# Pricing model

This document covers the pricing engine: the pure functions in `pricing.py` that
turn a supplier snapshot, a DSO overlay and a region into an all-in EUR/kWh
breakdown for a given hour, plus the injection (feed-in), capacity and prosumer
math that surrounds it in `injection.py` and `fees.py`. It is the reference for how each
Belgian contract kind resolves to an energy rate, how the network and tax layers
add up, how VAT is (or is not) applied, and how meter type routes the rate on
both the supplier and the DSO side. Read it before changing any rate arithmetic
or adding a contract kind.

Related docs:

- [architecture.md](architecture.md) - where the pricing engine sits in the data flow.
- [provider-framework.md](provider-framework.md) - the dataclasses (`EnergyRates`,
  `DsoOverlay`, `TaxOverlay`, `InjectionRates`, `SupplierSnapshot`) whose fields
  this engine consumes.
- [coordinator.md](coordinator.md) - how the coordinator fetches snapshots and
  spots, tracks the monthly peak, and calls into this engine each hour.
- [glossary.md](glossary.md) - Belgian-energy and HA terms used below (DSO, SMR3,
  bi-horaire, CWaPE, prosumer, injection).
- [data-sources.md](data-sources.md) - the ENTSO-E spot curve the dynamic and
  spot-indexed-injection paths depend on.

## Scope and design invariant

The engine is pure: no Home Assistant imports, no EUR values hardcoded in
source (`pricing.py`, `providers/base.py`). Every number comes from a
live-fetched `SupplierSnapshot`. All example numbers below are illustrative and
are taken verbatim from source comments; do not treat them as current rates.

The engine's central invariant is that a `PriceBreakdown`'s components sum to its
total, bit for bit:

```
energy + network + taxes == all_in
```

This holds because VAT is applied to each component separately and then summed,
never as `(e + n + t) * vat`, which would diverge by sub-femto-euro rounding once
`vat_rate` is non-zero (`pricing.py`, same reasoning at
`pricing.py` for `static_breakdown`).

## Public surface

`pricing.py` exports one result dataclass and a small set of pure functions.

```python
@dataclass(frozen=True)
class PriceBreakdown:      # pricing.py
    energy: float          # VAT-incl EUR/kWh, energy component
    network: float         # VAT-incl EUR/kWh, distribution + transport
    taxes: float           # VAT-incl EUR/kWh, per-kWh levies
    all_in: float          # == energy + network + taxes
```

| Function | Location | Returns | Purpose |
| --- | --- | --- | --- |
| `compute_breakdown(snapshot, dso_key, region, when, spot_eur_per_kwh=None, meter="mono", dso_tariff_mode="bi_horaire")` | `pricing.py` | `PriceBreakdown` | Top-level all-in EUR/kWh for one hour. |
| `energy_eur_per_kwh(energy, when, spot_eur_per_kwh, meter, region, dso_tariff_mode)` | `pricing.py` | `float` | Energy component; dispatches on the `EnergyRates` subtype. |
| `network_eur_per_kwh(dso, when, meter, dso_tariff_mode, region)` | `pricing.py` | `float` | Distribution + transport for the hour. |
| `taxes_eur_per_kwh(taxes, region)` | `pricing.py` | `float` | Per-kWh federal + regional levies that VAT applies to. |
| `taxes_vat_exempt_eur_per_kwh(taxes, region)` | `pricing.py` | `float` | Per-kWh levies billed at face value whatever the card's VAT basis (the Walloon connection fee). |
| `_routed_rate(base, energy, when, meter, region, *, bi_capable, dso_tariff_mode)` | `pricing.py` | `float` | Shared Fixed/Variable meter routing. |
| `_bills_pair(energy, meter, dso_tariff_mode, bi_capable)` | `pricing.py` | `bool` | Whether the day/night pair applies: the meter's answer, or under Impact the card's own statement. |
| `tou_slot(when, weekend_rule="weekend_offpeak")` | `pricing.py` | `"peak"|"transition"|"offpeak"` | TOU band for a datetime. |
| `dso_impact_band(when)` | `pricing.py` | `"pic"|"medium"|"eco"` | Wallonia Tarif Impact band for a datetime. |
| `is_offpeak(when, region, *, day_start)` | `day_night.py` | `bool` | Classic bi-horaire off-peak test, per region; `day_start` is the hour the entry's day register starts (`day_start_for`). |
| `is_belgian_holiday(d)` | `day_night.py` | `bool` | Federal public-holiday test. |
| `static_energy_eur_per_kwh(energy, band)` | `pricing.py` | `float | None` | Stable (no time-of-day) rate for a band. |
| `static_breakdown(snapshot, dso_key, region, band, dso_tariff_mode)` | `pricing.py` | `PriceBreakdown | None` | All-in for a static band, used by the YTD/current-year path. |
| `yearly_fixed_fee_for_meter(energy, meter)` | `pricing.py` | `float` | Supplier yearly fixed fee for the meter type. |
| `slots_per_hour(resolution)` / `slot_delta(resolution)` / `slot_start(when, resolution)` | `pricing.py` | `int`/`timedelta`/`datetime` | Quarter-hour vs hourly grid helpers. |

The injection, capacity, prosumer and Brussels-OSP arithmetic is not in
`pricing.py`; it lives in `injection.py` (the feed-in) and `fees.py` (capacity, prosumer,
Brussels OSP) and is documented in the later sections.

## The all-in formula

For one hour, `compute_breakdown` computes three VAT-incl components and their
sum (`pricing.py`):

```
all_in = energy(VAT) + network(VAT) + taxes(VAT)

  energy  = energy_eur_per_kwh(snapshot.energy, when, spot, meter, region, dso_tariff_mode)
  network = distribution(when, meter, dso_tariff_mode, region) + dso.transport
  taxes   = federal_excise
          + energy_contribution
          + regional_renewables(region)          # flanders | wallonia | brussels
  exempt  = region_connection_fee                # Wallonia only (taxes_vat_exempt_eur_per_kwh)

  each_component(VAT) = component * (1.0 + snapshot.taxes.vat_rate)
  taxes(VAT)          = taxes * (1.0 + snapshot.taxes.vat_rate) + exempt
```

Note what is deliberately absent from the per-kWh formula:

- `dso.data_management_per_year`, `capacity_eur_per_kw_year`, the Brussels OSP
  table, and `taxes.energy_fund_eur_per_month` are per-year or per-month EUR
  charges, not EUR/kWh. They are billed by the coordinator's cost sensors, not
  folded into the hourly all-in rate. `taxes_eur_per_kwh` sums only the per-kWh
  levies (`pricing.py`); `energy_fund_eur_per_month` is defined on the
  `TaxOverlay` (`providers/base.py`) but is not touched here.
- `data_management_per_year` carries three different charges depending on the
  region, and one of them is tied to the tariff configuration. The Walloon
  `terme fixe` is not billed under the CWaPE incitative configuration that the
  cards sell as the IMPACT tariff, and `_walloon_fixed_term_applies`
  (`fees.py`) is what drops it; nothing offsets it, because CWaPE set the
  capacity term that replaces it to 0 EUR/kW for 2026 through 2029. The Flemish
  `databeheer` and the Brussels `mesure` plus fixed-term pair are billed
  whatever the mode says.
- The Wallonia `region_connection_fee` is a per-kWh term and IS billed, but
  through `taxes_vat_exempt_eur_per_kwh` (`pricing.py`), not
  `taxes_eur_per_kwh`. Engie's Walloon card prints `Redevance raccordement(8)`
  and footnote (8) reads *"Vous ne payez pas de TVA sur ces couts"* — the same
  footnote that exempts the Flemish energy fund on its Flanders edition.
  `_finalize_breakdown` adds it to the taxes component **after** the VAT factor,
  so it lands at face value. On a VAT-inclusive card (`vat_rate == 0`) the total
  is identical either way; on a professional Walloon card it was billed at
  0,0009075 EUR/kWh against the 0,00075 printed, about 9,45 EUR/yr at 60 000 kWh.

### Regional renewables selection

`taxes_eur_per_kwh` starts from the two always-present federal levies and adds
exactly one region's renewables surcharge (`pricing.py`):

| Region | Terms added (VAT-able) | Added VAT-exempt |
| --- | --- | --- |
| Flanders | `flanders_renewables` | — |
| Wallonia | `wallonia_renewables` | `region_connection_fee` |
| Brussels | `brussels_renewables` | — |

The `TaxOverlay` carries all three renewables columns; an extractor that operates
in only one or two regions leaves the others at `0.0`
(`providers/base.py`). Illustrative magnitudes from the dataclass
docstring: Flanders roughly 1.5 c/kWh, Wallonia roughly 3.1 c/kWh, Brussels
roughly 2.7 c/kWh (`providers/base.py`, illustrative).

### VAT handling and the vat_rate == 0.0 convention

Belgian residential electricity is billed at 6% VAT, and every scraped
residential card prints numbers that are already VAT-inclusive, so the snapshot
convention for them is `vat_rate = 0.0` and the multiplier `1.0 + vat_rate` is
`1.0` (`providers/base.py`, `pricing.py`). Under that convention
the reported components match what the PDF prints exactly.

A non-zero `vat_rate` means the opposite: the snapshot carries the numbers
**excluding** VAT, at the rate given. The expert custom supplier does this today
(the user types ex-VAT coefficients, default rate the month's residential one), and professional cards,
which print *"Prix tva exclue"* at 21%, do the same.

VAT then has to reach two kinds of value, and only one of them goes through the
pricing engine:

- **Per-kWh rates** are grossed per component in `_finalize_breakdown`
  (`pricing.py`), uniformly across energy, network and taxes rather than
  smeared into the taxes component. Applying it per component before summing is
  what keeps `energy + network + taxes == all_in` exact (see the invariant
  above).
- **Fixed and annual fees** - the yearly fee, data management, capacity, the DSO
  and supplier prosumer forfaits, the Brussels OSP table - never reach that path:
  the live, YTD, backfill and compare paths each sum them raw.
  `_resolve.apply_vat` (`providers/_resolve.py`) bakes them once instead.

**Which rate.** A card that states its VAT rate is priced at it for everything on
its own basis; `TaxOverlay.card_vat_rate` records it. Three suppliers state none
(Bolt, energie.be, OCTA+ since June 2026), so their parsers gross the energy formula
by the residential rate as an assumption, recorded as `TaxOverlay.assumed_vat_rate`.
`resolve_vat_rate` (`providers/_resolve.py`), the first step of `_resolve_snapshot`,
moves exactly those coefficients (`_vat_basis.vat_grossed_fields`) onto the rate of the
month being billed (`vat_rates.residential_vat`), sets an ex-VAT card's assumed
`vat_rate` to it (Ecopower, were its sentence to go missing), and gives a
professional card the month's standard rate. The regulated figures published
excluding VAT - the flat excise, the VREG network ceiling and Brugel's power term -
are put onto a VAT-inclusive card at the rate it states, or else the month's
(`card_residential_vat`), by one rule, `on_card_basis`. A custom business entry
typing a 0 rate deducts VAT and typed every figure excluding it, which a 0
`vat_rate` alone would read as VAT-inclusive, so `providers/custom.py` records 0
as its card's own rate and those figures stay as published. A signing cohort
keeps the coefficients it signed for but not the VAT of the month it signed in:
`_CohortLegs.vat_rate` records the rate its leg carries and `energy_on` moves it
onto the month delivered (`cohort.py`). Every rate is the delivery month's and
none is applied backwards; with no table held the months take the constants, so
all of this is identity today.

`apply_vat` is called per config entry, from `_resolve_snapshot`
(`snapshot_resolve.py`), never before the shared snapshot cache: that cache is
keyed on `(supplier, contract, region)` and shared between entries that may
answer the VAT question differently. It is identity on a `vat_rate == 0.0`
snapshot, so it costs nothing for a residential entry. `CONF_INCLUDE_VAT`
chooses the factor: a business that deducts VAT sets it False and the card's
own ex-VAT numbers stand.

Two values are exempt outright and are never baked, whatever the card's basis.
The **Flemish energy fund** is levied VAT-free and the cards say so on the fund
row itself: Engie footnotes `Cotisation Fonds Energie Region Flamande(8)` with
*"(8) Vous ne payez pas de TVA sur ces couts"*, and DATS 24 marks `Bijdrage
Energiefonds Vlaams Gewest8` with *"8Niet aan btw onderworpen"*. It used to be
baked with the other annual fees, which charged a professional Flanders entry
12,18 EUR/month against an invoiced 10,07, about 25 EUR/yr on `current_year_cost`,
the compare quote and the config-flow estimate alike.

The residential cards print the fund a **domiciled** household pays, 0 since 2023. A
connection nobody is domiciled at, a second home for one, pays the non-residential rate
instead, and an entry that says so on the `domicile` step bills it off the Flemish
government's table for the year of each month billed (`resolve_domicile`,
`energy_fund.py`; see [config-flow.md](config-flow.md#domicile-whether-someone-is-domiciled-at-a-flemish-connection)).

Injection is the other: residentially it is VAT-exempt, and a professional card's is
credited as printed, excluding VAT, whatever `CONF_INCLUDE_VAT` says. Those cards tax it at
21% *"sauf si votre entreprise n'est pas assujettie TVA, ou bien si elle en est exemptée"*
(Engie), *"sauf si vous êtes soumis au régime d'exonération des petites entreprises"*
(Mega). An entry priced with VAT is a business that cannot deduct it, which is one that
charges none either, and a business that can owes what it is paid to the state. Grossed up
to December 2026, the feed-in of an exempt business was credited 21% too high, 25 EUR a
year on 2.000 kWh of Mega Smart Fixed. `InjectionRates.vat_applies` records what the card
says, for the live check.

### The federal energy contribution stops at a date, not at a card

The Belgian "bijdrage op de energie" was abolished as a line of its own on
2026-08-01 and folded into the special excise, which was flattened in the same
measure. It is a federal levy on consumption rather than a contract term, so
the DELIVERY month decides whether it is owed: a July bill still owes it, a
September one does not, whatever the card prints.

Three residential card families went on printing it into September 2026
(Cociter, Ecofix whose card is an OCR reading of a rasterized July one, and
TotalEnergies), so pricing their cards as printed billed a levy nobody
charges, roughly 7 EUR/year at 3.500 kWh.
`resolve_federal_contribution` (`providers/_resolve.py`) zeroes it for a delivery
month at or after `FEDERAL_CONTRIBUTION_ZEROED_FROM` (`const.py`), and
`_resolve_snapshot` (`snapshot_resolve.py`) applies it once on the way from a
stored card to a priced one, beside `apply_vat` and the two resolvers below.
Running there rather than in the parsers keeps the archive holding what each
card actually printed, needs no schema bump, and reaches every path that
rebuilds a bill. The month rows pass their own delivery month; every other
caller prices the running one.

The professional scheme kept the levy through that change, which is why the
resolver takes the flag: Bolt, Engie and Mega printed 0,0019261 ex-VAT on their
professional cards from August to October 2026, and a business owed it. The
law of 25 October 2026 replaced article 419, i), from 1 November 2026, and
bills professional consumption five excise tranches (11,10, 9, 8,30, 7,60 and
0,5 EUR/MWh) and no contribution, so a professional card's is zeroed from that
delivery month (`PROFESSIONAL_CONTRIBUTION_ZEROED_FROM`,
`const.py`). Bolt's, Mega's and TotalEnergies' professional cards
print 0 from November, Mega's beside the new tranches alone (1,11, 0,90 and
0,83 c/kWh ex-VAT, against October's 1,421, 1,209 and 1,139 beside the
contribution). Engie's November cards still print 0,19261 c/kWh beside the new
1,110 tranche, which is not billed, and its December ones drop it. A business
on the custom supplier is billed the contribution it typed whatever the month,
as its **Business contract** box says.
The live check still
reports every disagreement against the month's consensus, which is how a stale
card gets noticed at all (`docs/ci-and-testing.md`).

### The special excise is the law's, not a stale card's copy of it

The same measure set the residential special excise at 4,876 c/kWh incl. VAT
from 2026-08-01. It is a federal levy on consumption, so one rate covers the
whole country in any month and two cards disagreeing about it is one of them
being out of date: on the September 2026 cards thirteen suppliers print it,
TotalEnergies prints it rounded to 4,88, and Ecofix prints July's 5,03288
because its card is a picture of July's card, which no parser change can read
differently (about 5,49 EUR/year at 3.500 kWh).

`resolve_federal_excise` (`providers/_resolve.py`) writes the law's figure for a
delivery month, applied beside the contribution in `_resolve_snapshot`
(`snapshot_resolve.py`), and it is identity for a card that already prints it.
On the card's OWN VAT basis: most print the levy including VAT and Ecopower
prints it excluding, the engine grossing it later, so writing one number into
both would be 6% wrong for one of them. The basis is read from
`published_vat_rate` where `apply_vat` set it, since that step runs first and
zeroes `vat_rate` for an entry that deducts VAT, whose card still printed the
levy excluding it. The ex-VAT figure is the law's amount
whatever rate the card is on, so the bill follows the month's rate there as it
does on a VAT-inclusive card. A professional card is left alone: that scheme
bands the levy by annual volume and is a different rate entirely. A residential
card printing the household's degressive table is billed it for the months
before August 2026, which the law's text in force does not describe, and takes
the law's one rate from August on, its bands dropped: Aspiravi's cards went on
printing the July table into October 2026.

The figure is read from the law, not typed in. `excise_law.py` fetches the
consolidated text of article 419 of the programme law of 27 December 2004 from
Justel (`EXCISE_LAW_URL`, `const.py`) once a day and reads the household rate
under "consommation non-professionnelle", with every step the law has already
voted ("A partir du 1er janvier 2027: ..."), so a step is billed in its own
month. The date the current wording took effect comes from the law too: Justel
brackets every passage an amendment wrote and titles the bracket with its entry
into force, and the innermost bracket around the rate dates it (2026-08-01 for
the measure that flattened it). The table is held for the process and kept in
each entry's store, so a restart without the network still bills it.

