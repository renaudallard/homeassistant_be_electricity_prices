# Provider: mega

This document covers the Mega Belgium extractor (`providers/mega.py`). Mega is a
multi-region residential supplier with the widest product line in the registry:
fixed, variable ("Flex"), dynamic, and a Wallonia-only Tarif Impact contract, all
published as monthly per-region PDF cards discovered through a public listing page.
Read this before you touch the code the day Mega rotates its card layout, renames a
product, or ships a new tariff. The test module `tests/test_mega.py` encodes the
expected parse output against real April 2026 fixtures and is the ground truth for
what each extractor function must produce.

Related reading:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the dataclasses (`SupplierSnapshot`, `EnergyRates`, `DsoOverlay`,
  `TaxOverlay`, `InjectionRates`), the registry, and the shared `_pdf` helpers.
- [../pricing-model.md](../pricing-model.md): how `compute_breakdown` turns a
  snapshot plus a DSO sub-area into the all-in price and the injection credit,
  including the prosumer forfait summation and the CWaPE Impact band routing.

## Overview

| Property | Value |
| --- | --- |
| Registry id | `mega` (`mega.py`) |
| Label | `Mega` (`mega.py`) |
| Regions served | Flanders, Wallonia, Brussels (union across contracts, `base.py`) |
| Publication | Monthly per-region PDF cards, one file per (product, region) |
| Discovery | Scrape the public listing page, regex the `data-product-element` anchor to its PDF URL |
| Probe | Listing GET + filename match (the URL month rotates monthly) |
| Archive | Month-addressable via URL rewriting of both month placeholders |

Mega publishes each monthly card under a predictable CDN filename
(`mega.py`):

```
https://my.mega.be/resources/tarif/Mega-FR-EL-B2C-<REGION>-<MMYYYY>-<SUFFIX>.pdf
```

`<REGION>` is one of `VL` / `WL` / `BX` (`_REGION_TO_CODE`, `mega.py`). The
`<MMYYYY>` segment rolls every month, and the product `<SUFFIX>` (for example
`Smart0104`, `Smart2204-Fixed`, `Cosy1306`) carries an internal launch-date code that
drifts whenever Mega launches a product variant. Because the suffix is unstable, the
extractor never constructs the URL from a hardcoded suffix. Instead it scrapes the
public listing page `https://www.mega.be/fr/energie/cartes-tarifaires` (`_LISTING_URL`,
`mega.py`), where every product card exposes an
`<a data-product-element="<Product Name>" ... href="<PDF URL>">` anchor, and reads
those links by product and region (`listed_cards`, `_mega_days.py`).

On 1 January 2027 the listing already named the new month and kept the days of December's
cards, `012027-Smart1112-Fixed`, which the CDN answers with a web page, while it held
`012027-Smart0101-Fixed`. So a link whose day is one of another month is read as the
month's first card (`_of_its_month`, `_mega_days.py`); no name read before had one.

The `source_url` recorded on the snapshot is the resolved PDF URL for the live
`fetch` (`mega.py`); the pure `parse_snapshot` defaults it to `_LISTING_URL`
when called without one (`mega.py`).

## Contracts

