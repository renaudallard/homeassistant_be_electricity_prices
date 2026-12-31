# Provider: bolt

This document is the maintainer's reference for the Bolt Belgium tariff extractor
(`providers/bolt.py`). Read it alongside the source when Bolt changes its tariff card and the
weekly live-check starts failing. Bolt is a nationwide (all three regions) supplier that publishes
one visually rich PDF per contract, at a predictable CDN URL, with the DSO, tax and injection
overlays for every region packed into the same document. The extractor is a pure-regex parser over
`pdfplumber` layout text; almost every hurdle here is a PDF-layout quirk, not a pricing-model one.

Related reading:

- [../provider-framework.md](../provider-framework.md) : the extractor protocol, the dataclasses
  (`SupplierSnapshot`, `EnergyRates`, `DsoOverlay`, `TaxOverlay`, `InjectionRates`) and the
  `_pdf.py` helper library this module leans on.
- [../pricing-model.md](../pricing-model.md) : how `compute_breakdown` consumes the snapshot this
  extractor produces (meter routing, exclusive-night fallback, injection, capacity, taxes).

## Overview

| Property | Value | Source |
| --- | --- | --- |
| Extractor id / label | `bolt` / `Bolt` | `bolt.py` |
| Regions served | Flanders, Wallonia, Brussels (all three) | every `Contract` uses the default `regions`; `EXTRACTOR.regions()` unions them, `_rates.py` |
| Publication shape | Monthly PDF card per contract, at a predictable CDN URL; a public HTML listing page links every current PDF | `bolt.py` |
| Fetch transport | `fetch_pdf_text_layout` (pdfplumber, layout-aware) | `bolt.py` |
| Probe | the card's address and its `Last-Modified`, the Online card's too for Plenty Online | `bolt.py` |
| Archive | The `fix` folder (`bolt_fix`, `bolt_plenty_fix` and their professional twins) is monthly-archived back to 2024-01; the variable folder has no month-addressable card and falls back to the current snapshot, rebuilt on the month's own register indices and feed-in where the entry has a day-ahead source and the month can be averaged (`month_registers.py`), else credited its own quarter's feed-in figures off the fixed card of the quarter after (`stand_in_reference`), while a variable month the card archive holds settles in place on the next quarter's card (`settle_month`) | `bolt.py` |
| VAT convention | Prices are VAT-incl; `vat_rate=0.0` | `bolt.py`, `base.py` |