Justel consolidates an amendment some time after it takes effect. The law of
25 October 2026 on the energy norm (Moniteur belge of 30 October 2026, numac
2026007970) replaced article 419, i), from 1 November 2026: 42,20 EUR/MWh
excluding VAT for a household, 4,4732 c/kWh with it, as Mega's and Eneco's
November cards print, then 39,20, 36,20 and 34,20 each 1 January from 2027 to
2029, where the text it replaced had 43, 40 and 38. Justel still printed that
text the day it took effect, so `excise_law.py` types the new steps in
(`_AMENDED_STANDARD`) and lays them over a reading that starts before
1 November; a reading that starts on it is Justel's consolidated text, as it
has printed since, and is billed as read. A consolidated text only prints the
wording in force, so with a text that starts on 1 November the months of
August to October 2026 take the rates they had, 46 and, for a protected
customer, 1 EUR/MWh (`_REPLACED`), provided the law has been read at all.

The consolidated text is only the wording in force, so a month before the
first step it holds is billed as the card prints it, which is every month
before August 2026. A card standing in for such a month is the exception
(`_proxy_for_month`, `snapshot_resolve.py`): it prints another month's levies,
so the month takes the household excise schedule and the energy contribution
the law then set, read from Justel's archived copy of the article as it stood
before the measure (`EXCISE_LAW_ARCHIVE_URL`), ended where the archive's note
says, and started the day after the last rate the law that wrote it fixed in
its own articles, read from that law's page, which the bracket's footnote
links: from 1 July 2023 to 31 July 2026, since that law billed the first band
42,5755 EUR/MWh from April to June 2023. Earlier months stand in with the
card's levies, as before. A month's own card is not given them: the quarterly
notices article 420 provides for are on no page the law is read from, and
only the card carries one (the cards of July 2023 to July 2026 show none was
issued).
The same holds while the law has never been read, which is a host that cannot
reach Justel at all: once read, the table is kept in the store across
restarts, and a fetch that fails with nothing held logs a warning every six
hours. A page that does not parse as the article (a layout change,
or a bot check served instead of the law) keeps what is held and logs a
warning. GitHub's runners are served such a check, so the live check cannot
read the law; the parser is tested on a saved copy of the page
(`tests/fixtures/justel_loi_programme_2004_fr.html`), and the live check's
consensus row still compares the cards with each other.

### Degressive federal excise

The federal special excise is normally one rate, but a card may print it as a
schedule that decreases by annual consumption band. `TaxOverlay` then carries
`federal_excise_bands` as `((upper_kwh, eur_per_kwh), ...)` ascending
(`providers/_resolve.py`), and `resolve_excise_band` (`providers/_resolve.py`)
resolves it against the entry's yearly volume (`entry_annual_kwh`) and writes
one rate to `federal_excise`. The pricing engine never sees a band.

The schedule is billed PER TRANCHE, which the cards state outright: *"un tarif
degressif par tranche de consommation, calcule sur une base annuelle"*. So the
resolved figure is the BLEND over the year's volume (`blended_excise_rate`,
`providers/_resolve.py`), not the rate of the band the total lands in. At the
professional schedule Mega printed until October 2026, a 30.000 kWh site pays
the first 20.000 at 1,421 and the rest at 1,209, which is 405,10 EUR/year and a
1,3503 c/kWh blend; billing all 30.000 at 1,209 gives 362,70. The engine prices
per hour and cannot know where in the year an hour sits, but it does not need
to: the charge is defined on an annual basis, so the year's total over the
year's volume is the honest per-kWh figure, and the annual bill is exact
whenever the volume estimate is.

A volume past the last band is billed at the last band's rate for the
remainder. Until July 2026 the household excise was a schedule too (5,0329 to
20.000 kWh, then 4,8188 and 4,7467), and most residential cards print it,
as rows or as a footnote. `excise_tier_bands` (`providers/_parse.py`) reads it
from the row the parser bills, each further row starting where the one before
ended, so another volume table on the card is never taken for it, and a table
whose tiers all carry one rate leaves `federal_excise_bands` at `None`, where
the resolver is identity. A run of thousands groups that starts no row is
passed over whole (`_tier_row`), since every group in it reads to the same end. Cociter prints the first tranche alone, and
energie.be and Frank say the excise is degressive without printing the other
rates, so a household above 20.000 kWh on those cards is billed the first
tranche on every kWh.

### The Flemish network ceiling

The ceiling is the VREG's, not the card's. It is one rate for the whole of
Flanders per calendar year, so a card stating another one is wrong rather than
different, which is the reasoning `resolve_federal_excise` already follows for
the excise. `fluvius.py` reads it, EXCLUDING VAT as the regulator sets it,
off Fluvius's tariff sheet of the delivery year (see
[data sources](data-sources.md#part-6-the-vreg-network-ceiling-and-capacity-floor-read-from-fluviuss-tariff-sheet-fluviuspy)),
and `resolve_vreg_network_ceiling` (`providers/_resolve.py`) puts it on every
Fluvius overlay, except on the social tariff, whose CREG network component
replaces the operator's tariffs and has no capacity term to cap. A year whose
sheet has not been read stands on the latest earlier sheet held, never a later
one, as the capacity floor and the analog kWh rate do: from 1 January until
Fluvius lists the new year's sheet, and for a year whose sheet no longer
reads, the cards that print no ceiling would otherwise bill capacity uncapped.
While an earlier year's figure stands in, a card printing a higher ceiling
keeps its own, since the cards whose figure is read print their own year's
and the ceiling has never fallen; a lower one, as Mega's and Bolt's 2023 and
2024 figure, gives way to the stand-in (`tariff_sheet_held` tells the two
apart). Only before any sheet has been read does the card keep the figure it
prints whatever it is.

Five suppliers read it correctly and are unaffected: Luminus, Frank and
energie.be print 0,3472738 including the 6%, and energie.be's professional
card and Ecopower print the 0,3276168 behind it. DATS 24 is what settles that
it is not a per-DSO term, printing it as a COLUMN of its DSO table with eight
identical copies, one per Fluvius area. Mega and Bolt print 0,2035480 instead,
the 2023 and 2024 ceiling (0,1920264 before VAT), which would cap about 1,7
times too tight and UNDER-bill; Bolt prints that figure on its Wallonia and
Brussels cards too, where no VREG tariff exists, and on its professional card
without the VAT conversion Mega does make. Ten further suppliers print no ceiling
at all, so the cap simply never bound for their Flemish entries.

It is resolved BEFORE `apply_vat`, which rewrites `vat_rate` to 0 for an entry
that deducts VAT: a resolver running after it would read an ex-VAT card as
VAT-inclusive and put the ceiling 6% above the rate it is compared against.
Only the Fluvius overlays are touched, whatever regions the card covers.

The Flemish cards print a `maximumtarief` per kWh, and Ecopower states what it
does: *"zou u met het capaciteitstarief en het nettarief per kWh meer
nettarieven betalen dan met het maximumtarief? Dan betaalt u het
maximumtarief."* So the capacity charge plus the per-kWh network term may not
exceed the ceiling times the volume, and `_capped_capacity_annual`
(`fees.py`) takes the excess off the capacity term, which is the leg that
produced it.

It cannot be applied without a volume, and the volume it wants is a YEAR's:
the rule caps the two network legs against what the year carries, so a running
total cannot measure itself against it. `_annual_consumption_kwh` supplies the
same figure the excise band and the volume tranche resolve against
(`entry_annual_kwh`: a full year of meter, then the typed figure, then a shorter
measurement scaled up, then the household default), and
`_capped_capacity_year_eur` returns the capped year, of which the caller bills
each day its `1 / days_in_year` share.

All three figures have to be on ONE VAT basis, and on a professional card they
were not. `apply_vat` grosses the overlay's EUR/year fees and leaves every
per-kWh rate as printed, because the pricing engine grosses those per
component; the ceiling is a per-kWh rate and was grossed with the fees anyway,
so the headroom came out as a gross ceiling minus a net distribution term.
The ceiling now stays as printed and the difference is grossed where the
comparison happens, against a capacity charge that already is. On a
residential card the factor is 1 and none of this moves. Every path that bills the charge goes through it -- the
live `capacity_cost` sensor, the year-to-date walk and the backfill's per-hour
accrual, each handing the cap the card's own `vat_rate` (the backfill handed the
default 0 and sat a fifth short on its headroom) -- because it used to sit on the
quote paths alone, and a card printing
a ceiling then had it honoured in the compare page and billed straight through
by the sensor the compare page is meant to match. At the regulated 2,5 kW
floor the ceiling cannot bind at all, since the card's minimum is that same
2,5 kW of capacity. Above it, on Fluvius Zenne-Dijle at the 2026 rates, it
reduces the charge only below roughly 600 to 2.450 kWh a year for a peak of 3
to 12 kW (`_capped_capacity_annual`, `fees.py`), so
nothing moves for a typical household and the gap shows on a low-volume
connection with a high peak, such as a garage box or a second home.

### Monthly-indexed variable cards

