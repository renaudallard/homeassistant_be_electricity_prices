# Provider: frank

This document is the maintenance reference for the Frank Energie Belgium extractor
(`providers/frank.py`). It explains how the extractor discovers Frank's monthly PDF
tariff cards through a Sanity CMS API, how it maps each of the six dynamic tiers and the
seven variable ones to a contract id, how the energy / injection / tax / DSO fields are parsed out of one shared
PDF layout, and the land mines a future maintainer must know when Frank changes its card.
The test module `tests/test_frank.py` is treated as ground truth throughout: it pins the
expected parse output against real fixtures, so the illustrative numbers below all come
from that test file or from source comments.

Related reading:

- [../provider-framework.md](../provider-framework.md) - the extractor protocol, the
  `SupplierExtractor` / `Contract` / `SupplierSnapshot` dataclasses, and the shared PDF
  helpers this module calls.
- [../pricing-model.md](../pricing-model.md) - how `DynamicRates`, `InjectionRates`,
  `TaxOverlay` and `DsoOverlay` are consumed by `compute_breakdown`.

## Overview

Frank Energie Belgium sells dynamic (spot-indexed) and variable (month-indexed)
electricity, only in Flanders. The module docstring (`providers/frank.py`) and `_FRANK_REGIONS`
(`providers/frank.py`) fix the region to `REGION_FLANDERS`; `fetch` rejects any other
region with "Frank Energie only operates in Flanders" (`providers/frank.py`). All
eight Fluvius sub-areas are covered (see the DSO section).

Frank publishes one PDF per tier per month, hosted as a Sanity CMS file asset. The
extractor never scrapes an HTML page and never downloads a fixed URL: it queries the
Sanity file-asset API with a GROQ expression, filters the returned filenames to the
requested tier, and downloads the winning asset's `url`. The API base is
`_SANITY_API = "https://8navd656.api.sanity.io/v2023-01-01/data/query/production-be"`
(`providers/frank.py`); it is public and needs no auth.

```
config (contract_id) ->  probe(): the URL fetch() resolves -> freshness key
                     \-> fetch():  GROQ "*Dynamisch*" or "*Variabel*" (gas excluded)
                                     |
                                     v
                              _matches_suffix() filters rows to this tier
                                     |
                                     v
                              newest _createdAt row of a begun month -> asset .url
                                     |
                                     v
                              fetch_pdf_text_layout() -> layout text
                                     |
                                     v
                              parse_snapshot() -> SupplierSnapshot
```

The asset's `url` is followed only on `_CARD_HOSTS` (`frank.py`, through `on_hosts` in
`_links.py`): every card in the archive and every one the API named on 2026-11-06 sat on
`cdn.sanity.io`. A newest row elsewhere raises an `ExtractorError` rather than fall back
to an older card.

The `source_url` stored in the snapshot is the resolved Sanity asset URL (whatever
`_resolve_pdf_url` returned), not a stable human-facing page. The `publication_label` is
a lowercased "month year" string ("april 2026") reconstructed from the filename by
`_resolve_pdf_url` (`providers/frank.py`).

## Contracts

Six tiers are declared in `_TIERS` (`providers/frank.py`) and turned into `Contract`
objects by the `EXTRACTOR` comprehension (`providers/frank.py`). Every one is
`kind="dynamic"`, `regions=_FRANK_REGIONS` (Flanders only), and leaves
`spot_indexed_injection` at its default `False` (a dynamic contract already collects the
ENTSO-E key via its energy formula, so the injection regime does not need to gate it; see
`_rates.py`). No parser here sets `quarter_hourly`, because the card always prints the
hourly formula; the household's own answer flips it, and every tier carries
`quarter_hourly_option=True` to say the choice exists.

| contract id | label | TariffKind | regions | filename suffix | quarter-hour choice | note |
| --- | --- | --- | --- | --- | --- | --- |
| `frank_dynamic` | Frank Energie Dynamisch | dynamic | flanders | none (bare month) | offered | standard tier |
| `frank_dynamic_hv` | Frank Energie Dynamisch HV | dynamic | flanders | `HV` | offered | since October 2026 the same formula and subscription as VT; until September a higher subscription, a lower per-kWh margin and a 115 EUR cashback after 1 year |
| `frank_dynamic_korting` | Frank Energie Dynamisch VT (Korting) | dynamic | flanders | `VT` | offered | titled "VT" since October 2026, HV's card billed on a double advance; until September titled "Korting", with a 120 EUR cashback after 1 year. Withdrawn from 1 November 2026 (`_WITHDRAWN`): Frank published no November card for it while the five others had theirs on 30 October, and its conditions page lists the five others alone from 4 November. Households on it keep the October card, and the live check asks no freshness of it |
| `frank_dynamic_jn` | Frank Energie Dynamisch JN | dynamic | flanders | `JN` | offered | lower subscription, different formula and injection base; 35 EUR cashback after 1 year until October 2026, from November the subscription waived for the first 12 months |
| `frank_dynamic_slim` | Frank Energie Dynamisch Slim | dynamic | flanders | `SL` | offered | requires smart devices (solar, EV, battery, heat pump) |
| `frank_dynamic_plus` | Frank Energie Dynamisch Plus | dynamic | flanders | `Plus` | offered | since October 2026; the lowest subscription and per-kWh margin of the six, HV's injection formula, no cashback, billed on a double advance like VT |

