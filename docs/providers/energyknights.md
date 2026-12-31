# Provider: energyknights

This document is the maintenance reference for the Energy Knights extractor
(`providers/energyknights.py`, with its DSO and tax readers in
`providers/_energyknights_overlays.py`, its formula rows and their units in
`providers/_energyknights_formulas.py`, and the rows and the feed-in of the cards from
January 2027 in `providers/_energyknights_sheets.py`). It explains how the extractor addresses Energy
Knights' monthly tariff cards, how the energy / injection / tax / DSO fields are
parsed for each supported product, and the land mines a future maintainer
must know when Energy Knights changes its cards. The test module
`tests/test_energyknights.py` is treated as ground truth throughout: it pins the
expected parse output against fourteen real fixtures, and
`tests/test_energyknights_2027.py` against seven of January 2027.

Related reading:

- [../provider-framework.md](../provider-framework.md) - the extractor protocol, the
  `SupplierExtractor` / `Contract` / `SupplierSnapshot` dataclasses, and the shared PDF
  helpers this module calls.
- [../pricing-model.md](../pricing-model.md) - how `DynamicRates`, `InjectionRates`,
  `TaxOverlay` and `DsoOverlay` are consumed by `compute_breakdown`.
- [energyvision.md](energyvision.md) - the closest sibling for the energy math: both
  cards print their formula in EUR/MWh excluding VAT, so the coefficient takes the VAT
  gross-up and no rescale.
- [energiebe.md](energiebe.md) - the closest sibling for the Flanders DSO + tax table
  shape, and for a supplier selling a dynamic and a monthly-indexed product side by side.

## Overview

Energy Knights BV (Mechelen) sells residential electricity in Flanders only. It
publishes six products, three base and a "green" twin of each, since Optima
Online and its twin were withdrawn in October 2026. The integration tracks all
six, and the two withdrawn ones for the households still under contract on them:

| Contract id | Card product | Kind | Settles on |
| --- | --- | --- | --- |
| `energyknights_agilior` | Agilior Online | `dynamic`, quarter-hourly | `Belpex_15`, the 15-minute day-ahead price |
| `energyknights_agilis` | Agilis Online | `dynamic`, hourly | `Belpex_h`, the hourly day-ahead price |
| `energyknights_essentia` | Essentia Online | `spot_monthly` | the month's plain mean; up to December 2026 `Belpex-RLP-M` for offtake, `Belpex-SPP-M` for the credit |
| `energyknights_agilior_green` | Agilior Online Green | as above | as above, plus the green adder |
| `energyknights_agilis_green` | Agilis Online Green | as above | as above, plus the green adder |
| `energyknights_essentia_green` | Essentia Online Green | as above | as above, plus the green adder |
| `energyknights_optima` | Optima Online *(withdrawn 2026-10-01)* | `dynamic`, quarter-hourly | `Belpex_15` |
| `energyknights_optima_green` | Optima Online Green *(withdrawn 2026-10-01)* | as above | as above, plus the green adder |

Agilior and Agilis are the same card design on different settlement grids (two separate
PDFs, one slug each); the only thing separating them in the parsed snapshot is
`DynamicRates.quarter_hourly`.

That flag and the `index` token are independent fields, and only the card decides which
is right. `_extract_rows` (`energyknights.py`) already refuses a card whose printed
index differs from the declared one, but nothing tied that to the flag the coordinator
actually bills on, so a product declared on `Belpex_15` with the flag left off would
parse clean and silently price a 15-minute contract on hourly slots. A module-level
assertion (`energyknights.py`) now pins the pairing against
`_QUARTER_HOURLY_INDICES`. It fails on an unknown token paired with the flag as well as
on a mismatched pair: a new 15-minute index has to be classified by someone who has read
the card, since defaulting it either way is the same mistake facing in one direction or
the other. Essentia Online
is also the contractual fallback for both: page 3 of every dynamic card says that
consumption Fluvius cannot deliver quarter values for is billed "volgens het variabele
tarief (Essentia Online) dat van toepassing is in dezelfde tariefmaand".