A variable card can print a rate that is not what the contract bills. Cociter
Tarif Variable prints one computed from the PREVIOUS month's BELIX and labels it
so ("le prix indique est calcule avec l'indice BELIX du mois precedent ...
renseigne a titre indicatif"), while note (7) indexes the contract on the
delivery month's own arithmetic mean and settles it retroactively. Billing the
printed rate therefore bills last month's index: the April 2026 card's printed
12,6625 c/kWh is exactly the formula at March's BELIX of 92,61, and April
settled at 78,93 and 11,5749.

`VariableRates.month_indexed` marks such a card, and `_month_indexed_leg`
(`cohort_legs.py`) resolves the coefficients against the delivery month's mean
through the same `SpotMonthlyRates` leg a signing cohort uses, so all five
costing paths follow one decision. BELIX is exactly the arithmetic monthly mean
the coordinator already computes, so nothing is approximated here.

Without an ENTSO-E key it returns `None` and the printed indicative stands: the
key is offered as an optional, skippable step to every contract the registry
flags `month_indexed_energy`, on any solar regime, and an entry that skipped it
is better served by a rate a month stale than by no energy leg at all. That
holds for the running month only: the next card prints the BELIX the month
settled at and names it ("dans ce cas-ci septembre 2026"), so
`cociter.fetch_for_month` rebuilds a closed month's printed rates through their
own formulas at that value (every meter row on the variable card, the three
bands on the trihoraire one, each recording it as `index_realised`) and flags
the month `SupplierSnapshot.provisional` until that card is out.

Eneco Zon & Wind Flex and Flex One are the same shape on an RLP-weighted index,
Belpex-RLP-M, and Eneco closes the loop itself: every card footnotes "de
maandprijs berekend op basis van de laatst gekende waarde van Belpex-RLP-M
(08/2026: €133,4366/MWh)", the realised value of the month before, to four
decimals. Up to November 2026 `eneco.fetch_for_month` therefore looks one card ahead and
settles an archived month on the value the next card prints (`VariableRates.index_realised`,
with `current` re-resolved on it), which is the figure Eneco invoices. Measured
on the 2026 cards the printed estimate ran from 1,50 c/kWh over (April) to
2,50 c/kWh under (June). The cards of 2027 are on the plain mean and name a value taken
before the month was over, so December 2026 and later settle on the indexation document
Eneco publishes (`settle_on_document`, `_eneco_index.py`). A month not published yet keeps its
estimate and is flagged `SupplierSnapshot.provisional`, so the monthly cache
re-asks after its TTL instead of filing the estimate as a closed month's fact.

The running month has no published value yet, and Eneco's own rule for a
settlement that falls inside it is the index "berekend op basis van de tot dan
toe gekende waarden van Belpex Day Ahead Market". So the Flex cards carry
`month_indexed` and `rlp_indexed`, `_month_indexed_leg` re-prices them like
Cociter, and `_energy_month_spot` resolves the leg in this order: the month's
published `index_realised` when the splice found one -- which is asked FIRST
and needs no day-ahead cache at all, so an empty one still bills a settled
month exactly -- else the RLP-weighted mean of the cached hours (`_rlp_month_mean`, Synergrid's profile as `synergrid_rlp.py`
reduces it, reproducing Eneco's seven published 2026 values to the cent), else
the plain mean while the profile is not loaded. The feed-in credit keeps the
plain mean: Belpex-injectie is the arithmetic one, and the live tick computes the
two means separately for that reason. Without an ENTSO-E key the printed figure
stands, as on every month-indexed card.

`TimeOfUseRates.month_indexed` does the same for a time-of-use card that prints
one formula per band: Luminus SmartFlex, and Engie Empower Flextime, whose
"Flextime Heures pleines = 2,3228 + (0,1487 x EPEXDAM)" rows sit on the very card
whose Empower Variable rows were already re-priced. Both become the three-band
`SpotMonthlyRates` leg carrying the card's weekend rule.

The trihoraire card is the same contract on the three CWaPE bands and carries
the same note (7), so `ImpactRates.month_indexed` marks it and the three band
formulas become a `SpotMonthlyRates` leg carrying `factor_pic` / `factor_medium`
/ `factor_eco` with their ceilings, chosen per hour by `dso_impact_band`. Its
September 2026 card printed August's BELIX of 129,32 in every band; the month
to the 7th ran at 136,24, which moves PIC from 19,0079 to 19,7414 c/kWh. A
closed month settles on the next card's BELIX as the variable card's does, and
the splice hands `ImpactRates.index_realised` to the banded leg, so a keyed
entry bills it with no day-ahead cache for the month.

Bolt's variable cards print their rates at the QUARTER's indices, "Belpex Q3
2026" on the October 2026 card, one RLP-weighted mean of the Walloon DSOs'
curve per meter register and CWaPE band, and bill each month on its own: "le
prix de votre energie est calcule sur la base du prix du marche de
l'electricite de ce mois-ci", which the household's invoices of July to
September 2026 bear out (issue #223). `VariableRates.quarter_indexed` marks
the card as printed, and `_month_indexed_leg` re-prices on it as on
`month_indexed`, which these cards leave False: a version that predates the
quarter flag then keeps billing the printed rates rather than one month's
mean with no per-register spread. With a day-ahead source the card is rebuilt
in `_resolve_snapshot` on its month's own index per register
(`month_registers.resolve_month_registers`): the mean of the month's hours of
that register weighted by the load profile, on the weekday 07:00-22:00 day
and the CWaPE bands its one table for all regions is computed on (over the
third quarter of 2026 the hourly cache gives 139,14 / 147,50 / 131,96 for the
printed 139,36 / 147,78 / 132,12), every rate set to the card's formula at its
register's index (`settled_registers`) and the leg flagged `register_months`,
`month_indexed` and no longer `quarter_indexed`. `_quarter_leg`
(`cohort_legs.py`) carries each register's spread from the mono index on its
base, so the month bills its own spreads, and `_energy_month_spot` resolves
the mono on the month's mean like any month-indexed card. No `index_realised`
is recorded: the mono is the day-ahead's own mean, as the price history takes
it. A closed month is rebuilt only where the cache holds it from its first day
to its last, and the running month on its days so far each tick its
day-ahead grows (`register_stamp`). The feed-in figures of the variable settlement are rebuilt
the same way on the SPP-weighted means (`settled_spp_registers`), which loads
the solar profile for such an entry (`_spp_weighting_enabled`). Without a
day-ahead source, or for a closed month too thinly cached to average, the
quarter path stands: the printed rates, and the next quarter's card settling
them (`bolt.settle_month`), or the quarter's mean where a key exists but the
month cannot be averaged. See [providers/bolt.md](providers/bolt.md#quarterly-index).
Luminus ComfyFlex and ComfyFlex+ index on the quarter too, on its plain Belpex,
but print a formula per meter register, which `_quarter_leg` bills as it stands
rather than as a spread; their feed-in formula, on the same index, is
`month_indexed` for want of a quarter flag on a feed-in leg, and settles with
the energy. See [providers/luminus.md](providers/luminus.md).

Luminus, TotalEnergies, Bolt, Elegant and the social tariff settle a closed month IN PLACE rather than through
`fetch_for_month` (`settle_month`, `providers/_settle.py`). The card held for the month, the card
archive's row or the supplier's own answer, keeps every field, and only its
month-indexed energy and feed-in legs are re-priced at the index the next card
gives for the month, with `index_realised` recorded. Elegant publishes it apart from the cards, and its archive can
serve an older issue of a card than the one held. Luminus's next card names
it ("Belpex = 156,41 EUR/MWh (valeur de l'indice de septembre 2026)"), and
replacing the card instead would lose the new-customer campaign the archive
strips. TotalEnergies names neither index, so its next card's printed rates are
solved through their own formulas for the index and the Belpex_M they were
printed at, where that index is the closed month's own (December 2026 is not
settled on January's); that card is the live one while its month runs and the copy
TotalEnergies keeps beside it after, so a month the daily card archive run
did not settle while it was served still settles, but for December 2025,
whose next card was issued again at January's own index (`_REISSUED`). Until the
next card is out the month stays `provisional`, and at TotalEnergies also while
its feed-in card still names the month before or its monthly block is not
read, or no two cards of the range are printed at one index (`_range_index`),
the other leg settling meanwhile; a card misprinted or with its block unread
settles its energy on the index two other cards agree on. Bolt's variable
cards settle a quarter at a time for an entry with no day-ahead source: the next quarter's card prints that quarter's
index for each meter register and Impact band, each rate is rebuilt on the
month's formula at its own index (`settled_registers`), and the mono index is
recorded; its variable folder addresses no card by month either, so the next
card is the live one. Where that card prints no index, as from January 2027, the
card archive works the quarter's out and holds the month settled on them
([providers/bolt.md](providers/bolt.md#a-quarter-no-card-prints)). Luminus ComfyFlex settles a quarter at a time on the index
the first card of the next quarter names, every register on its own pair. The
social tariff's price is regulated and settles nothing; its feed-in does, off the
supplier's next social card ([providers/social.md](providers/social.md#feed-in)). A
signing cohort bills such a month on its own formula at
each of those indices (`_on_settled_quarter`, `cohort_legs.py`), or at the
month's own where the card was rebuilt on them, not on the spreads its signing
card printed.

A signing cohort without a key bills a settled month the same way as one with a
key: `_cohort_legs` keeps the signing card's coefficients whenever the month
being billed carries `index_realised`, which the leg bills with no day-ahead
cache at all, and drops them only for a month that has not settled, which then
bills its printed rate as an entry with no start date does. Its rate and nothing
else: the standing charge does not depend on the index, so such a month, the
live tick and the projections bill the signing card's
(`_with_standing_charge`, `cohort_legs.py`), as a keyed cohort does every month. A
signing card that prints no formula, as Mega's Online Flex of April 2025,
leaves each month on its own card's rate and is billed its standing charge the same
way, key or not.
Engie's Easy Variable needs no key at all: its formulas read ENDEX101, a futures
average each month's card names for its own month before the month starts
(`forward_indexed`), so a cohort is billed its signing pairs at the value the
card of the month billed prints, the running month's included, as a static rate
(`_at_forward_index`, `cohort_legs.py`). A month whose card names none keeps its
printed rate with the signed standing charge. Every supplier that
settles a month records the index its own formula reads (the RLP-weighted one
at Eneco, EBEM and TotalEnergies, the quarter's per register at Bolt, one BELIX
for Cociter's three bands), so the signing card's formula at that index is the
contract's figure. Keeping the month's own figure instead billed the energy off
one card while the feed-in, frozen with it (issue #85), was credited off the
signing card. The per-day walk a keyless entry takes bills such a month on the
recorded index (`static_energy_eur_per_kwh`) rather than dropping it for want
of a mean. The leg carries only the index of the month it bills, keyed or not,
and none on the live tick: a spot-monthly signing card carries its own month's,
which the day and night sensors fell back on while the running month had no
mean yet.

A month before the later of the tariff card month and the contract start
date's, which the year to date counts from 1 January unless the entry bills from
its start date, is on no signed formula at all. `_effective_snapshot_for_month`
hands `_cohort_legs` the month it bills, and such a month
(`_cohort_first_month`) gets what an entry with no start date gets: its own
card, re-priced on its own index with a key (`_month_indexed_leg`), feed-in
included. Every contract kind alike, a fixed or dynamic cohort's earlier months
too. Billing them on the signing card put an Engie Direct Online contract signed
in August 2026 13 EUR under its own cards over January to July at 3500 kWh a
year, key or not. Neither date alone will do: a switcher on June's card
supplied from August was not on the contract in July, and a renewal onto
August's card of a supply that began in 2020 was on the terms it renewed until
then. An entry that names only one of the two starts there.

The day within the tariff card month picks no card, except on a supplier that
issued more than one card in that month: Bolt's fixed cards of March 2026,
12,98 c/kWh up to the 13th and 15,61 from the 14th. The signing card is then the
one in force on the day the entry says it signed, else on the day its supply
began, where that is in the same month (`signing_day_of`, `signing_card.py`),
and everything else above still keys on the month.

### Monthly-indexed feed-in credits

The same lag applies to a feed-in credit. Eneco Power Fix, Fix One, Flex and Flex One
print a credit "berekend op basis van de LAATST GEKENDE waarde van Belpex-injectie",
i.e. the previous month's, while the contract indexes it monthly and settles
retroactively. `InjectionRates.month_indexed` marks that, and the credit then
resolves against the delivery month's mean on the live tick, in both
year-to-date walks and in the backfill. Measured on the August 2026 card, the
printed 6,38 c/kWh against 8,0649 that August settles at: a 20,9%
under-credit. A closed month is settled on the value the next card prints
(below), and that is also what an entry without a key is credited.

A signing cohort keeps the feed-in formula it signed (`_cohort_injection_from_archived`,
`cohort_legs.py`), so until its month settles an entry with no day-ahead source is
credited that formula at the index the month's card was printed at, read back from
that card's own figure and formula (`printed_injection_index`, `_settle.py`). The
figure itself is another contract's: TotalEnergies' Walloon feed-in went from `0.02132 *
BELPEXM - 0.625` on the March 2026 card to `0.04225 * BELPEXM - 0.5` in December,
and a March signer was credited December's printed 9,34 c/kWh where the signed
formula gives 4,34 at the same index (issue #233). The printed figure stands where
it tells no index: it sits at the card's floor, or is the figure the supplier stated
the month settled at. A feed-in credited per register (Bolt's variable settlement) has
each of its figures put on the signed formula the same way, with a day-ahead source
or without (`on_signed_registers`, `_settlement_grid.py`).

Where the two cards name different indices the signing card's leg stands whole, on
every path: OCTA+ credited the plain Belpex until March 2025 and the solar-weighted one
since, so a cohort of then is credited its own formula on the month's plain mean, and
the figure its signing card printed while no mean is held. A card that printed none,
Trevion LifePowr's of March to May 2026, leaves the credit unknown there. The live
tick takes the index and that fallback from the leg it prices, not from today's card:
in November 2026 it showed such an OCTA+ contract today's 6,65 c/kWh, a figure on the
other index, beside a year to date credited 19,32. It stands whole as well where the
month's card gives no feed-in price at all, as OCTA+'s since January 2027.

Belpex-injectie is the plain arithmetic monthly mean of the Belgian day-ahead.
Checked against the real 2026 series it reproduces the card's own published
values to four decimals (March 92,6102 against the card's 92,6114, July
109,2488 against 109,2498), so nothing is approximated. `spp_indexed` remains
the solar-weighted sibling for cards that name Belpex_SPP; a card is one or the
other, never both.

A supplier that publishes the credit's index settles it outright, the way
Eneco's footnote settles the consumption leg. Eneco does it for the credit too:
the next card footnotes the month's Belpex-injectie beside its Belpex-RLP-M
("Belpex-injectie (09/2026: €156,4069/MWh)"), so `eneco.fetch_for_month`
settles the feed-in leg of every card but Dynamic on it, Fix and Fix One
included, with the month's own coefficients, and from December 2026 on the plain mean of
Eneco's indexation document. Three publish a solar-weighted one.
Trevion names the
month in as many words on every card since March 2026, and settles both of its
legs that way (`docs/providers/trevion.md`). EBEM prints the month just closed
on every following card ("Voor de injectie is dit op basis van het
SPP0-lastprofiel. De SPP0 vorige maand bedroeg 79,11"), so `ebem.fetch_for_month`
carries it on `InjectionRates.index_realised` and rebuilds `current` from the
card's own coefficients, and `_spp_injection_spot` answers that figure before it
considers any mean, up to November 2026: its cards from January 2027 print one
plain mean instead (`docs/providers/ebem.md`). From May 2026 on the two publish identical figures, which is what
makes them the market's numbers rather than one supplier's; over the three
months before that they differ by up to 1,3 EUR/MWh, so each is settled on its
own card and never on the other's. Elegant publishes the same series as its
EPEXDAMSPP from May 2026 on, and EBEM's figure for April. Its next card used
to name the month with both indices, but since November 2026 its tariff
archive's copies name an older month, so `elegant.fetch_for_month` settles both
legs on the series Elegant publishes on its own site (EPEXDAMREK and
EPEXDAMSPP, one row per month), the credit alone on Zeker & Vast and Budget Fix,
and both legs of the cards on sale since January 2027 on EPEXDAMREK
(`docs/providers/elegant.md`).
The mean it replaces is not the same number for these two. It weights each
hour's MEAN price by that hour's solar share, while both of their indices weight
each quarter by its own, and since PV output and the day-ahead price both move
inside the hour the two do not agree. Over January to August 2026 the computed
mean sat about 0,9 EUR/MWh above both published series in every single month,
worth roughly 1,8 EUR a year of over-credit at 2.000 kWh injected.

That is a difference in definition, not an error in the mean, and the hourly one
is not the wrong default: Energy Knights publishes its own settled Belpex-SPP-M
and the integration's hourly computation reproduces that series to 0,007%.
Computing every card at quarter resolution would simply move the 0,9 onto
Essentia. So the resolution is read as a property of the card, the way the RLP
blend is, and only the suppliers that publish a settled value are settled on
it.

Both flags live on the parsed snapshot, and the config flow cannot see a
snapshot before the entry exists. So the registry carries the same fact a
second time, as `Contract.spot_indexed_injection`, and the two have to agree.
When they do not, the parser wins on paper and loses in practice: no key step
means no spots, no monthly mean, and every path silently falls back to the
card's printed figure, which is the defect the flag was set to fix. Nine
contracts across five suppliers shipped in exactly that state.
`test_every_month_indexed_card_can_collect_a_key` holds the registry against
the live check's `_INJECTION_SHAPE` and `_INJECTION_SHAPE_FROM_YEAR`. A contract
whose KIND already collects the key for its energy leg (`dynamic`,
`spot_monthly`) is exempt and leaves the registry flag False, which is why
energie.be Variabel does not set it, and so is one whose energy is
`month_indexed_energy`, which is offered the key on every solar regime.

A per-slot credit can be month-indexed too. Engie Empower Flextime prints one
EPEXDAM formula per Flextime slot on the injection side as well, so its triplet
carries `factor_peak` / `base_peak` and the two sibling pairs beside the printed
figures, and `_bake_monthly_injection` bakes the three slots on the delivery
month's mean while `_tou_injection_rate` resolves them the same way in the
historical walks, on either month flag (`month_indexed`, or `spp_indexed` for a
triplet indexed on the month's Belpex_SPP), as the bake does. The slot is chosen by the energy leg's weekend rule whichever
shape that leg took this tick: `_tou_weekend_rule` reads it off a
`TimeOfUseRates` card or off the `SpotMonthlyRates` leg the card re-prices
through, so a Flextime entry holding a key does not fall off the slot rate onto
the flat Normal credit the moment its energy re-prices.

`month_indexed` also makes `_injection_is_spot_formula` return False outright.
Month coefficients are never a per-hour formula, and without that guard a card
that stopped printing its indicative would flip to crediting the current slot's
spot, which is the 0.6.7 mis-credit and is silent.

### The direct-debit reduction

Brusol's Groene stroom charged 250 EUR/yr and 230 on domiciliëring on its cards up to
September 2026, the only card in the registry that prices how the invoice is settled in
its standing charge. `SupplierSnapshot` carries the REDUCTION
(`direct_debit_discount_eur`), the config flow asks the household how it pays
(`CONF_DIRECT_DEBIT`), and `resolve_direct_debit` (`providers/_resolve.py`) takes one off the
other before the snapshot is priced, clearing the field as it goes.

Resolved there rather than at the six places that read a standing charge (the live tick,
the year-to-date, the backfill accrual, the config-flow annual estimate and both comparison
quotes) for the reason the excise band and the volume tranche are: a transform that has to
reach every cost path is baked once into the snapshot the entry reads, and those paths keep
reading one fee and knowing nothing about how it is paid. It runs BEFORE the tranche, which
can turn a spot-monthly leg into a fixed one: the fee travels across that conversion but a
reduction still waiting to be applied would not. The result floors at zero, since a
reduction larger than the charge it comes off would pay the household to be supplied.

`_direct_debit` (`entry_answers.py`) requires the stored answer AND the registry flag of
the card in hand, so on the comparison page the household's payment method reaches a target
whose card prices it and nowhere else.

### The green electricity option

Engie's Dynamic cards, residential and pro, print an optional supply of 100% Belgian green
electricity per kWh beside the consumption formula ("Option énergie verte": 0,530 c€/kWh with
VAT in December 2023, 1,060 since January 2024, 1,000 without VAT on the pro card), and the
pro Direct Online card prints it beside its rates (1,000 without VAT since January 2024). The
reader keeps it as `SupplierSnapshot.green_option_eur_per_kwh`, the
config flow asks the household whether it took it (`CONF_GREEN_OPTION`, unticked by
default), and `resolve_green_option` (`providers/_green_option.py`) adds it to the dynamic
leg's base, or on a variable leg to every printed rate and every formula base, so the
monthly leg a month-indexed card is billed through carries it too, clearing the field
either way. It runs first in `_resolve_snapshot`, on the card's own
basis, so every VAT step after it moves the option with the base it joined, and the engine
grosses a pro card's two alike. Only consumption takes it; the feed-in is untouched.
Dots' Dynamic and Dynamic Insights cards price their Dynamic Green option, "Afname groen" since January 2027, the same way
(0,419 c€/kWh with VAT), read off the footnote both print.
Engie's pro Easy and Flow cards up to September 2025 print the same option (1,000 c€/kWh
without VAT), but those contracts are not asked: the reader reads no figure on them, and a
contract signed on one bills without it.

The leg records the amount (`green_option_base` on the dynamic and variable legs, carried
onto the monthly one), as `resolve_volume_tier` records the tranche, because a signing base
typed on the signed-rate step replaces the formula's base: `_manual_energy_leg` lays the
typed base under the option rather than dropping it. `_green_option` (`entry_answers.py`) gates on the card in hand like
`_direct_debit`, so the comparison page carries the household's choice onto a target that
prices the option and nowhere else.

### Volume-tiered energy

EnergyVision's tiered range prices a first tranche of the YEAR's volume at a
flat rate and only the remainder on a monthly formula: *"de vaste
tariefcomponent van het product Groene stroom is geldig voor 10 jaar en is van
toepassing op de eerste 1.800 kWh verbruik"*, with the rest on
`1,12 x Belpex-RLP-M + 20 EUR/MWh`.

The engine bills per slot and cannot know where in the year's cumulative volume
an hour sits, so the tranche never reaches it. `SpotMonthlyRates` carries the
pair as data (`tier_kwh` / `tier_rate`) and `resolve_volume_tier` folds it into
the coefficients before the snapshot is priced, the same arrangement
`federal_excise_bands` has with `resolve_excise_band`. A fixed tranche blended
with a formula that is linear in the index is still a formula linear in the
index, so no new rate kind is needed:

```
w * rate + (1 - w) * (factor * mean + base)
    == ((1 - w) * factor) * mean + ((1 - w) * base + w * rate)
```

with `w` the tranche's share of the entry's annual volume.

The blend is the annual bill exactly rather than an approximation of it, and
the card is what makes that true. Its *Voordeelzekerheid* clause settles the
year so the full tranche is charged at the fixed rate whenever the volume
allowed it, so the year costs `tier_kwh * rate + rest * formula` however the
pro-rata-per-day allowance fell across the months. That also makes the
bi-hourly split free: the card puts 900 kWh of allowance on each register, and
since both registers bill the same two rates, splitting per register and
blending once over the year reach the same annual total.

The withdrawn Goedkope stroom is folded the same way and is not exact on two
counts its cards state. Its tranche is not every register's: the September 2025
card read gives it to "verbruik tijdens de zonne-uren", the issues up to March
2025 to the single or day register. A day/night meter is billed exactly only
while the kWh it counts reach the 1.000 a year; under that, the fold credits the
tranche to the other kWh too. And it has no Voordeelzekerheid: the allowance is
spread over the year, and a month using less than its share loses the rest, where
the fold assumes the whole tranche used (see
[the provider notes](providers/energyvision.md#the-withdrawn-goedkope-stroom-gs)).

The volume comes from `entry_annual_kwh`, which is the one answer three legs
share (this tranche, the degressive excise band and the Flemish network
ceiling): a full year of the coordinator's daily `_annual_volume` measurement
first, then the figure typed on the entry, then a shorter measurement scaled up
to a year, then the 3.500 kWh household default. `_annual_volume` itself, which
is also the kWh the compare page and the projection multiply, ranks them in the
same order, so a card is never priced on one volume and multiplied by another:
before the two agreed, a 30.000 kWh business whose 90 days scaled to 52.000 had
its rates resolved on the stated figure and its rows on the extrapolation. Only a
professional card is ever asked for a typed figure, so before the measurement
was wired in every residential tiered entry split against that default: at
August 2026's index a 6.000 kWh household was billed 88 EUR/year under its own
card and a 2.000 kWh one 53 EUR over it. What is still not exact is the volume
itself, since a household under 90 days of history has none measured and a
wrong estimate moves the split proportionally.

Under compensation the tranche is filled by the kWh invoiced, the draw less the export
the meter nets (`entry_annual_netted_kwh`, a full measured year of it or nothing): the
card's guarantee counts *"1 800 kWh facturés à ce tarif fixe"*. Shared out over the gross
draw until December 2026, the block of a home drawing 3.500 and feeding in 2.000 kWh
covered half of the 1.500 kWh billed instead of all of them, 31 to 69 EUR a year too much.
The excise band and the network ceiling keep the draw. A quote resolves both sides on the
regime it asks and on the volumes typed for it, or else on those measured, whichever
regime the export was measured under (`_quote_entry`, `compare_inputs.py`, and
`_own_card`, `compare_household.py`), and the contract as configured on the entry's own
regime, so typed gross volumes are not split over the netted register they replace.

The tranche is dropped rather than folded on an exclusive-night entry. The same
footnote that grants it withholds it there: *"van toepassing op de eerste 1.800
kWh verbruik van je enkelvoudig tarief ... Niet van toepassing op het exclusief
nacht tarief"*, with a day/night pair splitting it 900/900. The card prints no
per-register formula, so a night circuit falls through to the mono pair, and
folding the tranche into that pair credited it a discount it never receives.

And `current_price` shows the blend, because a
tiered contract genuinely has two rates at once and the blend is the annual
average of them, which is also the basis the card's own headline figures use.

A household inside the tranche has no variable leg at all and comes back as
`FixedRates`: leaving it as a zeroed-factor formula would price correctly and
still demand a monthly mean, and a month with no cached spot would then fail
the tick over a coefficient that cannot matter.

The folded leg keeps `1 - w` (`tier_formula_share`) and `w * rate`
(`tier_base`), because a signing pair typed on the entry is the card's
formula, not the blend: `_manual_energy_leg` folds it the same way. Edit settings
shows the card's own pair beside the boxes, off the card resolved without its
tranche (`_card_figures`, `config_flow.py`), so a household inside it sees it too.

### Welcome credits

A card may grant a one-off credit to a new customer's first year. It is an invoice line
rather than a tariff, so it is subtracted from the bill after every component of it, and
only when the entry carries a contract start date: without one there is no first year to
place it in. That year counts from the start date. A household supplied since before its
product's first card (`Contract.first_cards`) moved to it later: the year then counts from
the month of the card typed, where that is one of the product's first year, and there is
no credit otherwise, since a later card may be the renewal of the one moved to
(`credited_from`, `signing_month.py`). Bolt's, EnergyVision's, Frank's and OCTA+'s cards,
and Mega's residential ones since October 2026, do not keep theirs from the customers they
had already, so there it counts from any card month typed after the start date
(`Contract.renewal_credit_from`), unless a withdrawn product had no card left that month.
What the contract before it was still owed is left out then, unless the change is recorded
as a supplier switch, which prices each contract on its own card. A candidate on the
comparison page counts from the same day, as if signed when the household signed its own,
and is credited nothing either where that day is not known. `SupplierSnapshot`
carries the amount and the rule its card states (`welcome_credit_kind`), and
`_welcome_credit_eur` (`welcome_credit.py`) applies it:

| kind | who | grant | cap |
| --- | --- | --- | --- |
| `pro_rata` | EnergyVision's cards from July 2026 · Mega's residential cards from October 2026 · Frank's JN subscription waiver from November 2026, on the dynamic and the variable card | accrued by the day across 365 days from the start date, totalling the printed amount over a full year | Mega's and Frank's cards state none; EnergyVision's July to September 2026 cards: the supplier's energy component of the consumption (gross of any feed-in credit, never the network or tax legs) + the supplier's standing charge + the region's green / CHP contribution, prorated onto the credited days |
| `anniversary` | Frank Energie, JN (and HV and Korting until September 2026), on the variable cards as on the dynamic ones where they print one · Mega, 19 of 21 contracts up to September 2026, and its professional cards since · Bolt's Plenty cards · OCTA+'s Fixed, Fixed Impact and Flux cards from July 2025 to September 2026 and its Dynamic ones from February to September 2026 · EnergyVision's cards from November 2025 to June 2026 · DATS 24's cards of August 2024 to June 2025 and September 2025 to July 2026 | the whole amount, in the window the first anniversary falls in and no other | Frank's, Bolt's, OCTA+'s, DATS 24's and EnergyVision's cards up to March 2026 state none; Mega's states its own ceiling where it has one (`welcome_credit_cap_eur`: from September 2025 848 EUR on the residential cards, which state none since October 2026, and 800 on the professional ones, the same figure ex-VAT, but 1480 on the SME pair's; before that 371, then 530 from December 2024, and 500 on the professional ones, though 212 and 200 on Cosy Fixed's of December 2024 to February 2025); EnergyVision's April to June 2026 cards hold the lump to the three components above (`welcome_credit_lump_capped`) as the first contract year charged them, walked on its own, a calendar year at a time on each year's load curve, and held as the ceiling in every window the lump lands in (`lump_held_to_first_year`); a quote of the coming year measures it on that year |

Either kind carries a cap only where its card states it, which
`welcome_credit_lump_capped` says, and the feed-in bonus comes on top of it. Mega's
ristourne was held to the first cap until December 2026, up to 130 EUR short on an
October Cosy Fixed that draws next to nothing. Suppliers change rule between two months of
the same products: EnergyVision's July 2026 cards accrue a credit its June cards paid at
the anniversary, and Mega's October 2026 residential cards grant the ristourne *"des la premiere facture
d'acompte durant la premiere annee du contrat ... au prorata des jours de fourniture
d'energie"* and state no ceiling and no direct-debit condition, where every earlier card
paid at the anniversary. `ristourne_kind` (`_mega_overlays.py`) reads which per card, so a
September signing keeps the lump its card promised and an October one accrues.

How long an anniversary card makes the household wait is its own, and not always a year:
Mega's Zen Fixed up to September 2026 and Smart Flex from June 2025 to June 2026, and their
pro twins, grant the ristourne *"apres QUATORZE mois ininterrompus de consommation ... et
octroyee sur la premiere facture de regularisation apres cette periode"*, Cosy Flex and
Smart Fixed cards of March to May 2025 and Smart Flex, Online Flex and Online Fixed ones of
March after thirteen, and every other card after douze.
`welcome_credit_after_months` holds it, `ristourne_wait_months` (`_mega_overlays.py`) reads
it, and `_months_after` (`welcome_credit.py`) counts in whole calendar months because the card does.
It moves only WHEN the lump lands, never how much: the amount is measured over the first
year, which is a different sentence on the same card. Paying at a flat 365 days put a
December signing's 320,65 EUR in the calendar year before the one it was paid in. A
contract left on the day its wait completes was held for the whole of it, so the lump comes
off its last bill, on the day before the switch (`lump_due_by`, `signing_month.py`).

A credit accrued by the day stops with the contract, unless its card promises the rest:
Mega's Cosy Fixed grants its ristourne *"intégralement et une seule fois par contrat"* since
November 2026, *"le solde éventuel étant accordé lors de la première facture de
régularisation périodique ou, si celle-ci intervient plus tôt, lors de la facture de
clôture"*. A contract left within its first year is then credited all it still had to come on
its last day (`welcome_credit_rest_on_leaving`), 87 of the 175 EUR after six months. The
feed-in bonus stays with the days the contract ran. The day of the first settlement bill is
not known, so for a contract that runs on the credit accrues over the year as before.

Mega's ristourne is not a lump. It is *"une reduction de 4.929 c EUR/kWh ... sur le prix de
l'energie ... pour votre premiere annee de consommation nette d'electricite"* plus a flat
cut off the standing charge, so the amount depends on how much the household uses. Most
cards put a ceiling over the total and some do not: Dynamic's and the Off-peak ones, their
pro twins included, state none, nor do the first ones of Cosy, Online Flex and Smart Fixed,
the residential ones since October 2026 and pro Cosy Fixed's since September, and those are
billed uncapped because that is what their card says.
`welcome_credit_eur_per_kwh` carries the per-kWh half and is measured on the volume the
energy price was actually charged on, because the card says *"nette"* and a reduction
*"sur le prix de l'energie"* can only come off what that price billed. Only the
compensation regime bills a netted register: the Walloon reversing meter turns back, so
what is billed already carries the export. The injection regime bills the gross draw and
credits the export on a separate line, and no-solar has nothing to net, so on those two
the export never comes off. Taking it off on all three credited a 3500 kWh site exporting
2500 on 1000 kWh of ristourne, 123,23 EUR under what the card grants it.

That volume is the first contract YEAR's, not the window being shown. `first_year_net_kwh`
(`welcome_credit.py`) resolves it from the entry's own yearly figure (`entry_annual_kwh`, the same
cascade the excise band and the volume tier read) scaled by the window's export share, and
the accrual inside `_welcome_credit_eur` is what places the result in the window. The three
windowed callers, the year-to-date sensor, the backfill accrual and the compare page's
year-to-date column, each convert; `_year_ahead_welcome_credit` does not, because the bill
it quotes is already an annual one. Passing the window's own volume billed the per-kWh leg
on whatever share of a year had elapsed: at the March anniversary of a 3500 kWh Mega Smart
Flex entry the engine credited 114,03 EUR against the card's 291,50, and a 20.000 kWh one
took 326,78 against its own 848,00 ceiling.

The entry's yearly figure estimates a first year still running. Once that year has closed
its volume is fixed, and the cards say which one it is: *"Elle s'applique sur votre
consommation lors des 12 premiers mois de contrat, telle que determinee par votre
gestionnaire de reseau"*. `first_year_volume` (`first_year.py`) reads it then: the first
twelve months' metered draw, net of their export under compensation, and their export on
the injection regime, each over a full year of meter (`_full_year_kwh`), read once and kept
on the coordinator from a read the recorder answered, as the first year's charges are. An
export meter that recorded the year with nothing on it is a year without export, not a
meter short of one. `_welcome_credit_eur` takes it (`metered`) in place of the estimates,
for the per-kWh half, a percentage credit and the feed-in bonus alike. Priced on the
trailing year still, a lump already paid moved with every later day: a Mega Online Flex
contract signed on 5 October 2025, whose first year drew 2.442,6 kWh, is granted 107,01
EUR, and the year to date credited 106,99 on the day, 109,59 at the end of October and
117,04 on 31 December once an electric car added half again to the draw; a Smart Flex
contract paying after fourteen months was credited 118,50 on the day it was paid, where
its card grants 109,11. Every caller reads it: the year to date and the month's share of
it, the backfill, the compare page's year-to-date column, and the year ahead of the
contract held, on the compare page and on the projection (`_own_credits`), where a
fourteen-month lump is still ahead when the first year closes. Each side stands on its
own: a draw history that does not cover the year keeps the draw half on the estimate and
an export one the bonus, the other side still priced on the meter, except under
compensation, where the export comes off the draw and the draw half needs both. Reading
either gap as the whole year's sent both halves back to the trailing year: a return
register reading zero until panels went up after the anniversary moved the 107,01 above
to 120,87 by 31 December, 3,83 of it a bonus on export the first year never had.
The flat half may also depend on how the household pays: *"une reduction de base de 37.1 EUR
+ 5.3 EUR supplementaires en cas de paiement par domiciliation bancaire"*, which
`welcome_credit_direct_debit_eur` holds and `resolve_direct_debit` settles once onto the
credit, the way it already settles the standing charge's own direct-debit cut.

The cards state the flat half four ways, and all four are read: the total with the split
beside it, the total alone where there is no split, a flat-only ristourne with no
per-kWh term at all, and on Dynamic and pro Dynamic a total with what a household paying
another way loses (*"une ristourne de 100,7 EUR ... pour votre premiere annee ... Si vos
paiements ne sont pas effectues par domiciliation bancaire, la ristourne sur la redevance
fixe sera diminuee de 21,2 euros"*), read as a base of the difference and a supplement of
the loss. Where a card prints both a total and the split, the two agree, which is how the
reading was checked across the range. The cards of April 2024 to May 2025 that do not hang
the whole ristourne on direct debit print the base alone and the supplement in a sentence of
its own: *"la ristourne sur la redevance fixe
sera majoree de 5,3 euros"*, all but Online Flex's of April and May 2025, which cut the
price per kWh alone. Pro Cosy Fixed's of October 2025 to January 2026 grant the
whole flat half to direct debit and lose it whole without, so their base is zero.

A fourth shape makes the payment method decide the whole offer instead of a share of it:
*"Si vous souscrivez a un nouveau contrat Cosy Flex **et optez pour la domiciliation**,
vous beneficiez d'une ristourne composee de ..."*, with no reduced alternative stated, so
a household paying another way is granted nothing. `ristourne_requires_direct_debit`
(`_mega_overlays.py`) reads it and `resolve_direct_debit` drops the base, the per-kWh leg
and the cap together. Cosy Flex, Smart Fixed and both their pro twins state it, 45 of
their cards of March to August 2025 as *"Si vous soucrivez"*, and Online Flex's of April to
June 2024 did; pro Cosy Flex has printed each wording in different months, which is why it
is parsed off the card rather than listed. The two readings are exclusive and the supplement wins: a card
printing it is offering the rest a smaller credit, not none.

Beside the ristourne the Mega cards since March 2025 print a bonus on the first year's
EXPORT, the Smart ones since September 2024 and Dynamic's never: *"Si vous injectez de
l'energie, en regime de commercialisation contrainte,
vous pouvez egalement beneficier d'un bonus de 1,06 c EUR/kWh (TVA de 6% incluse) ... pour
votre injection sur le reseau de distribution pour votre premiere annee de souscription"*,
1 c/kWh HTVA on the professional cards, 0,53 TVAC on the residential ones since October 2026
and up to 5,32 on Smart Flex's of July 2026.
`welcome_credit_injection_eur_per_kwh` carries it (`extract_injection_bonus`,
`_mega_overlays.py`), as printed whatever the card's VAT basis, as the feed-in is, and
`_welcome_credit_eur` adds it after the ceiling, which the card states for the ristourne
alone. It is paid with the ristourne and on its wait, the two footnotes agreeing on all but
a few cards of March to May 2025 (a year against thirteen months). Only a household whose export is SOLD earns it: that is the injection
regime, since under compensation the meter nets the export and there is no feed-in price
to add a bonus to. The volume is a full measured year of that export
(`entry_annual_injection_kwh`, measured daily beside the consumption volume) or nothing,
the rule the projection already holds feed-in to, because PV is too seasonal for a short
window scaled by a day count. The compare page's year-to-date columns credit it as the
sensor does. A target quoted on another meter, DSO mode, settlement or direct-debit
answer is priced through a proxy entry (`_quote_entry`), which carries no coordinator, so
the proxy freezes the year of export its real entry measured beside the consumption
volume. A what-if into the injection regime from another one gets no bonus in the
year-to-date columns, since the household has no measured year of SOLD export to credit.
The annual columns and the projection credit it on the year of export they already
quote.
The Smart cards of July 2026 add "et disposez d'une puissance de raccordement inferieure ou
egale a 10 kVA", which the entry cannot answer: the flow asks no connection power on the
injection regime, so the bonus is credited as printed.

The residential Online Fixed cards from October 2026 and the Zen Fixed cards from
November grant the bonus *"pendant toute la durée contractuelle, dès la première facture
d'acompte"*, where Zen Fixed's October card said *"durant la première année du
contrat"*. `welcome_credit_injection_years`
holds the term the card opens on (*"à durée déterminée de 3 ans"*), `None` for one
*"à durée indéterminée"*, which the Walloon Zen Fixed card states, and one year on every
other card. `_welcome_credit_eur` accrues the bonus by the day over that term while the
rest of the credit stops at the first year, and `last_credited_day` reaches the term's
end, so the year to date and the month's share of it, the backfill, the compare page and
the projection all keep crediting it; the direct-debit question, which the bonus does not
depend on, still stops at the first year (`bonus=False`). Each later year is priced on
the same yearly export as the first, what the first year metered once it has closed.
Crediting the first year alone left a Zen Fixed signer exporting 3000 kWh 15,90 EUR a
year short from the second year.

Nineteen products therefore depend on how the household pays, the residential ones on
their cards up to September 2026 alone and both Smart Flex up to June's, and the flow
asks only where
`direct_debit_discount` is set in the registry (`_DIRECT_DEBIT_RISTOURNE`,
`_mega_contracts.py`). A product whose card states either dependence and which is missing
from that set is never asked, so the resolver is handed a default and the card's wording
never reaches the bill.

Luminus states its credit two further ways, as a new-customer CAMPAIGN tied to the month
of signing: *"En tant que nouveau client, vous beneficiez d'une remise de 33% sur les
couts energetiques, non-valable sur un compteur exclusif nuit, ... pendant 12 mois pour la
conclusion d'un contrat Luminus Comfy Electricite en septembre 2026"*, or as a volume,
*"une remise de 750 kWh"* paid *"12 mois apres la date de debut via un cashback"*.
`welcome_credit_pct_of_energy` and `welcome_credit_kwh` carry them.

Both need a rate to become money, and each takes the rate its own sentence names.

The percentage takes the household's OWN realised rate over the window
(`window_energy_rate`, `welcome_credit.py`): the supplier's energy component divided by what the
window drew. Its sentence names both registers (*"en heures pleines et creuses"*), and a
realised rate is what makes that work on every rate shape, blending a bi-hourly card by
the hours actually drawn rather than needing register weights, and a variable or
spot-priced card by what it really billed. It is measured over the contract's own
first-year days inside the window (`in_first_contract_year`, `welcome_credit.py`), which the
year-to-date walks and the backfill each sum beside the window's total: the campaign is a
share of what that contract charged, and the window's months before the start carry a
rate it was never a share of. Measured over the whole window, a Luminus Comfy signing on
5 September was credited at January to September's blended rate on the year and at
September's own on the month, and its months summed to 3,53 EUR less than its year. A
window holding none of those days (an anniversary lump paid in a later year) falls back
to the window's rate.

The volume takes the card's own single rate (`static_energy_eur_per_kwh`, band `single`),
because its sentence names one register: *"le prix unitaire en EUR/kWh TTC du cout de
l'energie, applicable aux compteurs mono-horaires tel qu'indique dans les presentes
conditions particulieres, par 750 kWh"*. Valuing it at the realised rate instead cost a
bi-hourly household 0,89 to 4,50 EUR and an exclusive-night one 16,28 to 18,52, and on the
two variable cards it floated with the year where the clause pins the signing card. A card
publishing no single rate falls back to the realised rate rather than crediting nothing.
The printed single rate is grossed by the entry's `taxes.vat_rate`, the way the engine
grosses the energy leg, so on an ex-VAT card billed with VAT it sits on the same basis
as a stated `welcome_credit_kwh_rate` (which `apply_vat` grosses) and the realised rate.
The October 2026 MaxxFlex and ComfyFlex+ cards name another single rate, *"le prix unitaire
en EUR/kWh TVAC de l'estimation annuelle de l'energie fournie applicable aux compteurs
mono-horaires"*, the card's own yearly estimate printed under the rates (20,70 c/kWh on
MaxxFlex Wallonia against a printed 18,87, 23,85 on ComfyFlex+ against 18,00). The parser
carries it as `welcome_credit_kwh_rate`, which takes precedence over the printed rate;
MaxxFix's card still says *"des couts energetiques"* and keeps the printed one.

A volume folds into the flat leg and inherits its cap, accrual and VAT basis; it is a
cashback at the wait the card states. A percentage comes off each kWh drawn: *"vous
beneficiez pour chaque kWh consomme d'une remise de 20 % sur les couts energetiques ...
pendant 12 mois"* on the October 2026 cards, and *"au pro rata sur vos prochains
decomptes"* on September's, whose statements carry what was drawn. So the walks hand the
kWh the window's first-year days drew (`drawn_kwh`, net under compensation) and the credit
is that share of what they were billed. Spread by the day over a year's volume instead, a
heat pump home signed in October 2026 was credited 59,72 EUR too little by 31 December. A
quote of the year ahead has drawn nothing yet and takes the percentage of the yearly volume.

Two rules the cards make necessary:

- The campaign is read from **its own sentence**, anchored between *"En tant que nouveau
  client"* and the signing gate. The October 2026 ComfyFlex card drops the gate and names
  the product in the anchor instead (*"En tant que nouveau client pour Luminus ComfyFlex
  Electricite, vous beneficiez ... d'une remise de 27 %"*), which gates it as plainly, so
  either form is read. The same block prints the loyalty discounts (below) in
  nearly the same words, *"12 mois apres la date de debut, une reduction de 5 % sur les
  couts energetiques ... pendant 12 mois ... au pro rata de la consommation de votre 2e
  annee"*. They also say
  "pendant 12 mois" and carry their own exclusive-night exclusion, so reading the card as
  a whole attributed that exclusion to the campaign. The 20 EUR once for taking the direct
  debit up is not modelled.
- `welcome_credit_excludes_night_meter` is settled by `resolve_welcome_credit_meter`
  against the entry's own meter, beside the direct-debit answer and for the same reason.
  The same resolver keeps a volume credit (`welcome_credit_kwh`) off an exclusive-night
  entry: the card grants it once per contract, and the main meter's entry has it.
- `welcome_credit_new_customers` is settled beside it (`_resolve_new_customer_credit`,
  `snapshot_resolve.py`). The campaign is for new customers alone, and luminus.be sets those
  apart from *"si vous etes deja client et que vous passez a un autre tarif"*, so another
  contract of the household's own supplier is quoted and ranked without it, and so is the
  entry's own bill when its last recorded switch left a contract of the same supplier
  (`previous_periods` hands each earlier contract the switch it began with). A typed card is
  the supplier's its household named (`real_supplier`, `signing_month.py`), and the social
  tariff that of whoever supplies it (`social_kept`): Luminus's to Luminus, while the one for
  another supplier leaves its household a new customer there. An entry with no
  recorded switch is taken for a new customer's. Of the other cards on file only Mega's up
  to January 2024 and DATS 24's of August 2024 word their credit that way, which was paid by
  the end of 2025 and is given without that condition. Mega's since name nobody or, some of
  them from September 2025, the customers it has as well, as do EnergyVision's, OCTA+'s and
  Frank's; so did Bolt's up to September 2026, which ask only for a new contract since.

A household offered another discount than its card prints types it on the signing-rate step
(`CONF_MANUAL_WELCOME_DISCOUNT`, in percent; #234: a Comfy contract at 43 % in the month its
card said 30). `with_typed_discount` (`signing_month.py`) lays it on the signing card last,
after every rule that withholds the card's own credit: the signing month, the new
customer's, the night meter's and the cold tick, none of which speaks of the household's own
contract. It replaces the card's discount, a lump or a volume included, by a percentage pro
rata of what the first year's kWh were billed, and 0 grants none. A bonus on the feed-in is
another offer of the card's and stays, as it does for a household that pays without direct
debit; one the card pays after a year accrues over that year instead, a card having one
`welcome_credit_kind`. That year is the card's own (`credited_from`), so a start date before the product
was sold still places none. It is laid on the entry's own contract alone, so a candidate on
the comparison page keeps its card's offer, and a contract kept by a recorded switch keeps the
discount typed for it, on another supplier's card standing in for its own as well. A blank
box leaves the card's credit as it is.

What a past month can be credited is bounded by what was CAPTURED. Luminus's own archive
endpoint serves a month's tariff without its campaign, so a signing before the project's
archive began capturing live texts cannot be recovered: the promo exists only on the live
card during its own month. The archive has captured since September 2026, `_snapshot_for_month`
(`snapshot_months.py`) asks it before the supplier's own archive, and `archive_cards.py` replays every stored
text through the current extractor whenever the parser changes, so months from then on
resolve for every entry whatever date it was installed. A future card that pro-rates without a cap, or caps a
lump, is what would split them.

The cap counts only the three components the card names. Not the energy fund, the
data-management charge or the Brussels OSP fee that sit beside the standing charge in
`_annual_static_fees`, which is why `_ytd_static_fees` reports the supplier's share
separately; and not the all-in figure the walks bill, which carries the network and tax
legs and is net of the feed-in credit, which is why both walks keep the supplier's energy
component beside it (`energy_component_ytd_eur`). All three count with the VAT the bill
charges on them. Measured against the all-in figure the
cap let a 365 kWh/year connection through at 42,61 EUR over a quarter where the card
grants 26,28, and capped a site exporting more than it used below its own energiekost.
It binds only on a very small connection: around 1.100 kWh a year against a 200 EUR
credit.

The amount is read from the SIGNING month's card (`signing_month_snapshot`), because the
credit belongs to the product version signed and EnergyVision moved its figure four times
between March and September 2026. Until that card has been read, on the tick inside setup or
while no source has given it and one of them, the archive or the supplier, does not answer,
no credit is given at all, unless the card in hand is still that month's own or both have
said before that they hold none. A supply that began before its tariff card month, on a
product sold already then, was renewed, and its first year's credit is the first card's,
which no setting names: the renewed card's stands in for it, a known limit, except where
the renewed card grants its own (`Contract.renewal_credit_from`).

Where no card of the signing month can be had, today's stands in, and a campaign printed on
it would then reach a contract never offered it. Bolt's Plenty offer is for *"un nouveau
contrat ... au cours du mois d'octobre 2026"*, and its variable cards are addressed by
version rather than by month, so a Plenty Online contract signed in March was handed
October's 9 c€/kWh cut. A card that names its month says so in `welcome_credit_signing_month`
(Bolt, Luminus, whose campaign is for contracts concluded in the card's month, and DATS 24,
whose korting is the offer of the month its card is valid for),
and `signing_month_snapshot` withholds the credit from any contract whose card month is not
that one, a compare candidate included, since it is credited as if signed when the household
signed its own.

The compare page credits both sides, or the household's real bill sits beside alternatives
priced as though nobody had ever been granted one, up to a whole credit in the household's
favour. The year-to-date column walks the same engine for a candidate and credits it from
the day the own contract's counts from, off the candidate's current card: what this year
would have cost on it, signed when the household signed its own. The annual column credits a
candidate what a customer signing it today is granted over the coming year
(`_year_ahead_welcome_credit`: 365 days plus the day a lump paid *"na een jaar"* lands on),
and nothing where the card names another signing month (`_candidate_welcome_credit`):
a supplier still serving the previous month's card on the 1st, while the new one is unpublished.
The household's own row carries whatever is left of its first year (`_own_credits`,
on what that year metered once it has closed). `_annual_welcome_credit` re-walks the
energy leg on its `energy` component for the cap, and `_annual_bill` takes the credit off
last. A Frank Korting tier therefore ranks on the year it would cost,
cashback included, instead of as JN's loser. `projected_year_cost` takes the same
remaining first-year share off its full year, read off the signing month's card the way
the running bill reads it, and reports it as `welcome_credit_eur`; before that the two
full-year figures on one entry disagreed by the credit.

A negative `yearly_fixed_fee` was the obvious shortcut and is the wrong model: a fee box
has no expiry and no cap, so it would keep taking the discount off every year with nothing
to flag it, and would be right only for households that never hit the cap.

The statistics backfill (`_backfill_cost_sensor`) subtracts the same credit per day, off
the same signing-month card and capped against the same three running components, so the
imported `current_year_cost` series meets the live sensor at the end of every day instead
of at a step of everything credited so far.

### The loyalty discount

Luminus's Comfy, Comfy+, ComfyFlex and ComfyFlex+ take a share of the energy cost off for a
customer they keep who pays by direct debit: 5 % in the second contract year and 10 % from
the third, on every card from December 2023 to December 2026. `SupplierSnapshot` carries
each step the card states (`loyalty_discounts`, one `LoyaltyDiscount` per clause: the months
it asks for, the share, and whether it is *"non-valable sur un compteur exclusif nuit"*, as
the cards up to September 2026 say).

- `resolve_loyalty` (`entry_answers.py`), beside the direct-debit answer in
  `_resolve_snapshot`, keeps the steps on the entry's own contract alone, for a household
  that answered it pays by direct debit, and off an exclusive-night meter where the card
  says so. Another contract, quoted or ranked, is one the household would be new to, its
  year to date included.
- The terms are those of the card each month is billed on. A month from the signing card's
  first on takes them off that card, with its energy price (`_CohortLegs.charges`,
  `cohort.py`), and any other month off its own. So a night meter supplied since before the
  archive's first card gets the discount from October 2026 on, the first card that no longer
  refuses it, and one signed on a card that does gets none.
- `loyalty_steps` (`welcome_credit.py`) dates them from the contract start date, or from
  that of the first contract it renews where the renewals were recorded as switches
  (`loyal_since`, `signing_month.py`): the clause asks for a customer of the contract
  *"sans interruption"*. A later step replaces the one before it. Without a start date
  there is none.
- `CreditTally` (`welcome_credit.py`) keeps the energy component of the days walked, times
  each day's share, in the per-day, per-hour and backfill walks alike, and
  `loyalty_discount_eur` in the breakdown is what it comes to. The base is the price of the
  energy alone, *"prix unitaire de l'energie, hors redevance fixe"*, gross of the feed-in
  credit. Under compensation it is the energy each register is billed once netted
  (`_NetAllocation.loyalty`): one that ran backwards is billed none, and takes nothing off
  the discount on what the others are billed.
- The year ahead takes the mean share of its days (`loyalty_share_ahead`) of the yearly
  volume at the contract's energy price (`_own_credits`, `compare_quote.py`), on the
  projection and on the household's own row of both comparison pages, netted register by
  register as the bill is (`_netted_year`).

The price per kWh sensors stay as the card prints them, as they do under a welcome credit:
the discount is one the invoice takes off.

### The standing charge of a contract left early

A standing charge is billed by the day, and the cards of twelve suppliers have a customer who
leaves early pay more of it than its days (`SupplierSnapshot.minimum_fee`, read by
`providers/_minimum_fee.py` and, for Eneco, `eneco.py`):

| Owed | On |
|---|---|
| Six months of the contract | the variable and dynamic cards of Mega, Elegant's Flex and ComfortFlex, OCTA+ and Energy Knights up to December 2026, Dots and Belvus's Dynamisch, and since November 2026 its Flex Online and Smart Plus |
| A new customer's six months | the variable and dynamic cards of Luminus, TotalEnergies, Eneco and energie.be, Frank's HV, JN, Plus and VT up to December 2026 and Dynamisch Korting since September 2026, and the older cards of Belvus and Mega |
| The contract's first year | Elegant's Zeker & Vast |
| A new customer's first year | the fixed cards of Luminus, TotalEnergies, Eneco, energie.be and Bolt |
| Every contract year begun | Mega's fixed and professional cards and OCTA+'s fixed ones up to December 2026 |

`minimum_fee_share` (`fees.py`) turns that into a share of a year's charge: the months owed less
the days run, each at the 365th or 366th it was billed at. `_ytd_static_fees` and the backfill
(`_accrue_cost`) bill it on the contract's last day, at that month's charge, so it is in the
year and the month the contract was left in, and a welcome credit held to what the contract
charged counts it. A Mega Cosy Fixed at 145 EUR a year left after six months owes 73 EUR more
than its days, and one signed since November 2026 is paid the rest of its 175 EUR ristourne
on the same bill ([Welcome credits](#welcome-credits)): 30 EUR in the household's favour,
whenever within its first year it is left.

- Only a contract a switch was recorded for owes it. `previous_periods` (`contract_periods.py`)
  gives the settings it is priced on the day it was left (`CONF_LEFT_ON`) and the supplier it
  was left for (`CONF_LEFT_FOR`), neither of them stored.
- A new customer's term counts from the day the household came to the supplier, through every
  contract it held there without a break, a spell on the social tariff it supplied among them.
  The contract's own counts from the day the household took the product
  (`customer_since`, `signing_month.py`). A renewal of it begins no new term, and a later
  tariff card month without a recorded switch is taken for one, unless the product is known
  (`Contract.first_cards`) to be younger than the supply. The same Zeker & Vast signed again
  before its twelve months were over, or later at another time than its yearly renewal, does
  begin a new term (`_signed_again_since`): the first owes the rest of its twelve months, if
  any, and the second counts from its own start. Its general terms extend a contract at its end
  date, so once the twelve months are over a renewal is one that starts within 31 days of an
  anniversary (`_renews`). Where the contract was renewed on a later card, the anniversary is
  that of the card's month, and the renewal may start two months later still: the card says no day, and
  is often the one of the month before the supply.
  A contract the household said was a renewal when it recorded the switch (`CONF_RENEWED`)
  gives no day to count either term from.
- A contract year counts from each anniversary of the contract's start, or from the month of a
  later card that renewed it (`contract_since`): OCTA+'s "est entamée lors de l'entrée en
  application de cette carte tarifaire". A card of the month the anniversary falls in, or of
  the month before, renewed the contract on that anniversary.
- Moving to another product of the same supplier owes the rest where the card says so
  (`MinimumFee.on_change`): OCTA+'s fixed ones, "Si vous changez de tarif ou si votre contrat
  est résilié en cours d'année, vous serez redevable de l'intégralité de la redevance fixe pour
  l'année entamée", Mega's, paid "quelle que soit la durée de la livraison", and Elegant's
  Zeker & Vast. The other cards name no such move, and nothing is billed for it.
- A typed card names no supplier, so a contract left for one, or that follows one, is taken for
  a change of supplier unless the household named it (`CONF_CUSTOM_SUPPLIER`, the custom energy
  step). `real_supplier` (`signing_month.py`) answers for every contract, and the chain of
  contracts held (`renewed_contracts`), the supplier left for (`_left_for`) and the social
  tariff kept (`social_kept`) all read it.
- The social tariff takes a contract's place without ending it where the same supplier
  supplies it (`social_kept`, `signing_month.py`), so nothing is owed for it, nor the
  rest of a credit paid (`resolve_leaving`, `entry_answers.py`).
- A household's contract signed from 1 January 2027 owes nothing, whatever its card says: the
  charge "ne peut être facturée qu'au prorata du nombre de jours du contrat de fourniture
  d'électricité jusqu'à sa résiliation" (article 20bis of the law of 29 April 1999, as the law
  of 12 July 2026 replaced it). Professional contracts are not covered. A household's open-ended
  contract signed earlier follows on 1 January 2028, which is not applied yet: no card is read
  for whether its contract has an end.
- Without a contract start date there is nothing to count from, and nothing is billed. Nor is it
  on another contract's card standing in for one no archive holds.

### Contractual price ceilings

Mega Cap was the one product that capped what the commodity can cost: *"la
composante energie facturee est limitee a un plafond de ... vous payez le
minimum entre les prix variables mensuels et ce plafond"*, per meter, and
guaranteed a year from the start of supply. Mega retired it in September 2026, and the clamp is
driven by the card rather than by the product, so it carried straight over to
the next card that printed one: Cociter's September 2026 variable and
trihoraire issues cap supply at 26,5 c€/kWh TVAC under their own footnote 8.
`VariableRates` carries the four `ceiling_*` columns, `ImpactRates` the three
per-band ones, and `energy_eur_per_kwh` takes the `min()` of the routed rate
and the routed ceiling in both. `static_energy_eur_per_kwh` takes it too, so
the per-day walk behind `current_year_cost` bills the same capped rate: the cap
used to be dropped there, which meant the running bill would climb past the
plafond in the one situation the plafond is sold for.

The ceiling routes on its own half-pair rule rather than the rate's, which is
what the hourly branch gets for free by handing the four columns to
`_routed_rate` as a rate sheet of their own: a card printing a mono cap beside
a bi-hourly rate pair caps both bands at the mono figure.

Per SLOT, not on a mean: a ceiling is a `min()`, so clamping a monthly or
annual average would let an expensive month shelter under a cheap one, which is
the opposite of what the guarantee sells. The ceiling covers the energy
component only; network, taxes and surcharges stay due in full. Cards that cap
nothing leave the columns `None` and price exactly as before.

## Energy rate by contract kind

`energy_eur_per_kwh` dispatches on the runtime type of `snapshot.energy`
(`pricing.py`). The six `EnergyRates` subtypes are
`FixedRates | VariableRates | DynamicRates | SpotMonthlyRates | TimeOfUseRates | ImpactRates`
(`providers/_rates.py`). The `TariffKind` string on a `Contract` is
`"fixed" | "variable" | "dynamic" | "tou" | "tou_impact" | "spot_monthly"`
(`providers/_rates.py`).

```
energy_eur_per_kwh(energy, when, spot, meter, region, dso_tariff_mode)
        |
        +-- FixedRates       --> _routed_rate(energy.single,  ...)
        +-- VariableRates    --> _routed_rate(energy.current, ...)
        +-- DynamicRates     --> factor * spot + base          (live slot spot required)
        +-- SpotMonthlyRates --> factor * spot + base          (MONTHLY MEAN spot required)
        +-- TimeOfUseRates   --> tou_slot(when, weekend_rule) -> peak/transition/offpeak
        +-- ImpactRates      --> dso_impact_band(when)        -> pic/medium/eco
```

### Fixed and Variable: `_routed_rate`

Fixed and Variable share the meter-routing helper `_routed_rate`
(`pricing.py`). Priority order:

1. `meter == "exclusive_night"` and the card published an `exclusive_night` rate:
   use it (`pricing.py`).
2. Variable only: under `dso_tariff_mode == "impact"`, a card printing the three
   `impact_pic` / `impact_medium` / `impact_eco` rates (Bolt's variable cards)
   bills the band `dso_impact_band` picks. An exclusive-night circuit
   never takes these bands: it bills its own rate whatever the main
   connection's opt-in, the same rule the network leg applies.
3. The pair applies (`_bills_pair`) and both `peak` and `offpeak` are
   published: pick one by schedule (`pricing.py`). The pair applies to a
   `bi_capable` meter (`bi` or `dynamic`), except under Impact, where a card
   that says how it bills an Impact connection decides whatever the meter
   answer:
   - Under `dso_tariff_mode == "impact"`: ECO band bills off-peak, MEDIUM/PIC bill
     peak (`pricing.py`). This aligns the energy side with the Impact-banded
     distribution when an SMR3 meter registers in CWaPE bands. A card whose
     `day_night_under_impact` is set bills it so on every meter but a night
     circuit, the mono answer included: Eneco footnotes its consumption prices
     with "zullen de “ECO”-uren overeenkomen met de nachturen. De “MEDIUM”- en
     “PIC”-uren worden beschouwd als daguren" on every card since January 2026,
     Engie's Walloon cards head the pair "Bihoraire / IMPACT" over "Heures
     pleines / PIC-MEDIUM" and "Heures creuses / ECO" since April 2026 and
     state it in a footnote since November 2024 ("le prix de l'énergie pour
     l'électricité consommée pendant les 2 plages horaires les plus chères
     [...] est égal à celui du tarif bihoraire heures pleines"), and
     Mega's Walloon fixed and variable cards say "plages “medium” et “pic”:
     tarif bi-horaire heures pleines ; plage “éco” : tarif bi-horaire heures
     creuses". A card whose `single_under_impact` is set bills its single
     rate in every band instead: TotalEnergies' Walloon cards say "Le tarif
     bihoraire n'est pas compatible avec la structure tarifaire incitative
     (Tarif IMPACT)". A card
     stating neither keeps the meter's routing, the pair by band on a `bi` or
     `dynamic` meter and the single rate on a mono one. The monthly leg a
     variable card re-prices through (`SpotMonthlyRates`) carries both flags
     and follows the same rule. Both are rules of the month billed rather than
     prices locked at signing, so a signing cohort is bound by its signing
     card's statement or by the one on the card of the month billed, the
     current card on the live tick and the month's own on the year-to-date and
     backfill walks (`_with_billed_impact_rule`, `cohort_legs.py`, applied in
     `_CohortLegs.energy_on`): a contract signed before its card printed the
     rule is banded from the first month whose card does.
   - Otherwise: `is_offpeak(when, region)` picks off-peak vs peak on a
     `bi_capable` meter (`pricing.py`).
4. Fall back to the single/current `base` rate (`pricing.py`).

`FixedRates` fields: `single`, optional `peak`/`offpeak`/`exclusive_night`, plus
`yearly_fixed_fee` and `yearly_fixed_fee_exclusive_night`
(`providers/_rates.py`). `VariableRates` mirrors it with `current` in place
of `single` and an optional `formula` string (`providers/_rates.py`).
Suppliers that publish only a mono rate (e.g. Eneco Power Flex) leave
`peak`/`offpeak` `None`, and routing falls through to the single rate for every
meter type (`providers/_rates.py`).

### Dynamic: `factor * spot + base`

`DynamicRates` computes `factor * spot_eur_per_kwh + base` and raises
`ValueError("dynamic tariff needs a spot price")` when `spot` is `None`
(`pricing.py`). The spot is the ENTSO-E BE day-ahead price for the slot.
`DynamicRates.quarter_hourly` selects whether the contract bills on the native
15-minute grid (Belvus Dynamisch, Cociter, Dots Energy, EBEM, Ecofix,
Ecopower Dynamische Burgerstroom, energie.be, Energy Knights Agilior Online, EnergyVision, Engie, OCTA+, Trevion,
Wase Wind Vol dynamisch, Vol dynamisch energiedelen and Vast-dynamisch)
or the hourly-aggregated curve (Eneco, Energy Knights Agilis Online, Frank by
default, Luminus, Mega, TotalEnergies).
Bolt and Frank sell one card on both settlements, so their entries answer for
themselves and `resolve_settlement_grid` sets the flag; YTD billing stays hourly
regardless
(`providers/_rates.py`). See [data-sources.md](data-sources.md) for how the
curve is fetched and the grid helpers `slots_per_hour` / `slot_delta` /
`slot_start` (`pricing.py`).

### Spot-monthly: `factor * monthly_mean(spot) + base`

`SpotMonthlyRates` runs the exact same formula as `DynamicRates`, and raises
`ValueError("spot-monthly tariff needs a monthly mean spot")` when `spot` is
`None` (`pricing.py`). What differs is what the caller threads through
the `spot_eur_per_kwh` parameter: not the live slot price, but the arithmetic
mean of the delivery month's hourly Day-Ahead spot, which the coordinator
computes off its ENTSO-E cache. Reusing the one parameter keeps pricing a pure
formula with no month arithmetic of its own.

The rate is therefore a single flat value for the whole month, so the contract
always bills on the hourly grid and carries no `quarter_hourly` flag. The
current month's mean is a running estimate until the month closes
(`providers/_rates.py`). It is the whole delivery month's mean even for an
entry billing its year from a contract start date inside the month: the
day-ahead is fetched from the first day of the month's quarter by the tick
(`quarter_start`, `spot_stats.py`) and from the month's first day by the
backfill (`index_window_start`), and only the days from the start date are
billed.

Used by group-purchase style products that index the commodity to the realized
monthly average (the Mega iChoosr / Samen Overstappen groepsaankoop shape), and
by the expert **custom** supplier. It is also the leg a variable card is
re-priced onto for a signing cohort, which is why it carries
`yearly_fixed_fee_exclusive_night`: the variable cards it inherits from (EBEM
Groen Variabel / B@sic+) print a separate exclusive-night standing charge.

It also carries `factor_peak` / `factor_offpeak` for a card that prints one
indexation formula per meter. Mega does, and the bands differ by a fifth: mono
`Epex x 1,1095 + 3,6`, peak `x 1,3275`, off-peak `x 0,94`. Only the mono pair
was parsed, so a bi-hourly signing cohort was re-priced onto it for every hour
of the month, over-charging its peak hours and under-charging its off-peak
ones. The band rule is the one `_routed_rate` uses, Impact comptage included.

The index is exact where the leg says which blend it is. An `rlp_indexed` leg is
resolved against Synergrid's RLP profile in the blend it names (see the data
sources, Part 3): Eneco's Belpex-RLP-M against the equal mean of the three
distinct regional curves, Energy Knights Essentia (up to December 2026) against the Fluvius curve
alone, each reproducing its own supplier's published 2026 values to the cent.
EBEM Groen Variabel and B@sic+ name the Fluvius curve in as many words, "het
gemiddelde van de RLP's in Vlaanderen van Synergrid", and the workbook says
those are one curve: all eight Flemish columns carry identical values, against
one shared Walloon curve and one for Brussels. So the blend is settled by the
wording, and what was left was the RESOLUTION. Against the eight published 2026
values the Fluvius curve at quarter-hour resolution has a mean absolute error of
0,002 EUR/MWh, which is every month reproduced exactly; the same curve on hourly
prices is 0,19 low, the column-weighted one 0,71 and the equal mean of the three
curves 1,87.

Resolution is a property of the card, not a better way to compute. Eneco's
Belpex-RLP-M goes the other way: the hourly computation reproduces its eight
published values to the cent, and the quarter-hour one misses each by 0,08 to
0,21. Each supplier weights the quotation it contracts on, and the integration
keeps the hourly form for both. The 0,19 EUR/MWh EBEM loses by it is worth about
0,02 c/kWh. It reaches the running month and, from December 2026, the closed ones:
up to November a closed EBEM month is settled outright on the figure the following
card publishes (`ebem.py`), which the cards from January 2027 no longer do. The
estimate that figure replaces is the previous month's index, 15,62 EUR/MWh out
on average, which is the error that actually mattered.
energie.be Variabel against the column-weighted mean, every DSO sub-area counting
once, which is how it publishes the same phrase Eneco reads as the distinct
mean. Frank Energie's variable tiers call their RLP_BE the mean of the profiles
"van de verschillende distributienetbeheerders in Vlaanderen", yet the values
Frank publishes for it are the column-weighted mean as well: within 0,09
EUR/MWh in each 2026 month up to October, where the Fluvius curve alone misses
by up to 1,09. DATS 24's BE_spotRLP is the column-weighted mean too, at quarter-hour
resolution: 0,04 EUR/MWh off its six published 2026 values on average, 0,15 on
the hourly weighting the engine uses. Each blend was settled against the supplier's own published table rather
than against the wording, which is identical on two of the three cards.
Mega, Ecopower, Ecofix Flexy, Luminus BasicFlex, OCTA+ up to December 2026, Belvus and TotalEnergies carry the
column-weighted blend as well, Belvus's published RLP-M running about 0,2 EUR/MWh above
it over January to October 2026, the closest of the blends. TotalEnergies prints no index at all, so its cards were solved
for the one their monthly rates are printed at, which lands on the
column-weighted mean every month from September 2025 to September 2026 where
the distinct one runs up to 2,2 EUR/MWh low (see
[providers/totalenergies.md](providers/totalenergies.md)). A leg
that names no blend keeps the plain arithmetic monthly mean, a few percent
below any of them, since households draw in the expensive hours; the note lives
on `VariableRates.formula_factor` so that is not mistaken for an oversight.

### Time-of-use: `tou_slot`

`TimeOfUseRates` has three published rates `peak`, `transition`, `offpeak`, and a
`weekend_rule` (`providers/_rates.py`). `tou_slot` maps a local datetime to
its band (`pricing.py`).

Shared weekday schedule:

| Band | Weekday hours |
| --- | --- |
| peak | 07:00-11:00 and 17:00-22:00 |
| transition | 11:00-17:00 and 22:00-01:00 |
| offpeak | 01:00-07:00 |

The weekend rule differs by product (`pricing.py`):

| `weekend_rule` | Weekend/holiday behaviour |
| --- | --- |
| `weekend_offpeak` (generic CWaPE default) | Whole weekend off-peak; federal holidays follow it. |
| `weekend_no_peak` (Engie Empower Flextime) | Never peak on Saturday and Sunday; transition 07:00-11:00 + 17:00-01:00, offpeak 01:00-07:00 + 11:00-17:00. A weekday holiday keeps the weekday bands: the card defines its slots only "du lundi au vendredi" and "du samedi au dimanche". |
| `smartflex_seasonal` (Luminus SmartFlex) | Seasonal bands applied every day, no weekend exception. |
| `daily_bands` (TotalEnergies myComfort Smart and Smart Fixe) | The CWaPE bands of `dso_impact_band` every day, holidays included: peak 17:00-22:00, transition 07:00-11:00 + 22:00-01:00, offpeak 01:00-07:00 + 11:00-17:00. In any region, and whatever the network tariff. |

The `smartflex_seasonal` rule ignores weekday/weekend entirely and keys on season
(`pricing.py`): peak 07:00-11:00 + 17:00-22:00 both seasons; the
11:00-17:00 midday window is off-peak in spring/summer (21 March to 20 September
inclusive, `_is_smartflex_summer`, `pricing.py`) and transition otherwise;
22:00-07:00 is always transition. A card printing a Happy Sunday rate (Luminus SmartFlex
from October 2026, `TimeOfUseRates.sunday` and its monthly formula) bills it instead on
Sundays 11:00-17:00 of the spring/summer season (`is_happy_sunday`, `pricing.py`),
ahead of the slot rule; the card names no public holiday, so only Sundays take it.

Because the cheap midday band is a summer one, the annual estimates
(`projected_year_cost`, the compare page and the ranking) weight a
`smartflex_seasonal` card's year walk (`_year_avg_all_in`, `compare_weighting.py`)
on the household's measured shape per season, the kWh an average day of each
season drew in each hour (`HourShares.by_season`, `meter_hourly.py`), when the
trailing year measured both seasons. One hour-of-day shape for the year gave
the summer midday the load of a winter one, and on the Synergrid profile quoted
the card about 13 EUR a year under what the same load is billed hour by hour.
Every other card keeps the year-wide shape, which is exact for bands that do
not move with the season.

### Impact: `dso_impact_band`

`ImpactRates` (`tou_impact` kind) is Wallonia's Tarif Impact, distinct from TOU
because its schedule is the CWaPE-defined Impact one with no weekend exception,
matching the DSO Impact distribution tariff that gates eligibility
(`providers/_rates.py`). Fields: `pic`, `medium`, `eco`
(`providers/_rates.py`). `dso_impact_band` (`pricing.py`):

| Band | Hours (every day) |
| --- | --- |
| pic (highest) | 17:00-22:00 |
| medium | 07:00-11:00 and 22:00-01:00 |
| eco (lowest) | 01:00-07:00 and 11:00-17:00 |

Source cited in the docstring: TotalEnergies Impact card footnote 7 / ORES
"Comprendre ma facture / Impact" (`pricing.py`). Requires an SMR3
quarter-hourly meter and an opt-in to the DSO Impact tariff
(`providers/_rates.py`).

The bands are 5 / 7 / 12 hours a day, the 35 / 49 / 84 per week the cards
quote, and `dso_impact_band` is the only place that says so. The OptionsFlow
annual estimate used to count them into a per-band weighting and price each
band from one representative hour; it averages a representative WEEK instead,
because one sample per band is exact only when both the energy and the network
leg are banded on this schedule, and an Impact card on a standard bi-horaire
connection (or a time-of-use card on an Impact one) is not.

## Meter routing

`MeterType` is `"mono" | "bi" | "dynamic" | "exclusive_night"`
(`pricing.py`, `const.py`). A digital (SMR3) meter registers
peak/offpeak just like a bi-hourly meter, so `bi_capable = meter in ("bi",
"dynamic")` on both the energy and network sides (`pricing.py`,
`pricing.py`). The Belgian meter conventions are documented at
`pricing.py`.

### Supplier (energy) side

Handled by `_routed_rate` for Fixed/Variable (see above). An exclusive-night
meter physically only registers during DSO off-peak hours, so the code does not
gate it by `is_offpeak`; it just takes the `exclusive_night` rate when published,
else falls back to single/current (`pricing.py`).

### DSO (network) side

`network_eur_per_kwh` returns `distribution + dso.transport`
(`pricing.py`). Distribution selection, in strict precedence order:

1. **Exclusive night** (`pricing.py`), resolved BEFORE the Impact band so
   a dedicated night circuit bills its own rate even under Impact mode. Fallback
   chain: `distribution_exclusive_night` -> `distribution_offpeak` ->
   `distribution_single` (`pricing.py`). Each step is closer to the real
   bill than the day rate.
2. **Impact** (`pricing.py`), only when `dso_tariff_mode == "impact"` AND
   all three of `distribution_pic`/`medium`/`eco` are non-`None`. The all-three
   guard exists because `python -O` strips `assert`, and a partially populated
   triplet would otherwise raise `TypeError` on `None + transport`; treating
   Impact as available only when complete falls through to bi-horaire/single on
   cards that omit it (Brussels Sibelga, Flanders Fluvius)
   (`pricing.py`).
3. **Bi-horaire** (`pricing.py`), when `dso_tariff_mode != "simple"`, the
   meter is `bi`/`dynamic`, and both `distribution_peak`/`offpeak` are published:
   `is_offpeak(when, region)` picks the rate.
4. **Single** (`pricing.py`), the fallback for everything else, including
   `dso_tariff_mode == "simple"` and mono meters.

`DsoTariffMode` (`"simple" | "bi_horaire" | "impact"`, `pricing.py`,
`const.py`) is orthogonal to the supplier meter: it is the billing mode
set on the user's grid connection, and the coordinator falls back automatically
when the DSO does not publish Impact rates (`const.py`). The Impact configuration
took effect on 2026-01-01, with the Walloon schedule below, so a day before it
is billed on the bi-hourly configuration whatever the entry is on now, by one
rule (`impact_in_force`, `day_night.py`): both per-kWh legs
(`_tariff_mode_at`, `pricing.py`), the register a compensation net lands in
(`_register_for`, `spot_stats.py`), the Walloon terme fixe the Impact
configuration drops (`_walloon_fixed_term_applies`, `fees.py`) and a feed-in
figure per band (`_tou_injection_rate`, `injection.py`). A backfill reaching
into 2025 banded the energy leg by the CWaPE bands while the network leg had
none, netted a compensation year per band, and dropped the fixed term from a
2025 year, 13,84 EUR on ORES.

### is_offpeak schedule, per region

`is_offpeak` differs by region and Wallonia changed on 2026-01-01
(`day_night.py`):

| Region | Off-peak schedule |
| --- | --- |
| Flanders (Fluvius) | Mon-Fri 22:00-07:00 and all weekend, or Mon-Fri 21:00-06:00 in the municipalities on Fluvius's list (`CONF_DAY_HOURS`, issue #131). Weekday public holidays bill at the DAY rate (the meter clock switches on weekday/weekend only). |
| Brussels (Sibelga) | 22:00-07:00, all weekend, AND weekday public holidays (historical Brussels exception). |
| Wallonia (from 2026-01-01) | One uniform schedule every day including weekends and holidays: 22:00-07:00 and 11:00-17:00. |

`is_belgian_holiday` covers the seven fixed federal dates plus Easter Monday
(+1), Ascension (+39) and Pentecost Monday (+50) off Gregorian-computus Easter;
regional holidays are deliberately excluded because DSO billing applies federal
rules uniformly (`day_night.py`). The fixed-holiday set is lifted to module
scope so it is not reallocated on every call along the 8760-iteration backfill
path (`day_night.py`).

The Flemish schedule is the household's, not the region's: `day_start_for`
(`day_night.py`) reads `CONF_DAY_HOURS` off the entry data and answers 6 for a
Flemish entry on the 06:00-21:00 schedule and 7 for every other entry, so a
stray answer outside Flanders is inert. Every function that decides a band
takes it as the keyword `day_start`, defaulting to 7, and the functions that
receive the entry read it there. A default left in place at a call site bills
the standard hours in silence, so `tests/test_day_hours.py` walks the
package's calls and fails on any that pass a region without a `day_start`.

### Exclusive-night yearly fee routing

`yearly_fixed_fee_for_meter` bills the dedicated `yearly_fixed_fee_exclusive_night`
on an exclusive-night config entry when the card prints one (EBEM Groen Variabel),
otherwise the standard `yearly_fixed_fee` for every meter type
(`yearly_fixed_fee_for_meter`, `pricing.py`).
Three rate shapes carry the dedicated field: `FixedRates`
(`providers/_rates.py`), `VariableRates` (`providers/_rates.py`) and
`SpotMonthlyRates` (`providers/_rates.py`), the last because a variable card
re-priced onto a monthly-mean leg for a signing cohort keeps the separate charge
its card printed. An exclusive-night circuit is configured as a SECOND config
entry pointing at the night kWh sensor; the primary day meter stays
mono/bi/dynamic (`const.py`).

## The static path

`static_energy_eur_per_kwh` and `static_breakdown` produce a stable, no-time-of-day
rate for the current-year-cost / YTD sensor when the contract has one
(`pricing.py`).

`static_energy_eur_per_kwh(energy, band)` returns a rate for `band in
("single","peak","offpeak")` for Fixed and Variable, falling back to
single/current when the card publishes no split (`pricing.py`), and for a
spot-monthly leg once its month's mean is passed or the leg carries the index
its month settled at. A
HALF-published pair counts as no split, the same rule `_routed_rate` applies on
the hourly path: filling the missing half from the single rate reads a rate the
card never printed for that band, and it made the two walks disagree about one
entry, the hourly engine billing the single rate around the clock while the
per-day walk billed the peak rate for peak hours. It
returns `None` for `DynamicRates` (no constant rate), `TimeOfUseRates` (3-band
schema does not map onto the bi-hourly convention) and `ImpactRates` (per-band
rates vary by hour, caller must use the hourly path) (`pricing.py`).

`static_breakdown` assembles the all-in for one band with the same VAT-per-component
rule as `compute_breakdown` (`pricing.py`). It returns `None` when the
energy has no stable rate, and also when `dso_tariff_mode == "impact"` and the DSO
publishes Impact distribution: Impact distribution cannot collapse to
single/peak/offpeak, so the YTD path must read hourly statistics instead
(`pricing.py`). Distribution selection here mirrors the network side:
`simple` -> single, the band when the overlay publishes BOTH columns, else
single (inside `static_breakdown`, `pricing.py`). A half-published
pair counts as no split here for the same reason it does on the energy leg:
`network_eur_per_kwh` needs both columns before it bands, so testing one band
at a time billed the published half for its own hours while the hourly engine
billed the single rate around the clock. Only a custom entry can be in that
state, since its two distribution boxes are independently optional and every
parsed card binds the pair together.
A missing `dso_key` raises `KeyError` with the available
keys (`pricing.py`, same guard in `compute_breakdown` at
`pricing.py`).

## Injection (feed-in) math

Injection is computed in `injection.py`, not `pricing.py`, but it consumes the
same snapshot and `tou_slot` rule. `InjectionRates` carries a monthly indicative
`current`, an hourly formula `factor`/`base`, an optional per-slot TOU triplet
`peak`/`transition`/`offpeak`, and a `formula` string (`providers/_rates.py`).

**VAT-exempt invariant.** Belgian residential injection is exempt from VAT, so
`InjectionRates` values are NEVER VAT-inclusive regardless of the consumption
snapshot's `vat_rate` (`providers/base.py`). None of the injection code
paths multiply by `1.0 + vat_rate`.

Injection formulas can go negative at low spot (the producer pays to inject) and
the engine respects that by default. A contract carrying a never-negative
guarantee sets `floor_at_zero` instead, and `_floor_injection`
(`injection.py`) then clamps the resolved rate at 0 in
`_compute_injection_price`, in `_historical_injection_rate` and in the compare
estimate. The expert custom supplier sets it on request (`providers/custom.py`),
and one card does: Ecopower's Groene Burgerstroom from July 2026, which states
"De terugleververgoeding kan nooit negatief zijn" (`_ecopower_cards.py`).
Every other card leaves it False.

WHERE the clamp lands is a pricing decision, not a detail, because `max()` is
convex and the two orders give different money:

- a PER-SLOT formula floors each slot, because that is what the contract bills.
  The live array and the year-to-date replay (off the hour's own quarters) credit
  each slot at its own rate; the compare estimate (`_compare_injection_credit`,
  `compare_weighting.py`) has to collapse the window to one number, so it takes
  the mean of the floored rates weighted by the household's own export shape
  (`_export_weighted_credit`, `compare_weighting.py`), which is the basis the
  year-to-date walk bills on.
- a MONTH-MEAN formula floors once, on the delivery month's tariff, because such
  a card publishes one number a month and the guarantee is written against that
  number. Which of the two a credit is, the live tick and the compare page decide
  with one rule (`_injection_bakes_to_month_mean`, `injection.py`) asked of the
  PRICED leg, so a signing cohort on a quarter-hour card (Trevion LifePowr signed
  from March to May 2026) is credited per slot even though today's card is
  monthly. `_bake_monthly_injection` (`injection.py`) produces it and the floor
  lands on the flat `current` path. Every quote path calls that one helper: the
  compare estimate used to resolve only the Belpex_SPP cards and leave the rest
  to the live helper, which answers the card's printed figure on a snapshot
  nothing has baked, so the page quoted last month's index beside a sensor
  showing this month's. The projection reads the coordinator's already-baked leg
  for the same reason.

The per-slot TOU triplet is never clamped. No card ships both a triplet and a
floor, and `tests/test_custom.py` pins that rather than the pricing code
carrying a branch that cannot run.

Every annual bill the comparison pages draw carries what its card takes off the
year beside the rates, the welcome credit and on the own row the loyalty
discount, or a row of one contract is quoted net beside another at its full
price: `test_every_compare_annual_bill_carries_the_credits` reads the source and
holds every call to it. Their year-to-date rows are the sensor's own walk
(`compare_year.py`), which credits them itself.

When the compare page has no measured export shape it falls back to weighting
each slot by how long it is active, and those durations are counted off
`pricing.tou_slot` itself over a year (`_tou_slot_hours`, `compare_weighting.py`)
rather than written out a second time. Three things depend on that. A seasonal
rule has no representative week at all: Luminus SmartFlex moves its 11:00-17:00
block between super-creuses and creuses on 21 March and 20 September, so the
weekly triple this replaced answered the generic rule for it and put the whole
midday block, which is when a solar household exports, in creuses all year.
Federal holidays land in the slot the rule gives them, the weekend one under the
generic rule (2,7 hours a week off the weekday slots) and the weekday one on
Flextime, whose card names no holiday. And a weekend rule added later is weighted without
anyone remembering to come back, which is how the third one went unweighted.

### The injection shapes

| Shape | Populated fields | Needs spot? | Example |
| --- | --- | --- | --- |
| (a) Monthly indicative | `current` set | No | The fixed and variable cards that publish a realized rate |
| (b) Hourly formula | `factor` + `base` set | Yes | Dynamic contracts (Engie, Luminus, Mega, OCTA+, TotalEnergies) |
| (c) Spot-indexed on a static-energy card | `factor` + `base` set, energy NOT dynamic, and either `current is None` or the card flags `slot_indexed` | Yes | Every Bolt fixed card, a Bolt variable card on its dynamic settlement, Cociter Variable and Variable Trihoraire, whose feed-in stays per slot once a day-ahead source bills their energy on the month's mean, and a contract signed on a Frank Variabel card of January or February 2025, whose reader marks the formula `hour_indexed` beside that mean. The compare estimate and the projection, which multiply one rate by a whole year's export, price the formula per hour over the closed days of day-ahead the coordinator holds for the past year, each hour weighted by what the household exported in it (`_credit_year`, `compare_inputs.py`; `_year_weighted_credit`, `compare_weighting.py`). Not the live table's day or two, which moved the recorded projection by a median 76 EUR a day, and not an hour-of-day shape, which counts a winter hour as much as a summer one: on a curve dear in winter that credited about 5 c/kWh too much on six winter months and 0,7 c/kWh even on a full year. Short of a full year of both the day-ahead and the export, the projection, the compare page and the daily ranking all leave the credit out, and the projection's attributes and the page's solar note say so |
| (d) Month-indexed formula | `current` + `factor` + `base`, flagged `spp_indexed` or `month_indexed`; or the per-slot triplet with its three `factor_*` / `base_*` pairs and `month_indexed` | A monthly MEAN, not an hourly spot | Aspiravi Eco Plus Flex, DATS 24, EBEM Variabel/B@sic+, Ecofix Flexy, Elegant Budget Flex/Budget Fix/Flex/ComfortFlex/Zeker & Vast, Eneco Fix/Flex/Flex One, energie.be, Energy Knights Essentia, EnergyVision fixed (both regions), Luminus Comfy/ComfyFlex/MaxxFix/MaxxFlex/BasicFix/BasicFlex/SmartFlex (ComfyFlex settled a quarter at a time), Trevion Flex/LifePowr, TotalEnergies' fixed and variable cards (Belpex_M), Engie's EPEXDAM cards; Engie Empower Flextime per slot |
| (e) Register pair | `current` + `peak` + `offpeak`, flagged `bi_hourly` | No | Trevion Groene Energie Vast: one feed-in rate per meter register beside the consumption rates. Engie's Easy Fixed, Easy Variable and Flow cards up to February 2025, residential and pro, whose variable ones give each register its own formula on `factor_peak` / `base_peak` and `factor_offpeak` / `base_offpeak`, resolved like the single pair. Bolt's variable cards in Flanders and Brussels on their variable settlement, where `resolve_settlement_grid` turns the `spp_redistributed` leg into the SPP-weighted figures the card prints per register. A bi-hourly or digital meter is credited by register on the entry's day/night schedule (`day_start_for`), a single-register meter at `current`; a pair without the flag is shape (a). A pair the card heads under the Impact bands (`day_night_under_impact`, Engie's Walloon social card), which `resolve_impact_feed_in` keeps for an entry on that tariff alone, is credited by band instead on every meter but a night circuit, the night figure in ECO and the day one in PIC and MEDIUM, and averaged like shape (f) on the compare estimate and the projection (`_impact_pair_bands`). Every path asks per register, the per-day year-to-date walk included, which takes one hour inside each block; the compare estimate and the projection, which multiply one rate by a whole year's export, average the two registers by the household's export shape on that schedule (`_register_weights`, `compare_weighting.py`) rather than take the register the clock is in |
| (f) Impact bands | `current` + `impact_pic` + `impact_medium` + `impact_eco`, kept by `resolve_settlement_grid` for an entry on the Walloon Impact tariff alone | No | Bolt's Walloon variable cards on their variable settlement: the Tarif Impact block prints the SPP-weighted figure per CWaPE band (Eco 4,41, Medium 9,17, Pic 10,93 c/kWh in October 2026 against the single 6,21). Every path credits the band the hour falls in (`dso_impact_band`, `_impact_band_rates` in `injection.py`), a night circuit the single figure; the compare estimate and the projection average the three bands by the household's export shape (`_register_weights`, `compare_weighting.py`). A closed quarter's months settle them with the registers on the next quarter's card |

Shape (d) resolves through `_spp_injection_spot`, which is the one place that
decides WHICH mean and is deliberately not allowed to answer with an hour's
price. A caller's `spot` is a month mean only when the ENERGY leg is month-priced
too, and shape (d) is defined by the energy leg not being that, so the resolver
computes the mean itself from the spot bucket rather than echoing what it was
handed. Passing the hour through instead resolved a month formula per hour: real
backfilled August rows for Eneco Flex spanned -3,48 to +25,66 c/kWh against a
contractual 8,06, and their unweighted average is exactly right, which is why it
survived review.

Shape (d) is the one that looks like (a) and is not. Those cards print a
figure and a formula side by side, and their footnotes say the figure comes
from the last published value of an index the contract settles on monthly and
retroactively, so crediting the figure bills the previous month every month.
The flag distinguishes which mean resolves the formula and, just as
importantly, stops the month coefficients being read as shape (b).

Shape (c) is the subtle one: the energy contract is Variable (no spot needed for
energy) but the injection prices off the hourly BELPEX, so pricing the credit
still needs an ENTSO-E spot. It arrives two ways. Both Cociter variable cards
print no indicative at all, so the absent `current` is the tell. Bolt prints one and its
own footnotes call it an illustration of a per-quarter-hour settlement, so the
card is flagged `slot_indexed` and the formula wins over the printed figure (on a
variable card, for the dynamic settlement alone);
`current` is kept as printed and never credited, so an entry with no day-ahead source
gets no credit and the `feed_in_uncredited` notice. Every
predicate that asks "does this credit price off the spot" has to accept both
tells, or the flagged cards silently fall back on a rate they do not bill.
Shape (d) needs
one too, at monthly rather than hourly resolution. `Contract` advertises both
with `spot_indexed_injection` so the config flow offers the API-key
step on the injection regime (`providers/_rates.py`). At runtime,
`_injection_needs_spot` detects it (`injection.py`):

```python
def _injection_needs_spot(snapshot, entry) -> bool:   # injection.py
    if entry.data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_INJECTION:
        return False
    inj = snapshot.injection
    return (
        inj is not None
        and not inj.month_indexed
        and not inj.spp_indexed
        and (inj.current is None or inj.slot_indexed)
        and inj.factor is not None
        and inj.base is not None
        and not isinstance(snapshot.energy, DynamicRates)   # (c), not (b)
    )
```

The coordinator uses this to fetch spots for a static-energy card too (soft fetch:
falls back to cached curve, then to no injection price) so the credit does not go
unavailable (`coordinator_prices.py`). This is the
spot-indexed injection invariant: shape (c) must be gated on `_injection_needs_spot`
in the live, backfill and compare paths, or the credit drifts.

### Live injection price: `_compute_injection_price`

`_compute_injection_price(snapshot, entry, spot_prices)` returns the current-hour
EUR/kWh price only on the injection regime and only when the snapshot has injection
data (`injection.py`). Priority:

1. **Per-slot TOU** via `_tou_injection_rate` (`injection.py`).
2. **Spot formula** `factor * spot + base` when either the energy is
   `DynamicRates` (shape b) OR the leg is shape (c) as `_injection_is_spot_formula`
   (`injection.py`) reads it: both coefficients, no month or SPP index, and either
   no printed `current` or one the card flags `slot_indexed`. If no spot is
   available it returns `None` rather than fabricate a value
   (`injection.py`). The spot is looked up on the contract's own grid
   (`RESOLUTION_QUARTER` when `_energy_is_quarter_hourly`, else hourly), snapped
   with `slot_start`, and a nearest substitute is accepted only within one billing
   slot (900 s quarter-hourly, 3600 s hourly) (`spot_stats.py`).
3. **Monthly indicative** `inj.current` otherwise, including static-energy cards
   whose injection carries a monthly index but also a printed `current` (Ecofix
   Flexy, EBEM Groen Variabel / B@sic+) (`injection.py`,
   `injection.py`).

This scalar is resolved once per coordinator tick, so it is not what the
`injection_price` sensor publishes. The sensor indexes `injection_hourly` at the
current slot (`_current_injection`, `sensor_values.py`), the same way the price
sensors index `hourly`, nearest-slot guard included: an unpriced slot resolves
to an adjacent slot's rate, and the scalar is reached only when nothing lies
inside the guard's window. Beware that a dynamic contract with a hole in its
curve therefore shows a neighbouring hour's rate rather than the tick value the
diagnostics dump reports.
The tick is a plain 60-minute interval anchored on setup, so publishing the scalar
directly made the sensor lag every band change by however far the tick had
drifted (issue #44, Engie Empower Flextime).

### Per-slot TOU injection: `_tou_injection_rate`

`_tou_injection_rate(inj, energy, when)` returns a per-slot rate only when the
energy is `TimeOfUseRates` and `inj.peak` is set (Engie Empower Flextime publishes
a peak/transition/super-off-peak feed-in triplet, monthly-realized)
(`injection.py`, fields at `providers/base.py`). It reuses the
energy contract's own `weekend_rule` via `tou_slot` so injection and consumption
agree on the slot for a given hour (`injection.py`). Returns `None`
otherwise so the caller falls back to the current / factor+base path.

### Historical injection: `_historical_injection_rate`

`_historical_injection_rate(injection, spot, *, energy, when)` mirrors the live
priority for a past hour: TOU slot first, then `factor*spot+base` when both the
formula and a historical spot exist, then `current` unless the card calls that
figure an illustration (`injection.py`).
The ordering (formula before `current`) is a bug fix: several dynamic-injection
contracts (Engie, Luminus, Mega, OCTA+, TotalEnergies) publish BOTH a `current`
indicative and `factor`/`base`, and checking `current` first made the YTD credit
use the flat indicative while the live sensor used the spot formula, so the two
user-facing numbers diverged (`injection.py`).

### Historical bug: monthly-indexed injection emitting an hourly factor

A monthly-indexed injection (DATS 24, EBEM Variabel/B@sic+, Eneco Fix/Flex/Flex One,
EnergyVision 3 jaar vast / 5 jaar vast / 1 an fixe) must never be priced as a per-hour
`factor*spot+base`: its formula is a monthly one, shape (d). The guard that keeps shape (b)/(c)
from swallowing these cards is the `month_indexed` / `spp_indexed` refusal that
`_injection_needs_spot` and `_injection_is_spot_formula` (`injection.py`) apply
ahead of their `current is None or slot_indexed` test: a month-indexed leg is
never a per-hour formula, whatever the card prints, so the spot branch
is skipped and the realized rate is used, keeping the live sensor consistent with
the YTD credit for the same hour (`injection.py`). A latent mis-price
here is masked whenever the indicative prints, which is why it was fixed
explicitly rather than left to fall through.

### YTD injection paths

Past-month YTD billing routes injection per regime (`ytd_cost.py`,
context):

- `compensation`: yearly net metering, settled the way the supplier settles a
  yearly-read meter. Each slice's net `(cons - inj)` lands in its meter register
  (`_register_for`: single, day / night, the Impact band under Impact comptage,
  the dedicated night circuit) and `_NetAllocation` prices each register's net
  for the window at the RLP-weighted average of that register's all-in rates,
  clamped per register, since the DSO reports one net figure per register and
  the supplier spreads it over the year by the residential load profile (Eneco's
  rekenvoorbeeld: "Synthetic Load Profiles om de spreiding van het verbruik over
  het jaar heen te simuleren"). Netting the metered hours as they happen priced a
  summer surplus at summer rates against a winter draw at winter rates, a
  different number whenever the tariff moves within the year. The average
  takes in every hour (or day) of the window, the ones the meter did not
  report included, on the hourly walk as on the per-day walk and the backfill,
  since the supplier spreads the DSO's figure over the whole period; the
  hourly walk weighed only the hours it had rows for, so a meter added in June
  priced the year's net on the summer months alone. Without the
  profile loaded the slices are priced as metered, still clamped per register.
  The coordinator fetches the profile for every compensation entry.

  The compare page and the projection reach the same clamp through
  `_netted_year` (`compare_quote.py`), and have to divide the year into the
  SAME registers or they forfeit a different quantity than the meter does.
  `_register_weights` therefore reads its registers off the meter and the DSO
  mode exactly as `_register_for` does, and the clamp fires on how many came
  back rather than on a meter list of its own. Asking the meter instead left
  a mono entry under Tarif Impact (TotalEnergies Impact is that pair, and the
  config flow offers it deliberately) with no per-register clamp at all, so a
  midday band running backwards paid off the evening one and a matched
  3500 kWh install billed no energy; a bi-hourly one split its year day and
  night where the engine split it into the three CWaPE bands, 85,79 EUR out
  on the same install. A candidate is cut its own way too
  (`_HouseholdQuote.register_weights_for`, `compare_inputs.py`): a Tarif Impact
  candidate quoted to a bi-hourly household was handed the day/night pair,
  and its article 81 rebate fell back to the clock, which spread the midday
  export over the evening peak, 23 to 178 EUR a year short. Each register is
  also priced at its OWN rates, weighted by the consumption shape and by the
  export shape over that register's hours (`_register_rates`,
  `compare_weighting.py`), as the year-to-date bills it. At the all-hours
  rates a register that clamps is priced wrong: under Tarif Impact the
  evening band is billed alone while the other two run backwards, and the
  projection and every Impact row of the compare page came out 57 to 99 EUR
  a year under the year-to-date on the same card.
- `injection`: per-hour `cons * all_in - inj * inj_rate`, where `inj_rate` comes
  from `_historical_injection_rate` (`injection.py`).

Shape (c) has a dedicated YTD helper `_ytd_spot_injection_credit`
(`ytd_energy.py`) that replays the hour's own spot for a static-energy
contract whose injection prices off BELPEX; it is a no-op unless the month's
own card is that shape (the current card decides only when no per-month
resolver is handed in) and an injection sensor is wired, and it skips hours
with no cached spot (`ytd_energy.py`). It belongs to the per-day walk alone: that
is the only branch with no per-hour spot of its own, and the hourly branches
credit the same formula inside the walk.

Both of shape (c)'s tells reach it, and the guard reads them through the one
predicate `_injection_replays_hourly_spot` that also decides whether
`_historical_injection_rate` may fall back on a printed figure. Reading only
the absent-`current` tell excluded every Bolt fixed and variable card, so the
per-day walk credited the illustration while the `injection_price` sensor, the
backfill and the compare page all billed the formula: at a 5 EUR/MWh sunny
midday quotation the two answers do not share a sign. The two guards move
together, because relaxing either one alone would double the feed-in or drop
it.

## Capacity tariff

The Flanders capaciteitstarief is billed by the coordinator, not folded into the
per-kWh all-in. It is surfaced on its own `capacity_cost` sensor AND accrued into
`current_year_cost` through `_ytd_capacity`, so the running bill reflects what
Fluvius actually charges rather than the energy side alone. Yearly cost (`_compute_capacity`, `fees.py`), and each day's share of it:

```
capacity_year_eur = capped(peak_kw * overlay.capacity_eur_per_kw_year)
capacity_day_eur = capacity_year_eur / days_in_year
capacity_cost_eur = capacity_day_eur * days_in_month
```

where `capped` is the VREG network ceiling above, applied to the year, so the
sensor and the running bill charge what the card allows. A day is billed
`1 / days_in_year` (366 in a leap year) rather than a month `1 / 12`: the
supplier's bill counts it that way (#203, Wase Wind bills November 30/365),
and Fluvius's facturatiepiek is a mean of the monthly peaks weighted by days.

Returns `0.0` when the entry lost its `CONF_DSO` key, the overlay is missing, or
`capacity_eur_per_kw_year is None` (`fees.py`). The rate lives on
`DsoOverlay.capacity_eur_per_kw_year` (`providers/base.py`); Flanders digital
meters publish it, other regions leave it `None`.

`peak_kw` is the *billed* quantity, resolved by `_billed_peak_kw`, and applies
only to a connection `bills_capacity` (`fees.py`) says is charged on its own:
outside Flanders, and on an exclusive-night circuit, the peak is reset to `0.0`
and `_billed_peak_kw` answers `0.0`. On an analog meter the peak and the banked
months are reset the same way and `_billed_peak_kw` answers the minimum (see
[Analog meters](#analog-meters)). Fluvius bills a household with an
exclusive-night meter one monthly peak, the highest simultaneous sum of both
meters' quarter-hour peaks ("Jouw maandpiek is niet de som van deze twee
getallen ... De hoogste som van die twee kwartierpieken, dat is de maandpiek die
wij je zullen aanrekenen"). The night circuit is a second entry beside the main
one, so the main entry carries the charge and the night entry none: every path
multiplies the billed peak, so a zero there keeps the live sensor, the
year-to-date walk, the backfill and the comparison page alike from charging the
household twice. An analog night meter is no exception: Fluvius leaves such a
household its analog meters until 2028, and the regulator bills it one flat
amount ("Heb je nog een klassieke meter? Dan betaal je het capaciteitstarief als
een vast bedrag. Dat bedrag komt overeen met de minimumbijdrage"), which the
main entry carries. The decision is the connection's, read off the entry and
never off a comparison proxy, so a what-if meter does not move it.

Fluvius bills the "gemiddelde maandpiek": the mean of the last twelve monthly
peaks, where one monthly peak is the highest quarter-hour offtake of that month
(`de maandpiek is het hoogste kwartiervermogen van de maand`). So the tariff is
charged on a twelve-month mean, not on the month being accumulated:

```
billed_peak_kw = mean(max(monthly_peak, VREG_CAPACITY_FLOOR_KW) for the last 12)
```

`_track_monthly_peak` keeps the running month in `_peak_kw` and banks it into
`_peak_history` when the local 1st rolls over, keeping the 47 most recent
completed months: the running mean takes the eleven newest, and the running one
once its peak so far reaches their mean (`_peak_window`), and each of those eleven
closed months is billed on the mean of its own twelve
(`_billed_peaks_by_month`, #203), an older one, up to 36 back, where all twelve of
its peaks are held (#240). A month whose peak is still
`0.0` is not banked: that means no reading was ever collected (fresh entry, or
HA down throughout), which is not a measured zero and must not drag the mean
down. The history is persisted alongside the peak and is absent on blobs written
before it shipped, in which case the window simply starts over.

Two modes (`const.py`):

- `CAPACITY_MODE_FIXED`: use `CONF_CAPACITY_FIXED_KW` directly, bypassing the
  window (the user is stating a peak, not measuring one) and applying only the
  floor. A rolling max would ignore a mid-month decrease the user just made.
  Nothing is banked into the monthly history while it lasts, and the months
  measured before are kept for a return to the sensor.
- `CAPACITY_MODE_SENSOR`: rolling max of a power sensor, scaled by its unit (W/VA
  scaled by 0.001 to kW; issue #19 was a 1000x inflation when W was stored as kW).
  Prefer the meter's own monthly-peak entity here: a DSMR 5B meter publishes the
  billed quarter-hour peak directly, whereas an instantaneous power sensor is
  sampled hourly and only approximates it (see config-flow.md).

The regulated floor is applied to EACH MONTH before the mean, not to the mean
(`VREG_CAPACITY_FLOOR_KW = 2.5`). Fluvius's estimation methodology gives the
formula outright: `Formule = Rekenkundig gemiddelde van de Max (Maandpiek (m),
2.5) voor elke maand (m) ... Er worden maximaal 12 maanden gebruikt`. The
placement matters: a household at 1.0 kW for eleven months with one 20 kW spike
bills on `(11 x 2.5 + 20) / 12 = 3.96` kW, where flooring the mean instead would
give 2.58 kW. Because every term is then at least the floor, the mean is too, so
no outer clamp is needed; the customer-facing FAQ describes that consequence
(`een minimumbijdrage ... die overeenkomt met een gemiddelde maandpiek 2,5 kW`)
rather than the mechanism.

A month the integration never measured is left out of the running mean rather than
banked as a zero (a closed month's own mean counts one from before the history
began at today's mean, `_billed_peaks_by_month`). That matches the regulator: Fluvius estimates a missing
month as the mean of the validated ones, and inserting a set's own mean into it
leaves the mean unchanged.

`monthly_peak_kw` reports the running month RAW, without the floor: it is a
measurement, and the floor is a billing rule that belongs on the billed quantity.
The `capacity_cost` sensor carries `billed_peak_kw` and `months_counted`
attributes so the two numbers can be told apart, the latter reaching 12 once a
full year of history has accumulated, and `monthly_peaks_kw`, the months the
mean is taken over with each one's peak as measured.
`capacity_rate_eur_per_kw_year` is the DSO's rate the mean is charged at, before
the ceiling. Where the peak sensor is a DSMR meter's
monthly peak entity, the options menu's `load_monthly_peaks` step can bank the
months before the entry's first from the recorder's statistics, and
`import_monthly_peaks` those of a Mijn Fluvius export on any peak sensor (see
[entities.md](entities.md#past-monthly-peaks)).

### Analog meters

Fluvius cannot measure an analog meter's peak: *"Je betaalt dan een forfaitair
bedrag voor 2.5 kW als maandpiek en een aanvullend tarief voor je verbruik in
kWh."* Its tariff sheet prints the analog meter a column of its own, a "Vaste
term" in EUR a year and a kWh rate, and no maximumtarief. The vaste term is 2,5
kW times the capacity rate of the piekmeting column, to the cent on every sheet
from 2023 to 2026 (all areas and the merged operators before them), and the
public service and surcharge rates are the same in both columns. An entry that
ticks `CONF_ANALOG_METER` (`analog_meter`, `snapshot_resolve.py`) is billed
accordingly:

- `_billed_peak_kw` (`coordinator_peak.py`) answers the minimum peak whatever is
  stored, `_track_monthly_peak` measures nothing and drops the months measured
  before the box was ticked, so the meter Fluvius later puts in its place starts
  a mean of its own, and the flow
  asks no peak source, so `capacity_cost` is the vaste term on the card's own
  capacity rate (130,92 EUR a year with VAT on Fluvius Antwerpen in 2026, the
  figure Luminus prints in its "Compteur classique" column). An analog
  exclusive-night meter is not billed it again: the household pays the one
  flat amount, on the main entry (`bills_capacity`, `fees.py`).
- `_resolve_fluvius_network` (`snapshot_resolve.py`) first puts a custom entry that
  asks for it on its area's sheet of the delivery year (`fluvius.cached_area_terms`),
  in place of the network it typed, with no transport and no day/night split,
  on the basis the entry typed on.
  `_resolve_brugel_network` does the same for a custom Brussels entry off Brugel's
  sheet (`brugel.cached_network_terms`), on the basis the entry typed on, before
  Brugel's power term, which the sheet's yearly charge already carries.
  `_resolve_cwape_network` does it for a custom Walloon entry off its
  operator's grid valid on the delivery month and the transport grid
  (`cwape.cached_network`), each standing on its own, with every register and
  Impact band, the fixed term, which `fees.py` does not bill on Impact, and
  the prosumer rate.
- `_resolve_analog_meter` (`snapshot_resolve.py`) adds the analog surcharge, the
  analog kWh rate less the piekmeting one, to every distribution rate of the
  entry's own overlay (a custom entry's only when it takes Fluvius's), the
  exclusive-night one included, and clears the
  ceiling. The surcharge is read off the area's own sheet of the delivery year
  (`fluvius.cached_analog_surcharge`, the year before standing in for a year
  not published yet) and put on the card's VAT basis with `on_card_basis`: 2,73
  c/kWh with VAT on Fluvius Antwerpen in 2026, which lands on Luminus's 8,09 and
  7,55 c/kWh to the card's rounding. Until the area's sheet is read, and for
  2023 and 2024 in the five areas Fluvius published per merged operator then
  (all but Antwerpen, Limburg and West), it is identity: the kWh are billed the
  peak-metered rate while the capacity charge stays the flat one.

Not offered on a dynamic meter, which a contract only a digital meter carries
forces. On the custom supplier and the social tariff it is offered, but their
card is left as it is, since the custom supplier's network figures are the
household's own meter's and the social tariff's CREG component replaces the
operator's tariffs. The answer moves the cards either is compared with onto the
analog network and the minimum peak, and on the custom supplier its own
capacity term onto the minimum too; the social card has no capacity term. A
social entry that holds no answer, because its switch from a commercial contract
was recorded under 0.43.0 whose meter step did not ask, takes the answer of the
contract kept at that switch (`analog_answer`, `snapshot_resolve.py`), the same
meter, until the box is answered. The answer rides the comparison proxy with the meter the
quote is priced on, so a dynamic target is quoted digital, on the minimum peak
the household would start from.

#### A meter replaced during the year

The answer is one per entry, so once Fluvius replaces the meter and the box is
unticked, or left unticked by a household set up after it did, every day of the
year would bill digital: the months before without their analog kWh rate, and
on the new meter's mean. The flow asks the day the meter was replaced of a
Flemish entry that is not analog: once where it holds no answer, at setup and on
the first edit of an entry stored before the question existed, and again when
the box goes from ticked to unticked, or when an analog entry moves onto a meter
or contract only a digital meter carries
(`CONF_ANALOG_REPLACED`, see [config-flow.md](config-flow.md)), and
`analog_meter(data, day)` answers per delivery day: analog before it, digital
from it, whatever meter the entry has picked since. One place applies it, `meter_of_day` (`snapshot_resolve.py`), called by
`_effective_snapshot_for_month` (`cohort.py`), which every walk billing a past
day reads its card through: the live year to date and its hourly replay, the
backfill, the earlier contracts, both comparison year-to-date figures, the
year-end and the first contract year. The card is resolved for the meter the
entry has now (`_resolve_snapshot`), and `meter_of_day` puts the analog
surcharge on it and clears the ceiling for a day before the replacement. A month
the meter was replaced in is billed per day on each side: the walks key their
card on `meter_segment`, the 1st or the replacement day, and the year-to-date
month walk (`_walk_ytd_months`, `ytd_legs.py`) yields that month in two parts.
The capacity term of a day before it is billed on the minimum peak
(`billed_peak_on`, `fees.py`), the days from it on the billed peak the
coordinator holds, which is the new meter's own, as Fluvius bills a meter it
has just placed on the months it has: its mean takes no month before the one the
meter was replaced in (`_peak_terms`, `coordinator_peak.py`). A sensor could only
have measured those on the analog meter, so they are left out but kept, and count
again if the day is cleared; on an entry that ticked the box they were dropped
then, and nothing was measured while it stayed ticked. Engie Basic
Online in Antwerpen at 0,4 kWh an hour, replaced on 1 July with a 5 kW mean,
bills 1158,70 EUR to 24 October rather than the 1176,66 of an all-digital year:
6 months on 2,5 kW rather than 5 (65,46 less) and the analog rate on their
1.737,2 kWh (47,50 more). Ticking the box again drops the day, and so does
removing it in the step Edit settings offers on every edit while the day held falls in this year
or the last, with its Remove the day box, since the date field cannot be emptied; the blank
is kept as the answer, so the step is not asked again. An
entry without one bills as before.

## Prosumer term

The prosumer (compensation-regime) fee is Walloon-only and monthly
(`_compute_prosumer`, `fees.py`):

```
prosumer_cost_eur = kva * (dso_rate + supplier_rate) / 12.0

  dso_rate      = overlay.prosumer_eur_per_kva_year        (DsoOverlay)
  supplier_rate = snapshot.supplier_prosumer_eur_per_kva_year   (SupplierSnapshot)
```

Returns `0.0` unless the regime is `compensation` AND the region is Wallonia AND
`CONF_SOLAR_KVA > 0` (`fees.py`). The Wallonia gate is deliberate:
compensation is Walloon-only, and billing a prosumer fee in Flanders on top of the
always-billed capacity tariff would double-count grid recovery
(`fees.py`).

The DSO rate lives on `DsoOverlay.prosumer_eur_per_kva_year`
(`providers/base.py`), published by Wallonia DSOs (valid until 2030 per
CWaPE) and `None` on Flemish SMR3 connections. The supplier-side forfait lives on
`SupplierSnapshot.supplier_prosumer_eur_per_kva_year`
(`providers/base.py`), billed on top of the DSO tariff; Cociter Variable
and Trihoraire, Mega and OCTA+ publish one. It is the supplier's own price,
printed with the standing charge and limited like it to the contracts signed
that month, so a signing cohort is billed its signing card's
(`_CohortLegs.charges`, `cohort.py`), none where that card asks
none. It is already TVAC (VAT-incl) and summed raw, never VAT-scaled
(`fees.py`, `providers/base.py`).

Regime semantics (`const.py`): `compensation` ("compteur qui tourne a
l'envers") applies only to installations certified before 2024-01-01 and stays
valid until 2030-12-31; newer installations use the `injection` tariff (no per-kVA
fee); Flemish digital meters are SMR3 from the start. The YTD counterpart
`_ytd_prosumer` sums the monthly fee across the year using each month's archived
overlay, gated the same Walloon-only way (`ytd_cost.py`).

The flat per-kVA fee is one of the two ways CWaPE bills a compensation prosumer
(*Note explicative tarif prosumer*, 23 June 2025, section 4). It applies to a
household whose meter does not count draw and injection separately. With a
double-flow or communicating meter, distribution and transport are billed
proportionally on the GROSS draws instead, and article 81 of the 2025-2029 tariff
methodology caps that at what the flat fee plus the net draws would cost (the
note's section 4.3, "montant maximum a facturer"). The DSO applies the cap by a
rebate on the bill, so a household with such a meter pays the lower of the two
without asking. Energy and the levies stay on the net draws either way:
compensation still nets them, and only an install that is off compensation has
its whole bill on the gross draws (section 4.4).

The integration models it for an entry whose solar step says the meter counts
draw and injection apart (`CONF_DOUBLE_FLOW_METER`, gated with the regime,
Wallonia and a kVA above zero by `bills_gross_network`, `fees.py`). Every bill
still carries the flat fee and the network on the net draws, and subtracts the
difference the cap allows, never negative:

```python
rebate = max(0, prosumer_dso + net_network - gross_network)  # gross_network_rebate
```

`prosumer_dso` is the DSO half of the fee alone (`_dso_prosumer_monthly_fee`);
the supplier forfait beside it is not a network charge and is not capped.
`net_network` and `gross_network` are distribution plus transport, VAT as
billed, on the netted draws and on the gross ones. Each walk takes them where
it nets: `_NetAllocation` (`spot_stats.py`) carries each slice's network rate
and gross kWh beside its all-in rate, so the net side is allocated and clamped
per register exactly like the energy (a forfeited register carries no network
either) and the gross side is summed as metered. The year-to-date walk
(`_bill`, `ytd_cost.py`) and the backfill (`backfill_cost.py`) both subtract
`gross_network_rebate`; the compare page and the projection settle it from two
totals per register (`_annual_network_rebate`, `compare_quote.py`, with the
register network rates from `_register_network_rates`). A window with no gross
draws at all gets no rebate: that is a meter that reported nothing, not one
that drew nothing. For the same reason the walks take `prosumer_dso` over the
days the meter counted alone (`metered_span` and `_dso_prosumer_day`,
`ytd_legs.py`), from its first reading to its last, an outage in between
included since its draws stand on the next reading's row, each day
its month's fee over the month's days: summed over the whole window, a meter
added in June took five months of tariff off the bill with no network billed
against them. The days outside keep the flat fee. The live `prosumer_cost` sensor keeps showing the flat fee,
which is the cap. The capacity is required all the same
(`compensation_lacks_kva`, `fees.py`): at 0 neither option is billed, and the
solar step refuses it.

## Brussels OSP tier

The Brussels Brugel OSP (Obligations de Service Public) fee is a flat annual
Sibelga charge scaled by contractual connection power
(`_brussels_osp_fee`, `fees.py`):

```python
def _brussels_osp_fee(overlay, entry) -> float:      # fees.py
    if overlay is None or overlay.brussels_osp_by_tier is None:
        return 0.0
    tier = entry.data.get(CONF_CONNECTION_KVA_TIER, DEFAULT_CONNECTION_KVA_TIER)
    return overlay.brussels_osp_by_tier.get(tier, 0.0)
```

The table lives on `DsoOverlay.brussels_osp_by_tier` and is populated only on the
Sibelga overlay (`providers/base.py`). The user picks the tier in the
config flow; the eight tiers are `le1_44`, `le6`, `le9_6`, `le13`, `le18`, `le36`, `le56`
and `gt56`, the first four a home's up to 13 kVA, default `le6`
(`const.py`). Returns `0.0` outside Brussels or when the card omits the
OSP table. The fee is added to the Brussels annual cost in `_annual_static_fees`
(`fees.py`), not to the per-kWh all-in.