The October 2026 VT card is HV's card under another title: diffed line by line, the two
differ in the title, in the validity sentence (the VT card still says *"getekend in
september 2026"*, which `_valid_until` does not read because the title names the month) and
in the billing paragraph, where VT charges a *"dubbel voorschot"*, an advance for the next
two months at once. Nothing priced differs. The contract id keeps the old name so an entry
on it stays on it; only the label follows the card.

### Cashback

Until September 2026 three of the five tiers printed `Korting <amount> EUR (incl. btw)` and
they disagreed on the figure: 120 on Korting, 115 on HV, 35 on JN, nothing on the standard
and Slim tiers. From October only JN prints one. A contract signed on an earlier card keeps
its credit, read off its own month's card (`signing_month_snapshot`). The credit was the
whole reason the Korting tier existed, since its formula and its subscription were both
worse than JN's; without it the ranking page called it the cheaper tier's loser while in
year one it was about 93 EUR better. The ranking and the one-off quote now credit a
tier being quoted its cashback over the coming year (`_annual_welcome_credit`), and the
year-to-date column credits it from the day the household's own contract is credited from
(`credited_from`), so the tier ranks on the year it would actually cost.

`_welcome_credit` reads it with `welcome_credit_kind = "anniversary"`, because Frank
grants a LUMP rather than an accrual: *"De korting wordt toegekend via de factuur na een
jaar ononderbroken verbruik op dit contract"*. The year-to-date engine credits it whole in
the window the first anniversary falls in and in no other, and does not cap it, since this
card states no cap (EnergyVision's does, which is why the rule travels beside the amount).

The pattern is anchored on the `(incl. btw)` that follows the figure. `Korting` on its own
is also the Korting tier's TITLE line, and the two sentences under the amount open with
it as well: four occurrences in all, only one of which is the figure.

The three tiers do not attach the same conditions, and all of them are assumed to hold:

| condition | Korting | HV / JN | checkable here |
| --- | --- | --- | --- |
| *"na een jaar ononderbroken verbruik op dit contract"* | yes | yes | effectively: a household that left stops being priced on this card at all |
| *"op voorwaarde dat je jouw facturen ... steeds op tijd hebt betaald"* | no | yes | no, it is about the household rather than the tariff |
| *"niet cumuleerbaar met andere promoties of kortingen"* | no | yes | within the integration yes, since only one credit is ever applied per contract; a promotion taken outside it is invisible |
| *"Op een sociaal tarief wordt door ons geen korting toegepast"* | no | yes | no need: a household on the social tariff is priced by the social tariff supplier, never on this card |

The Korting tier says only that the credit goes to new customers and to existing ones
switching to it, so its single condition is the one the entry itself stands in for. HV and
JN carry all four, three of which are invisible from here. On each the year is one *"op dit
contract"*: for a household supplied since before that typed the card it moved to, it counts
from that card's month (`Contract.renewal_credit_from`).

A household that fails one sees a credit it will not be granted, which is still nearer
than ranking a tier as though its whole reason for existing were not there. The assumption
is stated rather than left implied, here and in the README.

### JN's waived subscription (from November 2026)

The JN cards from November 2026 drop the 35 EUR cashback and print `Abonnementskost (EUR/maand)
0,00*`, the asterisk opening *"Korting abbonementskosten (incl. btw)"*: *"Gedurende de eerste
12 maanden van het contract ontvang je een maandelijkse korting op de abonnementskosten,
waardoor deze worden verlaagd naar € 0,00 per maand. Na afloop van deze periode gelden de
abonnementskosten volgens de tariefkaart Dynamisch - JN - Oktober 2026"*, not to be combined
with another promotion; December's names the same October card. Read as printed, such a card
billed every JN household no subscription at all, while only a contract signed on one pays
none, and only for a year.

`_with_waived_fee` (`frank.py`), applied by `fetch` and `fetch_for_month`, reads the card the
footnote names (October's prints 2,33 EUR a month) and bills its subscription, 27,96 EUR a
year, then grants the waiver back as a welcome credit of the same amount with
`welcome_credit_kind = "pro_rata"`, accrued over the first year as EnergyVision's is. Like
every credit it is read off a contract's signing month's card, so it reaches a contract
signed on a card that prints it and no other. The named card's subscription is read once per
process (`_NAMED_FEES`): a published card's does not change, and laying out a Frank card
costs about 25 s of CPU on a Raspberry Pi. The card archive forgets it before every card and
every replayed row, so each row names the card its fee was read off. A waiver over another term than twelve months, or
one naming no card, fails the fetch, since a first-year credit would misprice it. So does one
lowering the subscription to another amount than € 0,00 a month, or not saying to what, and a
card printing another subscription than 0,00 above the footnote: the whole named subscription
would be credited back where only part of it is waived. A card whose subscription is 0 or bears a footnote
mark (`0,00*`) while no waiver was read is refused as well: a footnote worded another way would
otherwise bill every JN household, those past their first year too, no subscription at all. No
other card in the archive prints either.

### Hourly or quarter-hourly settlement

Frank is the only supplier here that sells one product on either grid. Both printed
formulas carry an asterisk pointing at the same footnote:

> \*Afrekening uur- of kwartierprijzen. De energieprijs wordt standaard berekend op basis
> van uurprijzen (EPEX Spot Belgie / Belpex). Je kan er via de Frank Energie app voor
> kiezen om de energieprijs te laten berekenen op basis van kwartierprijzen. In dat geval
> wordt het verbruik per kwartier afgerekend volgens de bijbehorende kwartiermarktprijzen
> [Quarter Hourly BELPEX]. De keuze voor uurprijzen of kwartierprijzen kan maandelijks
> aangepast worden en geldt vanaf de start van de volgende kalendermaand.

The coefficients are identical on both grids, so there is nothing in the PDF that says
which side a given account is on and nothing this parser could read. It is also not a
second product: the customer flips it in the app from one month to the next, and two
contract ids would make a billing preference look like a contract change and cost the
compare sweep a second download of a byte-identical card.

So the tiers carry `quarter_hourly_option` (`_rates.py`, beside `spot_indexed_injection` and
`month_indexed_energy`), the meter step shows a **Bill per quarter-hour** box for a
contract that has it, and `resolve_settlement_grid` applies the answer where the VAT
treatment and the excise band are already resolved. Two consequences worth knowing:

- The answer is applied on every path that produces a snapshot, cached and archived ones
  included, so unticking the box takes effect without waiting for a refetch and no schema
  bump was needed to ship it.
- The registry half of the gate is asked about the snapshot in hand, not about the entry's
  own contract. The compare page prices an alternative supplier's card through a proxy
  entry carrying the user's `supplier` / `contract`, so reading those would settle a Mega
  card per quarter-hour on the strength of a Frank customer's answer.

The footnote's wording covers `verbruik` explicitly; the asterisk sits on the
terugleveringsvergoeding formula too, and the injection leg moves with the energy one on
the assumption that Frank settles both on whichever grid the account is on.

The tier descriptions come from the module docstring (`providers/frank.py`). Note the
suffix mapping is not identity: the Korting tier's PDF filename token is `VT`, not
`Korting` (the card itself took that title in October 2026), and the Slim tier's token alternates between `SL` and the full word `Slim` from
month to month (both live in the CMS at once), so `_SUFFIX_ALIASES` treats them as aliases
(`providers/frank.py`). `test_matches_suffix_slim_accepts_both_sl_and_full_word`
(`tests/test_frank.py`) pins this behaviour. A tier's token must be followed by the
month: "Dynamisch JN Pro November 2026", the business card uploaded after the household
JN card on 30 October 2026, and "Dynamisch VT Slim", uploaded after the VT card in
December 2024 and March 2025, are other products, and were read as those tiers' cards
before (`test_matches_suffix_rejects_another_product_sharing_the_token`).

VT is withdrawn from 1 November 2026 (`_WITHDRAWN`). `discover()` (`providers/frank.py`)
reads the tiers Frank sells off its terms page, https://www.frankenergie.be/nl/voorwaarden,
whose links read "Actuele Tariefkaart Stroom Dynamisch" followed by the tier's word, none
for the standard tier and "Slim" where the files say `SL`. It read the 60 newest uploads
before, which still held VT's October card days after the withdrawal, so VT read as sold;
the page dropped VT's link on 4 November. A tier word no contract has reads as
`frank_dynamic_<words>`, so the catalog-drift detector flags a genuinely new tier, as it
did for Plus in October 2026, and the live check's baseline leaves VT out, so its link
coming back reads as new. `tests/test_discover.py` reads the pages of 29 September (VT
linked, no Plus yet), 5 November 2026 (the five tiers sold) and 31 December 2026 (the
variable tier of solar homes without a digital meter as well). The page links the
"Stroom Variabel" tiers too, read the same way into the contracts of the next section.

## Variable tiers

The same tiers are sold as Variabel cards, linked from the terms page as "Actuele
Tariefkaart Stroom Variabel ..." beside the dynamic ones. `_VARIABLE_TIERS`
(`providers/frank.py`) declares them, each `kind="spot_monthly"` (the kind energie.be's
Variabel is), Flanders only, with no settlement choice:

| contract id | label | filename suffix | note |
| --- | --- | --- | --- |
| `frank_variable` | Frank Energie Variabel | none (bare month) | standard tier |
| `frank_variable_hv` | Frank Energie Variabel HV | `HV` | November 2026 prints the standard tier's formula and subscription; September printed 8,50 EUR a month and 0,1020 x Belpex RLP_BE + 0,500 |
| `frank_variable_vt` | Frank Energie Variabel VT | `VT` | titled "Korting" on some cards (June 2025). Withdrawn from 1 November 2026 with its dynamic twin: no November card, no link on the terms page |
| `frank_variable_jn` | Frank Energie Variabel JN | `JN` | its cards from November 2026 waive the subscription for a contract's first 12 months, after which "de tariefkaart Variabel - JN - Oktober 2026" applies; `_with_waived_fee` bills and credits it as on the dynamic card (2,33 a month). A waiver naming the other product's card fails the fetch |
| `frank_variable_slim` | Frank Energie Variabel Slim | `SL` (or `Slim`) | requires smart devices |
| `frank_variable_plus` | Frank Energie Variabel Plus | `Plus` | since October 2026; its formula prints a stray bracket, "(0,10100] x Belpex RLP_BE + 0,485)" |
| `frank_variable_analoog_injectie` | Frank Energie Variabel Analoog Injectie | `Analoog` | since January 2027, for a home with solar panels and no digital meter: the variable cards say Frank moves it there by itself. The standard tier's formula, 36,67 EUR a month instead of 4,17, and no feed-in price (`prints_no_feed_in`); its terms page calls it "Variabel Analoog Injectie", its file "Variabel Analoog" |

The cards share the dynamic cards' title line, subscription row, levies, network table
and waiver wording, which `frank.py` reads for both products. `parse_snapshot` picks the
energy and feed-in readers by the contract's product; the variable ones live in
`providers/_frank_variable.py`:

```
Formule Stroomprijs: (0,1068 x Belpex RLP_BE + 1,500) x 1,06 in EURct/kWh
Verwacht volgens methode VNR voor november 2026 (EURct/kWh)  21,9710
Formule Terugleveringsvergoeding: (0,1 x M BELPEX SPP_BE -1,150), in EURct/kWh (vrijgesteld van btw)
Verwacht volgens methode VNR voor november 2026 (EURct/kWh)  8,2277
```

- **Energy.** `variable_energy` stores `factor = factor_pdf * vat_mult * 10` and
  `base = base_cents * vat_mult / 100` on a `SpotMonthlyRates` leg with `rlp_indexed` and
  `rlp_blend="columns"`. The card calls RLP_BE the mean of the profiles "van de
  verschillende distributienetbeheerders in Vlaanderen", but the values Frank publishes
  for it are the column-weighted mean: within 0,09 EUR/MWh in each 2026 month up to
  October, where the Fluvius curve alone misses by up to 1,09 (see
  [../pricing-model.md](../pricing-model.md)). The printed expected price is not read: it
  sits on VNR's estimate of the index, 180,03 EUR/MWh on every November 2026 card.
- **Feed-in.** `variable_injection` reads the formula and the estimate printed under it,
  as `current` with `factor`, `base` and `spp_indexed`: the month's SPP-weighted mean
  credits it, the printed estimate standing in while the Synergrid profile is not held.
  VAT-exempt, and the sign is kept. Up to February 2025 the cards credited the feed-in
  per hour, "(0,1 x BELPEX per uur -1,150)", the dynamic wording, which
  `_extract_injection` reads as the hourly shape, marked `hour_indexed`: the energy beside
  it settles on the month's mean, which a formula without the mark would read too.
- **Left early.** Up to December 2026 HV, JN, Plus and VT, and Dynamisch Korting from
  September 2026, bill six
  months' subscription when a contract ends in its first six months (`minimum_fee`, [the
  pricing model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)). A
  subscription waived for the first year is not owed either.
- **Not modelled.** The analog meter's prosumer tariff, which the cards print per
  area: a Flemish entry has no compensation regime to bill it under. Up to December 2026
  the cards charge such a home "Forfait zonnepanelen voor aansluitingen met analoge
  meter: 6,50 EUR/kVA/maand", which is not read for the same reason.
- **File names.** The "Elektriciteit" token is missing from many names (every one of
  September 2026) and misspelt "Elektricteit" once (VT, February 2026); re-uploads carry
  "(2)" or "v2". The
  business card "Variabel JN Pro" matches no tier. JN was named June until May 2025, in
  both products (`_SUFFIX_ALIASES`): its June cards of May 2025 print the terms of its
  first JN card. The variable June card first uploaded for February 2025 printed the
  standard tier's formula and 2,08 a month, and the one that replaced it on 6 February
  (JN's formula, 2,75 a month, the 35 EUR cashback) is filed as "... Variabel June
  2025.pdf", with no month a lookup can find, so the first is left out
  (`_SUPERSEDED`) and that month falls back as any month without a card does. A month is found by its name and year, which the file names carry from January
  2025, so `fetch_for_month` reaches back that far.
- **Live check.** Each variable tier gets its card rows and its freshness row (scanned on
  "Variabel", gas's files left out), and the catalog holds the page's "Stroom Variabel"
  links against the variable tiers sold.

## The cards from January 2027

Uploaded on 30 December 2026, a card per tier of both products. What moved, each read
beside the older wording:

- **The green costs are in the formula.** `Formule Stroomprijs: (0,1068 x EPEX Spot
  Belgium* + 2,950**) x 1,06`, where December printed 1,500, and the footnote `**` says of
  the GSC and WKK rows: "Deze kosten zijn al meegerekend in de formule voor de
  stroomprijs". The rows now print them without VAT, `GSC (EURct/kWh, excl. btw) 1,100`
  and `WKK (EURct/kWh, excl. btw) 0,350`, December's 1,166 and 0,371. `green_cost`
  (`providers/_frank_green.py`) grosses them by the VAT the formula multiplies by, and
  `parse_snapshot` takes them back out of the formula's base, so the rate and
  `flanders_renewables` add up to the formula as printed and `renewables_signed` is set,
  as on TotalEnergies' cards. A contract signed before pays the newest card's figure
  beside its own formula, and one signed on such a card the figure in its price. The card
  lets the costs follow the law from one quarter to the next, which a signed contract here
  does not: every card from January 2025 to January 2027 prints the same two. A formula
  whose last figure bears a mark while that sentence is not found is refused, since the
  costs would be billed twice.
- **The index has another name.** The dynamic cards write `EPEX Spot Belgium*` for `BELPEX
  per uur*`; the footnote gives it as "uurprijzen (EPEX Spot Belgium / Belpex)" and keeps
  the choice of quarter-hour prices. The variable cards write `M EPEX Spot Belgium` in both
  formulas and explain it further on: the day-ahead prices "in EUR/MWh", per calendar
  month, the use spread over the quarters "volgens het verbruiksprofiel RLP_BE", "het
  rekenkundige gemiddelde van de verbruiksprofielen van alle Belgische
  distributienetbeheerders", and "Voor injectie gebruiken we het productieprofiel
  SPP_BE". A card using that name without naming the profile is refused
  (`_require_profile`, `providers/_frank_variable.py`). The quarter prices are weighted
  where the cards before weighted "uurprijzen"; the integration weights the hour's mean
  for both.
- **The expected prices check the unit.** All eleven cards sit on one index, 141,27 EUR/MWh
  for the energy, and the ten that print a feed-in on 79,66 for it.
- **No minimum fee.** The six months' subscription owed for leaving early is gone.
- **A file without its year.** The standard dynamic card is `Dynamisch Januari.pdf`, which
  no lookup took for a card: the tier stayed on December's. `_upload_month` gives such a
  file the month of its name nearest its upload. Every card of 2024 is named so as well and
  stays unread, so the month lookup takes a name without a year only from an upload since
  December 2026 (`_UNDATED`).
- **Analog meters.** A household with solar panels and no digital meter is moved to a card
  of its own, "Frank Energie Variabel Analoog Injectie", with no feed-in and 36,67 EUR a
  month: `frank_variable_analoog_injectie`. The household ticks **Analog meter** with it,
  which bills the classic meter's network prices off Fluvius's sheet.

## Fetch strategy

### Discovery and download (`fetch`)

`fetch` (`providers/frank.py`) validates the contract id and region, calls
`_resolve_pdf_url(session, contract_id)` with no target month to get the latest card, then
`fetch_pdf_text_layout` to download and layout-extract the PDF, then `parse_snapshot`.

`_resolve_pdf_url` (`providers/frank.py`) builds a GROQ query. With no target month it
asks for every "Dynamisch" file asset ordered newest first (`[0..29]`):

```groq
*[_type=="sanity.fileAsset" && originalFilename match "*Dynamisch*"
  && !(originalFilename match "*Gas*")]
  {originalFilename,url,_createdAt} | order(_createdAt desc)[0..29]
```

The selector is built by `_card_select(product)` for all four lookups, "Dynamisch" or
"Variabel" after the contract (`_PRODUCT`), and its two halves are each load-bearing. It does **not** key on "Elektriciteit": Frank dropped that
token in September 2026, renaming
`... Tariefkaart Elektriciteit Dynamisch HV  Augustus 2026.pdf` to
`... Tariefkaart Dynamisch HV September 2026.pdf`. A filter carrying the old token
matched nothing newer than August, so every tier silently served the previous
month's card, and the probe could not see it either because its key came from the
same query. Gas is then excluded explicitly rather than left to its own naming,
because the same release also renamed "Gas ZTP" to "Gas" - matching "Dynamisch"
alone would adopt a future "Gas Dynamisch" card as an electricity tier, and the gas
cards of 2023 were named "Gas Variabel" or "Gas variabel".

The returned rows are filtered through `_matches_suffix(filename, suffix, product)`
(`providers/frank.py`), which extracts the word after the product's word and checks: for the
standard tier (`suffix is None`) the word must be a Dutch month name (so a tier-suffixed
card is rejected); otherwise the word must be the tier suffix or one of its aliases. The
surviving rows are sorted by `_createdAt` descending and the newest whose file name
gives a month that has begun in Belgium is chosen (`ahead_in_belgium`, `_validity.py`), or
the newest when none has, as for a tier whose first card is next month's
(`providers/frank.py`). Frank uploads a month's cards 7 to 35 hours before it begins:
December 2026's went up on 30 November between 10:52 and 14:03 UTC. Served at once, the
next card priced the running month's last hours, as on 30 September 2026, when HV's
October card, uploaded at 14:25 UTC, billed about 7,5 hours 1,57 c€/kWh above September's
at 100 EUR/MWh. A file name that gives no month counts as begun, as every upload did
before. A no-match raises `ExtractorError` (`providers/frank.py`).

### Probe (freshness key)

`probe` (`providers/frank.py`) returns the card URL `_resolve_pdf_url` resolves for the
contract, the one `fetch` downloads. Each upload is its own asset at its own URL, so the
key moves with a new card of a month that has begun, and on the 1st, when next month's
card, uploaded the day before, becomes the one served. It used to return the `_createdAt`
of the newest upload of any tier, which flipped when next month's cards went up and then
held through the 1st, so once the fetch waits for the month the running month's card
would have stayed served into the next. Network or parse failure returns `None`, in which
case the coordinator's TTL takes over.

The GROQ `[0]` selector is a maintenance land mine. When a GROQ query ends in `[0]`,
Sanity returns a single object, not a one-element array. `_sanity_query`
(`providers/frank.py`) normalises this: after `json.loads(...).get("result", [])` it
checks `isinstance(result, dict)` and wraps a lone dict in a list
(`providers/frank.py`). No query here ends in `[0]` since `probe` resolves the card
rather than asking for the newest upload's `_createdAt`; keep the branch, or a future
`[0]` query will crash on `list(result)` returning the dict's keys.

### Archive support (`fetch_for_month`)

Frank has a real, queryable archive: past months' PDFs remain in the Sanity CMS.
`fetch_for_month` (`providers/frank.py`) passes `target_month=year_month` into
`_resolve_pdf_url`, which switches to the month-scoped GROQ query that adds
`originalFilename match "*<MonthName>*"` and `"*<year>*"` filters, a file named without a
year standing for the year only from January 2027 (`_UNDATED_FROM`) and when uploaded since
December 2026 (`_UNDATED`, `providers/frank.py`): an older month keeps the query its archived
row names, or its replay finds no answer. The Dutch month title comes from `_NL_MONTHS_TITLE`
(`providers/frank.py`) indexed by `target_month.month - 1`.

After parsing, the result is passed through `archive_validity_check(snap, text,
year_month, month_names=_NL_MONTHS)` (`providers/frank.py`). Because Frank cards carry
a parseable `valid_until` (see below), that check authoritatively rejects any snapshot
whose validity does not fall in the requested month, guarding against a CDN substituting
the wrong card (`_validity.py`). Because `month_names` is supplied, a snapshot with no
`valid_until` still gets the textual month cross-check. An `ExtractorError` during
resolution or parsing makes `fetch_for_month` return `None` (`providers/frank.py`),
letting the coordinator fall back to the current snapshot as a proxy, except a
transient one (`is_transient_fetch_error`), which is raised so the month is asked
again rather than cached as absent.

## Parsing

`parse_snapshot` (`providers/frank.py`) assembles the `SupplierSnapshot` from five
sub-parsers. All five run against the layout-preserving text from
`fetch_pdf_text_layout` (which keeps column alignment, important for the DSO table).

| field | parser | source |
| --- | --- | --- |
| `energy` (`DynamicRates`, or `SpotMonthlyRates` on a variable card) | `_extract_dynamic`, or `variable_energy` | `providers/frank.py`, `providers/_frank_variable.py` |
| `injection` (`InjectionRates`) | `_extract_injection`, or `variable_injection` on a variable card | `providers/frank.py`, `providers/_frank_variable.py` |
| `taxes` (`TaxOverlay`) | `_extract_taxes` | `providers/frank.py` |
| `dsos` (`dict[str, DsoOverlay]`) | `_extract_dsos` | `providers/frank.py` |
| `valid_until` | `_valid_until`, then `parse_valid_until` (shared) | `providers/frank.py`, `_validity.py` |

### Number format

`_NUM = r"([\d]+(?:[.,][\d]+)?)"` (`providers/frank.py`) accepts both decimal
separators and `to_float` normalises either. The comment (`providers/frank.py`)
records why: a dot-decimal re-render of the card would otherwise truncate a mandatory tax
row to 0 or collapse the VAT multiplier 1,06 to 1 rather than failing loud.
`test_dot_decimal_render_matches_comma` (`tests/test_frank.py`) pins that a comma card
and its dot-replaced twin parse identically.

## Energy formula

`_extract_dynamic` (`providers/frank.py`) parses the PDF formula row with `_FORMULA_RE`
(`providers/frank.py`), which matches:

```
(<factor_pdf> x BELPEX per uur* <sign> <base_cents>) x <vat_mult>
```

or `EPEX Spot Belgium*` for the index, from January 2027.

The stored `DynamicRates` feeds `energy_eur_per_kwh = factor * spot + base` in the
integration's canonical EUR/kWh, where the spot is ENTSO-E BE day-ahead in EUR/kWh
(EUR/MWh / 1000). The card is in EURct/kWh with BELPEX in EUR/MWh, so
(`providers/frank.py`):

```
factor = factor_pdf * vat_mult * 10.0          # EURct/kWh -> EUR/kWh with MWh->kWh
base   = base_pre_vat_cents * vat_mult / 100.0
```

The VAT multiplier (1,06 for the 6% residential rate) is applied here because the energy
formula on the card is stated ex-VAT and multiplied by `x 1,06`. `test_energy_formula_factor`
(`tests/test_frank.py`) pins the standard April card at factor `0.1068 * 1.06 * 10`
(illustrative) and `test_energy_formula_base` at `1.500 * 1.06 / 100` (illustrative).

### Stated unit

Every formula says what it gives in the words after it: `x 1,06 in EURct/kWh` after the
energy formula and `-1,150), in EURct/kWh (vrijgesteld van btw)` after the feed-in one,
on the dynamic and the variable cards alike, in those words on every card held from
January 2025 to November 2026. The conversions hold on that unit only, so
`require_formula_unit` (`providers/_frank_variable.py`) reads the statement after each
of the four formulas (`_extract_dynamic`'s, `_extract_injection`'s and the variable
cards' two) and accepts `EURct/kWh` alone. A card that states another unit, or none,
fails the fetch with "formula stated in <unit>, expected EURct/kWh" instead of billing
ten or a hundred times out, which is what OCTA+'s November 2026 cards did. No card
states the unit of BELPEX itself (none in the archive prints "MWh" anywhere), so the
factor's x10 rests on BELPEX being quoted in EUR/MWh and there is nothing to check for
it.

The monthly standing charge is parsed by `_MONTHLY_FEE_RE` matching
`Abonnementskost (EUR/maand) <num>` (`providers/frank.py`) and multiplied by 12 to
`yearly_fixed_fee` (`providers/frank.py`). A missing row is fatal: the comment notes
the ~35 EUR/yr charge is mandatory, so a miss raises "monthly fixed fee row not found"
rather than silently billing zero (`providers/frank.py`).
`test_missing_monthly_fee_is_fatal` (`tests/test_frank.py`) locks this. The April
fixture's 2,92 EUR/month resolves to 35.04 EUR/year (illustrative,
`tests/test_frank.py`).

## Injection

Frank's injection is the hourly `factor*spot+base` shape (shape (b) in the taxonomy in
[../pricing-model.md](../pricing-model.md)), not a monthly indicative and not the
spot-indexed-variable shape. `_extract_injection` (`providers/frank.py`) parses a
`terugleveringsvergoeding` row with `_INJECTION_RE` (`providers/frank.py`):

```
terugleveringsvergoeding: (<factor_pdf> x BELPEX per uur* <sign> <base_cents>)
```

Injection is VAT-exempt (Belgian residential feed-in is never VAT-incl,
`_rates.py`), so no `vat_mult` is applied (`providers/frank.py`):

```
factor = factor_pdf * 10.0
base   = base_cents / 100.0
```

A missing formula is fatal: every Frank dynamic card prints one, so a miss is layout
drift, not a fee-free contract, and raising avoids silently crediting a solar user 0
EUR/kWh (`providers/frank.py`). `test_missing_injection_is_fatal`
(`tests/test_frank.py`) pins this. The sign between BELPEX and the base is mandatory
in the regex; a sign-less or reworded formula misses and raises rather than defaulting to
minus (`providers/frank.py`).

The April fixture yields factor `0.1 * 10 = 1.0` and base `-1.150 / 100` (illustrative,
`tests/test_frank.py`). Watch the JN tier: it carries a different injection base
(-0,02 vs -0,0115 on the other five tiers), pinned by the parametrized tier test
(`tests/test_frank.py`, with a comment beside it).

The solar forfait the variable cards charge an analog meter is not read (**Not modelled**
above), so `parse_snapshot` leaves `supplier_prosumer_eur_per_kva_year` at its default
`None`. Flanders digital meters (post-2024 SMR3) carry no DSO prosumer tariff, so `DsoOverlay.prosumer_eur_per_kva_year`
stays `None` too.

## Taxes

`_extract_taxes` (`providers/frank.py`) parses five levy rows and builds a `TaxOverlay`.
All card values are VAT-inclusive (6% BTW), so `vat_rate=0.0` is set explicitly
(`providers/frank.py`, comment at :439) and pinned by `test_taxes_vat_rate_zero`
(`tests/test_frank.py`).

| overlay field | card row | regex | required |
| --- | --- | --- | --- |
| `federal_excise` | Bijzondere accijns op Energie (EURct/kWh) | `_EXCISE_RE` | yes; its footnote said "Degressiviteit van toepassing voor verbruik > 20.000 kWh" until July 2026 without printing the other rates, so no bands are read |
| `energy_contribution` | Bijdrage op Energie (EURct/kWh) | `_ENERGY_CONTRIB_RE` | no (0.0 default, abolished 2026-08-01) |
| `flanders_renewables` | GSC + WKK (EURct/kWh), or (EURct/kWh, excl. btw) from January 2027 | `_GSC_RE`, `_WKK_RE` (`providers/_frank_green.py`) | yes (both) |
| `energy_fund_eur_per_month` | Bijdrage Energiefonds Residentieel (EUR/maand) | `_FUND_RE` | no (0.0 default) |

`flanders_renewables` is the sum of the GSC (green-certificate) and WKK
(cogeneration) surcharges (`providers/frank.py`). Because Frank is Flanders-only, both
are mandatory renewables levies on every card; a miss raises "could not parse Frank
Energie GSC/WKK levies" rather than under-billing (`providers/frank.py`).
`test_missing_gsc_wkk_is_fatal` (`tests/test_frank.py`) locks this, and
`test_taxes_flanders_renewables_gsc_plus_wkk` pins GSC 1,166 + WKK 0,371 = 1,537 EURct/kWh
(illustrative, `tests/test_frank.py`).

The federal excise is mandatory; a miss raises "could not parse Frank Energie tax block"
(`providers/frank.py`), pinned by `test_missing_federal_excise_is_fatal`
(`tests/test_frank.py`).

The federal energy contribution used to be mandatory too. It dropped to zero on
2026-08-01 and Frank deleted the row from the card outright rather than printing a zero,
which took every Frank contract offline (issue #49). An absent row is now read as the
levy being abolished and defaults to 0.0 (`providers/frank.py`, comment at :423);
`test_august_card_drops_the_energy_contribution_row` (`tests/test_frank.py`) pins it
against the August 2026 fixture, and the April fixture still pins the pre-reform 0,2042.
The energy fund is
optional and defaults to 0.0; the April fixture has no residential fund row, pinned by
`test_taxes_energy_fund_residential_zero` (`tests/test_frank.py`). All EURct/kWh values
are divided by 100 to reach EUR/kWh.

## DSO overlay

`_extract_dsos` (`providers/frank.py`) covers all eight Fluvius sub-areas via
`_FLUVIUS_LABELS` (`providers/frank.py`), which maps the card's human label to the
canonical DSO key:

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
(`tests/test_frank.py`) asserts all eight are present.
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

The parser first narrows to the digital-meter section between the "Digitale meter" and
"Klassieke meter" markers (`providers/frank.py`); a missing "Digitale meter" marker
raises "could not locate Frank Energie DSO table". For each label it matches a row of the
form `Fluvius [<label>]` followed by four numbers on their own lines
(`providers/frank.py`):

```
databeheer  -> data_management_per_year   (EUR/year, no /100)
capacity    -> capacity_eur_per_kw_year   (EUR/kW/year, no /100)
normal      -> distribution_single        (EURct/kWh /100)
excl_night  -> distribution_exclusive_night (EURct/kWh /100)
```

`transport` is always 0.0: transport is bundled into distribution on Frank's card, pinned
by `test_dso_transport_is_zero` (`tests/test_frank.py`). A label that does not match is
skipped (not fatal), so a single relabelled sub-area drops out silently rather than failing
the whole snapshot; the eight-sub-area test is the safety net.

Two layout hurdles are handled in the row regex:

- The bracket around the label is character-class-tolerant: `[\[\(]...[\]\)]`
  (`providers/frank.py`) accepts a mismatched open/close bracket. Frank's PDF renders
  Kempen as `Fluvius [Kempen)` with mismatched brackets;
  `test_dso_kempen_despite_bracket_artifact` (`tests/test_frank.py`) pins that it still
  parses.
- The hyphen in labels like "Halle-Vilvoorde" is loosened to `[\s\-]*` so a space or
  missing hyphen in the rendered text still matches (`providers/frank.py`).

`test_dso_antwerpen_distribution` and `test_dso_antwerpen_capacity_and_databeheer`
(`tests/test_frank.py`) pin the Antwerpen row (illustrative: normaal 5,35 ct/kWh, excl
nacht 4,81 ct/kWh, capacity 52,37 EUR/kW/yr, databeheer 18,92 EUR/yr).

## valid_until

`_valid_until` (`providers/frank.py`) returns the last day of the month the card's title
names ("Frank Energie Dynamisch — JN — september 2026"), and falls back to the shared
`parse_valid_until` (`_validity.py`) only when the title names no month. The validity
sentence under the title ("geldig voor contracten getekend in <maand> <jaar>") agrees with
it on every card but four: the HV, JN and Slim cards for February 2026 say January and the
JN card for September 2026 says August, while their titles, file names and expected-price
lines name the card's own month. Read as August, the September card kept
`tomorrow_prices_available` off for the whole month, and `fetch_for_month` refused it for
September; read as January, the three February cards were refused for February, so the
card archive held no February row for those tiers until the title was read first.
`test_valid_until_is_end_of_april` pins the April fixture to a date in month 4,
year 2026, and `test_the_title_dates_a_card_whose_validity_sentence_is_wrong` pins the real
JN September card (`frank_dynamic_jn_sep.pdf`) to 30 September (`tests/test_frank.py`).
This parsed date is what makes `archive_validity_check` authoritative in `fetch_for_month`.

## Quirks and historical bugs (land mines)

- GROQ `[0]` returns a dict, not a list. `_sanity_query` wraps a lone dict
  (`providers/frank.py`); removing that branch breaks the next `[0]` query.
- Suffix is not the tier name. Korting's filename token is `VT`, Slim's is `SL` or the
  full word `Slim`, and JN's was `June` until May 2025 (both aliased in
  `_SUFFIX_ALIASES`, `providers/frank.py`). Both Slim
  spellings are live simultaneously.
- Both decimal separators must be accepted (`_NUM`, `providers/frank.py`); a
  comma-only regex truncated dot-rendered values (`test_dot_decimal_render_matches_comma`).
- VAT applied only to energy. The `x 1,06` multiplier scales the energy factor and base
  (`providers/frank.py`) but not injection (VAT-exempt, `providers/frank.py`).
  Card levy values are already VAT-incl, so `TaxOverlay.vat_rate=0.0`
  (`providers/frank.py`).
- Fail-loud on missing mandatory rows: energy formula, monthly fee, injection formula,
  federal excise, and GSC/WKK all raise `ExtractorError` rather than silently zeroing.
  The energy contribution is the one federal row that is NOT mandatory any more — see
  Taxes below. Five fatal-miss tests guard the rest (`tests/test_frank.py`-197,
  :184, :192, and `test_missing_federal_excise_is_fatal` at :169).
- Mismatched bracket artifact in the DSO table (`Fluvius [Kempen)`) is tolerated by the
  character-class brackets (`providers/frank.py`).
- Kempen and Midden-Vlaanderen map to non-obvious canonical keys (`fluvius_iveka`,
  `fluvius_intergem`).
- JN tier's injection base differs (-0,02 vs -0,0115 elsewhere,
  `tests/test_frank.py`).
- Hourly billing: no tier sets `quarter_hourly`, so the integration aggregates ENTSO-E's
  15-minute curve to hourly (`_rates.py`).
- A card costs its length. Read as two runs of blanks either side of an optional bracket
  or footnote star, or around a line break, a run of blanks after the variable formula's
  factor, the excise and fund labels or a network row's figure was split between them in
  every way before what follows failed. The optional piece now takes its own blanks and
  the DSO rows break their lines with `LINE_BREAK` (`providers/_parse.py`), so a crafted
  card of 100,000 characters takes milliseconds
  (`test_a_crafted_card_is_read_in_time_linear_in_its_length`, `tests/test_frank.py`).

## Test fixtures

Fixtures live under `tests/fixtures/`. Each is a real Frank PDF for one tier and month:

| fixture | tier | represents |
| --- | --- | --- |
| `frank_dynamic_apr.pdf` | `frank_dynamic` | standard tier, April 2026; the primary fixture, drives most assertions |
| `frank_dynamic_hv_jun.pdf` | `frank_dynamic_hv` | HV tier, June; higher subscription |
| `frank_dynamic_korting_jun.pdf` | `frank_dynamic_korting` | Korting tier (filename token `VT`), June |
| `frank_dynamic_jn_jun.pdf` | `frank_dynamic_jn` | JN tier, June; different formula and injection base |
| `frank_dynamic_slim_may.pdf` | `frank_dynamic_slim` | Slim tier (`SL`), May |
| `frank_dynamic_plus_oct.pdf` | `frank_dynamic_plus` | Plus tier, October 2026, its first card; its validity sentence says September |
| `frank_dynamic_aug.pdf` | `frank_dynamic` | standard tier, August 2026; the first card with the energy-contribution row deleted |
| `frank_dynamic_jn_sep.pdf` | `frank_dynamic_jn` | JN tier, September 2026; its validity sentence says August |
| `frank_variable_nov.pdf` | `frank_variable` | standard variable tier, November 2026 |
| `frank_variable_jn_nov.pdf` | `frank_variable_jn` | variable JN, November 2026; the subscription waiver naming the October card |
| `frank_variable_jn_oct.pdf` | `frank_variable_jn` | variable JN, October 2026; the subscription the waiver ends on |
| `frank_variable_plus_nov.pdf` | `frank_variable_plus` | variable Plus, November 2026; the stray bracket in its formula |
| `frank_variable_feb25.pdf` | `frank_variable` | standard variable tier, February 2025; the feed-in credited per hour |
| `frank_dynamic_2027-01.pdf` | `frank_dynamic` | standard tier, January 2027; the green costs in the formula, the file named without its year |
| `frank_dynamic_jn_2027-01.pdf` | `frank_dynamic_jn` | JN tier, January 2027; the same under three footnote marks, the waiver one of them |
| `frank_variable_jn_2027-01.pdf` | `frank_variable_jn` | variable JN, January 2027; the index named without its profile |
| `frank_variable_analoog_injectie_2027-01.pdf` | `frank_variable_analoog_injectie` | variable, solar homes without a digital meter, January 2027, its first card; no feed-in price |

The tiers share one PDF layout, but only the default tier had a fixture originally;
`test_non_default_tiers_extract_energy_and_injection` (`tests/test_frank.py`) was added
with the other four fixtures to catch a tier-specific card regression, and Plus joined it
with its first card. Tests load fixtures through `fixture_text(name, layout=True)`
(`tests/test_frank.py`), matching the layout-preserving extraction used in production.

## When the card changes, look here

| symptom | likely culprit | why |
| --- | --- | --- |
| Every tier serves last month's card | `_card_select` (`providers/frank.py`) | Frank renamed the filenames and the GROQ predicate no longer matches the new ones, as when "Elektriciteit" was dropped in September 2026. The probe shares the selector, so it goes blind at the same moment and nothing forces a re-fetch |
| A tier stops fetching, or a new tier is ignored | `_TIERS`, `_TIER_SUFFIX`, `_SUFFIX_ALIASES`, `_matches_suffix` (`providers/frank.py`-139) | filename token renamed or a new suffix appears; `discover` will surface `frank_dynamic_<suffix>` |
| "the price formula bears a footnote not read" | `_GREEN_INCLUDED_RE` (`providers/_frank_green.py`) | the footnote saying the green costs are in the formula was reworded |
| "the card names no RLP_BE profile" | `_require_profile` (`providers/_frank_variable.py`) | the card explains its monthly index in other words, or uses another one |
| "could not parse Frank Energie energy formula" | `_FORMULA_RE` | the index's name, sign chars, or the `x 1,06` multiplier changed on the card |
| "formula stated in ..., expected EURct/kWh" | `require_formula_unit` (`providers/_frank_variable.py`) | the card restated a formula's unit, or reworded the "in EURct/kWh" after it; see [Stated unit](#stated-unit) |
| Wrong per-kWh price after a card update | the EURct->EUR conversion in `_extract_dynamic` | Frank quoted BELPEX in another unit, which no card states, or dropped the VAT multiplier |
| "monthly fixed fee row not found" | `_MONTHLY_FEE_RE` | "Abonnementskost (EUR/maand)" label reworded |
| Solar credit wrong or "injection formula row not found" | `_INJECTION_RE` | "terugleveringsvergoeding" reworded or the sign dropped |
| Tax under/over-billing or "tax block"/"GSC/WKK" errors | `_extract_taxes` regexes (-416) | a levy row label changed; energy fund is the only optional one |
| A DSO sub-area missing, or all DSOs missing | `_FLUVIUS_LABELS` and the row regex in `_extract_dsos`; the "Digitale meter"/"Klassieke meter" section markers | a label renamed, a new bracket artifact, or the section headers changed |
| Historical months mis-billed | `_resolve_pdf_url` month query and `archive_validity_check` call | the filename month/year tokens or validity text changed |
| Coordinator never refreshes, or refreshes constantly | `probe`, which resolves the card through `_resolve_pdf_url` | Sanity changed the response shape, or a file name no longer gives its month |