Bolt's PDFs are the reason this extractor exists in its current form. They are around 5 MB each,
with rotated columns and a column-major text layout that `pypdf` cannot read, so the module fetches
through `pdfplumber` (`bolt.py`). Each PDF up to December 2026 covers all three regions in one
document (same convention as Eneco), so `fetch` downloads once and `parse_snapshot` slices out the
region the caller asked for. The cards of January 2027 are for one region each, about 3 MB, and laid
out otherwise (see [The cards on sheets](#the-cards-on-sheets-january-2027)).

### Source URL pattern

Since 18 December 2026 the listing `https://www.boltenergie.be/fr/listes-des-prix` (`_LISTING_URL`,
`bolt.py`) links each current card on Bolt's backend CDN (issue #210):

```
https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists/<YYYY>/<slug>_<res|pro>_el_fr_<vlg|bru|wal>_<YYYYMMDD>.pdf
```

The date is the day the card applies from. The page links Bolt's own products (`bolt`, `online`,
`fix`) under Flanders only and the Plenty ones under each region, the Brussels and Walloon ones only
in the page's own `__NEXT_DATA__` table, which `_CARD_URL_RE` (`bolt.py`) reads like the anchors.
On 18 December 2026 every regional copy had the ETag of the Flanders one, and each still prints all
three regions. The card read is the newest one in force today, Brussels time, for the slug and
segment: the region's own where the listing links one, else the Flanders one (`card_in_force`,
`providers/_bolt_days.py`; `_in_force`, `bolt.py`). A card linked before its first day does not
bill yet, and a pro card never borrows the res one. From January 2027 the Flanders one is for
Flanders alone and the region's own is read beside it (see
[The cards on sheets](#the-cards-on-sheets-january-2027)). The CDN held only the December cards on
18 December 2026 and answered any other with a 403, which `is_transient_fetch_error` reads as
transient.

Bolt also sells four "Dynamique" products since December 2026 (`dynamic`, `dynamic_online`,
`plenty_dynamic`, `plenty_dynamic_online`). On 18 December 2026 each was the very file of the
variable card it is named after, same ETag in every region and both segments, sold on the
quarter-hour settlement every variable contract already asks about. `discover` counts each as that
card's slug (`_SAME_CARD`, `bolt.py`), and no contract was added for them.

Up to 17 December 2026 the listing linked the old file host, where every card up to December 2026
is still filed (January's fixed cards answered 404 there on 31 December):

```
fix cards:  https://files.boltenergie.be/pricelists/fix/<slug>_res_el_fr_<YYYYMM>.pdf
var cards:  https://files.boltenergie.be/pricelists/var/<slug>_res_el_fr_<version>.pdf
```

A listing that links that host and no card on the CDN is still read as it was then (`_FILED_URL_RE`
and `_filed_suffix`, `bolt.py`); an old link beside CDN ones is not read, since that host keeps
superseded cards. The card archive replays every row it read up to 17 December 2026 on the listing
it read then, and the 144 live rows of September to December 2026 would otherwise no longer replay.
A row that does not replay is not settled in place either. Past fixed months and days are read on
that host (`_document_url`); whether Bolt files the months after December 2026 there is not known
yet.

There, fixed cards roll monthly via a `YYYYMM` suffix, and a card Bolt reissues within its month is
filed under the month with a number after it: March 2026's first cards are for the 1st to the 13th
and say so in their title (`01/03/2026-13/03/2026 - résidentiel`), and `<YYYYMM>_2` is the card for
the 14th to the 31st (15,61 c€/kWh on Bolt Fixe where the first card prints 12,98; 14,93 against
12,45 on the professional cards). The old listing is read for the highest reissue of the month it
links (`fixed_suffix`, `providers/_bolt_days.py`); on the CDN a reissue is simply the card filed
under its own first day. A past month
is the card in force on its last day (`card_on_last_day`, `providers/_bolt_days.py`): a card naming days that end before the
month does is passed over for its `_2` reissue, which is what the fetch read as the month ended.
The card archive's March 2026 row is the reissue as well (since 9 December 2026), so a contract signed
that month for a later start is billed 15,61 c€/kWh with the archive on or off, and one signed from the
1st to the 13th needs the box below.

A household that ticks 'The "Tariff card month" field holds the day I signed' has its signing card read by that
day instead, and one that does not by the day its supply began, where that is in the signing month
(`fetch_on_day`, `bolt.py`; `card_on_day`, `providers/_bolt_days.py`). Only a month whose
card Bolt reissued has an answer: its `_2` card is read first, a 404 or 410 meaning the month has one card
and answering None, an answer the store keeps. Any other failure raises (a web page served in a card's
place, a card that does not read, the card found failing to parse or naming another month), so the
day is asked again on the failure marker (`_read_filed`). The card whose title names days that hold the day signed is the one billed,
through the same parse, Dutch edition and month check as `fetch_for_month` (`_fixed_month_card`).
A card that names its days prints no month header, so it is labelled with them in ISO form
(`2026-03-14 to 2026-03-31`), which no reader of a label's month takes for one: the `signing_card`
attribute then tells March's two cards apart.
March 2026 is the only such month on file: 12,98 up to the 13th, 15,61 from the 14th, the archive on
or off. The day's card is not settled in place as a month's row is, since the contract takes only
its rates and its feed-in coefficients off it. Variable cards are not read by the day: Bolt put up
two June 2026 versions, `_11` on 4 June and `_12` on 22 June, and `_12` prints only the Walloon
and Brussels columns of its tax table, which the reader, built for three, does not parse.
On the old host variable cards carried a version number that Bolt
bumped in place on no fixed schedule, leaving every superseded file served, so a pinned version
kept returning 200 and parsing cleanly while billing an old formula. `_card_url` (`bolt.py`)
therefore reads the card off the listing on every fetch rather than trusting a constant, and
compares an old listing's versions as numbers. A pinned `_11` billed June's formula for ten weeks
after `_13` shipped on 2026-08-01.
When the listing cannot be read the fetch fails in the fetch helper's words, so a timeout or a
5xx stays transient and the coordinator keeps the card it holds; a listing that advertises
other cards and not this one fails as a card missing, and one that advertises none as a page
no longer read (`no_card_listed`). Up to 0.34.8 both fell back to a fixed version,
`_13`, which on 1 October 2026 was September's card: still served, still parsing, and billing
last quarter's 14,18 c/kWh where October's card prints 19,05.

The card is resolved **per (slug, segment)**, not once for the whole family. The slugs and both
segments happened to move together, but nothing enforces that, and a global maximum would build a
URL that does not exist for any slug whose card lagged - trading a stale card for a missing one on
that product. The `_fr_` token means the French-language card; up to December 2026 all three
regions live inside that one French document.

## Contracts

Bolt declares six residential-electricity contracts and a professional edition of each, twelve
in all (`bolt.py`). All are region-unrestricted (default `regions` = all three). Two are
fixed and four are variable. The fixed cards bill injection per quarter-hour off Belpex; a variable
card does on its dynamic settlement and, on its variable one, credits the SPP-weighted figures it
prints per meter register (see the injection block below).

### One card, two settlements

Each variable card is sold on either settlement, and says so in the same paragraph on all four:

> Dans le cadre d'une facturation dynamique, la consommation ou l'injection enregistree est
> multipliee, pour chaque quart d'heure, par la valeur Belpex correspondante pour ce meme quart
> d'heure. En optant pour une facturation variable, nous redistribuerons la consommation ponderee
> RLP (publication par Synergrid). Pour l'injection, nous redistribuerons l'injection ponderee SPP.

One printed formula, two ways of settling it, and nothing on the card says which one a given
account is on. So the variable contracts carry `quarter_hourly_option` and the config flow asks;
`resolve_settlement_grid` then builds the dynamic leg out of the coefficients the parser put on
the variable one.

This used to be modelled as a second contract id per card (`bolt_dynamic` and friends). It is not
any more, and the difference matters for more than tidiness: the settlement changes the contract
KIND, and everything the flow decides before it has ever fetched a card reads the kind. Unticked
the product is `variable`, so the meter step offers the full list and no ENTSO-E key is demanded;
ticked it is `dynamic`, so the meter narrows to SMR3 and the key becomes mandatory. That is why
`effective_kind` is a function of the entry rather than a field on the contract, and why the
settlement step runs directly after the contract step and before the signing-rate one.

Only the `bolt` slug ever had a dynamic sibling, which left a Plenty, Online or Plenty Online
household settling dynamically with nothing in the picker that matched their contract, and no
usable stand-in: the four cards carry different coefficients and different standing charges.
Plenty Online is billed on the base card's `1,168 + 16,90` at 0,99 EUR/month against 8,99 (its
French card prints another formula, see below), about 96 EUR/yr apart, all of it the standing
charge.

`_migrate_bolt_dynamic_contract` (`__init__.py`) moves an entry stored under one of the eight
retired ids onto its variable card with the box ticked, and moves the unique id and the title with
it. The bill does not change: same coefficients, same standing charge, same feed-in formula, same
card. The unique id stays put in the one case where the target is already taken, which is a
household that deliberately ran both readings as two entries. The title moves only when it is the
one the wizard made for the retired contract; a title the user typed is kept.

### Plenty Online's formula

The French residential Plenty Online card prints the Online card's monthly prices, `19,05
20,09 18,15 18,15` in October 2026, beside `Belpex * 1,145 + 16,45` and the Impact bands
`13,37 / 14,45 / 17,77`: the professional cards' formula and bands, digit for digit. The
prices back-solve to another index than that formula's (139,40 EUR/MWh on the base cards,
142,59 on Plenty Online), so the card contradicts itself. Its Dutch edition settles which half
is right: it prints the same prices beside the Online card's `Belpex * 1,168 + 16,90` and
Impact bands `14,47 / 20,77 / 24,19`, as the Online card does in both languages. The French
card's formula row is the professional one carried over.

So `bolt_plenty_online` carries `index_slug = "online"`: `fetch` also reads the Online card,
and while Plenty Online prints the Online card's monthly prices, `_with_index_card_formula`
(`_bolt_cards.py`) bills it on that card's formula and Impact bands. The prices, the 0,99
EUR/month standing charge, the feed-in and the levies stay Plenty Online's own. A card that
stops printing the Online card's prices keeps everything it prints. Up to 0.34.6 the prices
were instead re-derived at Plenty Online's French formula, 18,66 c/kWh mono where the card
prints 19,05, and a quarter-hourly entry was billed that formula: both about 0,39 c/kWh, 13,58
EUR a year at 3500 kWh, too low. `parse_snapshot` refuses to price the contract without the
Online card's text rather than fall back to the professional formula, and the live check hands
it the card it already fetched. It also refuses a pair whose `<Month> <Year>` headers differ:
each card's version comes off its own listing read, and Bolt can list a new version between the
two, which would pair October's card with September's, whose prices differ, and leave the professional formula in place, and Bolt's probe key would keep that snapshot until
either card next changes. The refusal's message
opens with `OUT_OF_STEP` (`_pdf.py`), which `is_transient_fetch_error` counts as transient: the
next fetch pairs the cards again, so it is held to the softer "could not reach the supplier"
card rather than the layout-change one. A card whose header cannot be read at all is refused with
a plain `ExtractorError` naming that card: it is a layout change, and reporting it as a pair out of
step would show the softer card for as long as the layout lasted.

### Plenty offers

The Plenty cards print a new-signing offer under a `Réduction` heading, read by
`_extract_promotion` (`_bolt_cards.py`) into the snapshot's welcome-credit fields. It
has taken two shapes:

- **Until September 2026, a lump and a feed-in bonus for the first year:** *"Lorsque vous
  concluez un nouveau contrat Plenty Fixe en Flandre au cours du mois de septembre 2026 (...),
  vous bénéficiez d'une réduction de €300 (TVA incluse), ainsi que d'une indemnité d'injection
  supplémentaire de 1,0 c€/kWh (hors TVA), valable durant votre première année de contrat."*
  The lump goes to `welcome_credit_eur`, the bonus to `welcome_credit_injection_eur_per_kwh`.
  The bonus is capped at 12 MWh of export a year, which binds only an installation far
  above a household's; the cap is not modelled.
- **From October 2026, a cut in the energy price:** *"Si vous souscrivez à un nouveau contrat
  Plenty Fixe en Flandre au cours du mois d'octobre 2026, vous bénéficiez d'une réduction de
  9,0 c€/kWh (TVA comprise), ainsi que d'une compensation d'injection supplémentaire de 1,0
  c€/kWh (hors TVA) pendant toute la durée du contrat."* The cut goes to
  `welcome_credit_eur_per_kwh`, measured on the first year's volume like Mega's ristourne.
  At 3500 kWh it is worth 315 EUR, more than the card's whole margin over Belpex.

The January 2027 Plenty Online card words the same offer on its two sheets, *"une réduction de 8,0
c€/kWh (TVA comprise)"* on the first and *"une réduction sur l'injection de 1,0 c€/kWh (hors TVA)"* on
the second, and each is read off its own (`sheet_promotion`, `_bolt_sheets.py`).

The first names Bolt's existing customers (*"tant pour les clients Bolt existants que pour les
nouveaux clients"*) and the second asks for a new contract alone, so a household supplied since
before that typed the card it moved to is credited from that card's month
(`Contract.renewal_credit_from`).

Both are paid at the yearly settlement (*"octroyée via la facture de régularisation après une
année de consommation ininterrompue"*, later *"lors de la facture de décompte annuelle"*), so
`welcome_credit_kind` is `anniversary`. The October wording runs *"pendant toute la durée du
contrat"*, and the same card fixes the contract's conditions at one year in Flanders and
Wallonia, so it is carried as the first year's, the way the lump before it was. A renewal is a
new year on whatever card is current then.

**Region.** The Plenty Fixe offer has said *"en Flandre"* since June 2026 (the Dutch cards say
*"in Vlaanderen"*), and a snapshot for another region carries no offer. Bolt republished the
October cards during 1 October to add those words: the first render of the day had none.

**Basis.** Each figure is read on the basis its card states and brought onto the card's own:
TVAC on a residential card, excluding VAT on a professional one, which `apply_vat` then
grosses for a business that pays VAT. On a professional card the basis comes from the Dutch
edition of the same card (`_dutch_edition` in `bolt.py`, the French URL with `_el_nl_`), because
the French sentence is the residential one carried over: the October 2026 French professional
Plenty Fixe card states its 10,0 c€/kWh *"TVA comprise"* on a card priced HTVA throughout, where
the Dutch edition says *"10,0 c€/kWh (excl. btw) korting"*, so the cut is 10,0 c€/kWh before VAT.
The two editions agree in August (*"470 € (TVA incluse)"*, *"€ 470 (incl. btw) korting"*), and that
lump stays 388,43 EUR before VAT. The Dutch figure is read from the start of its digits
(`_PROMO_DUTCH_RE`). The Dutch label counts only for the figure the French card
prints; a Dutch card that is not there, or names no such figure, leaves the French words as
printed, and a timeout fails the fetch so the tick retries. The feed-in bonus is *"hors TVA"*
everywhere and is carried as printed. The archive replays a row captured before the Dutch card
was read on its French reading (`_respelled` in `scripts/archive_cards.py`).

**Signing month.** The offer is for contracts signed in the month the sentence names, held in
`welcome_credit_signing_month`. The variable cards are addressed by version, so a Plenty Online
contract signed in a month no archive holds is billed on today's card as a stand-in, and
without that month `signing_month_snapshot` (`cohort.py`) would hand it today's campaign.
It withholds a credit whose month is not the contract's card month, and a compare candidate is
held to the household's own signing month the same way in the year-to-date column, and to the
month it is quoted in for the coming year (`_candidate_welcome_credit`, `compare_quote.py`).

The column beside the block is interleaved into the sentence by `pdfplumber`, even between a
figure and its unit (*"réduction de du lundi au vendredi, de 9 h à 17 h. €300"*). Each part is
therefore searched for on its own past the anchor, and a figure only counts with its currency at
most two line breaks on.

### The professional editions

Bolt publishes each product twice at the same path, with `_res_` or `_pro_` in the filename, so the
pro lane is just `_ContractDef.segment` feeding `_in_force` and `_document_url`. Three things differ on the card:

- **It prices excluding VAT at 21%**, so the snapshot carries `vat_rate=0.21`. The distribution
  block is still headed `TTC`, but its numbers match the other suppliers' ex-VAT tables to the
  cent, so the label is stale rather than the values - do not trust that heading.
- **Injection is taxed** (`vat_applies=True`), against the residential exemption, and credited
  as printed like every professional card's (`apply_vat`).
- **No residential card states its VAT rate either.** The variable cards' settlement formula and
  Impact bands are grossed by the residential rate (`_RESIDENTIAL_VAT`), recorded on the snapshot
  as `TaxOverlay.assumed_vat_rate`; a fixed card grosses nothing and records none.
- **The `N% TVA` phrase is gone.** `_consumption_formula` (`_bolt_cards.py`) reads it to scale the Belpex formula,
  and `vat_multiplier` falls back to 6% when it is missing, which would have scaled an already
  ex-VAT formula and then let `vat_rate` scale it again. The professional branch asserts `HTVA`
  and scales by 1.0 instead.

Up to October 2026 Bolt printed only the first excise tranche (`1,4210` c€/kWh, the 0-20.000 kWh
band) rather than the whole schedule Engie and Mega publish, so a professional Bolt snapshot of
those months carries no `federal_excise_bands` and a site above 20 MWh/year is billed the first
band's rate. Nothing can be done about that from the card alone, and inventing the other bands
would put EUR values in source. From November 2026 the professional footnote prints its own
schedule (see below), so those cards carry four bands.

A residential card prints its schedule in the excise footnote, "Tarif réduit en fonction de la
consommation annuelle : 0 - 3 000 kWh : 5,0329 c€/kWh, 3 001 - 20 000 kWh : 5,0329 c€/kWh, 20 001 -
50 000 kWh : 4,8188 c€/kWh" until July 2026, and `_extract_excise_bands` (`_bolt_overlays.py`) reads
it into `federal_excise_bands` through the shared `excise_tier_bands` (`_parse.py`). The layout reader
wraps "3 001" at its thousands space with a line of the next column between, which the shared reader
puts back together. Up to October 2026 the professional cards print the same household footnote
beside their own 1,4210, which is not its first tier, so they keep one rate. From November 2026
they print the professional schedule instead, "0-20.000 kWh: 1.11 c€/Kwh, 20.000-50.000 kWh:
0.9c€/Kwh, 50.000-1.000.000 kWh: 0.83 c€/Kwh, 1.000.000-25.000.000 kWh: 0.76 c€/Kwh", whose
first tier is the table's 1,110, so they carry those four bands.

The same limitation applies to **Brussels**, and it is worth stating so nobody "fixes" it by
hardcoding. Sibelga bills two separate regulated annual terms for a residential connection:
*Activités de mesure et de comptage* and *Puissance mise à disposition ≤13 kVA*. Engie sums both
(`engie.py`) and so does Mega (`_mega_overlays.py`, `mesure + fixed_term_le13`), which is why their
Brussels `data_management_per_year` is around 64,80 EUR/yr. **Bolt's card prints only six numbers
for the Sibelga row**, ending at the metering term, with no ≤13 kVA column anywhere in the
document, so its Brussels `data_management_per_year` is that term alone and a Bolt Brussels entry
under-states the annual network fee against an Engie or Mega quote for the same connection.

There is nothing to read on the card, and `providers/base.py` is explicit that no supplier EUR value lives
in Python source: every number in a `SupplierSnapshot` comes from a live fetch. So the term is read
from the regulator that sets it. **Closed**: `brugel.py` fetches Brugel's published "Grille
tarifaire - Electricite" for the year, one small PDF stating "prix hors TVA", and reads the two
`Puissance mise a disposition` rows out of its "Sans mesure de pointe" block (47,24 and 94,48
EUR/year for 2026). When the year's final sheet is not served, the year's page of the
2025 to 2027 grid Brugel published with its tariff methodology is read instead
(`_indicative_term`, `_parse_grid`: 53,22 and 106,43 for 2027, whose final sheet gives 54,30 and 108,59), which Brugel calls indicative;
the figure is flagged (`power_term_is_indicative`), the `brussels_power_term_missing` card
says so under its `brussels_power_term_indicative` wording, and the final sheet, asked for
again on the six-hour failure schedule, replaces it once served. `resolve_brussels_power_term` adds them to a Sibelga overlay that is missing
them, on the card's own VAT basis, and `_resolve_snapshot` applies it, so every path prices the
same completed overlay.

Two signals have to agree before a card is touched: it prints no band above 13 kVA, which every
card carrying the full charge does print, and its fixed term is smaller than the power part alone,
so it cannot already contain it. Bolt completing its row therefore retires the workaround with no
edit here, and the peers are untouched today. The fetch never raises: until the sheet has been read
the card bills exactly what it billed before, which is the gap this closes rather than a new
failure mode.

Sibelga's own site answers 403 to this integration, which is why the regulator's publication is the
source and not the operator's.

| id | label | registered kind | folder / slug | `spot_indexed_injection` | `quarter_hourly_option` | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `bolt_fix` | Bolt Fixe (1 year) | fixed | `fix` / `fix` | yes | no | The only card with a real monthly archive |
| `bolt_plenty_fix` | Bolt Plenty Fixe (1 year) | fixed | `fix` / `plenty_fix` | yes | no | Fixed, month archive like `bolt_fix` |
| `bolt_variable` | Bolt Variable | variable | `var` / `bolt` | yes | yes | `Belpex * 1,168 + 16,90`, 8,99 EUR/month |
| `bolt_plenty` | Bolt Plenty Variable | variable | `var` / `plenty` | yes | yes | Same formula, 3,99 EUR/month |
| `bolt_online` | Bolt Online | variable | `var` / `online` | yes | yes | Same formula, 5,99 EUR/month |
| `bolt_plenty_online` | Bolt Plenty Online | variable | `var` / `plenty_online` | yes | yes | Same formula, 0,99 EUR/month; its French card prints the professional formula, so the formula and Impact bands are the Online card's (below) |

The `spot_indexed_injection` column is the registry flag verbatim, and it reads the way it does
because the flag answers "does this product's feed-in need spots its ENERGY leg never fetches".
Every fixed and variable Bolt card sets it: they print the quarter-hourly Belpex injection formula
beside the illustrative figure and settle on it, while a fixed card's energy leg is a printed rate
that asks for no spot at all. On the variable cards it is redundant beside `month_indexed_energy`,
which they also set (see [Quarterly index](#quarterly-index)). The column used to read `no` down
the whole non-dynamic half, which is the exact inverse of `bolt.py`.

`test_bolt_is_registered` (`tests/test_bolt.py`) pins the count at exactly twelve, so adding or
removing a product must update that test. `test_every_variable_card_offers_the_settlement_choice`
pins which cards carry the box, `test_the_settlement_answer_moves_the_contract_kind` pins that the
answer reaches `effective_kind`, and `test_each_card_keeps_its_own_coefficients_and_standing_charge`
pins that the four slugs resolve to four different documents, which is how the mis-price above
would come back.

The variable branch of `_extract_energy` reads both halves of the card. The printed `Prix mensuel`
becomes `VariableRates.current`: the formula at the last closed quarter's index, which is what an
entry without an ENTSO-E key bills until the quarter closes (see [Quarterly index](#quarterly-index)); `_consumption_formula` reads the `Belpex * <factor> <sign> <base>` row beside it into
`formula_factor` / `formula_base`, converted to the EUR/kWh basis applied against the EUR/kWh spot
(factor stays a ratio, base is EUR/MWh -> EUR/kWh, both VAT-baked since `vat_rate=0`).
`resolve_settlement_grid` turns that pair into a `DynamicRates(quarter_hourly=True)` for an entry
that ticked the box. The professional branch asserts `HTVA` and scales by 1.0 instead, because the
pro card drops the `N% TVA` phrase the multiplier reads.

`_extract_injection` does not branch on the settlement at all: the card applies the injection
formula per quarter-hour whichever way consumption is settled, so both readings share one leg, with
the printed indicative kept beside it and never credited: an entry with no day-ahead source
gets no credit and the `feed_in_uncredited` notice. Bolt has no `tou` /
`tou_impact` product; `_extract_energy` still raises on any other kind.

## Fetch strategy

### `fetch` (current snapshot)

`fetch(session, contract_id, region)` (`bolt.py`) validates the contract id, calls the shared
`_fetch_pdf_text` to get `(url, text)` of the region's card, then hands off to `parse_snapshot`.
`live_check.py` reads the listing once, resolves each (contract, region) with `_in_force`, and
downloads each distinct card once: up to December 2026 Bolt's own products share one card across the
three regions and the Plenty ones read a card per region, as every product does since. The Online
card Plenty Online is priced on is the one `fetch` pairs with it (`beside_card`), so December's is
read beside December's while January's is the one listed.

Two decisions live in this path:

- **60 s PDF timeout** (`bolt.py`). The shared default is 30 s, but Bolt's CDN occasionally
  needs well over that to deliver one card. Issue #13 records all six fetches timing out for
  around 25 minutes on 2026-05-09 while the URLs themselves were healthy. The 60 s budget lets a
  2-3x CDN slowdown still yield a snapshot instead of an `UpdateFailed`.
- **No card stands in for one that does not read.** The address is the one the listing links, so
  a failure is Bolt's or the network's, and the coordinator keeps the card it holds. A listing
  that cannot be read fails the fetch in the fetch helper's words, a fixed card's too. The Flemish
  card read where Bolt files none for the region (`flemish_card_instead`, `_bolt_days.py`) only says
  so, and is refused.

  The card another is priced on is the one exception (`beside_card`, `_bolt_days.py`): Plenty
  Online is read beside the Online card of its own day. The Online card moves to January 2027 on
  its own, and the December Plenty Online card paired with it would be refused as out of step until
  Bolt puts up a January one. Where the listing links a later Online card than the Plenty Online one
  in force, the address is moved back to that day, `2026/online_res_el_fr_vlg_20261201.pdf`. A day
  before 2027 is always under `vlg`, whichever region the later card is linked for: Bolt linked its
  own products under Flanders alone up to then, one text for the three regions, so there is no
  `online_res_el_fr_wal_20261201.pdf` to ask for. From January 2027 a card is for one region, and
  the region of the later card is kept. The old host kept its superseded cards; whether the CDN will
  is not known yet, and a card gone from it answers 403, on which the coordinator keeps the card it
  holds.

  Up to December 2026 a fixed card was addressed by its month on the old host, and a card that
  answered 404 on the 1st was stood in for by the previous month's, with a `_LOGGER.warning` as the
  only trace. The path was narrow on purpose: a card that downloaded fine and carried no text layer
  (`CardNotReadableError`) and a fetch that failed transiently (a timeout, a 5xx, a 403) re-raised,
  since either served last month's prices with no Repairs card and no staleness signal. Live-check
  run 32223861276 is what the transient hole cost: a runner-wide network slowdown timed out three
  fixed contracts, each quietly fell back a month, and the card-period gate then reported nine
  stale-card failures against a supplier that was publishing normally. The CDN answers a card it
  does not hold with a 403, so that path could no longer be taken at all, and it went.

"Today" is `dt_util.now()` (Brussels local) and not UTC (`bolt.py`), so the card turns over at the
instant Bolt's does.

### `probe` (freshness)

`probe` (`bolt.py`) resolves the card `fetch` reads in the entry's region off the listing
(`_card_url`), and keys on its address and its own `Last-Modified` through `head_freshness_key`
(`_pdf.py`). Plenty Online adds the Online card's of its own day, the one its formula is read off.
The address moves with a new card; the header moves when Bolt overwrites a card in place, which it
does: the October 2026 Online card was served from 30 September and replaced on 2 October at the
same version. The probe used to key on the listing's `ETag`, which saw no such swap until the listing
next changed. Where Bolt files no card for the region, Plenty Online's of January 2027 in Wallonia and
Brussels, the key is the Flemish card's (`_flemish_instead`), so the refusal is remembered and the cards
are not downloaded again at each tick. The key is `None` for an unknown contract id, when the listing
cannot be read or links no such card, and when a card's HEAD fails or carries no header: the
coordinator's time-based TTL takes over.

### `discover` (live-check coverage)

`discover` (`bolt.py`) GETs the listing HTML and returns the slugs it links for residential
electricity, matching `_CARD_URL_RE` (`bolt.py`) and filtering to the `res` segment, a Dynamique
product counted as the card it is (`_SAME_CARD`). That pattern is shared with the card resolver,
and keeping it usable by both is why the region and day groups are loose and the match is
case-insensitive: pinning them for the resolver's benefit would silently narrow discovery, and a
slug this pattern cannot see is a new product the catalog diff reports as silence. The file name is
checked to end at `.pdf` before it is split, so a long name with no `.pdf` is read once. `live_check.py`
diffs that against the registry's `{c.slug for c in _CONTRACTS}` set, so a new Bolt product or a
renamed slug surfaces as a coverage gap. On fetch failure it returns an empty set rather than
raising.

### `fetch_for_month` (archive / YTD backfill)

`fetch_for_month(session, contract_id, region, year_month)` (`bolt.py`) supports the
time-correct yearly-cost flow. It gates on the `fix` FOLDER (`bolt.py`) and returns `None` for
everything else. That folder is archived monthly under the `YYYYMM` suffix going back to 2024-01,
and every card in it addresses its current card the same way, so all four clear the gate:
`bolt_fix`, `bolt_plenty_fix` and their professional twins. Variable cards are keyed by version
(`bolt_res_el_fr_13.pdf`) rather than by month, so past months cannot be addressed there at all;
those return `None` and the YTD path falls back to the current snapshot as a proxy (`bolt.py`).
A variable month the card archive holds is settled in place instead (see
[Settlement](#settlement)). A month it does not hold, every one before September 2026, is
credited its own quarter's feed-in figures off a fixed card, which prints the variable cards'
SPP-weighted table (see [Stand-in months](#stand-in-months)).

The gate used to require the slug to be `fix` as well, which locked the two `plenty_fix` contracts
out of an archive that does exist (verified against the CDN: `plenty_fix_res_el_fr_202601.pdf` and
`plenty_fix_pro_el_fr_202601.pdf` both serve). A one-year fixed contract signed in January was
therefore priced all year at the current card.

Because a `fix` card carries no parseable `valid_until`, `fetch_for_month` cannot trust the URL
alone: the CDN could serve a current card under a historical URL and silently bill a past month at
today's rates. So after parsing it runs `archive_validity_check` (`bolt.py`,
`_validity.py`) with `month_names=_FR_MONTH_NAMES`. Since `valid_until` is `None` for Bolt, that
check falls through to `text_mentions_month`, which requires the printed `<Month> <Year>` header (or
`MM/YYYY` / `YYYY-MM`) to reference the requested month inside an anchored window; a mismatch
returns `None` and the caller uses the proxy. `test_fetch_for_month_rejects_mismatched_month`
(`tests/test_bolt.py`) pins this: the April fixture is accepted for April 2026 and rejected for
January 2026.

> [!IMPORTANT]
> **The archive spans two card layouts.** Bolt redesigned its cards between March
> and April 2026, and the pre-redesign PDFs are still served, so any year-to-date
> walk crossing Q1 (and every Q1 signing cohort) reaches for them. They differ in
> two places:
>
> | | pre-April 2026 | April 2026 onward |
> | --- | --- | --- |
> | energy rates | `Coût de l'énergie Simple` + one labelled line per meter type | `Prix mensuel` row |
> | tax columns | three values **inline** on the label line | on the lines below it |
> | connection fee | markers as `(*)(***)` | bare digits (`6 7`) |
> | Brussels DSO | `SIBELGA` | `Sibelga` |
> | feed-in | `Injection (c€/kWh)` row under `Tarif d'injection (HTVA)` | `Prix mensuel` under the `Injection` header |
>
> `_extract_legacy_energy` (`_bolt_cards.py`) reads the older shape, keyed on which
> anchor the card actually carries rather than on a date, so it neither guesses at
> the boundary nor needs revisiting the next time Bolt redesigns. A label's value
> is the first `c` of the line below it, or else the last `c€` value on its own line
> (`_LEGACY_VALUE_RE`), and a line holding the label twice is read once, since the
> second can only find what the first did. The tax reader
> takes either column shape. Before this, `parse_snapshot` raised on those months,
> `fetch_for_month` swallowed the error, and January through March silently billed
> at the CURRENT card's rate: 16,71 c€/kWh against January's actual 13,27.
>
> One trap in the tax row: the current layout prints a bare footnote digit between
> the label and the values (`... (c€/kWh) 5` then `5,0329`). Matching the first
> number after the label captures that `5` and bills the excise at 5 c€/kWh.
> Requiring a decimal separator tells a value from a marker but is the wrong
> discriminator twice over — a levy printed as a whole number is rejected, and
> `_extract_taxes` raises on a miss, so every Bolt contract in all three regions
> stops refreshing (Belgium zeroed the federal levy in August 2026, so that is not
> hypothetical); and an unbounded skip runs past a row whose own values are missing
> and captures the next row's silently. `_three_col_row` bounds the row instead —
> read forward from the label until a line opens a new one, take the **last** three
> numbers — so a leading marker falls off the front, whole numbers are fine, and a
> genuinely empty row yields fewer than three and raises. `tests/fixtures/bolt_fix_jan_legacy.pdf` is the real January 2026 card
> and pins the old shape.
>
> **Teaching the energy block to parse is not enough on its own.** Every overlay
> reader has to take both layouts too, and each miss was silent rather than loud.
> The Brussels one was the worst: matching only `Sibelga` returned an EMPTY dso
> map, `static_breakdown` raises `KeyError` on a missing DSO, and the year-to-date
> walk reads that as "no rate to apply" -- so a Brussels entry billed Q1 at zero,
> which is worse than the pre-fix behaviour of falling back to the current card.
> Wallonia's connection fee sat behind parenthesised footnote markers and came out
> at zero, and the feed-in indicative vanished entirely.
>
> The feed-in row carries its own trap. `Injection (c€/kWh) 5,87 6,69 3,78` sits on
> a page whose tax rows are headed `VL WAL BRU`, so it reads as a regional split --
> but its header is `(*) TVA non applicable. Simple Jour Nuit` a few lines up, and
> the `Belpex Q4 2025` row above it uses the same three columns. They are METER
> REGISTERS. Billing them as regions credited Wallonia the Jour rate and Brussels
> the Nuit one. Every region bills the **Simple** column, which is what the current
> card's `Prix mensuel` branch already does with its own `Compteur simple` /
> `Exclusif nuit` pair.

## Parsing

This section is the layout of the cards up to December 2026, which the archive replays. The cards
on sheets have [their own reader](#the-cards-on-sheets-january-2027).

`parse_snapshot(contract_id, text, region, source_url)` (`bolt.py`) is the pure parser exposed
for unit tests. First it normalizes U+2028 LINE SEPARATOR characters that Bolt sprinkles where a
newline is expected, replacing them with `\n` so one set of regexes covers every block
(`bolt.py`). Then it fans out to the field extractors and assembles a `SupplierSnapshot`.

### Field map

| Snapshot field | Extractor | Notes |
| --- | --- | --- |
| `energy` | `_extract_energy` (`_bolt_cards.py`), `sheet_energy` (`_bolt_sheets.py`) | `FixedRates` or `VariableRates` |
| `injection` | `_extract_injection`, `with_spp_registers`, `with_table_figures` (`_bolt_cards.py`) | printed figure PLUS the quarter-hourly `factor`/`base`, flagged `slot_indexed`, on every card; a variable card adds the SPP-weighted figures per register its variable settlement credits, flagged `spp_redistributed`, and a fixed card the same figures off its own table, which nothing credits to it |
| `publication_label` | `publication_month` (`_bolt_days.py`) | `<Month> <Year>` header, or the `Mois de souscription` of a card on sheets. The accent classes span the whole Latin-1 range rather than the accents French month names actually use: Bolt's August 2026 fixed card prints "Aôut 2026" (circumflex on the wrong vowel) and an exact class blanked the label on that typo. Besides the display label, it checks that a card and the index card it is priced on are the same month's and names the quarter its index table should be (`check_quarter_table`), so a blank label can refuse a card a misspelt one reads; a misspelling is kept verbatim and its accents folded where the month is needed. |
| `taxes.federal_excise`, `energy_contribution`, `region_connection_fee` | `_extract_taxes` (`_bolt_overlays.py`) | 3-column FL/WAL/BX rows, sliced by region |
| `taxes.energy_fund_eur_per_month` | `_extract_energy_fund` (`_bolt_overlays.py`) | Flanders only. The card prints both categories: a domiciled residential connection pays the `résidentiel` row, which is `-` (0); a **professional** contract pays the `non-résidentiel` row (10,07 EUR/month on the August 2026 card). The two rows need separate patterns, since the residential value sits after a U+2028 and the non-residential values are inline on the label line |
| `taxes.{flanders,wallonia,brussels}_renewables` | `_extract_renewables` (`_bolt_overlays.py`) | certificats verts + Flanders WKK; zeroed outside the active region |
| `dsos` | `_extract_flanders_dsos` / `_extract_wallonia_dsos` / `_extract_brussels_dsos` | picked by region |
| `valid_until` | `parse_valid_until` (`_validity.py`) | always `None` in practice; Bolt prints no parseable validity date |

The region argument slices the multi-region document: `parse_snapshot` zeroes the two non-active
regional renewables columns (`bolt.py`) and calls exactly one of the three DSO parsers. The
Flanders energy fund is only read when `region == flanders`.

### Energy block (`_extract_energy`)

Bolt's price model has two convention quirks the parser normalizes:

1. **Monthly platform fee, billed annually.** `_extract_yearly_fee` (`_bolt_cards.py`) matches
   `€ N[,NN] / mois` and multiplies by 12 to fit the integration's annual-fee convention. The
   platform fee is the entire Bolt monetisation, so a missing match raises rather than returning 0
   (a silent miss would undercount the bill by roughly 130 EUR/year, illustrative from the
   docstring). The decimal portion is optional so a future round fee like `€ 11 / mois` still
   parses. `test_fix_yearly_fee_is_monthly_x_12` (`tests/test_bolt.py`) asserts `10.99 * 12`
   (illustrative). The fixed cards charge a customer who leaves in the first year the whole of
   it (`minimum_fee`, [the pricing
   model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)): "les frais de plateforme
   mensuels pour l'année entière doivent être payés", of which the column beside it leaves
   only the last words in one piece. The variable ones are left free of charge. In January 2027 the
   household's fixed cards drop the clause for "calculée au prorata", and the professional ones ask
   for twelve months of a contract "résilié prématurément (= au cours de la première année suivant le
   début de la fourniture)".

2. **`Prix mensuel` is the price a fixed card bills, and a variable card's last closed quarter.**
   On a variable card it is the formula at the index of the quarter before (see
   [Quarterly index](#quarterly-index)). The line prints two adjacent
   numbers: mono, then the **exclusive-night** rate (group 2 is the dedicated night-circuit rate,
   NOT a day/peak rate) (`_bolt_cards.py`). Values are in c/kWh, so the parser divides by 100.

Bi-hourly (Jour / Nuit) rates come from a separate `Prix de l'électricité verte` block that prints
two `Jour Nuit` subheads: the first pair is for consumption, the second is for injection
(`_bolt_cards.py`). The bi-horaire consumption row is the LAST same-line adjacent-number pair between
the two subheads, so the parser takes the span between them (`_green_block`: the first subhead after
the first block heading and the first after that) and takes `pairs[-1]`. This is the
stable invariant because `pdfplumber` sometimes renders the annual-estimate column vertically above
the row (variable cards) and sometimes drops it entirely (fixed cards), so a fixed positional offset
would break. `test_variable_uses_current_monthly_not_annual_estimate` (`tests/test_bolt.py`)
verifies the parser skips the annual estimate (15,20 / 15,20 illustrative) and picks the current
monthly (14,56 / 12,09 illustrative).

The fallback logic when no bi-horaire pair is found is kind-dependent (`_bolt_cards.py`):

- `fixed`: mono == peak == offpeak, and the card sometimes omits the bi-horaire row entirely, so the
  single rate is the right value for all three. `test_fix_extracts_consumption_rates`
  (`tests/test_bolt.py`) confirms all four rates equal the single value (16,71 c/kWh
  illustrative).
- `variable`: a miss is a layout drift, not a mono contract; variable cards always publish distinct
  Jour / Nuit rates, so the parser raises rather than silently billing a bi-hourly user at the mono
  rate. `test_variable_missing_bihourly_rates_fails_loud` (`tests/test_bolt.py`) enforces this.

`exclusive_night` is populated for every card from `Prix mensuel` group 2; the pricing engine routes
an exclusive-night meter through it.

### Injection block (`_extract_injection`)

The fixed card bills injection PER QUARTER-HOUR off the Belpex index, and says so in the same
paragraph as the figure: *"Le tableau ci-dessus indique le prix de vente basé sur la valeur Belpex
la plus récente. Dans la facturation, l'injection par quart d'heure est multipliée par la valeur
Belpex pour ce quart d'heure."* It is blunter still: *"Contrairement au prix fixe de consommation
pour l'électricité, le prix pour l'injection est quant à lui variable selon l'indice Belpex."* A
variable card says it of its dynamic settlement only (see below).

So the `Prix mensuel 5,31 4,03` figure under the `Injection` header is an illustration at the latest
QUARTERLY index, not a rate. The archive shows it standing still while the market does not: 202604,
202605 and 202606 all print 5,31; 202607 and 202608 both print 3,40. Crediting it flat also cannot
express a negative credit at all, and 15% of Apr–Aug 2026 quarters are negative under the card's own
formula.

`_with_slot_formula` therefore parses the figure AND the `Belpex * 0,94 - 11,33` row beside it,
marking the leg `slot_indexed`. That flag is what stops the pricing engine preferring a printed
`current` on a card whose ENERGY is static — correct for a card publishing a realized monthly rate,
wrong for this one. The figure is kept as printed and never credited: an entry with no
day-ahead source gets no credit, and the `feed_in_uncredited` notice says so. This is
INJECTION SHAPE (c): per-slot formula on a static-energy card, the same shape a ticked settlement has
always had, and VAT-exempt on both. A card generation that prints no formula table keeps the figure
alone rather than losing the credit.

Two land mines are baked into the anchor (`_bolt_cards.py`):

- The consumption side also has a `Prix mensuel` line ABOVE the injection block, so the parser
  anchors on the first `Injection` header and reads the first `Prix mensuel` row after it
  (`_INJECTION_MONTHLY_RE`) rather than counting occurrences. A third consumption-side row therefore
  cannot shift the match.
- The July 2026 fix cards print a NEGATIVE second column (`Prix mensuel 3,40 -0,43`, the "Exclusif
  nuit" injection column). Only the first column is billed, but the second is a required anchor
  token, so the regex allows an optional minus on it (`-?[\d.,]+`).
  `test_injection_accepts_negative_second_column` (`tests/test_bolt.py`) locks this in.

`test_injection_carries_the_quarter_hourly_formula` checks both fix and variable
cards yield `current` = 5,31 c/kWh (illustrative) beside the printed Belpex
coefficients (`factor` 0,94, `base` -0,01133 EUR/kWh) and `slot_indexed` set.

**The variable settlement credits the SPP figures.** Every variable card since the first quarter of
2026 says, in both languages, *"Dans le cadre d'une facturation dynamique, la consommation ou
l'injection enregistrée est multipliée, pour chaque quart d'heure, par la valeur Belpex
correspondante pour ce même quart d'heure. En optant pour une facturation variable, nous
redistribuerons la consommation pondérée RLP (publication par Synergrid). Pour l'injection, nous
redistribuerons l'injection pondérée SPP (publication par Synergrid)."* ("Bij injectie zullen we de
injectie SPP-gewogen (publicatie door Synergrid) herverdelen.") Its index table prints the feed-in
side too, `Injectie simple 78,09 €/MWh`, `Injection jour 96,66`, `Injection nuit 31,37` on the
October 2026 cards, and the injection figures it prints are the formula at those indices, 6,21,
7,95 and 1,82 c/kWh. They are the third quarter's SPP-weighted Belpex means per register: weighting
it by Synergrid's SPP profile on the Flemish weekday 07:00-22:00 day gives 79,08, 97,68 and 32,29
by the hour, the card's figures plus the 1 EUR/MWh an hourly weighting sits above a quarter-hourly
one (`spot_stats._spp_month_mean`). Up to 0.39.1 the variable settlement credited the feed-in per
quarter-hour as well, which pays a household less than the card does, its export being heaviest at
midday when the price is lowest: 20,87 EUR from January to September 2026 on a modelled 3.246 kWh
exported (4.750 kWh produced, 3.500 used), 25,60 on a household using 6.000 kWh.

`with_spp_registers` (`_bolt_cards.py`) reads those rows (`quarter_injection_indices`) and puts the
figures on the leg, `current` for a single register and `peak` / `offpeak` for the day and night
ones, flagged `spp_redistributed`; the per-slot formula stays beside them for the dynamic
settlement, and the pair is not read while `bi_hourly` is off. `resolve_settlement_grid`
(`_settlement_grid.py`) turns the leg into those register rates, with no formula, for an entry on
the variable settlement, and leaves it per slot for one on the dynamic settlement. The formula goes
to `register_factor` and `register_base`, which nothing puts a spot on: a contract signed on an
earlier card is credited each figure on the formula it signed, at the index the month's own figure
stands at (`on_signed_registers`). Every variable card on file prints the same formula,
0,94 x Belpex - 1,133 c/kWh, so the two agree until Bolt changes it
(`test_a_signed_feed_in_formula_credits_every_register_and_band`,
`tests/test_month_registers.py`). The day and night
indices are means over the Flemish and Brussels registers' hours. Wallonia's night register also
runs 11:00-17:00 since 2026 and holds most of a household's export, so the card's night figure is
not its register's mean there (1,82 c/kWh against about 4,4 over those hours in the third quarter):
a Walloon card carries the single figure alone and a two-register meter is credited it, within 3%
of the mean over its own registers' hours. Its Tarif Impact block prints the figure per CWaPE band
as well, "Eco injection 4,41 58,97 Belpex * 0,94 - 11,33", Medium 9,17 and Pic 10,93 c/kWh in
October 2026 against the single 6,21, each the formula at its band's SPP-weighted quarter index:
a Walloon leg carries them (`impact_eco`, `impact_medium`, `impact_pic`), `resolve_settlement_grid`
keeps them for an entry on the Impact tariff alone, and that entry is credited the band the hour
falls in, a night circuit the single figure (`_impact_band_rates`, `injection.py`). Credited the
single figure in every band, an Impact household was paid 1,80 c/kWh too much in the ECO band that
holds most of its export and 2,96 and 4,72 too little at MEDIUM and PIC: on the third quarter's
figures, about 23 EUR a year too much on 3.000 kWh exported at an 80/15/5 split. A closed quarter's months settle the figures with the
energy on the next quarter's table (`settle_month`, `settled_spp_registers`, `_settle.py`), which
marks them `spp_settled`, and a replay puts back only figures so marked (`settled_as`). The mark
is the leg's own, since `index_realised` on it would stand in for every slot's spot on the
dynamic settlement, and `is_settled` asks for it: the September 2026 rows settled their energy on
the third quarter's table before the figures were read, a replay then put the second quarter's
back, and counted settled on the energy alone they credited 3,40 c/kWh where 6,21 settled, asked
again by neither the month cache nor the archive. A next card whose feed-in rows do not read
settles the energy and leaves the month `provisional`. Without a day-ahead source the running
quarter stands at the previous quarter's figures, as the card prints them
(`test_the_variable_settlement_credits_the_spp_figures_per_register`,
`test_a_walloon_meter_is_credited_the_single_spp_figure`, `tests/test_bolt.py`).

### Fixed price unit

A fixed card's `Prix mensuel` has no formula to be checked against, and the card states its unit
once, in the heading of the chart the price is shown in: `Prix de l'électricité verte (c€/kWh)`,
489 to 523 characters behind the row on every fixed card on file from April 2026 (639 on the
April card the tests keep), or 96 ahead of it on Plenty Fixe since August 2026. `_fixed_price_unit`
(`_bolt_formulas.py`) reads it through `stated_unit` (`_parse.py`), and a fixed card stating another
unit there, or none, is refused: a price restated in €/kWh would read a hundredth of itself. The
cards before April 2026 print the unit with each figure (`c€13,27/kWh`), which their reader requires.

### Formula units

The card states the unit of its formulas once, in the heading of the column they print in:
`Formule tarifaire (€/MWh, HTVA)` from April 2026 and `(€/MWh - HTVA)` on the cards before it (back
to January 2025, the first month on file), with `(€/MWh, HTVA)` again over the Tarif Impact block's
formula column, whose index column is headed `(€/MWh)`. Each row prints its index between the
heading and the formula (`Simple 139,36 €/MWh Belpex * 1,168 + 16,90`), so the readers look for the
heading itself, never the nearest unit: `_formula_in_mwh` for the consumption, feed-in and Impact
formulas and `_impact_rows` for the Impact indices (`_bolt_formulas.py`), each through
`stated_unit` (`_parse.py`) within a reach sized on every card on file. Those spellings are the
only ones accepted. A card stating another unit, or none, is read as one printing no formula or
index there, and what goes depends on which heading moved:

- **The table's heading.** The consumption and feed-in formulas both print under it, so the printed
  rates bill, the quarter-hourly settlement goes inert, and the feed-in leg keeps the figure the
  card prints, with no figures per register or band worked out from the formula. The Impact energy
  bands, priced on the block's own column, are still read.
- **The block's formula heading.** Only the Impact energy bands go. The feed-in bands are the leg's
  formula at the block's indices, and those indices are the settlement's, so both stay.
- **The block's index heading.** Every band goes: the energy bands, the feed-in bands, and the band
  indices a quarter's months settle at. The meter rows of the table still read.

The live check reports a lost consumption or feed-in formula, not a lost band.

OCTA+ restated its formulas in c€/kWh in November 2026, which keeps the factor and prints a base a
tenth the size. Restated that way, the November 2026 Bolt Variable card passed `check_quarter_table`
and every live-check bound, and its feed-in figures, worked out from the slipped formula, came out
1,02 c/kWh high, the single register's 7,23 against the 6,21 it prints. Each heading has a test that
restates it on a real card (`tests/test_bolt.py`).

### Tax block (`_extract_taxes`)

Taxes print as 3-column rows (Flandres / Wallonie / Bruxelles) after the U+2028 normalization
flattened them to newlines (`bolt.py`). Federal excise (`Droit d'accise spécial`) and energy
contribution (`Contribution sur l'énergie`) are mandatory federal levies on every Belgian card, so a
regex miss raises (`_bolt_overlays.py`); the apostrophe class `['’]` handles both straight and curly
quotes.

One exception, scoped to the contribution row alone: Belgium abolished that levy in August 2026 and
Bolt kept the row while replacing its rates with `-`, one per region, the excise beside it having
absorbed it. `_row_is_explicit_zero` (`_bolt_overlays.py`) recognises that shape and prices it as 0. A dash
is the card **saying** zero, which is a different fact from a row whose values could not be read, and
only the first may pass silently -- reading a missing row as zero is how a card that changed shape
bills several c€/kWh short behind a passing extractor. So a row that vanishes entirely still raises,
and a dashed **excise** still raises too, since that levy is never zero (issue #78). `_pick` (`_bolt_overlays.py`) indexes group 1/2/3 by region and treats `-` or empty as 0.

The connection-fee row (`Redevance de raccordement`) is Wallonia-only on real cards, so a miss is
permitted (returns 0). Its regex eats up to three integer footnote markers ahead of the FL/WAL/BX
values (`_bolt_overlays.py`); the `{0,4}` cap deliberately stops a future integer-only Flanders value from
being mistaken for a footnote and silently shifting the columns. A marker is a whole run of digits,
never part of one.

The professional cards of October to December 2025 (`fix_pro_el_fr_2025{10,11,12}.pdf`, read by
`bolt_pro_fix` and `bolt_pro_plenty_fix`) break two values in their text layer: the Flemish
contribution renders as `0,19 26` and the connection fee as `- 0,0 75 -`. Read as printed, the tail
became a column of its own, so Flanders paid a 0,26 EUR/kWh contribution, Wallonia no connection
fee and Brussels one of 0,75 EUR/kWh. `_join_split_decimals` (`_bolt_overlays.py`) puts a digit run
one space after a decimal back on it before either row is read. Neither row is trusted on that
alone: the excise and contribution columns must print one rate, compared at the coarsest precision
printed since Flanders prints `0,1926` beside `0,19261`, and the connection fee must be `-` in the
Flemish and Brussels columns. A row that fails either check raises.

`test_taxes_split_correctly_per_region` (`tests/test_bolt.py`) checks nationwide excise
(0.050329) and contribution (0.002042), Wallonia connection fee (0.00075), and per-region renewables
(all illustrative).

### Renewables block (`_extract_renewables`)

Three columns under `Certificats verts (c€/kWh)`, plus a Flanders-only `WKK` (cogeneration) row that
is ADDED to the Flanders certificats-verts value (`_bolt_overlays.py`). This split across two lines is the
second Bolt-specific convention (`_bolt_overlays.py`). The WKK regex skips an optional multi-digit footnote
ref before the value and requires a real whitespace separator so a greedy `\d*` cannot swallow the
leading digits of a multi-digit value (`_bolt_overlays.py`). Certificats verts is charged in every region,
so a miss raises; WKK is optional. `test_taxes_split_correctly_per_region` asserts Flanders
renewables = `(1.17 + 0.39)/100` (cert + WKK, illustrative), proving the footnote skip and the sum.

### DSO overlays

Bolt maps every DSO sub-area the integration knows, region by region. A structural quirk that spans
all three parsers: `pdfplumber` sometimes renders a row vertically (one number per line), so the
regexes use `\s+` (which matches newlines) between values to handle both layouts.
`test_wallonia_dso_handles_vertical_layout` (`tests/test_bolt.py`) exercises this.

**Flanders (`_extract_flanders_dsos`, `_bolt_overlays.py`).** Eight Fluvius sub-areas via `_FLANDERS_LABELS`
(`_bolt_overlays.py`). Note the label-to-key mapping is not one-to-one by name: `Fluvius Kempen` maps to
`DSO_FLUVIUS_IVEKA` and `Fluvius Midden-Vl` to `DSO_FLUVIUS_INTERGEM`. Each row has 8 numbers; the
extractor bills the digital (SMR3) block (columns 1-4 plus the prosumer column 8) and ignores the
trailing classic columns. A row of nine is not read, since each number after the one added would be
billed as the column beside its own; `fetch` refuses a card that lacks an area. Group 4 is the dedicated exclusive-night meter rate, lower than normal
digital distribution, so a night circuit is billed at it. `transport` is `0.0` (Flanders folds
transport into distribution). Flanders digital meters carry no prosumer tariff on the DSO side in
the general case, but Bolt still exposes a prosumer column, which is read into
`prosumer_eur_per_kva_year`. `test_flanders_dso_includes_transport_in_distribution`
(`tests/test_bolt.py`) checks Antwerpen: transport 0.0, distribution 0.0535, exclusive-night
0.0481 (< distribution), capacity 52.37 (all illustrative).

**A Flemish card defect, billed as printed.** Every professional card of 2025 the archive holds
(`bolt_pro_fix` from January, `bolt_pro_plenty_fix` from May, its first month) prints the
exclusive-night column of `Fluvius Limburg` and `Fluvius Midden-Vl` the wrong way round: Limburg 4,46
and Midden-Vl 5,31 c€/kWh excluding VAT, where Engie and Ecopower print 5,3147 for Limburg and
4,4581 for Intergem the same months, and Mega from October. Midden-Vl's night rate then sits above
its own normal rate (5,29), which no other row does. A night circuit is billed about 0,85 c€/kWh low
in Limburg and as much too high in Midden-Vlaanderen through 2025. Both rows are billed as printed,
like the Walloon figures below. The residential cards of 2025 and the professional cards from
January 2026 print the right columns.

**And a stale data-management fee.** The residential fixed cards of January to March 2026
(`bolt_fix`, `bolt_plenty_fix`) print the Fluvius data management at 18,56 €/year, the 2025 figure,
where the other suppliers' cards print 18,92 from January; the April card prints 18,92. Billed as
printed.

**Wallonia (`_extract_wallonia_dsos`, `_bolt_overlays.py`).** Five DSOs via `_WALLONIA_LABELS`
(`_bolt_overlays.py`). Ten numbers per row: mono, jour, nuit, excl_nuit, PIC, MEDIUM, ECO, transport,
terme_fixe (EUR/an), prosumer (EUR/kVA/an). PIC/MEDIUM/ECO populate the CWaPE Tarif Impact band
columns (`distribution_pic`, `distribution_medium`, `distribution_eco`); `terme_fixe` becomes `data_management_per_year`.

The cards up to December 2025 print seven, the same without the three bands, under the header
"Coûts de distribution (c€/kWh) Simple Jour Nuit Exclusif nuit | Coûts de transport (c€/kWh) | Tarif
gestion des données/Activités de mesure et de comptage/Terme fixe GRD (€/an) | Tarif prosumer
(€/kW/an)", and a card where no ten-column row reads is read that way
(`_extract_wallonia_2025_dsos`, `_bolt_overlays.py`). Each column is checked against the other
suppliers' cards of the month: ORES on Bolt's October 2025 card, `10,79 11,46 6,63 5,41 3,20 13,84
86,96`, is Cociter's and Eneco's row of that month figure for figure but for the transport, where
Cociter prints `3,1993` and Eneco `2,98`; the professional card prints the same figures before VAT
(`8,92` for AIEG's `9,46`). The seventh number has to end the row, so a 2026 row whose ten columns
did not read is never taken for its first seven. Up to 0.39.1 none of these rows read, and the
Walloon months of October to December 2025 were left out of the bill, network, taxes and energy
alike (`test_a_2025_walloon_card_reads_its_seven_column_table`, `tests/test_bolt.py`).

Two figures of the 2025 cards disagree with the rest of the fleet and are billed as printed
wherever a 2025 month is priced on its own card:

- **Transport.** Every Walloon row prints 3,20 c€/kWh all year (3,02 before VAT on the professional
  card). Eneco and Engie print 2,98 from March 2025 and OCTA+ from April, so a month from March on
  is billed 0,22 c€/kWh high. Cociter's cards, held from October 2025, print 3,1993 the same way.
- **REW night.** The residential fixed cards (`bolt_fix` from January, `bolt_plenty_fix` from May,
  its first month held) print REW's `Nuit` at the exclusive-night figure,
  `WAVRE 11,48 11,65 6,17 6,17 3,20 28,09 89,91`, where Eneco and Cociter print 7,21 and the
  professional card 6,80 before VAT: a bi-hourly REW meter's night kWh is billed 1,04 c€/kWh low.
  The 2026 cards print the right column.

The Wallonia parser carries the module's single largest land mine, the **RESA/REW label swap**
(`_bolt_overlays.py`). In Bolt's `pdfplumber` text extraction the rows labeled `TECTEO RESA` and `WAVRE`
carry each other's values, so `_WALLONIA_LABELS` deliberately maps `TECTEO RESA -> DSO_REW` and
`WAVRE -> DSO_RESA` to un-swap them. This was verified against the regulator's rates and every other
supplier's PDF. It is a quirk of the 2026 layout: on the seven-column cards of 2025 the
`TECTEO RESA` row is RESA's own (`10,62 11,99 ... 26,50 85,94`, as Cociter and Eneco print RESA that
month), so `_WALLONIA_2025_LABELS` reads each row under its own name. After parsing, a runtime sanity check enforces the invariant that RESA's
`distribution_single` stays strictly cheaper than REW's (a Walloon-tariff pattern that holds for
every card parsed). The check uses a process-wide `_RESA_REW_LOGGED` latch (`_bolt_overlays.py`) so it
rings HA's notification bell at most once per boot. Three outcomes (`_bolt_overlays.py`):

- Both rows missing: stay quiet (the table read nothing, or `fetch` refuses the card below).
- Only one row parsed: log at ERROR once (the surviving row may now carry the other DSO's values
  with nothing to compare against).
- Both parsed but the inequality flipped: log at ERROR once, meaning Bolt likely fixed the upstream
  layout and the compensating swap now inverts correct values, so it should be removed.

**A table short of an area.** Each region's reader leaves an area whose row does not read out of
the card. `fetch` refuses a live card short of one of its region's areas, the eight Fluvius ones,
the five Walloon ones or Sibelga (`require_every_area`, `network_areas`), so the card held
before keeps serving, and `fetch_for_month` answers None for the running month's card short of one
(`running_month_short_of_an_area`). A past month keeps its own card, and the month cache bills the
missing area on the nearest card of the same calendar year that prints it (`_with_nearest_area`,
`snapshot_areas.py`). Up to 0.39.1 a short live card was adopted as it stood and an entry on the
missing area failed every tick with no network figures. A table nothing could be read from stays
empty rather than raising (`test_a_live_card_short_of_an_area_is_refused`,
`test_a_past_fix_month_keeps_a_short_network_table`, `tests/test_bolt.py`).

The swap needs manual re-validation at least every 6 months (last done on the January 2027 cards,
whose two rows still hold the prices of 2026; next due on the first card that prints them anew,
`_bolt_overlays.py`). `test_resa_is_cheaper_than_rew_after_label_swap` (`tests/test_bolt.py`) guards
the invariant in CI.

**Walloon figures the card prints differently from every other card.** The network rates are set
per DSO by the CWaPE, so every card for one month carries the same row, and Bolt's does not in
four places. Each is billed as printed: `providers/base.py` forbids EUR values in Python
source, and filling a Bolt row from another supplier's card would import a figure Bolt's own card
contradicts. `_check_network_consensus` (`scripts/live_check.py`) reports each one, and each is
allowed on its exact figure in `_KNOWN_NETWORK_FIGURES` until 2027-01-01, so a Bolt card that
changes the figure is reported again. The cards from January 2027 on are not billed as printed
there: see *The network rows* under [The cards on sheets](#the-cards-on-sheets-january-2027).

- **Professional cards, Medium = Pic.** All six professional contracts print the Pic rate in the
  Medium column for ORES (15,18), RESA, REW and AIESH, every month held; AIEG is right. An entry on
  the Impact network mode is therefore billed Pic for every Medium hour: on ORES about 51 EUR/yr ex
  VAT at 3500 kWh on a flat load, 289 at 20 MWh. The residential card prints distinct columns.
  This is the network overlay, not the energy bands, which Bolt derives from each row's formula
  (see [Wallonia Tarif Impact](#wallonia-tarif-impact)). The January 2027 cards print ORES's own
  Medium (11,41) and still Pic for the three others.
- **Professional cards, ORES and AIEG rows.** The whole row is the older set (ORES 10,85 c/kWh
  ex VAT) where every other card has printed 11,30 since February: about 16 EUR/yr low at 3500 kWh.
  In January the archive splits four against four: Bolt, EnergyVision, Mega and OCTA+ printed the
  older set, while Cociter, Eneco, Engie and Luminus already printed the newer one. By February
  Bolt was the only one left on it.
- **Residential fixed cards, January to August.** `bolt_fix` and `bolt_plenty_fix` printed the
  older ORES and AIEG rows (ORES 11,50 including VAT against 11,98), the same January split, until
  the September card corrected them, so a past month re-priced off the archive bills that figure.
- **Residential cards, ORES Medium.** 10,38 including VAT where every other card prints 10,83.

**Brussels (`_extract_brussels_dsos`, `_bolt_overlays.py`).** One row, `Sibelga`, with six captured
numbers: mono, jour, nuit, excl_nuit, transport, terme_fixe (the prosumer trailing token is `-`).
The exclusive-night column (group 4) is wired into `distribution_exclusive_night` via the shared
`brussels_sibelga_overlay` builder (`_bolt_overlays.py`); earlier it was dropped, which made a Brussels
night meter fall back to off-peak, correct only while the two columns happened to be equal. The
Sibelga overlay also carries the Brussels Brugel OSP annual-fee table via `parse_brussels_osp`
(`_parse.py`); Bolt prints `Obligations de service publique` with a lowercase `s`, which the
case-insensitive helper handles. A missing Sibelga row returns an empty dict (permitted).
`test_brussels_extracts_sibelga` (`tests/test_bolt.py`) checks distribution 0.0996, off-peak
0.0753, exclusive-night 0.0753, transport 0.0227 (all illustrative).

## Quirks and historical bugs (the land mines)

- **Monthly fee, x12.** `€ N / mois` is multiplied by 12 for the annual convention; a miss raises,
  not returns 0 (`_bolt_cards.py`).
- **Split renewables.** Flanders renewables = `Certificats verts` + `WKK`, two separate lines
  (`_bolt_overlays.py`).
- **VAT-incl.** Prices are already VAT-incl, so `vat_rate=0.0` (`bolt.py`). An extractor that
  ever ships ex-VAT numbers must set the parsed rate explicitly.
- **No parseable `valid_until`.** Bolt cards print `Carte Tarifaire Bolt Fixe <Month> <Year>` but no
  machine-readable validity date, so `parse_valid_until` returns `None` and the archive cross-check
  falls back to a textual month match on `_FR_MONTH_NAMES` (`bolt.py`).
- **U+2028 line separators.** Normalized to `\n` at the top of `parse_snapshot` (`bolt.py`);
  every downstream regex depends on that.
- **5 MB PDFs, slow CDN.** 60 s timeout to survive a 2-3x slowdown (issue #13, `bolt.py`).
  The CDN-slowness signature is a detail ending in `: TimeoutError` plus a missing per-supplier
  metrics row: a transient aiohttp timeout, not a regression. (Before `error_text`
  (`_pdf.py`) the same failure printed nothing after the colon, so an empty tail in an old
  run log means the same thing.)
- **RESA/REW swap.** Compensating label inversion plus a self-disarming ERROR invariant; re-validate
  every 6 months (`_bolt_overlays.py`).
- **Negative injection second column.** July 2026 fix cards; the anchor token tolerates a minus
  (`_bolt_cards.py`).
- **Vertical `pdfplumber` rows.** Every DSO regex uses `\s+` to span one-number-per-line renders
  (`_bolt_overlays.py`).
- **Walloon network rows that disagree with the fleet.** Billed as printed up to December 2026 and
  watched by the live check; see the DSO overlays section. From January 2027 the regulator's sheet
  bills them.
- **Exclusive-night everywhere.** `Prix mensuel` group 2 and Fluvius group 4 and the Sibelga column
  are all dedicated night-circuit rates, not day/peak rates (`_bolt_cards.py`,
  `_bolt_overlays.py`).
- **A card costs its length.** A pattern tried from every place it could start read the rest of a
  long run again from each: digits before the Dutch offer's basis or the VAT rate, a legacy label
  with no value on its line, block headings with no second subhead, feed-in headings with no row,
  quarter headings with no `Simple` row after them, the energy fund's label over and over on one
  line, blank lines before the archive's `Non-résidentiel` row or between the green certificates'
  figures. A connection-fee footnote of one long digit run was cut between up to four footnotes in
  every way. Each is now read once, so a crafted card of 100,000 characters takes milliseconds where
  it took seconds to hours (`test_a_crafted_card_is_read_in_time_linear_in_its_length`,
  `test_a_crafted_connection_row_is_read_in_time_and_the_card_s_own_kept`).

## Test fixtures

Under `tests/fixtures/` (2,5 to 5 MB each, French-language, all three regions but the January 2027
ones, which are for one each):

| Fixture | Card variant | Exercised by |
| --- | --- | --- |
| `bolt_fix.pdf` | Bolt Fixe (fixed) April 2026 | most tests: yearly fee, consumption rates, injection, per-region taxes, Wallonia/Flanders/Brussels DSOs, RESA/REW swap, `fetch_for_month` accept/reject |
| `bolt_variable.pdf` | Bolt Variable April 2026 | injection parity with fix, current-vs-annual bi-horaire selection, loud failure on missing Jour/Nuit |
| `bolt_plenty_fix_sep.pdf` | Bolt Plenty Fixe September 2026 | the lump-and-bonus offer, its figure split from its currency by the other column |
| `bolt_plenty_fix_oct.pdf` | Bolt Plenty Fixe October 2026, as republished on 1 October | the per-kWh offer, its Flanders gate and its basis |
| `bolt_plenty_online_oct_reissue.pdf` | Bolt Plenty Online October 2026, as replaced on 2 October | the Online card's prices beside the professional formula |
| `bolt_online_oct_reissue.pdf` | Bolt Online October 2026, as replaced on 2 October | the card Plenty Online's formula and Impact bands are read off, the quarterly re-price |
| `bolt_online_oct.pdf` | Bolt Online October 2026, as first published | a card whose index table is the quarter before its prices', refused |
| `bolt_fix_2026-03.pdf` | Bolt Fixe March 2026, first card ("01/03/2026-13/03/2026") | the card of a day up to the 13th, 12,98 c€/kWh |
| `bolt_online_jan_2027.pdf` | Bolt Online January 2027, as served on 28 December 2026 | the layout on sheets, `tests/test_bolt_sheets.py` |
| `bolt_pro_online_jan_2027.pdf` | Bolt Online January 2027, professional | the same excluding VAT, its certificate rows and energy fund |
| `bolt_online_wallonia_2027-01.pdf` | Bolt Online January 2027, Wallonia | the Walloon sheets: the certificates printed and in the price, the connection fee, the network rows |
| `bolt_online_brussels_2027-01.pdf` | Bolt Online January 2027, Brussels | the Brussels sheets and their public service obligations |
| `bolt_fix_brussels_2027-01.pdf` | Bolt Fixe January 2027, Brussels | a price with no formula |
| `bolt_plenty_online_2027-01.pdf` | Bolt Plenty Online January 2027, Flanders | its own index beside the older Online card's, the offer on both sheets, the excise on its own row |
| `bolt_pro_fix_wallonia_2027-01.pdf` | Bolt Fixe January 2027, professional, Wallonia | the certificates beside the price, the first year's fee owed |
| `bolt_fix_2026-03_2.pdf` | Bolt Fixe March 2026, reissue ("14/03/2026 - 31/03/2026") | the card of a day from the 14th, 15,61 c€/kWh |

Fixtures are loaded via `fixture_text("bolt_fix.pdf", layout=True)` (`tests/test_bolt.py`), which
routes through the `pdfplumber` layout extractor so tests see the same text the live path parses.

## When the card changes, look here

Ordered by likelihood of breaking when Bolt re-renders or restructures a card:

1. **DSO row regexes** (`_extract_flanders_dsos` `_bolt_overlays.py`, `_extract_wallonia_dsos`
   `_bolt_overlays.py`, `_extract_brussels_dsos` `_bolt_overlays.py`). Column-count changes, a renamed sub-area
   label, or a new footnote marker breaks these first. A row that stops matching is silently dropped
   (Flanders/Brussels) or raises via the Wallonia invariant path.
2. **RESA/REW swap** (`_WALLONIA_LABELS` `_bolt_overlays.py`). If the ERROR invariant fires, Bolt probably
   fixed the upstream layout; remove the swap and re-point the labels straight.
3. **`_extract_energy` bi-horaire span** (`_bolt_cards.py`). The two-`Jour Nuit`-subhead anchor is
   fragile; if Bolt reorders the injection/consumption blocks or drops a subhead, the variable path
   raises loud.
4. **`_extract_yearly_fee`** (`_bolt_cards.py`). A phrasing change away from `€ N / mois` raises.
5. **`_extract_injection`** (`_bolt_cards.py`). A relabeled `Injection` header or a third
   consumption-side `Prix mensuel` row shifts the anchor; a new second-column sign convention needs
   the `-?` tolerance revisited.
6. **`_extract_taxes` / `_extract_renewables`** (`_bolt_overlays.py`). Federal levy and
   certificats-verts misses raise; the connection-fee footnote `{0,4}` cap may need widening if Bolt
   adds markers.
7. **URL construction** (`_in_force` and `_document_url`, `bolt.py`; `card_in_force`,
   `_bolt_days.py`). A new card resolves itself off the listing, and the live-check freshness gate
   fails the run if it ever stops doing so. What still needs a code change is a change in the
   filename *shape* -- a day that stops being eight digits, a new region code, a host or slug
   rename -- which `_CARD_URL_RE` (`bolt.py`) would stop matching, as the move to the CDN did on
   18 December 2026 (issue #210); `discover` (`bolt.py`) plus the live-check coverage diff flag
   that case.
8. **The titles of the sheets** (`_TITLE_RE` and `_REGION_RE`, `_bolt_sheets.py`). A card on sheets
   whose titles change is read as the older layout, which refuses it for want of its rows.


### Wallonia Tarif Impact

The Walloon variable cards print a `Tarif Impact (Wallonie)` block beside the
standard rates: one row per CWaPE band, each with its printed price, that band's
own quarterly index and the shared formula
(`Eco consommation 9,91 65,59 Belpex * 1,168 + 16,90`).

**The fixed cards print the block too, and it is not read.** `bolt_fix` and
`bolt_plenty_fix` carry the variable card's three rows digit for digit, with the formula
column replaced by `Fixe` (`Eco consommation 9,91 65,59 Fixe`, `Medium consommation 14,64
111,82 Fixe`, `Pic consommation 19,23 140,87 Fixe`), on the September and October 2026
cards alike. A banded fixed price would not quote a quarterly Belpex index beside each
band, so this is a template left over from the variable card rather than an offer, and a
Walloon Bolt Fixe entry on the Impact network mode is billed the one fixed price in every
band (`_extract_energy`, `_bolt_cards.py`, which says so where the fixed branch returns).

This is one product in two network configurations, not a second product, so the
bands live on `VariableRates.impact_*` and are selected by `dso_tariff_mode`
exactly as the DSO side already is. Before this the network leg moved with the
band while the supplier energy stayed on the mono or bi-hourly rate, so the two
halves billed on different schedules: at 3500 kWh that is about EUR 36/yr on a
flat load and EUR 75/yr on the shifted load a customer opts into Impact for.

**The bands are derived from each row's formula and index, never from the printed
column.** At the Q2 2026 indices Eco resolves to 9,912 against a printed 9,91 and
Pic to 19,232 against 19,23, but Medium resolves to 15,636 against a printed
14,64 — a one-digit supplier typo that reading the column would bake into every
Medium hour.

**The bands belong to the monthly settlement, so ticking the quarter-hour box drops
them.** `resolve_settlement_grid` produces `DynamicRates`, which carries no
`impact_*` fields, and it is right that it does: the CWaPE band schedule prices a
month-indexed rate by hour of day, while a quarter-hourly settlement already prices
each quarter at its own Belpex. Measured on the Plenty card in Wallonia at a
0,10 EUR/kWh spot, the energy leg goes from 0,09912 / 0,15636 / 0,19232 by band to a
flat 0,14172. That is not a change of behaviour — the retired `bolt_dynamic`
contract produced exactly the same leg, and a differential across 135 priced
combinations confirms the two are identical — but it is now reachable by ticking a
box rather than by picking a different product, so a Walloon household on the
incitative network tariff should know that its energy stops being banded when it
switches settlement. The network leg and the Walloon terme fixe still follow
`dso_tariff_mode`, which is the connection and does not move with the contract. The feed-in bands
go with them: the quarter-hourly settlement credits each quarter at its own Belpex.

**A re-priced card keeps the bands.** The bands come from one formula on three per-band indices,
and the Jour / Nuit rates from per-register ones, so the monthly leg a variable card is re-priced
through (`_cohort_energy_from_archived`, `cohort_legs.py`) carries each as the formula with the
spread the card prints between that index and the mono one (see [Quarterly index](#quarterly-index)).
Before that leg existed, a Walloon Impact entry with a contract start date was billed the mono
formula in every band (on the September 2026 card Eco hours 4,3 c/kWh high, Pic hours 5,1 low)
and a bi-hourly meter the same rate on both registers. A variable card whose Impact bands carry
no formula and that prints no quarterly index table is still left un-re-priced, and the entry
keeps the current card, as one without a start date does.

## The cards on sheets (January 2027)

Bolt's January 2027 cards are for one region each and laid out anew. The first two, Online for
Flanders, household and professional, were put up on 21 December 2026 and the 30 others on the
31st. `providers/_bolt_sheets.py` reads them; `card_sheets` knows them by the titles `Carte
tarifaire de consommation` and `Carte tarifaire d'injection` and takes the region off the head of
each sheet (`Wallonie Électricité Résidentiel`), and `None` from it is a card of the layout above,
which nothing here touches.

What the Walloon household card of Bolt Online prints, and where it goes:

| Printed | Field |
| --- | --- |
| `€ 7,99/ mois 28,01 c€/kWh`, headed `TTC` | `yearly_fixed_fee`, and with the certificates taken out the one price of every meter register and Impact band |
| `18,341 c€/kWh 1,189 × Belpex + 4,620 c€/kWh` | the formula, excluding VAT, in c€/kWh, grossed like the cards before, the certificates taken out of its base |
| `Certificats verts 3,03` | `wallonia_renewables`, with `renewables_signed` |
| excise `4,155`, `Redevance de raccordement 0,075` | `federal_excise`, `region_connection_fee` |
| feed-in `16,11 c€/kWh`, `18,341 c€/kWh 0,94 × Belpex - 1,133 c€/kWh` | `injection`, one figure for every register |

- **One price.** The card prints one price, one index and one formula, where the cards before print a
  rate and an index per register. Each register carries the formula as its own pair, so a contract
  signed on it bills the single index in all of them. The feed-in sheet still says that "le facteur
  du mesure dépend du type de compteur", and prints one factor. The registers are filled in rather
  than left empty because a contract signed on an earlier card bills each register on its own index
  of the month, and reads those indices back off the card of the month billed (`on_indices_of`,
  `month_registers.py`): off a card without them it stayed on its signing card's quarter.
  The comparison bills a candidate's rebuilt rates as they stand, so it puts them all on the single
  index first (`on_own_formulas`, `month_registers.py`), as an entry on the card is billed.
  A sheet that prints another figure where its price is, a day and a night price under it or beside
  it, or a second formula, is refused (`_require_one_price`, `_formula`): the single price would be
  billed in its place. The fine print is not searched, since the offers are worded there.
- **A fixed card** prints its price and no formula, and is refused if it prints one. Its feed-in
  sheet is Bolt Variable's or Plenty Variable's, as its title says.
- **The index beside the formula is the plain mean of the month before**, the "moyenne arithmétique
  des cotations Belpex du mois écoulé": the quarter-hours of December 2026 average 183,41 EUR/MWh,
  and the cards name 18,341 c€/kWh. The Flemish Online cards were not put up again and still name
  the 16,865 of 21 December, so they print 24,74 where the other cards on the same formula print
  26,58, and 7,02 for the feed-in where the others print 16,11. `check_sheet_price` refuses a card
  whose formula at its index is more than 0,01 c€/kWh from its price, as `check_quarter_table` does
  on the cards before. Plenty Online is held to the index of the card its formula is read off: its
  own, unless it prints the Online card's price and takes that one's formula.
- **The bill is as before**, on "la cotation Belpex réelle" weighted by the load profile over the
  period billed, the feed-in by the solar one, or per quarter-hour on the dynamic settlement. The
  leg stays `quarter_indexed`, so an entry with a day-ahead source bills each month on its own
  index (see [Quarterly index](#quarterly-index)) and one without bills the printed price.
- **The French excise of the Flemish household Online card is one row low.** Its cell is blank and
  4,155 stands against `Cotisation Fonds de l'énergie, non-résidentiel (€/mois)`; the Dutch edition
  and every other card print it against the excise. A household does not owe that contribution, so
  on a household card a figure there under a blank excise is the excise, and the fund is 0. It is
  taken for one only up to the highest rate of the excise footnote, 5,0329 c€/kWh in January
  (`_shifted_excise`): the fund's own 10,07 in its place is refused, a 0,00 as well, and so is any
  figure there on a card without the footnote. The professional cards print the rows straight,
  1,11 c€/kWh and in Flanders the fund's 10,07 EUR a month, and are refused when one does not read.
  The Flemish and Brussels ones carry the four bands of the professional excise; the Walloon ones
  print the household's footnote instead, so they keep the one rate. A row of two figures does not
  read, and a levy the region's table is not known to print is refused (`_LEVIES`).
- **The certificates are billed once** (`_green_cost`). The household card says "Le prix indiqué pour
  l'énergie fournie comprend le coût de l'énergie, les coûts des certificats verts et les coûts des
  certificats de cogénération". In Flanders it prints no figure for them, so they stay in the price
  (`renewables_in_energy`). In Wallonia and Brussels it prints one, 3,03 and 2,69 c€/kWh, which is
  taken out of the price and of the formula's base and put beside them: the two together are the
  printed price, a contract signed on the card keeps the figure (`renewables_signed`), and one signed
  on an earlier card, whose formula leaves the certificates out, pays it once. The professional card
  names only "les coûts d'équilibrage" for its base and prints the certificates beside its price in
  every region: 1,10 and 0,36 in Flanders, 2,33 in Wallonia, 2,68 in Brussels. The prices bear it
  out: the fixed household prices without VAT, less those figures, are 19,53 in all three regions,
  and the fixed professional price is 19,23 in all three. So the 3,03 and 2,69 are December's figures
  left standing, where the price holds 2,47 and 2,84 with VAT. They are read as printed, which moves
  the split between the two lines and not their sum. A card that neither says its price includes the
  certificates nor prints each row of its region is refused.
- **The offer** of Plenty Online, the one January card that prints one, is worded on both sheets: 8,0
  c€/kWh with VAT off the price on the first and 1,0 c€/kWh on the feed-in on the second
  (`sheet_promotion`).
- **The network rows** are the cards' before, ten figures in Wallonia, metering included. Flanders
  prints the tariffs of 2027. Wallonia prints them for ORES alone: the rows of AIEG, AIESH, RESA and
  REW, and Sibelga's in Brussels, still hold the prices of 2026. The card's own small print bills
  the tariffs the regulator approved (*"Les tarifs d'utilisation des réseaux mentionnés correspondent
  aux coûts approuvés par le régulateur compétent"*) and passes any change on in full, back in time
  too. So the Walloon and Brussels cards name the year before as their network table's
  (`network_year`, `_bolt_overlays.py`), the contracts carry `Contract.earlier_network_cards` for the
  two regions, and an entry there is billed its area off the CWaPE's grid or Brugel's sheet of the
  year (`past_last_card`, `snapshot_resolve.py`), the card's row standing until that is read. At
  3.500 kWh on a single meter the rows printed are 77 EUR a year low for RESA, 61 for AIESH, 44 for
  AIEG, 26 for REW and about 20 in Brussels. Every month from January 2027 on does so, since nothing
  on a card says its rows were brought up to date, and the professional card kept January 2026's
  ORES and AIEG rows all that year. A row printed right gives the same bill: ORES's agrees with
  the CWaPE's grid to the cent.
- **The professional card is `HTVA` throughout**, as before, and a card whose basis is not the
  contract's is refused.

**One card per region.** A card read for another region would bill the wrong certificates, or none,
and no connection fee, so `parse_snapshot` refuses it with the message of a card its supplier does
not publish (`no_card_listed`), an `OtherRegionCardError` (`providers/base.py`). On 31 December 2026
the listing still linked December's cards, most of them under Flanders alone, while January's were on
the CDN for every region. `card_in_force` therefore gives a region the address of its own card beside
the Flemish one linked, and does so too where the region's own link is a month behind it. A region's
own link of the same month stands beside a Flemish card reissued within it.

**Plenty Online has no Walloon or Brussels card** in January, where December's was one text for the
three regions. The CDN answers a file it does not hold with a 403, as it would a reader it turned
away, so the Flemish card of the same day is read in its place (`flemish_card_instead`): it says
whom it is for and is refused, and where it does not read either the failure stays transient. An
entry there keeps the December card it holds, on December's formula, and the "tariff card is not
available" repair comes up from the 6th of the month, as for any card missing at a month's start. An
entry set up then holds no card, and has no price until its region has one. The card archive files no
unreadable card under the two regions. Their January holds December's card where the daily walk saw
it in force that month, and nothing where January's card was already linked on the 1st. The live check
reports the four rows as known (`_KNOWN_CARD_DEFECTS`, `scripts/live_check.py`) until February's cards
are due.

**No table of the quarter's indices.** The cards on sheets print none, so nothing on them settles a
closed quarter, and the card archive works its indices out instead (see
[A quarter no card prints](#a-quarter-no-card-prints)).

## Quarterly index

The variable cards are not indexed monthly. They print one formula, `Belpex * 1,168 + 16,90` in
October 2026, beside a table headed `Belpex Q3 2026`: 139,36 EUR/MWh for a single meter, 147,78
day, 132,12 night and exclusive night, and 102,42 / 153,31 / 180,89 for the Eco / Medium / Pic
bands. The card defines the index as "la moyenne pondérée par le RLP des prix par quart d'heure
belges", calls the printed rates "le prix de vente basé sur la valeur Belpex la plus récente", and
bills on "l'indice applicable pendant la période pour laquelle vous êtes facturé", "le prix du
marché de l'électricité de ce mois-ci". So the printed `Prix mensuel` is last quarter's index, and
the bill is each delivery month's own: the household's invoices of July, August and September 2026
(issue #223) moved every month, by day from 0,13686 to 0,21714 EUR/kWh, and their feed-in figures
are the card's formula at each month's SPP-weighted register means to about 1 EUR/MWh.

Of the RLP blends, the Walloon DSOs' curve alone (`rlp_blend = "wallonia"`, the ORES columns,
`synergrid.py`) reproduces every one of the third quarter's six printed indices to 0,01 EUR/MWh
at quarter-hour resolution, in every region; Fluvius misses by up to 1,0 and the distinct-curve
mean by 2,6. The day register is Monday to Friday 07:00 to 22:00 with no public-holiday exception.
The engine's spot cache is hourly, which leaves 139,14 against the printed 139,36 for the third
quarter and 100,00 against 100,09 for the second, 0,03 and 0,01 c/kWh.

`_extract_energy` (`_bolt_cards.py`) marks a variable card that prints the table
`quarter_indexed` and `rlp_indexed` on that blend, and the registry flags the variable contracts
`month_indexed_energy`, so the flow offers the ENTSO-E key. The card leaves `month_indexed`
False: a version that predates `quarter_indexed` reads that flag alone and would re-price the
card on one month's mean with no per-register spread and the Impact bands in every
configuration, so it keeps billing the printed rates instead.

With a day-ahead source (an ENTSO-E key or the keyless setting), `_resolve_snapshot` rebuilds the
card on the month it bills (`resolve_month_registers`, `month_registers.py`, from the extractor's
`month_registers` capability): each register's index is the load-profile-weighted mean of the
month's hours in that register, on the schedule above and the CWaPE bands (`is_offpeak` in
Flanders, `dso_impact_band`), the exclusive night on the night register's as the card prints one
figure for both, and every rate is the card's formula at its index (`settled_registers`). Over the
third quarter of 2026 that gives back the card's table to 0,1 to 0,6 EUR/MWh from the hourly cache;
on the Walloon schedule the day and night would come to 164,39 and 120,16. The leg is flagged
`register_months` and `month_indexed`, no longer `quarter_indexed`, so `_quarter_leg`
(`cohort_legs.py`) builds the monthly leg on the month's own spreads and every reader takes the
month path: `_energy_month_spot` (`spot_stats.py`) resolves the mono on the month's mean for the
year-to-date walk, the backfill, the live price, the projections and the comparison page. The
rebuilt card records no `index_realised`, which drops the quarter a row was settled on: the
month's mono index is the day-ahead's mean, which the walks work out from the same hours and the
price history takes as such (`on_day_ahead`, `price_history.py`). A closed month is rebuilt only
where the cache holds it from its first day to its last, so a month cut short by the year's prune
keeps the quarter path rather than bill a part month's mean. The running month is rebuilt on its
days so far whenever the day-ahead grows (`register_stamp`, `_reresolve_snapshot`, on
`_spot_generation`). Each caller rebuilds a month on the hours and curves it bills it on, so a
register's spread rides on the very index it bills, and one taken on other hours or another curve
would move every register (`RegisterSource`, `registers_for`, which keeps a source for as long as
its inputs stand: the hours and their prices compared in full, so the tick and the walks over the
same hours share one, and the curves by identity). The tick: the cache with the curve it fetched (`_tick_spots`, the hours its
month mean merges in) and the entry's own curves, none while it holds none, as after a restart,
when its mean is the plain one and the card is not rebuilt (`month_register_source`); it resolves
the card again after its own fetch. Every year-to-date walk, the entry's own, an earlier contract
of a switch and each comparison row alike: its own day-ahead, the curve it takes the month's index
on and its solar curve (`walk_registers`, around `_compute_current_year_cost` by
`walking_registers`), the energy_rate action on the hours it fetches and each year's own curve
(`energy_rate.py`), and the backfill
the same (`walk_registers`, `resolving_on`). A quote: the page's month with the page's day-ahead,
on the installation's curves where the household holds none (`_quote_registers`), as the
comparison's month mean is taken. For a home that sells its export it takes both curves or
neither: the whole card stays at the quarter it prints where one of them gives the month no index
(`_day_ahead_for`, `compare_household.py`), unless the home is itself on such a card, which its
sensors keep on the month for its energy and the other Bolt cards then follow (`_quoted_whole`). A key typed on the page counts as the source. A Bolt
row's year column is handed the solar curve for its figures per register
(`_coordinator_spp_weights`). A month
no archive holds takes its own indices too (`_proxy_for_month`, `on_indices_of`), as does a signing
cohort's card (`_on_settled_quarter`). A register the running month has no hour of yet (the day
register over a month's first weekend) stands at the month's single index so far, and so does a
register whose hours the profile weighs at nothing, in a closed month too: the solar profile
weighs December's whole evening Pic band at 0, which credits no kWh there. Coverage is judged on
the hours held, not on their weights. A closed month with a register no hour falls in, a closed month too thinly cached and an entry without the load
profile keep the quarter path: the printed rates settled on
the next quarter's card, or with a day-ahead source the quarter's mean (`_quarter_index`,
`coordinator_spots.py`), for which the day-ahead history is fetched from the quarter's first day
(`quarter_start` on the tick, `index_window_start` on the backfill, `spot_stats.py`). The Impact
bands bill only on the Impact configuration and a night circuit keeps its own rate
(`energy_eur_per_kwh`, `pricing.py`).

On the quarter path the spreads are the last closed quarter's, the only ones the card prints.
They moved by 0,6 to 2,4 EUR/MWh between the second and third quarter of 2026, and far more from
month to month: July 2026's night register stood above its day one, September's well below.
Between the second and third quarter, priced on the October card, the second
quarter comes out 0,06 c/kWh high by day, 0,13 low at night, 0,32 low on Eco and 0,26 high on
Medium, against about 4,9 c/kWh on every register in the third quarter before, when the
second quarter's printed rates were billed. A month of a closed quarter settled on the next
quarter's card carries that quarter's own spreads (see [Settlement](#settlement)). Without a day-ahead
source the running quarter bills the printed rates. The quarter-hour settlement box is unaffected: it
bills the same formula per quarter-hour.

The table is checked against the price it stands beside. `check_quarter_table` (`_bolt_cards.py`)
puts the table's mono index through the card's formula and refuses the card (an `ExtractorError`,
so the card held before keeps billing) when the result is more than 0,01 c/kWh, one step of the
printed price's last digit, from `Prix mensuel`, and the table is not the quarter before the card's
month either (`_quarter_before`): every consistent card on file names that quarter (April and June
2026 name Q1, August and September Q2, October Q3), and the refused October edition named Q2. A change
of VAT parts price and table too, since a residential formula is grossed by the rate the parser
assumes while the price carries the rate the card was printed under, but it leaves the quarter
right, so such a card is read whether or not the new rate is known. A margin on the price would not
do: the first quarter's table on the second quarter's card parts them by only 0,72%, as the index
moved from 99,24 to 100,09 EUR/MWh. The Online card first published for October 2026
printed 19,05 c/kWh, the formula at the third quarter's index, beside the second quarter's table
(100,09 EUR/MWh mono), which prices it at 14,18; its Impact bands were that table's, about 5 c/kWh
below the rest of the card. Bolt replaced the file in place two days later with the third
quarter's table. Plenty Online is checked on the Online card's table, the one behind the formula
it is billed on, so it is refused with it. Every other variable card on file reproduces its price
to 0,005 c/kWh.

### Settlement

A closed quarter's months settle on the indices the next quarter's card prints
(`settle_month`, `bolt.py`, flagged with `settles_on_next_card`). Billed on its own card, a
keyless entry ran a quarter behind: September 2026 printed 14,18 c/kWh at the second quarter's
100,09 EUR/MWh, where the third quarter's 139,36 gives 19,05, 25% low on every September kWh.
`quarter_indices` (`_bolt_cards.py`) reads the next card's table, from its first quarter heading
and the first `Simple` row after it (`_quarter_mono_index`), one index per meter register
and CWaPE band, and `settled_registers` (`_settle.py`) rebuilds each rate on the month's own
formula at its own index, recording the mono one as `index_realised`. Every variable card on file
prints the same seven indices for a quarter, the professional and Plenty Online cards included.

An entry with a day-ahead source bills its months on their own indices instead (see
[Quarterly index](#quarterly-index)): the month's rebuild overrides the quarter a row was settled
on, `index_realised` included, and only a month it cannot be taken for keeps these rates, which
`_energy_month_spot` (`spot_stats.py`) then bills on `index_realised` over its own quarter mean.
A contract signed on an earlier card bills a month on its own formula at the indices the month is
billed on, for every register and band: `_on_settled_quarter` (`cohort_legs.py`) rebuilds the
signing card's rates on them before the leg is built, the month's own where the month was rebuilt
on them, its settled quarter's otherwise, where the signing card's spreads, a quarter or more
old, billed the third quarter of 2026 0,06 to 0,32 c/kWh off per register.

The January 2027 cards print no such table, so the fourth quarter of 2026 has nothing to settle on
while they are the only cards of that quarter. `settle_month` hands the month back as its own card
prints it, still `provisional`: an entry with no day-ahead source is billed October to December 2026
at the third quarter's 139,36 EUR/MWh, until the card archive holds the month settled
([A quarter no card prints](#a-quarter-no-card-prints)), and for good with the archive box off. The
indices other suppliers' cards state put October at
181,84 and November at 237,79 weighted by the load profile, 5,3 and 12,2 c€/kWh more on a single
meter. With the keyless day-ahead box or a key every month bills on its own index instead.

It is in place, as at TotalEnergies: the variable folder addresses no card by month, so the next
quarter's card is only ever the live one, fetched off the listing. Until the quarter has closed,
and while the live card's table names another quarter (the October 2026 Online edition that
printed the second quarter's), the month keeps its printed rates and is `provisional`, so it is
asked again. Home Assistant does not download the live card to learn that while the card it
already holds is dated before the quarter that follows, whichever month of the quarter is asked
(`next_card_not_out`, `snapshot_store.py`): a variable card is about 2,4 MB and 38 s of layout
read on a Raspberry Pi, and the cohort lookup reaches it inside setup. Once the live card is a
later quarter's, the card archive's row, settled by the daily run while the next quarter's card
was served, holds the month, and an unsettled one is handed back as it is. A replay after a
parser change puts each register's index back on the re-parsed card (`settled_as`, `_settle.py`).
The feed-in leg settles on the same table, on its SPP-weighted rows, for an entry on the variable
settlement; on the dynamic one it is credited per quarter-hour, and not at all
without day-ahead prices. A month is settled once both have: a next card whose feed-in rows do not read
settles the energy and keeps the month `provisional`. The Impact block's figures per band settle
with them, on a Walloon row stored before the bands were read too; where that block does not read
they are dropped, so an Impact entry is credited the quarter's single figure in every band rather
than the month held on the quarter before (`settled_spp_registers`, `_settle.py`), and a replay
drops the bands a settled row does not hold the same way.

#### A quarter no card prints

The daily archive run works the table out where the card that should print it does not
(`scripts/bolt_quarter.py`). It goes by the card: once the quarter has closed, the product's live
card names a month of the quarter that follows and heads no index table (`prints_no_indices`). Each index is the mean of the
day-ahead over the register's quarter-hours, on the clock of `month_registers.py`, weighted by the
Walloon load curve for the energy and the solar profile for the feed-in, and rounded to the 0,01
EUR/MWh Bolt prints. The day-ahead comes without a key, from energy-charts or SMARD, and the curves
from Synergrid's workbooks of the year, by quarter-hour.

All twelve figures of the third quarter of 2026 come out as the October card prints them, energy and
feed-in, the three registers and the three bands (`tests/test_bolt_quarter.py`). By the hour they
miss by up to 0,5 EUR/MWh, and 3,2 on the feed-in. The second quarter's come out too, but for one
price: on 24 June 2026 at 20:45 the day-ahead was 1.038,25 EUR/MWh, and the table comes out to the
digit with 1,03825 in its place, as if the point were a decimal one. At its real value the single
index is 0,15 EUR/MWh higher, the day's 0,33 and Pic's 0,56, so a quarter with a price of 1.000 or
more can come out up to 0,07 c€/kWh over the table Bolt would have printed.

The clock changes in the fourth quarter and in the first, and no table on quarter-hour prices covers one
yet: those of the fourth quarter of 2025 and the first of 2026 stand on hourly prices. Worked out on
those, the first quarter of 2026 comes out within 0,07 EUR/MWh, energy and feed-in, and the feed-in of
the fourth of 2025 0,8 to 0,9 EUR/MWh under the printed one. That one comes out to the digit with the
solar profile an hour late from the clock change on, a slip the first quarter of 2026 does not have, so
none is made here. The feed-in of October to December 2026 may then come out about 0,1 c€/kWh under what
Bolt works out itself.

The three months of the quarter are settled on them in place, as on a printed table, and each row
says `_worked_out` with the quarter's name (`Q4 2026`). No installation reads that key. A quarter
missing one quarter-hour of its day-ahead or of a curve is left as it is and tried the day after. A
card that prints the table while the quarter that follows runs goes over the figures worked out, and
the key goes with them. A card on sheets has one formula for every meter, so its own months settle at
the single index in every register.

### Stand-in months

The card archive holds the variable cards from September 2026, and the variable folder addresses
no card by month, so every month before stands in on the current card (`_snapshot_for_month`,
`snapshot_months.py`). Its energy re-prices on the delivery quarter with a key, as a held month's
does, but its feed-in figures per register are the current card's, the last closed quarter's:
up to 0.42.1 every month of the first half of 2026 was credited the third quarter's 6,21 / 7,95 /
1,82 c/kWh, where the first quarter's table gives 5,31 / 5,84 / 4,03 and the second's 3,40 / 4,95
/ -0,43: about 45 EUR too much for a modelled household exporting 3.246 kWh from January to
September.

A variable card keeps its title until Bolt retitles or replaces it: version 12, put up on 22 June
2026 titled June and never rewritten since, was current until version 13 on 1 August, so no card
was ever titled July. The archive files such a card, which has no end date, under each month
it is seen in force in as well as the month it names (`_seen_in_force`,
`scripts/archive_cards.py`), so from now on a month like those has a row of its own card.

A stand-in month an entry with a day-ahead source can average is billed on its own register
indices and credited its own feed-in figures (`_proxy_for_month`, `month_registers.py`): no fixed
card is read for it, by the walk, the warm-up or the backfill (`bills_own_month`). What follows is
for the others: an entry with no day-ahead source, and a month the day-ahead does not hold from its
first day to its last.

The fixed cards print the same SPP-weighted table for the quarter before theirs, the single row
of three indices before April 2026 (`quarter_injection_indices`), are archived by month, and carry
the figures their table stands for (`with_table_figures`, `_bolt_cards.py`), which the fixed card
itself is not credited. `stand_in_reference` (`bolt.py`) names the fixed card of the quarter after
a stand-in month, its latest closed month, since a quarter's first edition has printed the quarter
before's (the first October 2026 cards), and `stand_in_for_month` (`snapshot_feed_in.py`) rebuilds
the month's figures on its indices through the current card's formula (`settled_stand_in`,
`_settle.py`); a figure the table prints no index for, a band of the Impact tariff, is dropped,
so an entry on that tariff is credited the quarter's single figure. While the quarter after has no
closed month the current card's table is the quarter's own. The fixed cards before April 2025 print
no table, only the RLP-weighted Belpex of the latest month beside the feed-in (9,02 c/kWh on the
March 2025 card), which no quarter settled at: a card carrying its single figure alone is taken as
one that cannot be had, which is where the months of 2024 land. Where the fixed card cannot be had an entry with a day-ahead
source is credited the month per quarter-hour on the formula, as the dynamic settlement is,
nothing for an hour without a spot, and one without a source the current card's figures, as it is
billed the printed figures wherever a card prints them; the backfill of an entry whose stand-in
reads the card, one on the injection regime and the variable settlement whose month is not billed
on its own indices, waits for it as for a month's own (`reference_failed`), and no other entry
does. The fixed cards read are kept in the entry's own blob
(`reference_cards`, `reference_rows_to_store`), which keeps only its own contract's months, so a
restart does not read them again. The fixed cards' labels are not read: the April 2026 card as
Bolt serves it now names the second quarter over the first quarter's indices.

The fixed cards print no Impact feed-in rows before September 2026, so an entry on the Impact
tariff is credited the single figure in every band for the stand-in months of the first quarter
of 2026; the second quarter's bands come off the September 2026 fixed card (Eco 1,35, Medium
6,22, Pic 8,77 c/kWh).
The June 2026 variable card (`bolt_res_el_fr_12.pdf`) printed the first quarter's bands, Eco 4,61,
Medium 6,78 and Pic 8,97 c/kWh against the single 5,31, but the archive holds no variable card
before September 2026, and a past quarter's is not fetched off the variable folder, whose
addresses name a version Bolt bumps in place rather than a month. At an 80/15/5 split the single
figure credits 0,16 c/kWh too much, under a euro on the 563 kWh the modelled household exports in
the first quarter.