Eleven residential electricity products are registered, plus ten professional
editions (`_CONTRACTS`, `_mega_contracts.py`; the test pins
`len(contract_ids) == 21` at `test_mega.py`). Zen Fixed's residential edition
was off the listing at the start of August 2026 and back on it by the 16th
(its professional one never went away). Off-peak Fixed was
retired in July 2026 and **came back for the August 2026 card**, in all three
regions -- the catalog check flagged it the day it reappeared (issue #57) --
and its B2B edition, on file from February 2026, was added then. Mega Cap was
retired with the
September 2026 cards, residential and professional together (issue #81). The
listing dropped Off-peak Fixed and Off-peak Flex again on 30 October 2026, in
all three regions, with no product page selling either: both are withdrawn
from that day (`withdrawn`), so the picker still offers them, marked †, to a
household whose contract runs on one, and the catalog baseline leaves them
out, which reads their return as new. `last_card` keeps the October card's
name, which their archive is built off and `fetch` asks this month's card
under: the last card until October ends, then the CDN's stub, which the
coordinator takes for a withdrawn product's last card being its last. The
B2B Off-peak Fixed followed on 1 November (see
[The professional editions](#the-professional-editions)). On 1 November 2026
the listing also left out Zen Fixed and Dynamic, in every region, and had both
back the next day, while the fixed-price and dynamic tariff pages sold them and
the CDN served their November cards. Neither is withdrawn: each carries its
October name as `last_card`, and `fetch` asks for this month's card under it
whenever the listing links none. The live check's catalog row does not report them
gone, nor the SME pair, whose professional cards are built by name.

Off-peak Impact has been off the listing since 1 January 2027, and the CDN held no
January card for it on the 2nd, while two pages of Mega's site still sold it. It is not
withdrawn: `last_card` keeps its December name, so its past months are read and its next
card is found under that name. The catalog row goes on reporting it until the listing has
it back or Mega's pages drop it too.

The table lists the residential products; the professional editions are
described under [The professional editions](#the-professional-editions).

| id | label | TariffKind | Regions | Notes |
| --- | --- | --- | --- | --- |
| `mega_smart_fixed` | Mega Smart Fixed (2 years) | `fixed` | all three | flagship fixed product |
| `mega_smart_flex` | Mega Smart Flex (2 years) | `variable` | all three | monthly-indexed "Flex" |
| `mega_zen_fixed` | Mega Zen Fixed (3 years) | `fixed` | all three | off the listing at the start of August 2026 and on 1 November 2026; asked for by name then |
| `mega_online_fixed` | Mega Online Fixed | `fixed` | all three | |
| `mega_online_flex` | Mega Online Flex | `variable` | all three | |
| `mega_cosy_fixed` | Mega Cosy Fixed | `fixed` | all three | publishes on a non-1st day |
| `mega_cosy_flex` | Mega Cosy Flex | `variable` | all three | |
| `mega_offpeak_fixed` | Mega Off-peak Fixed | `fixed` | all three | retired July 2026, back for the August 2026 card, withdrawn 2026-10-30 |
| `mega_offpeak_flex` | Mega Off-peak Flex | `variable` | all three | withdrawn 2026-10-30 |
| `mega_offpeak_impact_var` | Mega Off-peak Impact | `tou_impact` | Wallonia only | CWaPE Tarif réseau IMPACT + SMR3 meter |
| `mega_dynamic` | Mega Dynamic | `dynamic` | all three | hourly-billed (see below); off the listing on 1 November 2026; asked for by name then |

Notes on the enumeration:

- Off-peak Impact is Wallonia-only (`regions=frozenset({REGION_WALLONIA})`,
  `_mega_contracts.py`) because it needs the CWaPE Tarif réseau IMPACT plus an SMR3 smart
  meter, both Wallonia-specific. The test `test_offpeak_impact_contract_is_wallonia_only`
  (`test_mega.py`) enforces this. Every other product keeps the default,
  `ALL_REGIONS` (`_mega_contracts.py`).
- Mega Cap ("prix variable plafonne") was discontinued with the September 2026
  cards. The listing dropped the product block in all three regions at once and
  the CDN answers the September filename of both the residential and the B2B
  edition with its HTML stub, while August's cards are still served; only the
  `data-filter-tarif="CAP"` button survives on the listing, with no product
  behind it. The B2B half is the one that had to go with it: `fetch` rolls a
  professional card back one month when the current one is missing, so the
  contract kept pricing off August's variable index instead of failing
  (`mega.py`). The `_energy_price_ceiling` parser and the `ceiling_*`
  fields stay: they key off the card's own "plafond" sentence, not off the
  product, so they cost nothing and work again the day a card prints one.
- Off-peak Fixed was discontinued in July 2026 and revived for the August 2026
  card. This is exactly what `discover()` exists for: the daily catalog diff
  flagged the returned `data-product-element` and the product went back into the
  registry. It parses on the existing fixed path with no parser change -- it is
  an ordinary bi-hourly fixed card (Wallonia August 2026: single 0,1932, peak
  0,2350, off-peak 0,1610, fee 74,20 EUR/yr).
- The Tarif Social variant is not a product here: the social tariff is the
  CREG's and the social tariff supplier prices it ([social.md](social.md)).
- `mega_dynamic` is hourly-billed. `DynamicRates.quarter_hourly` defaults to `False`
  (`_rates.py`) and Mega leaves it unset, so the coordinator aggregates the
  ENTSO-E 15-minute curve to clock hours for this contract, unlike Engie / Cociter /
  EBEM / Ecofix / OCTA+ / Ecopower which bill per quarter-hour.
- 8 of the 21 contracts set `spot_indexed_injection`, derived rather than listed:
  `mega.py` sets it for the variable and Impact kinds, whose credit indexes on a
  monthly mean the energy leg never fetches. The dynamic products leave it False
  because their energy formula already makes the key mandatory. This said "no
  contract sets it" for as long as the derivation had been there.

The catalog also carries `Prepaid Fixed` / `Prepaid Flex`, which are topup-card
products with a different billing model (no monthly invoice, no recorder-backed
consumption sensors), out of scope for the Energy-dashboard integration
(`_KNOWN_UNSUPPORTED_PRODUCTS`, `_mega_contracts.py`).

### The professional editions

Mega publishes a B2B card for ten of its products, to the same CDN. It links
only the SME pair from the public listing; for every other one the
`data-product-element` anchors carry `Mega-FR-EL-B2C-` hrefs alone. There is
nothing to scrape, so the pro lane builds the URL instead (`_pro_pdf_url`,
`mega.py`), the SME pair's included:

```
https://my.mega.be/resources/tarif/Mega-FR-EL-B2B-<REGION>-<MMYYYY>-<Family>01<MM>[-<Variant>].pdf
```

`01<MM>` is the day the card came out, the first of its month, so a
contract only needs its family token (`Smart`, `Cosy`, `Dynamic`, ...) and the
`-Fixed` variant suffix. Mega issues a professional card again on the days it issues
the residential one of the same product (every month of 2024 to 2026, Wallonia), so
`fetch` looks for the newest of the month (`_card_in_force`), as `fetch_for_month` does
below: read off the card of the 1st, the professional Smart Fixed of April 2026 stayed
at 16,86 c/kWh to the end of the month, sold at 15,65 from the 22nd. Of the days after
the 1st it asks only for those the listing's links show for this month, which are the
same (`days_listed`, `_mega_days.py`; `_pro_card_in_force`, `mega.py`): asked for on
every day so far, the 27 cards on sale would take a daily run some eight hundred requests
by the end of a month, to a site that has shut the GitHub runners out before. Where the
page does not load, or shows another month, every day is asked for.

Mega spells the variant suffix two ways and moves a product
between them: Off-peak has always been `-Fix`, and the October 2026 pro Zen Fixed
card came out as `-Fix` too while `-Fixed` answered the stub. So `_pro_pdf_urls`
(`mega.py`) yields the registry's spelling and then the other one, each in both editions
for the SME pair (below), then the same names without their day (`with_undated`,
`_mega_days.py`, below), and every pro path (`fetch`, `fetch_for_month`, the next-month
settlement) follows the first of them that is filed (`issued_cards`, `_mega_days.py`).
From February to September 2026 Zen Fixed had a card under each spelling, with different
ristournes; the listing linked the residential `-Fixed` on every copy of it from those
months, so that one is asked for first in them (`_ZEN_TWICE`), as it is for the
professional one, which nothing links. On 15 May only the `-Fix` one was issued again,
residential and professional, at the same price, and no copy shows what the listing
linked from then to the end of the month: a contract signed in those days is read on the
`-Fixed` card of the 1st, whose residential edition grants 74,2 EUR and 42,4 more by
direct debit after fourteen months, where the other grants 106 and 5,3 after twelve. A
month Mega has not published
resolves to the CDN's
HTML stub, which `fetch_pdf_text` rejects, so a wrong guess fails loud; `fetch`
then falls back to the previous month's last card, which covers the day or two of lag around
a month boundary. Only that case takes the fallback: a transient failure (a timeout,
a reset, a 5xx, an anti-bot 403) is raised like everywhere else, because falling
back on it served last month's index, overlays and taxes as this month's for the
24 h TTL a probe-less contract gets, with no error recorded. And only for the first
`_PRO_PUBLICATION_GRACE_DAYS` (5) days of the month: a card still missing after that
has moved rather than lagged, and rolling back served the September pro Zen Fixed
card for all of October. Past the grace the fetch raises, so the entry keeps the card
it holds and says why. The live check's publication row reads the same grace and the
same names, and counts an SME card published in either edition. Last month's card, once
read for the fallback, is kept for the rest of the grace (`_ROLLED_BACK`): a card already
expired when fetched is asked for again every hour to notice this month's, and each ask
downloaded last month's whole card again, which is superseded and cannot change.

Consequences of having no listing:

- **No probe.** The built URL only changes at a month boundary, so returning it
  as a freshness key would pin the snapshot for a whole month and swallow a
  mid-month re-publish. `probe` returns `None` for a pro contract and the
  24-hour TTL takes over. That includes the listed SME pair: `listed_cards`
  reads the `Mega-FR-EL-B2C-` links, and only a fetch reads the card the listing
  links for those two (`_pro_card_in_force`).
- **`discover()` cannot see them**, so a new professional product will not
  surface in the daily catalog diff -- with the SME pair the exception, since
  Mega does advertise those two. `_ContractDef.advertised` (`_mega_contracts.py`) is
  which side a contract is on, and the live check's catalog baseline counts
  advertised products only: an unlisted B2B edition must not vouch for a
  product name the listing shows (that is what hid Zen Fixed's return), and a
  listed one must, or it is reported as new every day.

The variable formula line names its index `Epex` and nothing more, but the
card says which one in a paragraph of its own: "Il est base sur la moyenne des
valeurs quart-horaires Day-Ahead EPEX SPOT Belgium, ponderee par le RLP (publie
par Synergrid), sur le mois de fourniture", against "ponderee par le SPP" on
the injection formula beside it. So the offtake leg carries `rlp_indexed` and
the credit keeps the SPP weighting. The Off-peak Impact card prints the same
paragraph, and its `ImpactRates` leg carries the flag and the blend too, through
the three-band `SpotMonthlyRates` it is re-priced on. `_rlp_indexed()` reads the clause from the
card rather than listing products, because the SME cards drop it and settle on
the plain arithmetic mean, as the Smart Flex and Cosy Flex cards up to March 2024 do;
reading every card as a plain mean billed 2,4 to 7,6 percent low, about 21 EUR a year
at 3500 kWh. The weighting is the `columns`
blend of the profile (`_RLP_BLEND`, `_mega_cards.py`), every DSO column alike:
it reproduces the rates Mega settled January to September 2026 to within
0,03 c/kWh in each month whose card kept the previous month's coefficients,
where the `distinct` default ran up to 0,25 c/kWh under. The variable cards of January
2027, the SME ones included, word it *"les volumes de consommation attribués au mois
concerné sont répartis entre les quarts d'heure selon le profil de référence applicable
(RLP0N ou SLP pour l'exclusif nuit)"*. They keep the old paragraph without its weighting
beside it, and their tables settle it: in December the SME card's stood at 162,4 EUR/MWh
where Smart Flex's stood at 168,6, and in January all stand at 141,25.

SME Fixed and SME Flex are "Carte tarifaire PME" cards, added for the
September 2026 month and flagged by the catalog check the day they appeared
(issue #82). They are the only pair with no residential edition at all, and
they parse on the existing professional path with no parser change: the
ordinary mono / jour / nuit / exclusif-nuit block, a 180 EUR/yr fee, the three
excise tranches, and an Epex SPP injection formula on the Flex card. Mega files
each in two editions at the same prices: `SME01<MM>-ND-Fixed` and `SME01<MM>-ND`
grant nothing, `SME01<MM>-Fixed` and `SME01<MM>` a new contract 180 EUR and
1,3 c/kWh off its first year, 1480 EUR at most, and 1 c/kWh more for its
feed-in, all excluding VAT. The listing linked the `-ND` pair in September and still on
5 October 2026, and the other on 9 October and since: on the `-ND` cards an SME contract
signed since had no discount. This month's card is the one the listing links, a later
card of the month included (`_pro_card_in_force`, `mega.py`; `linked_first`,
`_mega_days.py`). A closed month's is the `-ND` one up to September 2026
and the other from October (`_pro_pdf_urls`), so a contract signed in the first days of
October is given a discount the card listed then did not have. The live check fails if the
listing goes back to the other edition, since that rule then needs a second date
(`_check_mega_sme_edition`, `scripts/live_check.py`). Nothing is asked for from before
September (`first_card`, `_mega_contracts.py`), and a contract signed earlier is granted
no discount (`Contract.first_cards`, `_signed_as` in `signing_month.py`): there was no card of
the pair then, and the current one stands in for its prices alone. One that kept the date
its supply began and typed the card it moved to, one of the product's first year, is granted
that card's, counted from that card's month (`credited_from`, `signing_month.py`): from the
older date it came too early. The products sold before the first card read have no first
card there (`Contract.first_read` alone), so a card typed on one is a renewal's. The cards
used to ask for *"un nouveau contrat"*, and from September 2025 to July 2026 one product
after the other added *"exclue lors d'un renouvellement de contrat"*, which the professional
ones still say. Since October 2026 each residential one grants its discount *"à tout client
qui choisit le produit"*, and mega.be *"aux nouveaux clients et aux clients existants qui
choisissent le produit Smart Fixed"*: a card of October 2026 or later typed on a supply that
began before it is granted that card's discount, from its month
(`Contract.renewal_credit_from`). A contract renewed without the household choosing one is
granted it as well, since nothing tells the two apart.

Online Flex, Off-peak Flex and Off-peak Impact have no B2B card. Off-peak Fixed
has one on file from February 2026 (`Offpeak-Bi-Fix`, then
`Offpeak-Bi01<MM>-Fix`) and lost it
with the November 2026 cards, which every other professional edition got and it
did not, in any region: it is withdrawn from 1 November (`withdrawn`), its
October card the last, and the publication row leaves it out from then. Zen
Fixed kept its own through the month its residential edition was off the
listing -- which is why the catalog diff never flagged the return: `known` was
built from every contract's `product_name`, professional ones included, so the
B2B entry covered the listing name for a residential product that was gone.

Card differences, all handled in `parse_snapshot` on the contract's
`professional` flag:

| | residential | professional |
| --- | --- | --- |
| Header | `Client résidentiel - <Region>` | `Client professionnel - <Region>` |
| VAT basis | TVAC, `vat_rate=0.0` | HTVA, `vat_rate=0.21` |
| Federal excise | one `Accise spéciale` rate since August 2026 | three tranches (0-20.000 / 20.000-50.000 / 50.000-1.000.000 kWh) into `federal_excise_bands` |
| Energy contribution | folded into the excise, row gone | printed beside each tranche until October 2026; from November 2026 it is 0, folded into the excise, and each tranche prints the excise alone |
| Injection | not taxed | fixed and smart cards say *"les prix d'injection sont à majorer de la TVA"*; the DYNAMIC card says *"exemptés de TVA"* like its residential twin |

The region header check accepts either wording but still pins the region, since
a wrong-region card mis-prices silently.

`vat_applies` is read off the card's own sentence rather than off the edition
(`_injection_vat_applies`, `providers/_mega_cards.py`), because the two sentences
do not split the way the editions do: the professional dynamic card is exempt.
No credit is grossed by it (`apply_vat`): it records what the card states. A card
printing neither sentence falls back to the edition, which is what every card
did before.

## Fetch strategy

### Live fetch

`fetch(session, contract_id, region)` (`mega.py`):

1. Validate the contract id and resolve the region to its `VL` / `WL` / `BX` code.
2. GET the listing HTML (`_fetch_listing_html`, `mega.py`).
3. Resolve the current PDF URL with `_resolve_pdf_url` (`mega.py`). It reads the
   listing's links with `listed_cards` (`_mega_days.py`): in the tag of each
   `data-product-element="<Product Name>"`, the `href` matching
   `Mega-FR-EL-B2C-<REGION>-\d{6}-...\.pdf`, which leaves out the gas links
   (`Mega-FR-NG-...`). One pass gives every product and region, so telling a
   product off the listing from a page that no longer reads, or finding a card the
   listing links for a signing day, does not search the page again for each
   (`test_a_page_naming_products_it_links_no_card_of_is_read_once`). When that
   regional block is missing but the card is still published (Dynamic Wallonia, July
   2026, #42), the resolver rewrites a surviving sibling region's URL by swapping the
   `-B2C-<REGION>-` code (`_REGION_SEGMENT_RE`, `mega.py`). The test
   `test_listing_url_finder_picks_electricity_for_region` (`test_mega.py`) confirms
   a Smart Fixed / WL match ends `Smart2204-Fixed.pdf` and never contains `NG`;
   `test_resolver_falls_back_to_sibling_region_when_block_missing` (`test_mega.py`)
   covers the fallback. When no region links the product, one with a
   `last_card` is asked for this month's newest card under that name, its months
   moved (`issued_on`, `_mega_days.py`; `_card_in_force`, `mega.py`), on the days the
   listing shows for the others: a withdrawn product, Zen Fixed and
   Dynamic, which the listing left out in every region on 1 November 2026 while
   Mega sold both and published their cards, or Off-peak Impact since January 2027. A withdrawn product's last month
   has no next card of its own to state its index, so Off-peak Flex's October
   2026 settles on the one Smart Flex's November card states
   (`_SETTLES_WITHDRAWN`, `mega.py`): the November cards of all three Flex
   products state the same.
4. Download the PDF text (`fetch_pdf_text`, `_pdf.py`) and hand it to
   `parse_snapshot`, which asserts the card's own `Client résidentiel - <Region>`
   header matches the requested region (`_assert_card_region`, `_mega_feed_in.py`) so a
   wrong sibling guess fails loud rather than mis-pricing a region's overlays.

`fetch` raises `ExtractorError` on an unknown contract, an unknown region, or a
listing that has no entry for the (product, region) pair in any region when
the product has no `last_card` (`mega.py`).

### Probe

`probe(session, contract_id, region)` returns the resolved PDF URL for the pair
(`mega.py`), followed by its feed-in card's once a HEAD says the CDN holds that one: the
listing links it before it is there, and a card read without it is read again then. Mega's listing has neither `Last-Modified` nor `ETag`, so the
cheapest reliable freshness key is the listing GET plus filename match: the URL
contains the publication month (`MMYYYY`), so the probe value changes whenever Mega
rotates the card. The coordinator only re-runs `fetch` when this key changes. The
probe returns `None` (falling back to the TTL) for an unknown contract or region, a
professional contract, a product the listing does not link, or when the listing or that
HEAD fails.

### Historical fetch (archive)

`fetch_for_month(session, contract_id, region, year_month)` (`mega.py`) uses
the fact that Mega's CDN keeps every card it issued. A file name gives its month
twice, in the `-<MMYYYY>-` segment and in the `<MM>` half of the `<DD><MM>` before the
variant, and `<DD>` is the day the card came out. Every product has a card of the 1st
(checked for every month from January 2024 to December 2026, Wallonia), and a third of
the product months of 2026 got more after it: of the 48 later residential cards, 41
changed something, the first-year ristourne as a rule and the price on ten of them.
Cosy Fixed went from 14,62 to 17,13 c/kWh on 6 March 2026. The month's card is the
newest, the one in force on its last day, or today for the running month:

1. Name the card of the 1st (`_archive_pdf_urls`, `mega.py`): the name the listing links
   for the product, or the last one it linked, moved to that day (`issued_on`,
   `_mega_days.py`: `Smart2204-Fixed -> Smart0103-Fixed`). The rewrite cannot anchor on
   `.pdf`, because the day can sit before a `-Fixed` / `-Green` / `-Fix` variant. The
   month segment is the first in the file name, after its last slash and before the
   `.pdf` it ends in (`month_segment`), searched for inside those bounds rather than
   checked ahead from each candidate, which read the rest of a name made of such
   segments again from every one. The month the listing itself shows is refused,
   whatever day its card came out on, so the current card is never served as a past
   month's. After it goes the same name without the day (`with_undated`): Mega put the
   day in product by product, Smart Fixed's from May 2024, Online Fixed's from February
   2025, Cosy Flex's from March, Cosy Fixed's from June, Dynamic's from July and Online
   Flex's from September, and the February 2026 cards Zen Fixed and Off-peak Fixed were
   first sold on had none either (`022026-Zen-Fixed`). Not asked for by that name, they
   were missing, and a Zen Fixed contract signed that month at 15,48 c/kWh for three years
   was billed at the current card's price, 23,31 in December. January's `012026-Zen-Fixed`
   is a draft with every kWh and the fee at 0, which the reader refuses. Nothing is asked
   for from before a product's first card, where the CDN shows it (`first_card`,
   `_mega_contracts.py`): Online Fixed's of January 2025, Zen Fixed's, Off-peak Fixed's and
   Off-peak Flex's of February 2026, Off-peak Impact's of May 2026, and by region for
   Dynamic, which came to Brussels in August 2025 and to Wallonia in March 2026
   (`came_later`). The others are read from August 2023, Dynamic in Flanders among
   them. The CDN holds their cards back to April 2022, under names without a day, but up
   to June 2023 the variable ones print a new customer's price between the price and the
   feed-in's (`17 15.68 5.57`), which would be read as the feed-in's, and up to July 2023
   the table holds the prices of the month before: the month's own are in the table of
   the next card, which is not read for them, where September's says in its text what
   August settled at. A contract signed before
   its product's first card in its region (`Contract.first_cards`), or before the first
   card read (`Contract.first_read`), is granted no welcome credit, as on the SME pair
   (above).
2. HEAD that name, then the name on every later day of the month, eight at a time
   (`issued_cards`, `_mega_days.py`). A name with no card under it answers 200 with a web
   page, which `head_or_raise` reports as a missing card, and a HEAD that fails any other
   way raises, so a day that did not answer is not taken for a day without a card. A
   month with no card of the 1st is not searched: a month before the product existed
   costs two requests or a few more, not thirty. A name with no day in it
   (`Offpeak-Impact-Var`) is the month's one card.
3. Download the newest one (`_card_in_force`, `mega.py`), parse, then cross-check it
   against the requested month with `archive_validity_check` (`_validity.py`), passing
   `_FR_MONTH_NAMES` (`mega.py`). If validity or the month text does not match, return
   `None` so the YTD walk falls back to the proxy snapshot rather than mis-billing.

The day the listing shows is no guide to another month's. With it on `Cosy0804`, the
February card was asked for as `Cosy0802`, which does not exist, and the January and
April 2026 Cosy Flex rows stayed on the estimate, April billing 15,34 c/kWh where the May
card states 13,81. The settlement of a month reads the next month's card of the 1st and
looks for no later one: both state the same figures for the month before (checked on
January, April and September 2026).

`fetch_for_month` returns `None` when Mega has no card for the month, when the parse
fails, or when the card is another month's, so the walk falls back to the proxy
(`mega.py`). `test_a_past_month_is_the_newest_card_mega_issued_in_it` (`test_mega.py`)
pins the three Smart Fixed cards of April 2026.

A **professional** contract skips the listing: it links no B2B card but the SME pair, so
`fetch_for_month` builds the names with `_pro_pdf_urls` for the requested month
(`mega.py`) and asks for a card on each of its days, where `fetch` asks only for the days
the listing shows. Routing them through the
listing matched the residential card of the same `product_name` (`Smart Fixed` is
shared by `mega_smart_fixed` and `mega_pro_smart_fixed`) and billed a B2B contract
at residential rates on every archived month. Unlike `fetch`, the card archive has
**no previous-month retry**: a month Mega never published must return `None` so the
caller falls back to the current-card proxy rather than billing the neighbouring
month's card. `test_fetch_for_month_builds_the_b2b_url_for_a_professional_contract`
(`test_mega.py`) pins the `-B2B-` segment, the variant suffix and that no other
month is asked for.

### The card of a signing day

A household that ticks 'The "Tariff card month" field holds the day I signed' has its
signing card read by that day (`fetch_on_day`, `mega.py`): the newest card issued on it or
before, in its month. One that does not tick it has it read by the day its supply began,
where that is in the signing month: a card issued later cannot be the one it signed.
Smart Fixed of April 2026 signed from the 1st to the 21st is at
18,40 c/kWh and from the 22nd at 17,12, which is what the month's own card says. The names
come from the same lookup as a month's (`_archive_pdf_urls`), the month the listing still
shows included, since a day is only ever asked of a month that has closed. A month with one
card answers None, an answer the store keeps, and its card stands. Since January 2027 the
feed-in card counts as well (`feed_in_cards`, `_mega_feed_in.py`): where it came out again
without the other, the day gets the one sold then, and a day before the first came out gets
that first one.

So does a month Mega files no card for. That answer looks like a site serving a web page
for every name, so it is taken only where the CDN holds a card the listing links
(`holds_a_listed_card`), and a day from before the product's first card is answered None
with nothing asked. Any other failure raises, a card that does not parse or is
another month's included, and the day is asked again on the failure marker. The card is not
settled on the next one as a month's is: a contract takes its formulas and its ristourne
off the card it was signed on, and the index of each month billed. The cards of a month all
print its name, so this one is labelled with the days it was sold on instead
(`2026-04-08 to 2026-04-21`, `card_on_day`, `_mega_days.py`), as Bolt's are, and the
`signing_card` attribute says which it is. The "Publié le" on a card is no such day: it is
when the file was made, and `Cosy0112` of December 2026 said 30 November until Mega filed
it again under the same name on 10 December.

A product the listing has dropped is not found by day either, since its card's name comes
from there: the day is asked again until a release names its `last_card`, rather than
settled on the month's card for good. The automatic backfill waits for it twelve hours
(`_DAY_HOLD`, `signing_card.py`) and then writes its window on the month's card.

### Catalog discovery

`discover(session)` (`mega.py`) returns every `data-product-element` value on
the listing minus `_KNOWN_UNSUPPORTED_PRODUCTS`. It is best-effort catalog signal
for the daily live-check: diffing against `{c.product_name for c in _CONTRACTS}`
flags any new Mega product to add to the registry. Filtering out the prepaid
products keeps them from re-opening the same catalog issue every day (regression
2026-05-05, `test_discover_filters_known_unsupported_products`, `test_mega.py`).
On a listing fetch failure it returns an empty set rather than raising.

## Parsing

`parse_snapshot(contract_id, text, region, source_url, beside)` (`mega.py`; `beside` is the
text of the [feed-in card](#injection), where there is one) is the pure,
unit-tested parser. It first asserts the card is the requested region's edition
(`_assert_card_region`, `_mega_feed_in.py`), anchoring on the `Client résidentiel -
<Region>` header rather than a bare region name (every card names all three regions
in its cross-region Cotisation Verte table); this backstops the sibling-region URL
fallback so a wrong guess raises instead of applying the wrong region's overlays.
It then dispatches on the contract's `TariffKind` and the configured region, then
assembles a `SupplierSnapshot`. All rates are printed in c€/kWh on the card and
divided by 100 to reach EUR/kWh. The general pypdf hazard on these cards is
that labels and their values land on separate lines up to pypdf 7.1, and on the
label's own line from 7.2, which keeps the pieces drawn on one line together
(`Compteur mono-horaire 17.12 1.67`). An installation keeps the pypdf it has, so
nearly every parser anchors on a label token and takes the first number after
it across blanks of either kind (`GAP` in `_parse.py`). Three cards are kept as
both versions put them (`*.pypdf6.txt`, `*.pypdf72.txt`) and must read to the
same snapshot: `test_a_card_reads_alike_from_either_pypdf_layout`.

Fields pulled and their helpers:

| Field | Helper | Location |
| --- | --- | --- |
| Energy rates (per kind) | `_extract_energy` | `_mega_cards.py` |
| Injection | `_extract_injection` | `_mega_cards.py` |
| Publication label | `_extract_publication_month` | `_mega_cards.py` |
| Valid until | `parse_valid_until` then `_extract_valid_until` | `_validity.py`, `_mega_cards.py` |
| Federal excise | `_extract_federal_excise` | `_mega_overlays.py` |
| Energy contribution | `_extract_energy_contribution` | `_mega_overlays.py` |
| Wallonia connection fee | `_extract_connection_fee` (Wallonia only) | `_mega_overlays.py` |
| Regional renewables | `with_green_cost` (`green_cost`, `green_cost_in_price`) | `_mega_green.py` |
| DSO overlay | `_extract_flanders_dsos` / `_extract_wallonia_dsos` / `_extract_brussels_dsos` | `_mega_overlays.py`, `_mega_overlays.py` |
| Supplier PV forfait | `_extract_supplier_prosumer` | `_mega_overlays.py` |

### Energy block

`_extract_energy` (`_mega_cards.py`) always reads the yearly standing charge first
(`_extract_yearly_fee`, `_mega_cards.py`), which accepts both the split dynamic layout
(`Redevance fixe\n(€/an)\n42.4`) and the joined fixed layout
(`Redevance fixe (€/an)\n111.3`). A missing standing charge raises (it is on every
card); `test_missing_yearly_fee_is_fatal` (`test_mega.py`) enforces it. The fixed and
the professional cards have it paid "par année de contrat entamée", the others for the
first six months at least (`minimum_fee`, [the pricing
model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)). The residential
cards of January 2027 bill it *"au prorata du nombre de jours de fourniture effective,
jusqu'à la date de prise d'effet de la résiliation du contrat"*, so they owe no minimum.

- `dynamic`: parse the consumption formula (see next section) into `DynamicRates`.
- `tou_impact`: parse three CWaPE bands (`_extract_impact_tier` for `PIC`,
  `MEDIUM`, `ECO`, `_mega_cards.py`) plus the footnote formula text into `ImpactRates`.
  The regex is permissive on the `Tarif` prefix because circulating cards print a
  bare `PIC` on the last row and lowercase `tarif` in the footnote.
  `_impact_band_coefficients` (`_mega_cards.py`) also parses the footnote's three
  per-band formulas (`Epex * 0,8528 + 0,95 c€/kWh` and friends) into numeric
  coefficients, converted the same way the variable card's are: x 1,06 and /100 on a
  residential card, left ex-VAT on a professional one. Inverting the three bands on
  that basis lands on one index (8,466 c€/kWh), which is what proves the conversion;
  the ex-VAT reading does not agree across bands. PIC's printed rate is one unit in
  the last decimal above what its own formula gives, because Mega rounds each band
  separately -- `test_offpeak_impact_coefficients_agree_with_the_printed_rates` pins
  that rather than hiding it.
- `fixed` / `variable`: read `Compteur mono-horaire` (mono), plus `Tarif jour`
  (peak), `Tarif nuit` (offpeak) and `Exclusif nuit` (exclusive night) via
  `_extract_meter_value` (`_mega_cards.py`). The bi-hourly labels are only read inside
  the `Compteur bi-horaire` scope so a later mention in a dynamic-formula footnote
  cannot shadow the energy-block value; the anchor regex tolerates the newline pypdf
  inserts inside `Compteur bi-horaire`. The variable cards' day and night formulas are read
  under both labels they have had, *"bi-horaire - Jour :"* up to August 2025 and *"heures
  pleines :"* since. The cards up to December 2023 name the index `Belpex` in every one,
  the feed-in's included, and Online Flex printed one formula for every meter up to
  February 2024, *"La formule tarifaire est la suivante (HTVA) : Epex * 1,15 + 2,15
  c€/kWh"*, read as the single one
  (`test_the_first_flex_cards_carry_their_formulas`). From January 2027 the yearly fee,
  excluding VAT, stands before the index: *"Compteur mono-horaire : 65€ + Epex * 1,1095 +
  2,75 c€/kWh"*. Those cards state no settled price any more, so the formula is the only
  price on them: 2026.12.64 did not read it on the professional ones and billed the
  table's forecast, 18,42 c€/kWh, whatever the month's index. A variable or Impact card
  with neither a formula nor a settled price is refused (`_require_a_billed_price`). A
  missing mono rate raises. `fixed` builds `FixedRates`, everything else builds
  `VariableRates`.

Every Walloon fixed and variable card since mid 2025 says how an Impact connection
is billed: *"Si vous optez pour la structure tarifaire incitative à trois niveaux
(éco / medium / pic) ... et qu'aucun prix d'énergie spécifique n'est prévu dans
votre contrat pour ces tranches horaires, vos consommations seront facturées comme
suit : - plages “medium” et “pic”: tarif bi-horaire heures pleines ; - plage “éco” :
tarif bi-horaire heures creuses."* The rule names no meter, so `_extract_energy`
reads it (`_IMPACT_PAIR_RE`, `_mega_cards.py`) into `day_night_under_impact` on the
fixed and variable legs, as Eneco's and Engie's cards are read, and an entry on
Tarif Impact is billed the night rate in ECO and the day rate in PIC and MEDIUM
whatever its meter answer, the mono one included (`_bills_pair`, `pricing.py`). The
mono answer used to keep the single rate in every band: 19,95 EUR a year short on
the December 2026 Cosy Fixed card at a flat 3500 kWh. The pattern reads the words
alone, since the quotes, colons and dashes between them vary and a page footer
splits the sentence ahead of the rule on some cards (Smart Fixed, April 2026).
Off-peak Impact prints its own band prices and words its sentence otherwise, the
Dynamic cards print none, and the Dutch edition, which the parser does not read,
says the same (`test_a_walloon_card_bills_its_pair_by_impact_band_whatever_the_meter`).

> [!IMPORTANT]
> **On a `variable` or `tou_impact` card, that table is not the billed rate.** The
> card states it outright: *"Les prix affiches dans le tableau ci-dessus et utilises
> pour realiser une simulation tarifaire sont calcules sur base d'une prevision des
> prix de l'energie pour une livraison les 12 prochains mois."* The rates Mega
> settles on are in the sentence below it, *"Les derniers prix constates et utilises
> pour le calcul de votre facture de regularisation pour le mois de &lt;month&gt;"*,
> in c€/kWh. `_realized_rates` (`_mega_cards.py`) parses that sentence and both
> `_extract_energy` and `_extract_injection` prefer it, falling back to the table
> when it is absent. The cards of January 2027 print it no more, so the last month a
> card states a settled price for is November 2026. December 2026 keeps the
> price its own card states, which is November's. An entry with a day-ahead
> source is billed on December's mean instead where the card prints its formula.
>
> Two label sets share one parser: `Compteur mono-horaire / Jour / Nuit / Exclusif
> nuit` on a variable card, `tarif ECO / MEDIUM / PIC` on an Impact one, each
> followed by `Injection`. The text layer wraps mid-word (`Compteur mono-\nhoraire`)
> so the soft hyphen is stripped first, `Nuit` must not match inside `Exclusif
> nuit`, and the number pattern must not swallow the sentence's closing period
> (`Injection : 2.32.`). It must also accept a leading minus: every May 2026 card
> prints `Injection : -0.32`, a month the customer pays to inject. Matching digits
> only dropped the key, so `_extract_injection` fell back to the simulation table
> and credited +2,42 c€/kWh against a billed -0,32 — the wrong sign, about
> **82 EUR** over 3000 kWh injected. Two slips of the card's own are read as they
> are meant: `Compteur mono-horaire : 11;42` on pro Smart Flex's of May 2025 and
> `Injection -0,35 : .` on Cosy Flex's Walloon one of September 2025.
>
> Reading the table billed the April 2026 Walloon Smart Flex card at 17,42 c€/kWh
> where Mega settles 15,30 — about **74 EUR/yr** at 3500 kWh — and credited
> injection at 3,84 where it pays 2,32. `fixed` and `dynamic` cards carry no such
> disclaimer and are left alone.
>
> A fixed card says the opposite about its feed-in: *"le prix de rachat de votre
> énergie injectée sur le réseau sera fixé également pour une durée d'un an"* (two
> years on Smart, three on Zen, and on Cosy one year up to the July 2026 card and
> two from August), on every fixed card and no other.
> `_extract_injection` sets `InjectionRates.fixed_for_term` from that sentence, and a
> signing cohort then keeps its own card's printed feed-in price
> (`_cohort_injection_from_archived`, `cohort_legs.py`) where it would otherwise track each
> month's card: a January 2026 Online Fixed signer is paid 0,98 c/kWh for the term,
> not the 3,56 September's card prints.
>
> **The sentence names the month BEFORE the card's own**, so on the ARCHIVE path
> it has to be read off the *next* month's card. The June card's sentence says
> "pour le mois de mai"; the figures that bill June are on the July card. On the
> live path that lag is unavoidable — the current month's index does not exist
> yet — but `fetch_for_month` was taking it at face value and billing every past
> month of the year-to-date at the month before it. Measured on four consecutive
> Walloon Cap cards: May was billed 12,67 c€/kWh where Mega settled 14,24, June
> 14,24 where it settled 16,95.
>
> `_apply_realized_for_month` fetches the M+1 card and splices in only its energy
> and injection legs; the DSO and tax overlays, the yearly fee and the cohort
> coefficients stay the delivery month's, because those really are properties of
> its own card. The stated figures are the M+1 card's own formulas at M's index,
> not M's, and the base moves between the two: Online Flex Flanders states 0,1864
> for August 2026, the September card's 2,703 c base at 135,09 EUR/MWh, where
> August's own 2,438 c gives 0,18375. So `_settled_energy` (`_mega_settle.py`)
> flags the leg `settled_as_stated`, and `_month_indexed_leg` (`cohort_legs.py`)
> leaves its stated figures standing for an entry holding an ENTSO-E key too, which
> rebuilt M on M's pairs at the mean it computed and billed 0,265 c/kWh under it.
> The index the stating card's pairs solve the figures to is recorded as
> `index_realised`, and a band the sentence leaves out is priced through the same
> pairs. `_settled_injection` does the same for the feed-in, which
> `_historical_injection_rate` (`injection.py`) then credits as stated: July's
> 3,01 c is the August card's 0,80 x Epex SPP - 2 at the 62,65 EUR/MWh EBEM and
> Trevion publish, where July's own 0,85 gives 3,33. A contract signed in M is
> billed M at the stated figures like any other entry (`_effective_snapshot_for_month`,
> `cohort.py`), keeps M's printed pairs on both legs, and bills each later month
> on them at that month's `index_realised`, with an ENTSO-E key or without one:
> the settled index needs no spot (`_cohort_legs`). Billing a keyless entry
> those months' stated figures instead, while their feed-in was credited on M's
> pair, read the two legs off two cards and billed a Cosy Flex contract signed
> in January 2026 0,26 c/kWh under its own formula in August and September. The
> running month, and one whose next card is not out, has no index yet, so a
> keyless entry bills its printed figure there and is credited its own feed-in
> formula at the index that card was printed at. A stating card printing its
> prices and no formula, as the professional Smart Flex of Flanders does since
> October 2026, gives no index, and the one its Walloon edition states is taken
> (Wallonia's own would be read off Brussels'). The index is one for every region: the 191
> contract-months of the archive that state it in two or more of them agree within
> 0,08 EUR/MWh, the rounding of the prices. A month neither card gives an index for,
> as Online Flex's March 2025 in all three regions, keeps its stated prices alone. That
> second card not being out yet leaves the month `provisional` while the month it is out in
> runs, and a timeout on it is raised. The M+1 card goes through the same
> `archive_validity_check` as the main path, so a CDN stub cannot shift the rates by
> a further month. When that card is not out yet (or does not resolve) the month
> keeps its own figures but comes back `provisional`, as Eneco, EBEM and Trevion do,
> so the month cache asks again and the archive walk leaves it for later: unflagged,
> the running month's row cached on the 30th became a closed month at midnight
> and kept the previous month's figures for good (Smart Flex Wallonia September
> 2026 at 0,1943 where Mega settled 0,2291). A timeout on that card is raised
> for the same reason. A next card that is out and states no figure for the
> month leaves it as it is, settled.
>
> Two consequences worth knowing. It costs **one extra archive fetch per month**
> for a variable or Impact contract, on a walk that already caches one snapshot
> per month, and a second one where the stating card prints no formula. And the
> most recently completed month's source card is the CURRENT one, so
> `_archive_pdf_urls` takes `allow_current=True` there; `fetch_for_month` itself still
> refuses to serve the current card as a historical month.

The Wallonia Smart Fixed fixture pins mono / peak / offpeak / exclusive-night to
0.1712 / 0.1938 / 0.1549 / 0.1549 EUR/kWh with a 111.3 EUR/yr fee (illustrative,
`test_mega.py`).

### Dynamic formula

Mega prints two distinct formulas in every Dynamic PDF (`_mega_cards.py`):

- Consumption: `formule tarifaire suivante : Day Ahead Epex Spot * 1.05 + 1.35 c€/kWh`
  (spot already in c€/kWh, result in c€/kWh). The line does not say so, but the formula
  is excluding VAT: the card's table prices it at the year's forecast plus 6% (15,827
  c/kWh at 145,02 EUR/MWh, printed 16,78 in October 2026), and the professional card,
  priced Hors TVA, prints the same formula with a table exactly 1,06 lower. A residential
  card is therefore grossed by its stated rate (`_cohort_vat_multiplier`), the way the
  variable and Impact formulas are; it was read as VAT-inclusive until 0.37.0 and billed
  about 6% low. The card's residential rate is read from `(TVA de 6% incluse)` or `TVAC (6%)`
  (`_VAT_PATTERNS`, `_mega_cards.py`); the pattern read before took `TVA 6% incluse`
  only, which no 2026 card prints, so the variable formulas were grossed by the helper's
  default rather than by the card. The first Flemish cards word it their own way, and
  were refused whole until it was read: `Day-Ahead Epex Spot * 1,06 + 1` up to December
  2023, and in October and November 2024 `formule` ends its line, `tarifaire suivante`
  opening the next (`test_the_first_dynamic_cards_word_their_formula_their_own_way`).
- Injection: `formule suivante (HTVA) : Day Ahead EPEX SPOT Belgium * 1 - 4 c€/kWh`
  (HTVA, but residential injection is VAT-exempt so the HTVA value is already what
  the user receives).

Each is matched by its own label-anchored regex (`_CONSUMPTION_FORMULA_RE`
`_mega_cards.py`, `_INJECTION_FORMULA_RE` `_mega_cards.py`) sharing `_FORMULA_TAIL`
(`_mega_cards.py`). This is critical because Mega prints the injection formula BEFORE
the consumption formula, so a naive "first / second formula" policy swaps them; the
test `test_dynamic_consumption_and_injection_are_not_swapped` (`test_mega.py`)
guards against exactly that. `_parse_formula` (`_mega_cards.py`) converts factor and
signed base-cents to EUR via `to_float` and `parse_sign`. The sign parser accepts any
Unicode dash, which matters because the injection base uses an en-dash, not an ASCII
hyphen (`test_dynamic_injection_uses_separate_htva_formula_with_endash`,
`test_mega.py`). The tail regex accepts dot or comma decimals so a re-render of
`* 1,05 + 1,35` as `* 1.05 + 1.35` does not dead-end the snapshot. The gap from each
label to its formula stops at the next sentence opening one, so a card of those
sentences with no formula after them is read once.

With the spot in c€/kWh, the parsed `factor` maps EUR/kWh-spot to EUR/kWh-energy
directly and the base cents are converted to EUR (`_mega_cards.py`); a residential card
then grosses both by its stated VAT rate, a professional one keeps them as printed.
Illustrative: factor 1.05 x 1.06 and base 0.0135 x 1.06 EUR on the residential card,
1.05 and 0.0135 on the professional one, fee 42.4 EUR/yr (`test_mega.py`); injection
factor 1.0, base -0.04 EUR (`test_mega.py`).

The spot is in c€/kWh because the card says so, once, after both formulas up to 2026 and
before the consumption one from January 2027, whose formula line has the yearly fee in
front, *"80€ + Day Ahead Epex Spot * 1,05 + 0,45 c€/kWh"*: "la
dernière valeur connue du paramètre pour le mois précédent (...) est la suivante (en
c€/kWh): 23.226", spelled so on every dynamic card since July 2025. `_index_unit`
(`_mega_cards.py`) reads it, and a card stating another unit, or none, is refused: the
consumption formula raises, and the feed-in one is read as none, the table's figure
standing. The variable and Impact cards never state the unit of their Epex, only that
of each formula's result, so only the result's unit is checked on them.

### DSO overlays

The region dispatch in `parse_snapshot` (`mega.py`) selects exactly one DSO
parser and one renewables levy per snapshot.

Flanders (`_extract_flanders_dsos`, `_mega_overlays.py`, `_FLANDERS_LABELS` `_mega_overlays.py`)
maps the eight Fluvius sub-areas. Note the label-to-key gotchas: `Fluvius Kempen`
maps to `DSO_FLUVIUS_IVEKA` and `Fluvius Midden-Vlaanderen` to
`DSO_FLUVIUS_INTERGEM`. Static cards print 6 numbers per row (digital + classic
bundles); dynamic cards up to June 2026 print only the 2 digital-meter numbers, and
from July 2026 the same 6. Every card surfaces the
`Tarif de gestion des données` fee in a separate `18.92 €/an` line outside the table,
read from the first figure after the label, from the start of its digits, before the
next such label.
The third digital column (exclusive-night distribution, lower than normal) is
captured optionally and only set when present, so dynamic cards up to June 2026 leave
`distribution_exclusive_night` as `None`. Distribution rates already include
transport (`incluant déjà les coûts de transport`), so `transport` is set to 0.0,
same convention as Engie / Luminus Flanders. The 2024 cards are the exception: each
row opens with a `Tous les compteurs` transport column (`Transport (c€/kWh)`) before the
capacity tariff, which `_TRANSPORT_COLUMN_RE` detects; the row is read one column on
and the transport added to both distribution rates, matching Engie's 2024 cards. Those
cards print the areas of that year (Gaselwest, Imewo, Intergem, Iveka, Iverlek, PBE VL,
Sibelgas beside the three Fluvius ones), and only Antwerpen, Limburg and West match a
label; the others are left out, as on Engie's 2024 cards. Compensation-regime Flanders cards also
carry a Fluvius `Tarif Prosumer` (EUR/kW/an) table, scoped to its own block to avoid
picking up a distribution rate; dynamic cards omit it up to June 2026.

That table's Halle-Vilvoorde row disagrees with every other supplier's card: 58,43 on
the residential cards where the rest print 62,66, and 55,12 ex VAT on the professional
ones where the rest print 59,11. The parser reads the card correctly and the entry is
billed the figure Mega prints, as for every other card figure. The live check's
cross-supplier network comparison lists both as known disagreements
(`_KNOWN_NETWORK_FIGURES`, `scripts/live_check.py`) until 2027-01-01, when the DSOs
publish the next year's tariffs, so a new disagreement still files and these two do not.

Wallonia (`_extract_wallonia_dsos`, `_mega_overlays.py`, `_WALLONIA_LABELS` `_mega_overlays.py`)
maps AIEG, AIESH, ORES (Brabant wallon), RESA, and Régie de Wavre (`DSO_REW`). Each
row is a 9-number vertical block: mono, jour, nuit, excl_nuit, terme_fixe (€/an),
PIC, MEDIUM, ECO, transport. The Impact triplet (`distribution_pic`,
`distribution_medium`, `distribution_eco`) is always populated here because every Wallonia card prints the three CWaPE
bands. Prosumer rates come from a separate small `Tarif Prosumer (€/kW/an)` table
further down and are cross-referenced onto each overlay
(`test_wallonia_dso_carries_prosumer_rate_from_separate_table`, `test_mega.py`).
A card where no row of that layout reads is read as the one printed before the
Impact bands, up to December 2025 (`_wallonia_2025_rows`, `_mega_overlays.py`): six
figures a row, mono, jour, nuit, excl_nuit, transport, terme_fixe (€/an), the
prosumer tariff in its own table as above. The sixth figure has to be the row's
last, so a longer row is never read as its first six. Mega prints a few figures a
cent below Eneco's of the same month (AIEG exclusive night 6.99 for 7,00), billed as
printed (`test_wallonia_card_before_the_impact_bands_reads_six_figures`).

Brussels (`_extract_brussels_dsos`, `_mega_overlays.py`) maps the single Sibelga row, an
8-number block: mono, jour, nuit, excl_nuit, transport, mesure_comptage (€/an),
terme_fixe <=13kVA (€/an), terme_fixe >13kVA (€/an). Brussels has no capacity charge
(capacity is Flanders-only), so both flat annual euros (the metering fee and the
Sibelga <=13kVA fixed term) are folded into `data_management_per_year`; the >13kVA
term (group 8) goes to `power_term_above_13kva`. The Brugel OSP annual fee table is parsed by the
shared `parse_brussels_osp` (`_parse.py`) and keyed by connection-power tier. The
test `test_smart_fixed_brussels_extracts_sibelga_row` (`test_mega.py`) pins the
folded fee to 14.73 + 50.0744 and the OSP tiers to
`{le1_44: 0.0, le6: 13.36, le9_6: 21.37, le13: 26.71}` (illustrative).

Mega headed that table "(€/mois)" on its cards up to June 2024 and "(€/an)" from July
2024, but only those up to February 2024 print monthly figures under it (0,95 to 1,05
for 1,44 to 6 kVA); from March to June 2024 the monthly heading tops the yearly fees
(12,59, as Engie printed). `_yearly_osp` (`_mega_overlays.py`) tells them apart by size:
a 1,44 to 6 kVA figure under 6 EUR is monthly, and every tier is taken twelve times,
rounded to the cent. A zero there is no monthly card and is left as read. That tier has
come to 11,40 to 13,36 a year on every Brussels card since October 2023
(`test_brussels_osp_printed_per_month_read_as_yearly`, `test_mega.py`).

### Publication label and validity

`_extract_publication_month` (`_mega_cards.py`) first tries the versioned Smart Fixed
prefix `V<n> <month> <year>` (the token class includes `é` and `û` so `août` keeps
its version, `test_publication_month_keeps_version_for_august`, `test_mega.py`),
then falls back to `Prix du mois MM/YYYY` rendered as `<month-name> YYYY` from
`_FR_MONTH_NAMES` (`_mega_cards.py`). `valid_until` prefers the shared
`parse_valid_until` keyword scan and falls back to `_extract_valid_until`
(`mega.py`), which reads `mois MM/YYYY` and returns the last calendar day of that
month (Mega cards are valid for the printed month).

## Taxes

`TaxOverlay` (`mega.py`) is assembled from:

- Federal excise: the flat `Accise speciale (c€/kWh)` value when the card prints
  one, else the whole tier table from `Consommation entre 0 et 3000 kWh` on, returned
  as `federal_excise_bands` and blended over the household's volume
  (`_extract_federal_excise`, `_mega_overlays.py`), uniform across regions. On
  2026-08-01 the federal scheme folded the energy contribution into the special
  excise and flattened it, so the August card dropped the tier table; Mega renders
  the flat value with a DOT decimal (`4.876`) where the tiered rows used commas.
  Still mandatory: a miss on BOTH shapes raises, because dropping it would silently
  undercount the bill by roughly 5 c€/kWh (about 50 EUR/year at 1000 kWh,
  `_mega_overlays.py`, illustrative).
- Energy contribution: the next number on the same `0 et 3000 kWh` row
  (`_extract_energy_contribution`, `_mega_overlays.py`). No longer mandatory: the levy
  was abolished on 2026-08-01 and the row went with the tier table, so an absent
  row returns 0 rather than raising.
- Regional renewables (`green_cost`, `_mega_green.py`): exactly one of
  `flanders_renewables` (a single `Cotisation Verte` line that already folds in
  cogeneration, so no separate cogénération row appears), `wallonia_renewables`, or
  `brussels_renewables`, per region. A card stating none for its region is refused.
  The value is read as the region's name at the start of a line, or run into the
  `Certificat vert` label before it as some cards come out of pypdf 7.2
  (`Certificat vertBruxelles 2.482`), and the number after it, on the next line
  or from pypdf 7.2 on the same one, where it can run into the footnote
  (`Flandre 1.554(1) Ces prix`), anywhere after the heading and
  before the next one (`_green_levy_value`), not within a character budget:
  a page break under the heading puts the page footer in between, 407 characters
  on the October 2026 Cosy Flex Flanders card, which failed it under the old
  400-character window.

  The residential cards of January 2027 print no such row. Their price is *"Le prix
  de l'énergie MEGA, incluant les coûts liés aux obligations de certificats vert"*, and
  a note names the amount before VAT: *"Le prix unitaire de l'énergie indiqué dans cette
  carte tarifaire comprend un coût lié aux obligations de certificats verts de 1,118
  c€/kWh HTVA. Ce montant est déjà inclus dans le prix de l'énergie et n'est pas facturé
  en supplément"*. The professional cards of January still print the row, *"repris
  séparément sur la facture"*. A card with both the row and the note is refused.

  In Wallonia (2,483, 2,599 or 3,081 by product) and Brussels (2,304)
  `green_cost_in_price` takes the amount, VAT added, back out of the price, so the two
  still add up to the price printed, and `renewables_signed` is set: a contract signed on
  such a card keeps the figure it names, and one signed on an older card pays the month's
  beside its own price.

  Flanders' note names 1,118 or 1,100, the certificates alone. Its price holds the
  cogeneration too: on the variable cards the table stands 1,45 to 1,47 c€/kWh over the
  formulas, as the professional row of the month (1,466) and December's own (1,554 with
  VAT) do. The fixed cards show no such sum. So a Flemish price stays as printed
  (`renewables_in_energy`): a contract signed on it pays that and nothing beside, and an
  older one pays the last cost a card printed beside, December's.

  The note speaks of the price, not of a formula, and the formulas leave the cost out: on
  all eight residential variable cards the table is the formulas at 141,25 EUR/MWh plus
  the cost. So on a variable card the cost comes out of the table alone, and in Flanders
  what the table holds over the formulas goes into them. Each table must show it
  (`_INDEX_FIT`): less the cost, its bands are the formulas at one index, and the cost
  read off a Flemish table lies between its note and twice that. That reading is as good
  as a table of two decimals allows, 0,04 c€/kWh under at most in January, about 1,40 EUR
  a year at 3500 kWh. A card not showing it is refused, and so is one stating a settled
  price, which may hold the cost or not, and a Dynamic one, which states no index for its
  table. None of those was out on 1 January 2027: look at the first.
- `region_connection_fee`: the Wallonia raccordement
  (`Redevance de raccordement`, `_mega_overlays.py`), 0.0 outside Wallonia. Mandatory in
  Wallonia, raises on a miss.
- `energy_fund_eur_per_month`: the Flemish `Fonds Energie` block
  (`_extract_energy_fund`, `_mega_overlays.py`), 0.0 outside Flanders, where the cards
  carry no such row. Inside it a **professional** contract bills `Montant de base`
  (10.07 EUR/month on the August 2026 card) and a residential one bills `Montant
  réduit (résidentiel avec domicile)` (0.00); the professional card omits the
  reduced row entirely. A residential contract never falls back to the base
  amount on a missing reduced row, so a household is never billed the business
  rate. This was hardcoded 0.0 until it was found to drop 120,84 EUR/yr on every
  professional Flanders contract.
- `vat_rate`: **0.0**, meaning the snapshot's prices are already VAT-incl (`mega.py`).
  This is the same convention as Eneco and Cociter; do not add a VAT multiplier when
  parsing.

The test `test_taxes_split_correctly_per_region` (`test_mega.py`) pins the
cross-region excise (0.0503288) and the per-region renewables split.

## Injection

`_extract_injection` (`_mega_cards.py`) produces an `InjectionRates` from the same energy
block, second column. What it reads depends on the kind:

- `tou_impact`: `current` is the second number under any of the three tier labels
  (all three rows print the same value, so the first found wins;
  `test_offpeak_impact_injection_uses_per_tier_column`, `test_mega.py`, illustrative
  0.0292 EUR).
- `fixed` / `variable`: `current` is the second number under
  `Compteur mono-horaire`. On a fixed card that is the whole leg.
- `variable` and `tou_impact` also read the card's monthly formula on Epex SPP
  (`_VARIABLE_INJECTION_RE`) into `factor` / `base` with `spp_indexed`, or with
  `month_indexed` where it names the plain mean, as every card up to November 2023
  does (`Belpex * 0.6 - 1`), and the realized figure the card states for the last
  month (`_realized_rates`), when printed, replaces the table's `current`, which stays
  the fallback for a month whose mean is not known. No card since states a feed-in price
  on that plain mean, so without a day-ahead source a contract signed on one of them is
  credited what each month's own card gives, on Epex SPP since December 2023.
- `dynamic`: injection is the HTVA `factor * spot + base` formula
  (`_INJECTION_FORMULA_RE`), stored as `factor`, `base`, and the raw `formula` text.
  Residential injection is VAT-exempt, so the HTVA numbers are used as-is.

In the taxonomy from [../pricing-model.md](../pricing-model.md), Mega uses shape (a)
monthly indicative for its fixed products, shape (d) month-indexed formula for its
Flex and Off-peak Impact products, and shape (b) hourly `factor*spot+base` for
Dynamic. It never uses the spot-indexed-variable shape (c),
which is a statement about the INDEX and not about the flag: 8 of the 21 contracts
set `spot_indexed_injection`, because a monthly-mean credit needs spots the energy
leg never fetches. `_extract_injection` returns `None` only
when both `current` and `factor` are absent (`_mega_cards.py`).

The cards of January 2027, the professional ones included, print no feed-in price: *"Les
conditions tarifaires applicables à l'injection figurent dans la carte tarifaire
d'injection correspondante. Cette carte est distincte de la présente carte tarifaire de
prélèvement, mais les deux sont associées au même contrat."* They give no address for it,
and the listing has linked it since 2 January 2027, under the name of the card it goes
with and an *"_Inj"* at its end: `Mega-FR-EL-B2C-VL-012027-Smart0101-Fixed_Inj.pdf`. The CDN holds one for
every card it served that month, the professional and Zen Fixed ones the listing does not
link included.

`fetch_feed_in` (`_mega_feed_in.py`) looks for it once the card read says its feed-in is
apart (`feed_in_apart`, `_mega_overlays.py`), from the 1st of the month like the card itself
(`issued_cards`), since either may come out again without the other, and under the later
days while none is found (`feed_in_cards`), today's card only under the days the listing
shows. Its month is that of the card read (`in_month_of`, `_mega_days.py`), which the
listing may still have from the month before on the 1st. `read_feed_in`
refuses one of another region or month, and one whose meters are not all paid the same.
The reader is the one of the older cards (`_extract_injection` with `own_card`), for a table
of one column. Four things differ from them:

- the variable formula says `Epex * 0,80 – 2 c€/kWh` and no longer `Epex SPP`. The mean is
  still the solar one: *"les volumes de production attribués au mois concerné sont répartis
  entre les quarts d'heure selon le profil de référence applicable (SPP), publié par
  Synergrid"* (`_SPP_CLAUSE_RE`);
- the variable price printed, 4,37 in January 2027, is an estimate, not a month settled;
- Dynamic's card prints its formula and no price. The professional one says both that the
  feed-in is *"exempté de TVA"*, beside the formula, and *"à majorer de la TVA"*, in the
  general conditions: the first is read, as on the cards before;
- the bonus is on it too (see [Feed-in bonus](#feed-in-bonus)).

While Mega has not put the feed-in card up, `injection` is `None`, which the notice
`feed_in_not_printed` says, and the freshness key (`probe`) changes the day it appears. One
that is up and cannot be read, its month included, fails the pair, as an energy card that
cannot be read does, and a closed month is then answered like one with no card. Two cards
of different months are a passing failure (`OUT_OF_STEP`, as Bolt's are): a closed month is
asked again. A professional contract does not go back to last month's card for either. A
contract signed on a 2026 card keeps the feed-in of that one, which the signing month gives
(`_cohort_injection_from_archived`, `cohort_legs.py`). A card with no feed-in price and
without that sentence is refused.

### First-year ristourne

`extract_ristourne` (`_mega_overlays.py`) reads the ristourne paragraph under the tariff
table into the `welcome_credit_*` fields, and how the five cost paths credit it is in
[../pricing-model.md](../pricing-model.md). Up to September 2026 every card granted it
*"apres douze mois ininterrompus"* (fourteen on some, thirteen on cards of March to May
2025) on the regularisation invoice, the
anniversary shape. The October 2026 residential cards reworded the paragraph and the
payout together:

- the per-kWh half is *"un avantage de 1.484 c€/kWh"* or *"une ristourne (\*) de 5.3
  c€/kWh"*, and Cosy Flex and Smart Flex print it with no unit at all (*"ristourne (\*) de
  4.982 (TVA de 6 % incluse) sur le prix unitaire de l'energie consommee"*), read per kWh
  only when that clause follows the figure;
- the flat half is *"une reduction (\*) de 145 € ... sur la redevance fixe"*;
- the feed-in bonus is *"sur le prix unitaire de l'energie injectee"*, 0,53 c€/kWh where
  September printed 1,06;
- the footnote grants it *"des la premiere facture d'acompte durant la premiere annee du
  contrat"*, by the day, with no ceiling and no direct-debit condition.

`ristourne_kind` turns that footnote into `welcome_credit_kind` pro rata; a card without
it keeps the anniversary. The residential cards of January 2027 name no invoice and no wait,
only that the ristourne *"est calculée sur la base de la consommation indiquée lors de la
souscription et est ajustée, si nécessaire, en fonction de la consommation réelle du
client"*, which reads as pro rata too: up to then that sentence stood only on cards that
pay from the first advance invoice. The professional cards kept the old wording and the old payout.

October's Cosy Fixed writes the flat half *"ristourne (\*) de 275 € ... sur la redevance
fixe"*, and from November the residential cards drop that clause: *"ristourne fixe (\*)
de 175 €"*, *"reduction fixe (\*) de 105 €"* or *"reduction (\*) fixe de 40 €"*. Cosy
Fixed's footnote says the ristourne *"est prise en compte a partir de la premiere facture
d'acompte"* (October: *"La reduction sur la redevance fixe est octroyee des la premiere
facture d'acompte"*) and Zen Fixed's *"est octroyee au pro rata a partir du premier
acompte"*; both read as pro rata.
January 2027's Cosy cards name the fee before the amount: *"une réduction sur la redevance
fixe (\*) de 91 €"*.

From November Cosy Fixed also grants it *"integralement et une seule fois par contrat"*,
what is left *"lors de la premiere facture de regularisation periodique ou, si celle-ci
intervient plus tot, lors de la facture de cloture"*, on the cards of all three regions.
`ristourne_rest_on_leaving` reads that into `welcome_credit_rest_on_leaving`: a contract left
within the year is credited the rest on its last day. Zen Fixed's *"Le montant restant vous
est accorde au moment de votre premiere facture de regularisation"* names no closing bill,
and no other card says anything of one.

The per-kWh half is measured over the first twelve months of the contract, *"Elle
s'applique sur votre consommation lors des 12 premiers mois de contrat, telle que
determinee par votre gestionnaire de reseau"*, and the October 2026 cards compute it *"sur
la base de la consommation indiquee lors de la souscription et ... ajustee ... en fonction
de la consommation reelle"*. While those months run it is priced on an estimate of them,
the entry's yearly volume; once they have closed, on what they metered
(`first_year_volume`, `first_year.py`) where the draw meter recorded all of them. The
feed-in bonus below is priced the same way on the export meter, and each side stands on
its own: an export meter that recorded those months with nothing on it is a year without
export, one added inside them leaves the bonus on its estimate while the draw half stays
on the meter, and only under compensation, where the export nets the draw, does the draw
half need both.

### Feed-in bonus

The cards that grant the ristourne print a bonus on the first year's export beside it since
March 2025, Dynamic's excepted, Smart Flex's and Smart Fixed's since September 2024, and the
same of their professional twins: *"Si vous injectez de l'energie, en
regime de commercialisation contrainte,
vous pouvez egalement beneficier d'un bonus (\*\*) de 1,06 c€/kWh (TVA de 6% incluse)
... pour votre injection sur le reseau de distribution pour votre premiere annee de
souscription"*. `extract_injection_bonus` (`_mega_overlays.py`) reads it into
`welcome_credit_injection_eur_per_kwh` on every archived card that prints it and on
none that does not: 1,06 TVAC on the residential cards up to September 2026 and 0,53
since, 1 HTVA on the professional ones, and 3,52 to 5,32 on the July 2026 cards of Smart
Fixed, Smart Flex and their professional twins. Off-peak Fixed's and Off-peak Flex's cards
up to May 2026 mark it `(*)` and Smart Fixed's of that July write "visant votre
injection"; the pattern takes both.

"Commercialisation" is the export being SOLD to the supplier, which is the injection
regime: under compensation the meter nets it and the card prints no feed-in price to add
a bonus to. So it is credited on the injection regime only, on a full measured year of
export, the first year's own once it has closed, when and how the ristourne is paid (at the anniversary, the two footnotes stating
the same wait on all but a few cards of March to May 2025, or pro rata from the first advance invoice on the
October 2026 residential cards) and outside the ristourne's ceiling. The "puissance de
raccordement inferieure ou egale a 10 kVA" of those July 2026 cards is not checked: the flow
asks no connection power on the injection regime. How the five cost paths credit it is in
[../pricing-model.md](../pricing-model.md).

The first year is the rule, not the whole story. The residential Online Fixed cards from
October 2026 and the Zen Fixed cards from November grant it *"(\*\*) Le bonus est accordé,
pendant toute la durée contractuelle, dès la première facture d'acompte"*, where Zen
Fixed's October card said *"durant la première année du contrat"*, and the contract term is the one the card opens on: *"Votre
contrat de fourniture d'électricité 100% verte à durée déterminée de 3 ans"*.
`injection_bonus_years` (`_mega_overlays.py`) reads that term into
`welcome_credit_injection_years` when the footnote says so, and one year otherwise, or
when the card states no term. Zen Fixed runs three years and Online Fixed one, three on
the Brussels card of December 2026, which still guarantees its price for a year only;
the Walloon Zen Fixed card opens *"à durée indéterminée"*, a contract with no end, so
its bonus is credited for as long as the contract runs (`None`). The professional Zen
Fixed card keeps the first year and the anniversary.
The feed-in cards of January 2027 open on *"Votre contrat d'injection d'électricité"* and
every residential one grants the bonus, 0,5 c€/kWh, *"à chaque kWh injecté pendant toute la
durée du contrat"*: a year on Smart Fixed and Cosy, three on Zen Fixed, without end on Smart
Flex and Online Flex. Online Fixed's card grants no ristourne any more for the bonus to be
paid along with, so its feed-in card says how (`bonus_kind`). The Dutch editions, which the
parser does not read, say the same (*"tijdens de volledige looptijd van het
contract"*). Credited on the first year alone, a December 2026 Zen Fixed signer
exporting 3000 kWh a year went 15,90 EUR a year short from the second year.

### Supplier-side PV forfait

`_extract_supplier_prosumer` (`_mega_overlays.py`) parses the compensation-regime
`Forfait panneaux solaires (EUR/kVA par mois)` line and annualises it (times 12) into
`supplier_prosumer_eur_per_kva_year`. This forfait is TVA 6% incl, so it must NOT be
VAT-scaled: `fees._compute_prosumer` sums it raw on top of the DSO
`Tarif prosumer` column, exactly like the Cociter Variable forfait (`_mega_overlays.py`).
pypdf wraps the label and its unit differently across the card family, so the label,
the unit and the figure are matched across any blanks, and the figure is the number
right after the unit, decimals or not. The May to August 2025 cards print a whole euro
(`(€/kVA par mois) 7 0`) above the energy-sharing forfait `(€/an) 90,75 0`, and a read
of the first decimal after the label took 90,75: 1089 EUR/kVA/yr for 84
(`test_supplier_pv_forfait_read_when_printed_as_a_whole_number`). Illustrative: 7.63
EUR/kVA/month annualises to 91.56 EUR/kVA/yr (`test_mega.py`).

Absence is legitimate only on Brussels cards and on the Flanders Dynamic card up to
June 2026; from July 2026 that card prints the forfait too (76,92 EUR/kVA/yr in July,
116,40 in December), as the Walloon Dynamic card does. That one left out both this line
and the `Tarif Prosumer` table in May and June 2026, which parses: a compensation entry
takes the regulated tariff of those months from another card of the year
(`_with_held_prosumer`, `snapshot_areas.py`) and owes no forfait the card does not ask,
nor in any later month where it was signed on one of those cards.
Everywhere else a miss is a layout drift and raises (`_mega_overlays.py`), the Dynamic
card printing the table without the line included.
The January 2027 cards bill it *"comme composante tarifaire distincte jusqu'au 31 décembre
2027, sous réserve d'une éventuelle prolongation de la dérogation"*, and no card says what
follows.
`test_supplier_pv_forfait_absent_on_brussels_and_flanders_dynamic` (`test_mega.py`) pins
the two legitimate-`None` cases, the Flemish one on a card from before July 2026.

## Quirks and historical bugs

The land mines a future maintainer must know, drawn from the module comments:

- **Consumption / injection formulas are printed in reverse order.** Injection comes
  first in the Dynamic PDF; anchor on the distinct labels, never on position
  (`_mega_cards.py`, `test_mega.py`).
- **The injection base can be an en-dash, not an ASCII hyphen.** `SIGN_CHARS` /
  `parse_sign` handle every Unicode dash variant (`_parse.py`); do not narrow the
  sign class (`test_mega.py`).
- **VAT convention is TVAC (`vat_rate=0.0`).** Both energy and taxes are already
  VAT-incl; the PV forfait is TVA 6% incl and must not be VAT-scaled
  (`mega.py`).
- **`Compteur bi-horaire` is split across a newline by pypdf**, so a literal `find`
  never matched; the anchor uses `Compteur\s+bi-horaire` (`_mega_cards.py`). The same
  split affects `Fluvius` label matching (matched via `re.IGNORECASE` and `\s`).
- **`Redevance fixe` heading splits differently on dynamic vs fixed cards**; accept
  both the joined and the split layout (`_mega_cards.py`).
- **A variable formula can drop the c of its unit.** The Cosy Flex cards in Flanders
  since August 2026 print "heures creuses : Epex * 0,999 + 3,35 €/kWh" between three
  formulas in `c€/kWh`. Every formula of the sentence takes `c€/kWh`, or `€/kWh` on a
  base of 0,5 or more, read in cents (`_cents_base`): the bases run from 0,85 to 3,6
  c€/kWh on every card since January 2024, so the same bases really restated in
  EUR/kWh would print 0,0085 to 0,036, and such a formula is read as none
  (`test_a_formula_really_restated_in_euros_is_not_read`). The live check fails a
  row that has one of the peak and off-peak formulas without the other
  (`test_a_band_formula_missing_its_cent_sign_is_still_read`).
- **The page footer can split the exclusive-night formula from its unit.** On the
  Smart Flex cards of Flanders for September 2025 and of Wallonia for February to
  June 2026, "Sources d'énergie pour : ... www.mega.be" falls between "+ 3,6" and
  its "c€/kWh". The pattern requires the unit right after the base or, on that
  layout, past the footer
  (`test_the_night_formula_needs_its_unit_past_the_page_footer`).
- **Off-peak Impact cards lack the `Compteur mono-horaire` anchor** and use a bare
  `PIC` (not `Tarif PIC`) on the last row; the tier regex is permissive on the
  prefix (`_mega_cards.py`).
- **DSO label-to-key is not one-to-one:** `Fluvius Kempen` maps to IVEKA,
  `Fluvius Midden-Vlaanderen` to INTERGEM (`_mega_cards.py`).
- **Prosumer rates live in a separate table** from the main DSO row in both Flanders
  and Wallonia; scope the match to the `Tarif Prosumer` block to avoid grabbing a
  distribution rate (`_mega_overlays.py`).
- **Flemish Dynamic cards up to June 2026 carry no compensation regime:** no
  supplier forfait, no DSO prosumer table, only 2 Fluvius columns (digital). From
  July 2026 they print all three like the static cards. The data-management fee is
  broken out into a separate paragraph on every card (`_mega_overlays.py`).
- **Brussels folds two flat annual euros** (metering fee + Sibelga <=13kVA term) into
  `data_management_per_year`; the >13kVA term is `power_term_above_13kva`
  (`_mega_overlays.py`).
- **Off-peak Fixed retired (July 2026), revived (August 2026)**, and its B2B
  edition added then. `discover()` surfaced the return the same day;
  a product Mega pulls is dropped from the registry rather than left to 404, and
  re-added when the catalog check says it is back.
- **Mandatory-line policy:** the yearly fee, federal excise, Wallonia raccordement,
  regional renewables, and the (non-Brussels, non-dynamic) PV forfait all raise on a
  miss rather than silently defaulting to 0, so a layout drift fails loudly instead
  of mis-billing (`_mega_cards.py`, `_mega_overlays.py`, `_mega_green.py`). The energy contribution left that set on 2026-08-01: the levy is
  abolished, so an absent row is a real zero rather than drift.
- **`fetch_for_month` must rotate two month placeholders and start from the card of the
  1st**, whatever day the listing shows, and reject the CDN HTML stub via the PDF
  magic-byte check plus `archive_validity_check` (`mega.py`).
- **Every segment-aware path needs the `contract.professional` branch.** `fetch`,
  `probe` and `fetch_for_month` all have to know that the B2B cards live off the
  listing; `fetch_for_month` lacked it and served the residential card, because the
  B2C and B2B definitions of a product share `product_name`.
- **A card costs its length.** Mega prints a label and its figures on lines of their
  own, and every such row was spelt `\s*\n\s*` (or `\s*\n?\s*`): a run of blank
  lines was split between the two blank runs in every way before the row failed.
  They read through `LINE_BREAK` (`_parse.py`), which takes the same blanks one way.
  A pattern tried from every place it could start read the rest of a long run again
  from each: the cap's sentence over and over with no closing bracket, the blanks
  around its colon, formula sentences with no formula after them, blanks in the
  Impact formula, levy and data-fee headings over and over, digits after the data
  fee, a listing of one product's mentions with no link, and a card name of month
  segments that is not a `.pdf`. Each is now read once, so a crafted card of 100,000
  characters takes milliseconds where it took seconds to hours
  (`test_a_crafted_card_is_read_in_time_linear_in_its_length`, `test_mega.py`). The
  ristourne and feed-in bonus sentences are read on the card with its blanks
  collapsed, where no run of blanks is longer than one, and the energy fund in a
  window of 160 characters, so those patterns cost no more than they did. The PV
  forfait's row is matched over the whole card (`_PV_FORFAIT_RE`), its blanks
  through `GAP`, so a card of that row over and over with no figure, or of the row
  and 100,000 blank lines, still costs its length.

## Test fixtures

The fixtures under `tests/fixtures/` that this provider's tests exercise:

| Fixture | Card variant |
| --- | --- |
| `mega_listing.html` | The public `cartes-tarifaires` listing (URL finder, probe, discover, fetch_for_month tests) |
| `mega_smart_fixed_w.pdf` | Smart Fixed, Wallonia (bi-hourly rates, prosumer rate, PV forfait) |
| `mega_smart_fixed_v.pdf` | Smart Fixed, Flanders (static DSO exclusive-night column, Fluvius prosumer, taxes) |
| `mega_smart_fixed_b.pdf` | Smart Fixed, Brussels (Sibelga row, OSP tiers, no PV forfait) |
| `mega_smart_flex_w.pdf` | Smart Flex, Wallonia (variable contract, PV forfait) |
| `mega_dynamic_w.pdf` | Dynamic, Wallonia (consumption + injection formulas, connection fee) |
| `mega_dynamic_w_2026-05.pdf` | Dynamic, Wallonia, May 2026 (no prosumer table, no PV forfait) |
| `mega_dynamic_v.pdf` | Dynamic, Flanders, before July 2026 (2-column Fluvius rows, external data fee, no prosumer, no PV forfait) |
| `mega_pro_dynamic_v_2027-01.pdf` | professional Dynamic, Flanders, **January 2027** (unit of the index before the formula) |
| `mega_pro_smart_flex_w_2027-01.pdf` | professional Smart Flex, Wallonia, **January 2027** (yearly fee in the formula line, no settled price) |
| `mega_offpeak_impact_w.pdf` | Off-peak Impact, Wallonia (three-tier rates, per-tier injection, Impact DSO triplet) |
| `mega_cosy_fixed_w_2025-11.pdf` | Cosy Fixed, Wallonia, **November 2025** (the six-figure Walloon table printed before the Impact bands) |
| `mega_smart_flex_v_2027-01.pdf`, `mega_smart_flex_w_2027-01.pdf`, `mega_cosy_flex_v_2027-01.pdf`, `mega_online_flex_bx_2027-01.pdf` | residential variable cards, **January 2027** (green energy cost in the table and not in the formulas) |
| `mega_smart_fixed_v_2027-01.pdf`, `mega_smart_fixed_w_2027-01.pdf` | Smart Fixed, Flanders and Wallonia, **January 2027** (green energy cost in the price, feed-in on a card of its own) |
| `mega_online_fixed_v_2027-01.pdf` | Online Fixed, Flanders, **January 2027** (no ristourne) |
| `mega_smart_fixed_v_2027-01_inj.pdf`, `mega_smart_flex_w_2027-01_inj.pdf`, `mega_cosy_flex_v_2027-01_inj.pdf`, `mega_online_fixed_v_2027-01_inj.pdf`, `mega_zen_fixed_v_2027-01_inj.pdf` | residential feed-in cards, **January 2027** |
| `mega_pro_smart_flex_w_2027-01_inj.pdf`, `mega_pro_dynamic_v_2027-01_inj.pdf` | professional feed-in cards, **January 2027** |

## When the card changes, look here

Ranked by how likely each is to break when Mega restyles or rotates its card, and why:

1. `listed_cards` (`_mega_days.py`) and the listing HTML shape. If Mega changes the
   `data-product-element` attribute, the CDN host, or the `Mega-FR-EL-B2C-<REGION>-`
   filename convention, every `fetch` / `probe` / `fetch_for_month` / `discover`
   fails at once. Start here on a total outage.
2. `_extract_meter_value` / `_extract_impact_tier` / `_extract_yearly_fee`
   (`_mega_cards.py`). Label wording or the label / value
   newline split is the most common drift; these anchor on French labels
   (`Compteur mono-horaire`, `Tarif jour`, `Redevance fixe`).
3. `_CONSUMPTION_FORMULA_RE` / `_INJECTION_FORMULA_RE` (`_mega_cards.py`). A reworded
   `Day Ahead Epex Spot` formula, a swapped decimal separator, or a new dash glyph
   breaks the Dynamic snapshot; check the label prefixes and `_FORMULA_TAIL` first.
4. The DSO row parsers (`_mega_cards.py`, `_mega_cards.py`). A changed
   column count, a renamed Fluvius sub-area, or a moved prosumer table breaks the
   overlay; the fixed vs dynamic column-count difference in Flanders is the subtle
   one.
5. `_extract_supplier_prosumer` (`_mega_overlays.py`). A reworded `Forfait panneaux` line,
   or the appearance of the forfait on a card the code currently treats as
   legitimately absent, raises where it should not (or vice versa).
6. `green_cost` / `green_cost_in_price` (`_mega_green.py`). A reworded note on the
   certificates, or a variable card whose table less the cost is not its formulas at one
   index, refuses the card.
7. `fetch_for_month` (`mega.py`). If Mega changes the effective-date suffix
   scheme (day placement, variant tokens), the two-placeholder rewrite mis-targets;
   the YTD walk then silently falls back to the proxy, which is safe but hides the
   archive.