**Optima Online is withdrawn, and priced on its last card.** It is Agilior's card for a
household whose home energy management system trades its flexibility on the imbalance
market, sold from December 2025 (as `Elektriciteit Optima`, slug `optima`) to September
2026 (issue #135). Every one of those months printed `Belpex_15 * 1 + 12` and
`Belpex_15 * 1 - 12` on the Agilior layout, on a 15,00 EUR abonnement in December 2025
and 25,00 after. Two things on it are not modelled. What the imbalance trading earns is
paid in "munten", depends on the EMS and is not published. The EMS's own service fee was
printed once, 10,00 EUR/jaar for Flexio by Lifepowr on the December 2025 card, and listed
with no value from January 2026. The October 2026 listing names neither Optima Online
nor its twin, so both carry `withdrawn=date(2026, 10, 1)`. The card also says a contract
whose imbalance service stops, for instance when the EMS operator's agreement ends, moves
to Agilior Online.

**The green twins are the same card plus one row.** `Groene stroom (c€/kWh)`, no formula
and no footnote, so it is on the same VAT-inclusive basis as the printed rate columns and
is added straight to every register's offset - a bi-hourly or night-circuit customer pays
it on every kWh too, so putting it on the mono offset alone would under-bill them. It is
**not** a constant: April to November 2025 printed 0,42 c€/kWh against 0,32 before and since,
so a hardcoded adder would have been a quarter light those months. It is mandatory on a green
card, since the row is what the customer is paying the premium for.

**The plain cards of October 2025 print that row too**, and are billed without it.
Agilior's, Agilis's and Essentia's contradict themselves: they carry `Groene stroom
(c€/kWh) 0,42` and "We garanderen dat jouw stroom uit 100% duurzame Belgische bronnen
komt", but list "grijze stroom" as what the customer chooses, and the green card's note
that the green power is charged for ("Hiervoor wordt een extra toelage aangerekend") is
not on them. The plain cards of the months around them print neither. So `_green_premium`
(`energyknights.py`) adds the row on a green product alone, whatever a plain card prints.

`DISCOVER_IDS` lists the six published slugs so `discover()` only flags a genuinely new
product, and the module asserts that every slug it still sells is in that set - otherwise the
nightly catalogue check would report our own products as new. The same check reports a
slug the listing stops naming, which is why Optima Online and its twin left the set when
Energy Knights withdrew them: kept, they failed it every day.

## Fetching

Every card is served from a stable, product-keyed URL, so there is no listing to resolve
and no versioned blob to chase:

```
https://www.energyknights.be/website/getCurrentTariffchart/par/<slug>/offtake/nl
```

The `/website/` prefix is part of the path. Without it the site answers 404. So is the
`par` segment, which the site added on 1 October 2026 beside a `prof` one for its
professional cards, and so is `offtake`, added on 29 December 2026 beside an `injection`
one for the feed-in. Each time every URL without the new segment, current and archive
alike, answered 404 at once, which stopped all six contracts. Slugs are `agilioronline`,
`agilisonline`, `essentiaonline` and `optimaonline`, and the same four with `green`
appended.

`offtake` and `injection` give the same file, byte for byte, for every month up to December
2026, so `_read_card` reads the first alone. From January 2027 the feed-in is on a card of
its own, read beside the other ([below](#the-cards-from-january-2027)).

A withdrawn product never asks its current address (`_last_card`). That answers with the
homepage, except on a session that has already read an archived month: the site keeps
the last card viewed in its session cookie and serves it there, so with Home Assistant's
shared session, which keeps cookies, a year-to-date walk would leave a past month's card
to be read as the current one. `fetch` reads the archived card of the month before
`withdrawn` instead, and `probe` answers a key that never moves.

```
config (contract_id) -> fetch(): GET the product's card URL
                                    |
                                    v
                             _read_card(): fetch_pdf_text_layout() -> layout text,
                             and the feed-in card's from January 2027
                                    |
                                    v
                             parse_snapshot(contract_id, text, url, products, beside)
```

`probe` HEADs the same URL and the feed-in card's, and its key names both. Energy Knights sets a `Last-Modified` stamped at the moment
it generated the month's card (09:00 on the last day of the preceding month for the
August 2026 set), so the freshness key flips exactly when the rates do and the
coordinator does not need the 24 h TTL fallback.

`discover` scrapes `https://www.energyknights.be/par/tariffcharts` for
`getCurrentTariffchart/par/<slug>/` hrefs. The October 2026 listing no longer links
Optima Online or its twin, which have left `DISCOVER_IDS`, so their return would be reported
as a new product.

### The 302 that is not an error

An unknown slug, a malformed month or a month outside a slug's window all answer
**HTTP 302 redirecting to the marketing homepage**, and aiohttp follows redirects by
default. The result is a 200 carrying about 480 KB of HTML, which is the same order of
magnitude as the 334 KB card, so no size heuristic can tell them apart.

Nothing in this module inspects the payload, because it does not have to:
`_fetch_validated_pdf_bytes` (`providers/_pdf.py`) checks the `%PDF` magic bytes and
raises `expected a PDF, got ..., at <url>`, which `is_transient_fetch_error` correctly classes as
**permanent**. Never add a size check here.

## Units

This is the part to read before touching a number.

The card header says `Alle prijzen en tarieven zijn inclusief 6% btw`. That statement is
**not true line by line**:

| Row | Basis as printed |
| --- | --- |
| `Abonnement (€/jaar)` | VAT-inclusive |
| `Verbruik ... (c€/kWh)` | VAT-inclusive |
| the formula column | **excluding VAT**, per `(*)Tariefformule in EUR/MWh excl BTW` |
| `optie "solar" (c€/kWh) (1)` | **excluding VAT**, per footnote `(1) Bedrag niet onderworpen aan BTW` |
| `Bijdrage energiefonds (€/maand) (1)` | **excluding VAT**, same footnote |

The card's own arithmetic settles it. On the August 2026 Agilior card, which quotes a
VREG index of 127,50 EUR/MWh for offtake and 70,54 for injection:

```
offtake:    (127,50 * 1 + 12) / 10 * 1,06 = 14,79   <- card prints 14,79
injection:  ( 70,54 * 1 - 12) / 10        =  5,85   <- card prints 5,85
```

With VAT the injection line would print 6,21. Grossing it would overstate every solar
user's credit by 6%.

So the conversions are:

| Card | Snapshot | Conversion |
| --- | --- | --- |
| formula coefficient | `factor` / `formula_factor` | dimensionless multiplier on a EUR/kWh spot: `* VAT`, **no `* 10`** |
| formula offset (EUR/MWh) | `base` / `formula_base` | `/ 1000 * VAT` |
| injection coefficient | `InjectionRates.factor` | as printed, **no VAT** |
| injection offset (EUR/MWh) | `InjectionRates.base` | `/ 1000`, **no VAT** |
| `Abonnement` | `yearly_fixed_fee` | as printed |
| DSO c€/kWh columns | `distribution_*` | `/ 100` |
| DSO annual columns | `data_management_per_year`, `capacity_eur_per_kw_year` | as printed |
| `Bijdrage energiefonds` | `energy_fund_eur_per_month` | as printed, EUR/**month** |

`taxes.vat_rate` stays `0.0`, which in this codebase means "the values in this snapshot
already include VAT" rather than "no VAT applies". Same as every other residential
Flemish card here.

Every row read past a unit in brackets, the consumption and feed-in rows (`_formula_row`),
the abonnement and the green row, reads that bracket up to the next copy of its own label
with its bracket at most, which reads the same unit and row. The feed-in label's quotes
are each one optional piece with the blanks beside them. A card of labels with no closing
bracket, or a run of blanks around `solar`, costs its length: before, the first was read
to its end again from each label and the second split between runs of blanks in every
way (`test_a_crafted_card_is_read_in_time_linear_in_its_length`).

### The cards from January 2027

The offtake card states its formulas in c€/kWh, on an index that includes VAT as the price
does, and then what each is made of (`_energyknights_sheets.py`, `is_sheet` on the heading
"Opbouw van de energieprijs"):

```
Dynamisch kwartier Belpex_15 × 1,03 + 2,2578 17,15
14,461 c€/kWh incl. 6% btw (2027-01).
Vaste energiecomponent + 0,7420
Bijdrage groene stroom + 1,1554
Bijdrage WKK + 0,3604
```

14,461 is the 13,642 of the feed-in card and 6%, and `14,461 × 1,03 + 2,2578` is the 17,15
printed, so 1,03 multiplies the day-ahead price and its VAT, and 0,7420 is 7 EUR/MWh
excluding it: December's `x 1,03 + 7`. Every row is held to that (`_formula`), which refuses
a formula, an index or a VAT basis restated on another scale.

The two contributions, a block of their own before, are in the formula. The components have
to add up to the base of each row, within the rounding, which is what says so and that
nothing else is in it. They are taken out of the base and stay in `flanders_renewables`,
with `TaxOverlay.renewables_signed` set, so the two add up to the price printed. The green
twin's `Groene stroom (100% Belgisch) + 0,3180` stays in the energy leg as its adder did.

**Essentia changed index.** Both its cards name `Belpex`, "het rekenkundig gemiddelde van de
Belgische day-ahead marktprijzen per kwartier gedurende de betrokken maand", where the ones
before name `BelpexRLP` and `BelpexSPP` (`_ContractDef.sheet_index`). So its offtake carries
no `rlp_indexed` and its credit `month_indexed` instead of `spp_indexed`. A contract signed
on an earlier card keeps the index it was signed on.

The feed-in card is one for a product and its green twin: it names the plain product in its
intro line and both in "uitsluitend beschikbaar in combinatie met een afnamecontract voor
Agilior Online of Agilior Online Green", which is what is checked (`_SOLD_WITH_RE`). It has to be for the
month and the last day of the offtake card, so while one of the two is not up yet December's
card stands. Its credit bears no VAT, "Terugleververgoeding: 0% btw", and its formula is held
to its own reference price. The fee it prints, 25,00 or 10,00 EUR, is owed by a feed-in
contract left without its offtake one; "Afzonderlijke vaste vergoeding voor teruglevering"
is 0,00, and a card that prices it is refused, since no such fee is modelled.

### The units are read off the card

The conversions above hold only for the units the card states, so `_extract_rows` and
`_extract_injection` check them before taking a number (`_misstated_unit`,
`_energyknights_formulas.py`). The unit of each formula is `(*)Tariefformule in EUR/MWh
excl BTW`, printed once beside the energy rows. The unit of the index its coefficient
multiplies is that of the VREG price the indicatives are worked out at: `jaarprijs voor
afname. (2026-11 = 180,03 €/MWh)` among the consumption rows and `voor teruglevering.
(2026-11 = 93,78 €/MWh)` under the solar one. Every card on file, January 2025 to November
2026, spells them `EUR/MWh` and `€/MWh`, and nothing else is accepted. A formula stated in
another unit, or in none, goes the way of a row that does not read: the card is refused,
naming the unit found and the one expected, except that a dynamic card leaves out a dag,
nacht or exclusief nacht row, since it bills its mono formula alone. Restated in c€/kWh,
as OCTA+ restated its own in November 2026, the formulas would otherwise parse clean with
every offset ten times too small.

### The double rounding

Energy Knights rounds the ex-VAT cents to two decimals **before** applying the 6%. On
the May 2026 Agilior card, `(1,07 * 100,71 + 7) / 10` is 11,47597, which rounds to 11,48
and grosses to 12,17 - the figure the card prints. A single multiply gives 12,16.

This does not affect any stored value, since the coefficients are what get stored. It
matters when a test reconstructs the printed price from the parsed coefficients to prove
the VAT bake landed, which `test_the_offtake_indicative_reconciles_with_its_own_formula`
does, so the helper there rounds twice.

## The energy leg

### Agilior and Agilis

`DynamicRates(factor, base, yearly_fixed_fee, quarter_hourly)`. The card prints four
consumption rows (enkelvoudig, dag, nacht, exclusief nacht) and every dynamic card
published so far repeats the same formula in all four, which is what `DynamicRates`
models: one coefficient pair for every meter.

No `current` is stored on the injection leg for these two. The credit settles against
each slot's own index, so the printed figure is an illustration.

### Essentia Online

`SpotMonthlyRates`, from `kind="spot_monthly"`. The card prints four registers with
genuinely different coefficients, and all of them are carried:

```
Verbruik enkelvoudig      14,66   BelpexRLP * 1,03  + 7
Verbruik dag              14,97   BelpexRLP * 1,045 + 8
Verbruik nacht            14,32   BelpexRLP * 0,997 + 8
Verbruik exclusief nacht  14,32   BelpexRLP * 0,997 + 8
```

The dedicated exclusive-night pair is populated even though it happens to equal the
off-peak one on every card so far: `pricing.py` routes it ahead of the bi-hourly band
test, because that circuit is billed per meter rather than per hour of the day, and
OCTA+ proves the two rows can diverge. A test asserting the four are all *different*
would be asserting a coincidence.

All four rows are mandatory on this card, and only on this card. A dynamic card repeats
one formula in all four registers and `DynamicRates` carries a single coefficient pair
for every meter, so Agilior and Agilis read the mono row and a missing band row there is
an unread column. Essentia bills all four, so a row that goes missing is a silent
re-price instead: relabelling the dag row on the August 2026 card moves peak hours
-2,05% and off-peak +2,39%, and every bound in the live check still passes, because what
is left behind is entirely plausible.

**Nothing of the printed c€/kWh column is stored**, and that is the whole reason this
product is `spot_monthly` rather than `variable`. The figure is computed from the VREG
weighted average annual price, not the Belpex-RLP-M the contract settles on, and Energy
Knights publishes both series at `https://www.energyknights.be/par/priceparameters`. Over the
26 months that table covers, for Fluvius Antwerpen:

| | offtake (RLP) | injection (SPP) |
| --- | --- | --- |
| months at least 10% apart | 19 of 26 | 23 of 26 |
| range | -24,7% to +56,2% | -56,1% to +242,9% |

The VREG series barely moves (78 to 116 EUR/MWh over two years) while the settled index
swings 55 to 131, which is why the gap is large and signed both ways. As an *estimator*
of the month's settled index the printed figure is about 20% out on average and the
previous month's settled value about 15%; the plain arithmetic mean of the ENTSO-E curve,
which the coordinator resolved the coefficients against until the profile could be blended
per DSO, is about 5% out and always in the same direction (below). The leg now carries
`rlp_indexed` with the `flanders` blend, so it resolves against the Fluvius curve of
Synergrid's profile instead, which reproduces all eight BelpexRLP values Energy Knights
published for 2026 to 0,01 EUR/MWh. Energy Knights sells in Flanders only, so the
customer's DSO curve is always that one.

`spot_monthly` is in `SPOT_PRICED_CONTRACT_KINDS` (`const.py`), which routes the
config flow through `async_step_api_key` (`flow_wizard.py`) with a `vol.Required`
field validated live against ENTSO-E. So the coefficients always resolve, at the cost
that a user without a key cannot add this contract at all: they reach a password field
with no skip and the only exit is closing the dialog. That is exactly energie.be
Variabel's behaviour, and it is the trade this measurement buys.

## Injection

| Contract | Card row | Shape |
| --- | --- | --- |
| Agilior / Agilis | `optie "solar" ... Belpex_15\|h * 1 - 12` | `factor` + `base`, no flags, no `current` |
| Essentia, up to December 2026 | `optie "solar" ... BelpexSPP * 0,98 - 10` | `factor` + `base` + `current`, `spp_indexed=True` |
| Essentia, from January 2027 | `Belpex` on [its feed-in card](#the-cards-from-january-2027) | the same, `month_indexed=True` |

The two dynamic cards settle the credit on the same per-slot index as their offtake leg,
which page 3 states outright: the quarter values are quoted *"voor zowel afname als
injectie"*. So that leg carries no `current` at all, the same shape EnergyVision
Dynamisch and Bolt Dynamisch use, and the printed 5,85 is an illustration.

Up to December 2026 Essentia settles it on Belpex-SPP-M, the solar-weighted monthly mean, while its energy
leg indexes on the load-weighted Belpex-RLP-M. `spp_indexed` is what stops the
coordinator resolving the formula against the energy leg's mean. Both legs are now
*exact*: for the offtake see the `flanders` blend above, and on this side, measured
against Energy Knights' own published series, the
SPP-weighted mean the coordinator already computes from Synergrid's solar profile
reproduces the settled `BELPEX_SPP_M` to 0,007% mean and 0,015% worst over 2026-01..07.
Its `current` is kept anyway, because that profile has to land before the mean can be
computed and the coordinator leaves the credit on the printed figure until it does; it is
a VREG-derived illustration averaging 56% from the settled index, so it is the cold-start
value and never the answer.

`Contract.spot_indexed_injection` stays `False` on all six. It exists to offer an
*optional* key to a contract whose kind does not collect one, and every kind here is
spot-priced, so the key is already mandatory. `scripts/live_check.py` pins
`energyknights_essentia` to the `"spp"` shape, and to `"month"` on a card of 2027
(`_INJECTION_SHAPE_FROM_YEAR`): an unlisted `spot_monthly` derives
`"present"`, which asserts only that a leg exists, so the flag and both coefficients
would go unchecked. The dynamic pair needs no entry, because `"present"` asserts `factor`
and `base` exactly as `"spot"` would.

The offset is a deduction large enough that the credit turns negative whenever the index
falls below it - below 12 EUR/MWh on the August 2026 card, which happens at summer
midday, precisely when a PV installation is exporting.

## Network tariffs

The card prints the eight Fluvius areas **twice**, once for a digital meter and once for
a classic one, and the two differ by far more than rounding:

| Fluvius (Antwerpen), 2026-08 | digital | classic |
| --- | --- | --- |
| afname normaal | 5,35 c€/kWh | 8,09 c€/kWh |
| capaciteitstarief | 52,37 EUR/kW/jaar | 130,92 EUR/kW/jaar |

`_extract_dsos` (`_energyknights_overlays.py`) cuts at the `klassieke meter` header and
reads only the digital block.
Both markers are matched case-insensitively and only when they stand alone on their line.
A plain substring search binds the digital one to the solar footnote instead, *"Heb je
zonnepanelen en een digitale meter?"*, which sits 921 characters above the table on every
card where that sentence is not wrapped (the January 2026 card is one). Each DSO row is
also confined to a single line, so a row that loses its figures raises instead of
inheriting its neighbour's: dropping Midden-Vlaanderen used to hand it Fluvius West's
numbers, 27% more distribution, reported silently. A row's label runs to its figures up
to the next copy of the label at most, which reads the same figures: run on to the first
digit, a line of labels without one was read to its end again from each.
Every Energy Knights product is sold as "100% digitaal" and the dynamic ones bill on
meetregime 3 quarter values, which only a digital meter produces. A parser that read the
classic block would over-bill a typical Flemish entry by a few hundred euro a year.

The digital table's five columns are afname normaal, afname ex nacht, databeheer SMR1,
databeheer SMR3, capaciteitstarief. SMR3 is taken. Energy Knights has printed the two
databeheer columns at the same value on every card since January 2025, so the column choice has never mattered in practice. Should they ever
diverge, that is the decision to revisit.

An area whose row does not read is left out of the table, never handed the next row's
figures. `fetch` then refuses the live card rather than adopt it: a partial table would
leave that area's users with no distribution charge at all, which prices lower than the
truth (`require_every_area`, `_parse.py`). `fetch_for_month` refuses the running month's
card the same way (`running_month_short_of_an_area`), so the last good card stands in. A
past month's card keeps its short table: its energy is what the month is billed on, and
the month cache bills the missing area on the nearest card of the same calendar year that
prints it (`_with_nearest_area`, `snapshot_areas.py`). A table where no row reads at all
raises (`test_a_live_card_missing_a_dso_row_is_refused`,
`test_a_past_month_keeps_a_short_network_table`, `tests/test_energyknights.py`).

Two fields the card does not supply:

- `network_ceiling_eur_per_kwh` - no Energy Knights card prints the VREG `maximumtarief`.
  It is a regulated rule that applies whether or not the card prints it, so
  `resolve_vreg_network_ceiling` (`providers/_resolve.py`) now supplies it from
  Fluvius's tariff sheet (`fluvius.py`) for every Fluvius overlay but the social tariff's, here and on every other
  supplier whose Flemish card does not supply it. It never binds at the 2,5 kW
  floor and only on a low yearly volume above it, so the practical impact is small; see
  [the pricing model](../pricing-model.md).
- `prosumer_eur_per_kva_year` - the card **does** print it (54,63 EUR/kVA/jaar for
  Antwerpen, in the classic-meter table), but `fees.py` gates the prosumer fee to
  Wallonia and this is a Flanders-only supplier, so it is left `None`.

## Taxes

The block is a **two-column interleave**, and `Standaard tarief` heads a row in both
columns:

```
Bijdrage energiefonds (€/maand) (1)   Bijzondere accijns (c€/kWh)
Standaard tarief 0,00                 Verbruik tussen 0 en 3.000 kWh 4,8760
Niet-gedomiciliëerd 10,07             Verbruik tussen 3.000 en 20.000 kWh 4,8760
Beschermd tarief 0,00                 Verbruik tussen 20.000 en 50.000 kWh 4,8760
Energiebijdrage (c€/kWh)              Bijdrage groene stroom en WKK (c€/kWh) (d)
Standaard tarief 0,0000               Bijdrage groene stroom 1,16
Beschermd tarief 0,0000               Bijdrage WKK 0,36
```

A bare `Standaard tarief\s+(NUM)` matches the energy fund (EUR/month) and the
energiebijdrage (c€/kWh) interchangeably, which is a hundredfold unit error in whichever
direction it lands. Both patterns therefore anchor on the header line above them. The
header's bracket and the rest of its line each run to the next header at most, which reads
the same row under it: open to the closing bracket and to the end of the line, a line of
headers was read to its end again from each.

Both values happen to be zero on the August 2026 card, so a silent miss would look
identical to a correct parse. `test_tax_block_reads_each_column_of_the_interleave` uses
the May 2026 card, where the energiebijdrage is 0,2042, to prove the anchors hold.

The `Standaard tarief` fund row is taken, not the 10,07 `Niet-gedomiciliëerd` one: this
integration prices a domiciled residential entry, the same choice every sibling extractor
makes. The card's own spelling is `Niet-gedomiciliëerd`, with two e's.

Every value in this block is VAT-inclusive as printed, the excise included: 4,8760 is
4,60 x 1,06, and Ecopower, the one supplier here whose card is ex-VAT, prints 0,04748 for
the same band, which is 5,0329 / 1,06. The energy fund is the single exemption, per
footnote (1).

The excise is read from the first band, the one from 0 kWh whatever its upper bound:
3.000 kWh so far, 20.000 kWh on the table the law of 25 October 2026 set, as Ecopower's
November card prints it. Energy Knights prints three bands and they have
**not** always been equal: every month from 2024-06 to 2026-07 read
`5,0329 / 5,0329 / 4,8188`, and only from August 2026 is the table flat at 4,8760, after
the federal contribution was folded into the excise. The shared `regional_tax_overlay`
(`_parse.py`) reads the table that first band opens into `federal_excise_bands`
(`excise_tier_bands`), so a household above 20.000 kWh is billed the blend over its volume
for the months before August 2026, as on every card that prints the table. The flat August
table carries one rate and gives no bands.

## Quirks and land mines

**Nothing on these cards may be pinned as a constant.** Coefficients, offsets and the
standing charge all drift monthly. Agilior ran `x 1,07 + 7` on a 15,00 EUR abonnement
from January to July 2026 and `x 1 + 12` on 25,00 in August; its injection went
`x 0,86 - 5` to `x 0,94 - 11` to `x 1 - 12` inside the same year.

**Leaving early.** Up to the cards of December 2026 a contract ended in its first six months
owes six months of the standing charge (`minimum_fee`, [the pricing
model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)). January 2027's no
longer say so, so one signed on them owes its days.

**Two products can print the identical formula.** In August 2026 Agilior and Optima both
read `Belpex_15 * 1 + 12`, the same `- 12` injection and the same 25,00 abonnement. No
check on the formula or the figures can tell them apart, so `_require_product` reads the
card's own intro line, `Met <product> van Energy Knights kies je voor:`, and raises when
it names anything else. That also keeps the "Green" twin, which prints
`Agilior Online Green`, from parsing as the plain product. The name starts past the blanks
after `Met`, ends on a character that is not blank and is at most 120 characters long
(`_PRODUCT_RE`): the 168 Energy Knights card texts on file in November 2026 name products
of 13 to 32 characters. Unbounded, every "met" of a long line read the rest of it again,
and blanks around the name were split between it and its neighbours in every way.

**Energy Knights renames its products.** `Elektriciteit Dynamisch15` became
`Agilior Online` at the turn of 2026, `Elektriciteit Dynamisch` became `Agilis Online`
and `Elektriciteit Variabel` became `Essentia Online`. Contract ids do not carry
"online" for that reason. A future rename makes `fetch` raise loudly, which is the
intended failure.

**The coin rebate is not netted.** `Spaar korting met munten (€/jaar) 25,00` is an
average potential rebate for shopping through the supplier's platform, and footnote (2)
settles it on the ex-VAT amount. On the Agilior card it is numerically equal to the
abonnement, so netting it would report a zero standing charge to every user including
those who never use the platform, on a different VAT basis from every stored value.
Same treatment as Frank's cashback. `Lid van
energiegemeenschap (€/jaar) 0,00` is likewise not modelled.

**Only the Dutch card parses.** All three languages carry identical numbers, but the
French card wraps the long DSO names onto their own lines, splitting the label away from
its figures:

```
Fluvius (Halle-
5,64 5,12 18,92 18,92 59,41
Vilvoorde)
```

`_LANG` is pinned to `nl` for that reason.

**Footnote (3) is an orphan.** `Op administratieve kosten is 21% BTW van toepassing` is
never referenced from any row on pages 1 or 2, and page 3 says of the reminder fees that
`Op deze bedragen is geen BTW verschuldigd`. No 21% component is modelled from it.

## The archive

`fetch_for_month` reads `getHistoricalTariffchart/par/<YYYY-MM>/<slug>/offtake/nl`, so a past month
bills at the card Energy Knights actually published for it rather than at today's. Three
things make that work, and each of them is a way to get it wrong.

**The slug and the product name both change at 2026-01.** Energy Knights renamed all four
products at the turn of the year, so an archived month resolves under a predecessor:

| Contract | 2026-01 onward | before that | archive reaches back to |
| --- | --- | --- | --- |
| Agilior | `agilioronline` / "Agilior Online" | `dynamic15` / "Elektriciteit Dynamisch 15" or "Dynamisch15" | 2025-09 |
| Agilis | `agilisonline` / "Agilis Online" | `dynamic` / "Elektriciteit Dynamisch" | 2025-01 |
| Essentia | `essentiaonline` / "Essentia Online" | `variable` / "Elektriciteit Variabel" | 2025-01 |
| Optima | `optimaonline` / "Optima Online" | `optima` / "Elektriciteit Optima" | 2025-12, last 2026-09 |

The handover is clean, measured against the live site: no month resolves under both
slugs, and none is missing between them. Agilior stops at 2025-09 because `dynamic15`
did not exist before that, and Optima at 2025-12 for the same reason, not because of
the horizon.

**"Elektriciteit Dynamisch" is a prefix of "Elektriciteit Dynamisch15".** The product
guard compares the whole captured name, so it separates them; a prefix or a substring
match would hand every archived Agilis month the quarter-hourly card, and since the two
products carry the same formula against different grids, that is a wrong bill rather than
a failure. September 2025 spells it with a space and every later month without one, so
Agilior accepts both.

**The horizon is 2025-01 and it is not negotiable.** The 2024 cards print the pre-merger
ten Fluvius areas (Gaselwest, Iverlek, Pbe, Sibelgas, none of which exist in `const.py`)
and omit Halle-Vilvoorde and Zenne-Dijle, two live DSO keys; 2024-06 prints `0,05` and
`0,03` under a `(c€/kWh)` header, which are EUR/kWh values in a cents column; and the two
databeheer columns differ there (13,95 SMR1 against 15,14 SMR3) where every later card
has them equal. Their ENERGY block parses perfectly well, which is exactly the danger, so
the month is refused before any fetch rather than left to the DSO table failing.

Everything else is the shape `providers/ebem.py` already uses. An out-of-range month
or a retired slug answers 302 to the marketing homepage, which aiohttp follows, so the
payload is a few hundred bytes of HTML rather than an error status; nothing here inspects
it, because `_fetch_validated_pdf_bytes` rejects it on the magic bytes. Every failure
returns `None` rather than raising, since this runs inside the year-to-date walk and one
unpublished month must not take the whole year down. The exception is an error status:
an absent month answers 302, so a status never means absent, and it is raised like a
transient failure. The month cache then retries it rather than storing it as absent, and
the card archive's backfill records a failure instead of skipping the month. Reading the
404 of the October 2026 move as absent had emptied both without a word. The result goes through
`archive_validity_check`, and because these cards carry their own "geldig van ... tot en
met ..." range the authoritative tier always applies.
