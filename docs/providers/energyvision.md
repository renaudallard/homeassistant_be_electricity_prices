# Provider: energyvision

This document is the maintenance reference for the EnergyVision extractor
(`providers/energyvision.py`). It explains how the extractor finds EnergyVision's
monthly "Goedkope stroom" tariff cards, how the energy / injection /
tax / DSO fields are parsed for each supported product, and the land mines a future
maintainer must know when EnergyVision changes its cards. The test module
`tests/test_energyvision.py` is treated as ground truth throughout: it pins the expected
parse output against real fixtures.

Related reading:

- [../provider-framework.md](../provider-framework.md) - the extractor protocol, the
  `SupplierExtractor` / `Contract` / `SupplierSnapshot` dataclasses, and the shared PDF
  helpers this module calls.
- [../pricing-model.md](../pricing-model.md) - how `DynamicRates`, `FixedRates`,
  `InjectionRates`, `TaxOverlay` and `DsoOverlay` are consumed by `compute_breakdown`.
- [bolt.md](bolt.md) - the closest sibling for the dynamic energy math: EnergyVision's
  dynamic card prints Belpex in EUR/MWh HTVA, the same axis as Bolt Dynamisch (see below).
- [energiebe.md](energiebe.md) - the closest sibling for the Flanders DSO + tax table
  shape (both cards carry the eight-Fluvius net-tariff table and the same tax block).

## Overview

EnergyVision sells a "Goedkope stroom" family of residential electricity cards; the
integration tracks these:

- **GSDYN** ("Goedkope Stroom Dynamisch", Flanders) - a quarter-hourly spot-indexed dynamic product.
- **GS3JV** ("Goedkope stroom 3 jaar vast", Flanders, and from November 2026 "Électricité
  bon marché 3 ans fixe", Wallonia) - a flat 3-year fixed rate.
- **GS5JV** ("Goedkope stroom 5 jaar vast" / "Électricité bon marché 5 ans fixe", Flanders
  and Wallonia, from November 2026) - the same fixed shape on a 5-year lock, on the same
  cards.
- **GS1JV** ("Électricité bon marché 1 an fixe", Wallonia) - the same fixed shape on a
  1-year lock, off a French card. The listing's script ends it with October 2026, so the
  contract is withdrawn from 1 November 2026 (`withdrawn`): households on it keep its last
  card and the picker marks it †.
- **GS1800V** ("Goedkope stroom met 1.800 kWh vast", all three regions) - the tiered
  shape: the year's first 1.800 kWh at 10,60 c€/kWh and the remainder on
  `1,12 x Belpex-RLP-M + 20 EUR/MWh`. All three cards price that leg identically; only
  the standing charge differs, and only in Wallonia, whose card prints its own (see below).
- **GSVI3** ("Goedkope stroom met vaste injectieprijs 3 jaar", Flanders) - the same shape
  on a 1.000 kWh tranche at 9,54 c€/kWh with a `1,15` coefficient, and a feed-in price
  fixed for the term instead of indexed.
- **GSLP** ("Goedkope stroom + Laadpunt", Flanders) - the 1.000 kWh tranche again, with the
  charging point's much larger 410 €/yr standing charge.
- **GGS** ("Goedkope groene stroom", Flanders) - the 1.000 kWh tranche, counted during the
  solar hours and settled by Voordeelzekerheid, on GS1800V's `1,12 x Belpex-RLP-M + 20
  EUR/MWh` and 50 €/yr. Cards from October 2026, supplied to existing customers and absent
  from the listing's script; the card is found by its name like the rest. November's
  first upload printed 9,54 c€/kWh for the tranche, its reissue (`_0`) 11,66, which the
  newest-upload walk reads; October's card prints 9,54.
- **GS** ("Goedkope stroom", Flanders) - the original tiered product, withdrawn from
  October 2025 and read off its last card alone: see
  [The withdrawn Goedkope stroom (GS)](#the-withdrawn-goedkope-stroom-gs) below.
- **GRS** ("Groene stroom", Brussels) - the same monthly index with no tranche in front of
  it, so it bills `1,12 x Belpex-RLP-M + 38 EUR/MWh` from the first kWh. Brusol's own
  product and the one any Brussels household can sign, where GS1800V asks for
  EnergyVision/Brusol panels on the roof. The ranking leaves GS1800V out in Brussels, and
  GGS everywhere, for that reason (`Contract.existing_customers`).

A product is published once per region, one card each (`-nl` for the Flemish cards,
`-WAL-fr` for the Walloon one, `-BXL-nl` for the Brussels ones), so `_ContractDef`
(`providers/_energyvision_contracts.py`, the registry) carries a
`_CardDef` per region and derives `regions` from its keys; `fetch` rejects a region the
contract is not sold in, naming the regions it is. Most products are sold in one region,
but GS1800V is sold in two. The Flemish and Walloon publications share no wording, so the
Walloon card has its own parser set (the `*_fr` helpers) rather than bilingual alternations
- see [Wallonia](#wallonia-gs1jv) below. The Dutch Brussels card is the opposite case and
needs no parser of its own for the energy leg - see
[Brussels](#brussels-is-published-as-brusol-on-another-site) below. Gas (GSG / GS1JVG) stays out
of scope, and so do GSEZ / GSEZLP: they are tiered like the three above but also price
self-consumed solar ("Groene stroom uit zonnepanelen op je dak 20 €cent/kWh"), a third
energy leg with no representation in the model. `DISCOVER_IDS` (`providers/_energyvision_contracts.py`) lists all of
them so `discover()` only flags a genuinely new code. Group buys are not in it: the listing
names them apart, by partner rather than by product code (the iChoosr GRSO cards of May to
July 2026 among them), and `discover()` reads none.

EnergyVision publishes its cards as PDFs named `EV-<MMYY>-<CODE>-<lang>.pdf` under
`/sites/default/files/inline-files/` (`_ContractDef.file_name`; the withdrawn Goedkope
stroom's are `EV-GS-<MMYY>-01.pdf`). The filename carries the pricing month
(`EV-0726-GSDYN-nl.pdf` = July 2026) and the Drupal CMS adds a dedup suffix to a card
uploaded again (the fixed card ships as `EV-0726-GS3JV-nl_0.pdf`), so the plain name can
be a draft. Since 30 October 2026 the tariefkaart listing
(`_LISTING_URL = https://www.energyvision.be/nl-be/tariefkaart`,
`providers/energyvision.py`) links no card: its script,
`/sites/default/files/ftp/tariefkaarten-new.min.js` since 25 November 2026
(`tariefkaarten.min.js` before), builds the names for the month and shows the newest
upload that answers. Its 25 November version also shows a later version of a card, filed
as `-N` with an optional DDMM suffix for the day it is sold from, off an index of the
site's documents rather than by name, and the integration reads them off the same index
(see "Later versions" below). The fetch finds a card's first version the same way, by
name, and reads Brusol's cards off the pages that link them. Since the script's version
of 2 November 2026 it asks Drupal's upload folders first, the delivery month's and then
the month before's, and `inline-files` last, taking the first folder that holds an
upload: on 3 November the inline copy of the Flemish 1.800 kWh card was gone, and the
card corrected on 2 November (a 35 EUR welcome credit where the 30 October drafts say
50) sat in `2026-11` alone. The fetch asks the same folders in the same order from
November 2026 (`_UPLOAD_FOLDERS_FROM`); the months before were sold off `inline-files`,
and the upload folders hold their drafts too, so they are still asked there alone.

```
config (contract_id) -> fetch(): HEAD EV-<MMYY>-<CODE>-<token>.pdf, _0, _1, ...
                                    |
                                    v
                             fetch_pdf_text_layout() -> layout text
                                    |
                                    v
                             parse_snapshot(contract_id, ...) -> SupplierSnapshot
```

The `publication_label` is a lowercased "month year" string ("juli 2026") from the card
header via `_publication_label` (`providers/energyvision.py`).

## Contracts

The contracts are declared in the `EXTRACTOR`, built from `_CONTRACTS`. Each carries one
`_CardDef` per region it is sold in, and the card, not the contract, says which filename
token, which site and which archive layout that region's publication uses:

| contract id | label | TariffKind | code | region → token | quarter_hourly |
| --- | --- | --- | --- | --- | --- |
| `energyvision_dynamic` | EnergyVision Dynamisch | dynamic | GSDYN | flanders → `nl` | True |
| `energyvision_fixed_3y` | EnergyVision 3 jaar vast | fixed | GS3JV | flanders → `nl`, wallonia → `WAL-fr` | n/a |
| `energyvision_fixed_5y` | EnergyVision 5 jaar vast | fixed | GS5JV | flanders → `nl`, wallonia → `WAL-fr` | n/a |
| `energyvision_fixed_1y` | EnergyVision 1 an fixe (withdrawn 2026-11-01) | fixed | GS1JV | wallonia → `WAL-fr` | n/a |
| `energyvision_tiered_1800` | EnergyVision 1.800 kWh vast | spot_monthly | GS1800V | flanders → `nl`, wallonia → `WAL-fr`, brussels → `BXL-nl` | n/a |
| `energyvision_fixed_injection_3y` | EnergyVision vaste injectieprijs 3 jaar | spot_monthly | GSVI3 | flanders → `nl` | n/a |
| `energyvision_laadpunt` | EnergyVision Laadpunt | spot_monthly | GSLP | flanders → `nl` | n/a |
| `energyvision_goedkope_groene_stroom` | EnergyVision Goedkope groene stroom | spot_monthly | GGS | flanders → `nl` | n/a |
| `energyvision_groene_stroom` | EnergyVision Groene stroom | spot_monthly | GRS | brussels → `BXL-nl` | n/a |
| `energyvision_goedkope_stroom` | EnergyVision Goedkope stroom (withdrawn 2025-10-01) | spot_monthly | GS | flanders, not in the file name | n/a |

Contract ids carry no region token, per the project convention: the region lives only in
the keys of `cards`, which `regions` is derived from. The Walloon product is a separate
contract rather than the Flemish one in another region because it is a different product
(a 1-year lock, not 3). GS1800V is the opposite case: the same product in all three
regions, so it is one contract with three cards.

### Brussels is published as Brusol, on another site

EnergyVision sells in Brussels under the **Brusol** brand, on `brusol.be`, and nothing on
`energyvision.be` links to it. Two consequences worth knowing before hunting for a card:

- A Brussels card is never on the tariefkaart listing. Brusol has no equivalent listing
  either: each product's current card is advertised on the page you sign up for it from
  (`_BRUSOL_GS1800V_URL`). Its archive page exists but stopped being updated in May 2026
  and lists every product Brusol has ever sold, so it is the wrong page for both jobs.
- The Brussels cards are published in both languages and the **Dutch one is worded exactly
  like the Flemish card of the same product**, down to the energy figures. So `-BXL-nl` is
  the card this module reads and `_extract_tiered` parses it unchanged; the `-BXL-fr`
  variant would have needed a French parser set for nothing. Only the network row and the
  tax block are the region's own.

`quarter_hourly=True` on the dynamic card (`providers/_energyvision_cards.py`): it bills "op
kwartierbasis" on the Day-Ahead EPEX SPOT Belgium 15-minute curve, so the live price table,
next-slot sensor and cheapest-window service keep the native 15-minute slots. YTD billing
stays hourly. Both fixed contracts set `spot_indexed_injection` and the dynamic one does not:
its energy formula already collects the ENTSO-E key, while the fixed cards' injection indexes
on a MONTHLY mean that still needs spots the energy leg never fetches. The flag is about which
leg pays for the key, not about whether the index is hourly.

## Fetch strategy

### Find + download (`fetch`, `_current_upload`, `_resolve_card_url`)

`fetch` (`providers/energyvision.py`) looks the contract's card up by region, refusing a
region it is not sold in. A card with no `index_url`, every card on the EnergyVision site,
is found by name as the listing's script finds it. `_current_upload` asks `_newest_upload`
for this month's plain name in each folder `_archive_card_urls` names, in turn, until one
holds an upload: the name, `_0` and `_1` with HEAD requests, keeping the newest that
answers, then from `_1` on each next one while it answers, up to `_MAX_SUFFIX` (`_9`,
the script's limit). The script's 25 November version keeps that rule for group buys
and walks a card up from its plain name while each next upload answers, which finds the
same newest upload unless one between two others is missing. With none for this month it takes last month's
card, which the listing shows until the new one is up, and with neither the fetch fails
as the 404 every name answered, which reads as a card missing: the entry is told its card is
not out, and one on a withdrawn product keeps its last card. The month is Home Assistant's, where the script takes Brussels'. A HEAD failing for another
reason than a 404 or a 410 raises, so a site that is down fails the fetch as transient
rather than as a month without a card.

A Brusol card is linked from its signup page: `_resolve_card_url` GETs the card's
`index_url` and regexes every
`href=".../sites/default/files/<any path>/EV-<4 digits>-<CODE>-<token>...pdf"`, keeping the
one whose `EV-<MMYY>` names the latest month. A page can link more than one: from October
2026 Brusol's signup pages link last month's card in the form's consent checkbox, ahead of
the current card on the button, and the first match was September's. The `[^"]*` before
`.pdf` tolerates the Drupal `_0` dedup suffix; the site prefix is optional, so a
site-relative href reads too; whitespace is allowed before the closing quote because
Brusol's October 2026 page ended the gas card's href in a space; and the directory is not
anchored because Brusol files each card under the month it uploaded it. The host is held to
the page's own (`on_page_site`, `_links.py`): every card Brusol's pages have linked sits on
`www.brusol.be`, so a link to any other host, even over https and for a newer month, is one
a changed page carries and is not followed. A page whose only links leave its site reads as
"no listing entry". The card's name is looked for ahead and the href then read to its last
`.pdf` once (`_card_href_re`), so a value naming the card over and over costs its length.
Either way the card
is layout-extracted with `fetch_pdf_text_layout` (the layout extractor keeps column
alignment, important for the DSO table), then parsed.

The page can lag the upload. On 1 October 2026 Brusol's pages still linked the September
cards while the October ones had sat in its `2026-09` folder since the day before. So when
the linked file's `EV-<MMYY>` names a month before the running one, `fetch` first asks
`_archived_card`, the lookup `fetch_for_month` uses, for the running month's card, then
for last month's when the link is older still, and serves the linked card only when
neither is filed or that lookup fails.

### Later versions (`_energyvision_index.py`)

A later version of a month's card is a new product version for the households signing
from its day: the Flemish 1.800 kWh card of December 2026 went up again on the 4th as
`EV-1226-GS1800V-nl-2_0412_1.pdf`, its welcome discount 0 EUR where the first version's is
35, its prices the same. Only the listing's document index finds such a file: the script
holds a snapshot of the site's documents (`docSnapshot`, `max` and `files`), and the ids
after it are asked eight at a time at `/nl-be/document/<id>`, each redirecting to its file,
until twelve in a row answer nothing. `index_files` keeps the snapshot and the documents
walked for the process, as the script keeps them in the browser: it walks again at most
once an hour (`_WALK_TTL_S`), from the last document it found on, about twelve HEAD
requests when nothing is new, and reads the script again once a day (`_SCRIPT_TTL_S`),
walking again from the snapshot then: an id walked before may name another file, or none,
and the snapshot's own files win over a walk's for their ids. Under a rebuilt snapshot a
walked card of a month it covers that it does not name is dropped, as taken down or
replaced, and so is an id still to be asked under it (`_under_the_snapshot`); a later
version of a month its window has moved past is kept, since nothing would find it again. A script listing no product (`listed_products`, each `code` and
`lang` of `PRODUCT_RE`, the pattern `_listed_codes` reads the catalogue with too) is not
read; only a listed product is looked up in the index (`index_of`), since the snapshot
holds the listed products' documents alone and an unlisted one's later version, seen past
it, would be lost once the script is built again: Goedkope groene stroom (`GGS`) is found
by name only: the products are taken before the snapshot is checked, so once a script
was read an index that fails does not fail it, and the list is read again with the
script's daily read even where no listed card asks. A
card's name is read off the file's name alone, in a path of at most 512 characters
(`card_name`): tried from every `/EV-` of a long path, the script's pattern took the square
of its length.
The script must be on `www.energyvision.be` and every document's redirect is held to it; a
file outside `/sites/default/files/` or not named as a card is dropped. Only a 404 or a 410
says no document is filed at an id (`_MISSING`): any other refusal, a 403 or a 429, or a
timeout, counts towards the misses that end the walk but is asked again at its end, and a
document found then walks on from it. The ids that failed are kept with the index
(`_Held.pending`), so a walk cut off by a card's time budget does not lose them: the next
walk asks them again after walking on, before it counts as complete, and an id it answers
on its way is asked no more. One failing again with a document found after it is passed
over and asked again by the next walk; one past the last document found leaves the walk
short of where they end, so the walk fails. A document whose redirect leaves the site's
hosts is refused, as every hop is, and counts as a document that is no card (`_OFF_SITE`),
and so does a page in place of a file; a redirect refused for anything else, to http or to
the LAN, fails the walk. A batch of failures and pages alone fails it too where the
snapshot's last document answers no better (`_answers`): the site is down, or answers every
address with one page. A document is waited for 10 s (`_DOCUMENT_TIMEOUT`) and the whole
read 60 s (`_READ_BUDGET_S`), since the probe runs it inside the tick and at setup; a walk
cut off there goes on from the last document found. The browser's script counts every refusal as missing, which ended a walk
early, or passed over a card for good, on a 429. The walk goes no further than three
thousand ids past the snapshot (`_MAX_WALK`), all walks together. The index counts
as read once a walk has run to its end (`_Held.complete`): a walk cut short holds part of
what came after the snapshot, and a version past the cut would read as none. Until then a
read raises, and for the few seconds after a failure ends (`_UNREAD_RETRY_S`, the cards of
one tick asking together) it raises what that failure did, so a network error stays one that
passes and a retry a little later, as the live check and the card archive make, reads
again. Once read, a read that fails leaves the index
held, served until the next is due. `build_index` keeps per month, product, language and
version the newest document, a dated name over one without, as the script does.

`later_version` gives the version after the first in force on a day: the highest up from
the second, a dated one only from its day in its month. `_current_upload` takes it over
the first for today's card, and the probe key moves with it. An index that cannot be read
fails the fetch rather than leave the first version in its place: the entry keeps the card
it holds and the card archive the row it has, since the first version, read on a day a
later one is in force, would have been filed as that month's card. The probe answers None
then, and the TTL takes over. `fetch_for_month` reads a month as the listing showed it when
it closed, the version in force on its last day, or today's in the running month, and the
first version's uploads where it has none; an index that cannot be read raises there too,
so the month cache asks again. `fetch_on_day` (`EXTRACTOR.fetch_on_day`) gives the card a household signed on,
by the day it says or else the day its supply began in that month,
for a month with a later version: the first before its day, else the one in force; a
month with one version answers None, so its card stands, and a failure raises, so the
signing day is asked again. The day printed beside a later version's product name
("V04/12/2026") is taken out before the card's validity is read (`_VERSION_STAMP_RE`),
since `parse_valid_until` would read it as the day the card runs to. A Brusol card, and a
product named another way (`_ContractDef.file_name`), is not looked up in the index
(`indexed_as`). The card archive's replay reads no listing: inside `replayed_index`, which
`scripts/archive_cards.py` enters for an EnergyVision row (`_row_index`), the index is the
cards the row was read on, so a row read on a later version reads it again and one read on
the first does not meet a version found since.

### Probe

`EXTRACTOR.probe` = `probe` (`providers/energyvision.py`). For a card found by name the key
is the current card's URL and `Last-Modified`, from the same walk as the fetch, so a new
month and a card uploaded again both move it and the coordinator re-fetches then rather
than on the time-based TTL; the listing's own ETag no longer moves with a card. A walk that
fails gives `None`. From January 2027 the feed-in card's URL and `Last-Modified` follow in
the key, since it is uploaded on its own.

For a Brusol card it is a cheap `head_freshness_key` HEAD on the card's own `index_url`
(ETag / Last-Modified), but Brusol's pages are Drupal dynamic pages and send neither
header, so a **Brussels entry has no probe key and falls back to the 24h TTL**, the path
Engie and Luminus take. `probe` returns `None` to say so, which is the documented way of
saying it; it does not refetch the card every tick.

### Discover + archive

`discover` (`providers/energyvision.py`) returns the product codes advertised, which
live_check diffs against `DISCOVER_IDS` to flag a new SKU or a product gone. EnergyVision's
own come from `_listed_codes`: the listing names the script it draws its cards with
(`_SCRIPT_SRC_RE`), and the script's catalogue holds one `{code:"...",...}` object per
product (`_PRODUCT_RE`). A product of Flanders or Wallonia with no `end` month is sold, and a
Walloon code drops its `-WAL` (`GS1JV-WAL` is the `EV-<MMYY>-GS1JV-WAL-fr.pdf` card); the
business products (`zakelijk`) and the group buys are left out. The script is the one the
listing names, so a renamed one is followed rather than an old copy read, as long as it
stays on the listing's site (`on_page_site`, as for Brusol's cards). A listing, a script or a
Brusol page that does not read, or a script named on another host, gives no code at all, which
the live check reports as a failed discovery: the codes of the other site alone read as this
one's products being gone (issue #230).
Brusol's codes come off every page a registered card is advertised on; the token
alternation is built from the registered cards rather than written out, so a card added
with a new token extends the check with it. Only pages advertising CURRENT cards are read:
Brusol's archive page would report every product it has ever sold as a new SKU.

`fetch_for_month` builds the archived URL rather than scraping, through
`_archive_card_urls`:

| card | layout | candidates tried |
| --- | --- | --- |
| EnergyVision (`nl`, `WAL-fr`), from November 2026 | upload folders, then the flat folder | `<delivery month>/…`, `<delivery month - 1>/…`, then `inline-files/…` |
| the same from January 2027 (`nl`, `fr`) | the same places, each asked for `fr` and then `WAL-fr` | the same |
| EnergyVision (`nl`, `WAL-fr`), before | one flat folder | `inline-files/EV-<MMYY>-<CODE>-<token>.pdf` |
| Brusol (`BXL-nl`) | filed by UPLOAD month | `<delivery month>/…` then `<delivery month - 1>/…` |

Brusol's upload month is usually the month before delivery and sometimes the delivery month
itself: measured over March to September 2026, the April card sits under `2026-04` and the
May one under `2026-04` as well, so one candidate would lose a month and both are tried.
The delivery month's folder goes first because a card in both was uploaded again there:
the August 2026 cards in `2026-07` are the drafts with the old levy block. Each candidate
is then walked for its reissues, newest first (see Month archive). A
month before the product existed answers Drupal's HTML 404, which `fetch_pdf_text_layout`
rejects on the magic bytes, and that becomes "no archive here". Every card prints its
validity, so `archive_validity_check`'s authoritative tier applies in both regions; a
candidate that turns out to hold another month's card is skipped rather than ending the
search.

## Parsing

`parse_snapshot` (`providers/energyvision.py`) dispatches on the contract kind
(dynamic -> `_extract_dynamic`, fixed -> `_extract_fixed`) for the energy + injection legs,
and shares `_extract_dsos` + `_extract_taxes` across both cards (their DSO and tax tables
are identical). `_NUM = r"([\d]+(?:[.,][\d]+)?)"` accepts both decimal separators; a
dot-decimal re-render must not truncate a mandatory value.
`test_dot_decimal_render_matches_comma` pins that a comma card and its dot-replaced twin
parse identically. The unit after a figure is `_CENT` (`providers/_energyvision_cards.py`):
the euro sign and the blanks after it are one optional piece, shared by every `€cent/kWh`
row of both languages.

## The cards of January 2027

From January 2027 (`FEED_IN_CARDS_FROM`) a card is read by
`providers/_energyvision_2027.py`. `_read_card` takes the plain text of a card named for
that month or later and asks `is_2027_card` for its table page; one still in the older
layout, as Brusol's may be, is laid out and read as before. What changed on the cards:

- **Feed-in** is on a card of its own, `EV-0127-<code>-<lang>.pdf` beside the product's:
  `INJDYN` for GSDYN, `INJV` for GSVI3 (4,00 c€/kWh for 3 years, filed as `INJV-NL`) and
  `INJVAR` for the rest, with an `INJVAR-fr` for Wallonia. It has to name its product and the
  product card's month. None of them prints a yearly fee. The dynamic one's "je krijgt
  minstens 1 €cent/kWh (per maand)" is held to a month's mean, which a floor per quarter
  hour would overpay, so no `minimum` is set and a month under it is credited short.
- **Green cost** is inside the printed price: "Dit tarief is incl. WKK en GSC", "Ce tarif
  comprend les coûts certificats verts". `_energy` takes the levy table's figure back out of
  the printed price and the tax overlay carries it with `renewables_signed`, so a contract
  of January keeps its own figure and an older one pays it once beside its own price. The
  formulas are printed without it ("Ook de bijdrage voor groene energie en/of
  warmtekrachtkoppeling komt erbij"): 20,44, 20,89 and the Walloon 21,89 c€/kWh give one index,
  141,2 EUR/MWh, only with the cost on top. A card that does not say its price includes the
  cost is refused, but for **the Dutch GS3JV and GS5JV cards** (`_Words.unsaid`), which only
  have the "komt erbij" sentence that GSDYN, GS1800V and GSVI3 print beside "incl. WKK en
  GSC". Their 19,95 and 18,45 c€/kWh are December's 18,40 and 16,90 plus 1,554, and the
  French cards of both products say it is included.
- **Index names**: "EPEX Spot Belgium/Belpex H" is the hourly day-ahead price, weighted "met
  een RLP" that GSVI3, GSLP and GGS define as the mean of the Flemish grid operators' profiles,
  so what the cards called Belpex-RLP-M. "EPEX Spot Belgium/Belpex 15" is the quarter-hourly
  one ("de dagelijkse prijsnotering per kwartier").
- **One table page** for the three regions, in Dutch or French. Fluvius' data management fee
  comes first and the analogue meter's four columns last. `_WORDS` holds each table's
  heading with its columns and their units, so a column that moves is refused.
- **AIEG's network prices** on the Walloon cards are not those of the grid the CWaPE
  replaced its first 2027 one with on 10 December 2026: 11,10 c/kWh single for 11,60 with VAT, 82,43
  EUR/kVA for 87,09 and 20,43 EUR a year for 18,39. Those are the replaced grid's; the night
  rate and the Impact bands stand about 0,15 c above it and match neither. The other areas
  match. `_on_the_grid` names the year before's network (`network_year`) on every Walloon
  card from 2027 on, so a home there is billed the grid once it is read and the card's row
  until then.
- **Walloon names** lost their `WAL-` (`EV-0127-GS1800V-fr.pdf`), and the document index files
  them under the code the script still lists, `GS1800V-WAL`.

The text has blanks inside words and figures ("202 7", "1. 8 00 kWh"). The prose is matched
with every blank taken out, a figure held between the words before it and its unit after it. A
table row has to give its exact number of cells, so a split figure is refused rather than read
one column off. No card prints its index: `_require_index` refuses a formula that gives the
printed price at less than 20 or more than 600 EUR/MWh, which a unit ten times off does.

## Units: the dynamic card is EUR/MWh HTVA (Bolt axis, no c€/kWh trap)

The most important thing to get right. EnergyVision's dynamic card writes the formula as
`1,05 x Belpex per kwartier + 15 EUR/MWh` **(exclusief btw)**, with Belpex in **EUR/MWh** -
the same axis as Bolt / Frank, *not* energie.be's c€/kWh axis. The `+15` and `-15`
constants are stated in EUR/MWh, and the printed headline (12,63 c€/kWh incl. VAT) confirms
the scaling: `1,05 x 1,06 x Belpex + 15/1000 x 1,06` reconciles to the printed value at a
plausible annual-average Belpex. The coefficient `1,05` is a **dimensionless Belpex
multiplier**, so it is NOT scaled by 10 the way Frank's cents-output coefficient is -
applying the x10 would 10x the energy leg.

## Energy formula (GSDYN)

`_extract_dynamic` (`providers/_energyvision_cards.py`) does one `findall` with
`_DYN_FORMULA_RE` (`providers/_energyvision_cards.py`), which matches both the `afnametarief`
and `injectietarief` rows in the running formula sentence and keys them by group 1:

```
<afname|injectie>tarief ... : <factor> x Belpex per kwartier <sign> <base> EUR/MWh
```

The card quotes the formula ex-VAT while every printed price is VAT-inclusive, so the
energy leg is scaled to the VAT-inclusive basis (`vat_rate` then stays 0.0, matching Bolt /
Frank). `vat_multiplier(text, _VAT_RE)` reads the "6% BTW" header
(`providers/_energyvision_cards.py`). Converting EUR/MWh HTVA to the EUR/kWh basis applied
against the EUR/kWh spot:

```
factor = factor_pdf * vat          # dimensionless, NO * 10
base   = base_eur_mwh / 1000 * vat # EUR/MWh -> EUR/kWh, VAT baked
```

`test_dynamic_energy_factor` pins `1,05 * 1,06`, `test_dynamic_energy_base` pins
`15/1000 * 1,06`, and `test_dynamic_yearly_fixed_fee` pins the 50 EUR/jaar vaste
vergoeding.

## Fixed energy (GS3JV)

`_extract_fixed` (`providers/_energyvision_cards.py`) parses the "Groene stroom - vast tarief
13,57 €cent/kWh" row with `_FIXED_ENERGY_RE` (`providers/_energyvision_cards.py`). The fixed
rate is printed VAT-inclusive, so it is used as-is (`single = 13,57 / 100`), with the 75
EUR/jaar vaste vergoeding as `yearly_fixed_fee`. `test_fixed_energy_is_fixed_rates` and
`test_fixed_yearly_fixed_fee` pin both. From November 2026 the row drops the word "tarief"
("Groene stroom - vast 18,40 €cent/kWh"), which the pattern takes either way
(`test_the_november_2026_fixed_card_drops_tarief_from_its_energy_row`).

## Injection

Two shapes, one per contract:

- **GSDYN (spot).** `_extract_dynamic` reads the `injectietarief` row (`1 x Belpex per
  kwartier - 15 EUR/MWh`) into `InjectionRates(factor, base)` - the hourly `factor*spot+base`
  shape. Injection is VAT-exempt, so no VAT bake: `factor = 1,0` (as printed) and
  `base = -15/1000`. The coefficient is exactly `1,0`, which is why the extractor parses the
  injection row explicitly rather than copying Bolt's `factor < 1.0` row discriminator (that
  heuristic would miss it). `test_dynamic_injection_factor_is_one` /
  `test_dynamic_injection_base` / `test_dynamic_injection_current_is_none` pin the shape.
- **GS3JV (monthly).** The card's injection is indexed monthly (`0,6 x Belpex-SPP-M - 15
  EUR/MWh`) and it prints a figure that cannot be the delivery month's, because the card
  itself says *"De waarde van Belpex-SPP-M van de lopende maand is pas gekend aan het einde
  van de maand"*. `_spp_injection` parses the coefficients out of that prose and marks the
  leg `spp_indexed`, so the coordinator fetches the Synergrid profile and resolves the
  credit against the delivery month's own solar-weighted mean; the printed "Injectie –
  variabel 2,07 €cent/kWh" stays as `current`, the fallback for a month whose index is not
  out yet. `spp_indexed` is also what keeps the month coefficients away from the hourly spot
  (the 0.6.7-class latent-mispricing trap). VAT-exempt. The card's 1 c€/kWh guarantee is
  parsed too and lands in `InjectionRates.minimum`, which `_floor_injection` applies to the
  resolved monthly rate: April 2026 resolves to 0,25 c€/kWh and is lifted to 1,00.
  `test_fixed_injection_carries_the_spp_formula`,
  `test_fixed_injection_guarantee_is_parsed`,
  `test_fixed_injection_is_never_priced_per_hour` and
  `test_fixed_injection_resolves_the_delivery_month` pin the shape.

A missing injection row is fatal on the dynamic card ("could not parse dynamic injectie
formula", `test_missing_dynamic_injection_is_fatal`) rather than silently crediting 0.

## Taxes

`_extract_taxes` (`providers/_energyvision_overlays.py`) passes this card's anchors to the shared
`regional_tax_overlay` helper (`providers/_parse.py`), naming Flanders as the region whose
renewables field the levy lands in. The helper owns which rows may be missing; a lost
GSC/WKC row now reports "GSC/WKK levies" rather than the generic "tax block" this extractor
used for both. All card values are VAT-inclusive (the federal excise and energy fund
are VAT-exempt), so `vat_rate=0.0` is set explicitly (`test_taxes_vat_rate_zero`).

| overlay field | card row | regex | required |
| --- | --- | --- | --- |
| `federal_excise` | Federale accijns, Verbruik tussen 0 & 3.000 kWh | `_EXCISE_RE` | yes |
| `federal_excise_bands` | the four "Verbruik tussen" rows from that one, until July 2026 | `excise_tier_bands` (`_parse.py`) | no (None from August 2026) |
| `energy_contribution` | Energiebijdrage, until July 2026 | `_CONTRIB_RE` | no (0.0 from August 2026) |
| `flanders_renewables` | Kosten GSC en WKC geldig voor | `_GSC_WKC_RE` | yes |
| `energy_fund_eur_per_month` | Standaard tarief gedomicilieerd (EUR/maand) | `_FUND_RE` | no (0.0 default) |

Two EnergyVision-specific notes versus energie.be: GSC and WKC print as a **single combined
value** ("1,554 €cent/kWh"), not two rows to sum; and the energiefonds prints a domiciled
row (standard residential = 0 EUR/month) and a non-domiciled row (10,07) - the extractor
bills the domiciled one, and its regex anchors on "Standaard tarief gedomicilieerd" so the
"niet-gedomicilieerd" sibling cannot match. The federal excise uses the residential
0-20.000 kWh band (5,03288 c€/kWh). All c€/kWh values are divided by 100.
`test_taxes_flanders_renewables_combined_gsc_wkc`, `test_taxes_federal_excise`,
`test_taxes_energy_contribution` and `test_taxes_energy_fund_domiciled_zero` pin the block.

### Brussels

`_extract_brussels_taxes` calls the same helper with `region=REGION_BRUSSELS` and three
anchors:

| overlay field | card row | regex | required |
| --- | --- | --- | --- |
| `federal_excise` | Bijzondere accijns | `_FLAT_EXCISE_RE`, then `_EXCISE_RE` | yes |
| `federal_excise_bands` | the tier rows from the 0-3.000 kWh one, until July 2026 (the Walloon card's "Consommation entre" rows likewise) | `excise_tier_bands` (`_parse.py`) | no (None on the flat row) |
| `brussels_renewables` | Kosten Groene stroom | `_BRUSSELS_GREEN_RE` | yes |
| `energy_contribution` | Energiebijdrage, until July 2026 | `_CONTRIB_RE` | no (0.0 from August 2026) |

The energy fund is not looked for: Brussels levies none, that being Flemish, so it reads
zero because the levy does not exist rather than because a row went missing. The cards up
to July 2026 print the federal energy contribution (0,20417 c€/kWh) like the Flemish ones;
from August it is folded into the excise and the row is gone.

All the December 2026 cards but the Walloon fixed 3 and 5 year ones print October's
excise, 4,876 c€/kWh, where the law sets 4,4732 from November; the Flemish fixed 3 and 5
year cards printed 4,4732 in November and went back. The law's rate is billed (`resolve_federal_excise`), and the
stale figure is listed among the live check's known tax blocks (issue #196).

`_BRUSSELS_GREEN_RE` requires the literal "Kosten" in front, which is what keeps it off the
page-1 energy rows that name the same product without it.

## DSO overlay

`_extract_dsos` (`providers/_energyvision_overlays.py`) covers all eight Fluvius sub-areas via
`_DSO_ROWS` (`providers/_energyvision_overlays.py`). EnergyVision prints the area names in **upper
case** ("FLUVIUS ANTWERPEN", "FLUVIUS KEMPEN", ...), so the shared Title-case
`FLUVIUS_CARD_LABELS` map does not apply and this module carries its own:

| card label | canonical key |
| --- | --- |
| FLUVIUS ANTWERPEN | `fluvius_antwerpen` |
| FLUVIUS HALLE-VILVOORDE | `fluvius_halle_vilvoorde` |
| FLUVIUS IMEWO | `fluvius_imewo` |
| FLUVIUS KEMPEN | `fluvius_iveka` |
| FLUVIUS LIMBURG | `fluvius_limburg` |
| FLUVIUS MIDDEN-VLAANDEREN | `fluvius_intergem` |
| FLUVIUS WEST | `fluvius_west` |
| FLUVIUS ZENNE-DIJLE | `fluvius_zenne_dijle` |

Note Kempen -> `fluvius_iveka` and Midden-Vlaanderen -> `fluvius_intergem`: the card's
regional trade name is not the canonical key. `test_dsos_cover_all_eight_fluvius_subareas`
asserts all eight are present on both cards.
An area whose row does not read is left out of the table, on the Flemish and the Walloon
card alike. `fetch` then refuses a live card missing any of the eight, or a Walloon one
missing one of its five (`ExtractorError` naming the keys), rather than adopt it: a partial
table would be persisted and shared, and the entry on the missing area would fail every
tick with no Repairs card while the last good card was gone from the cache
(`require_every_area`, `_parse.py`). `fetch_for_month` holds the running month's card to
the same areas (`running_month_short_of_an_area`) and passes over one short of an area as
it passes over a card that does not read. A past month's card keeps its short table: its
energy is what the month is billed on, and the month cache bills the missing area on the
nearest card of the same calendar year that prints it (`_with_nearest_area`,
`snapshot_areas.py`). A table where no row reads at all raises, and so does a Brussels
card with no Sibelga row, its only area. `test_a_live_card_missing_a_dso_row_is_refused`
and `test_a_past_month_keeps_a_short_network_table` drop a row from the real cards.

The card prints two meter tables (`Vlaams Gewest Digitale Meter` then
`Vlaams Gewest Analoge Meter`); the parser slices to the **digital-meter** block between
`_DIGITAL_MARKER` and `_ANALOG_MARKER` (`providers/_energyvision_overlays.py`) - a modern SMR3
customer is on a digital meter - and reads the five columns:

```
capaciteitstarief -> capacity_eur_per_kw_year     (EUR/kW/year, no /100)  [col 1]
kWh-tarief         -> distribution_single          (c€/kWh /100)          [col 2]
excl. nacht        -> distribution_exclusive_night (c€/kWh /100)          [col 3]
databeheer         -> data_management_per_year     (EUR/year, no /100)    [col 4]
maximumtarief      -> network_ceiling_eur_per_kwh  (c€/kWh /100)          [col 5]
```

The maximumtarief is the VREG ceiling on the capacity and per-kWh network terms together.
`resolve_vreg_network_ceiling` (`providers/_resolve.py`) replaces the parsed figure with the
one on Fluvius's tariff sheet for the delivery year, put on the card's VAT basis, once the
sheet has been read; EnergyVision prints that same figure (34,72738 c€/kWh with VAT).

`transport` is always 0.0 (bundled into distribution, `test_dso_transport_is_zero`). The
analog-meter block (with its prosumer column) is skipped, so
`DsoOverlay.prosumer_eur_per_kva_year` stays `None`.
`test_dso_antwerpen_digital_meter_columns`, `test_dso_kempen_maps_to_iveka` and
`test_dso_midden_vlaanderen_maps_to_intergem` pin the columns and the two non-obvious keys.

## valid_until

`parse_valid_until` (`_validity.py`) is the shared best-effort validity parser. EnergyVision's
card says "is geldig voor het product ... van juli 2026", so the month name sits inside a
"geldig" validity-keyword window and resolves to the last day of the month
(`date(2026, 7, 31)`, `test_publication_label_and_valid_until`).

## The monthly cards (GS1800V / GSVI3 / GSLP / GGS / GRS)

Four of the five print the tranche and its remainder as two rows on page 1:

```
Groene stroom (<1.800 kWh - vast tarief)     10,60 €cent/kWh
Groene stroom (>1.800 kWh - variabel tarief) 18,03 €cent/kWh
```

The second figure is an illustration, not a rate. Footnote c says the printed prices are
computed "volgens methodologie Vlaamse Nutsregulator die een inschatting maakt op
jaarbasis", and footnote b gives what actually bills: `1,12 x Belpex-RLP-M + 20 EUR/MWh`,
quoted ex-VAT against a VAT-inclusive card, so the coefficients are scaled by the card's
own 6% the way the dynamic leg's are. The tranche's rate is printed inclusive and is used
as-is.

`_extract_tiered` carries both halves on a `SpotMonthlyRates` leg (`tier_kwh` / `tier_rate`
beside `factor` / `base`) rather than blending them, because which one a household pays
depends on its yearly volume, which is entry data and not card data.
`resolve_volume_tier` folds them together when the snapshot is read for an entry - see
[the pricing model](../pricing-model.md#volume-tiered-energy) for the algebra and for why
the blend is the annual bill exactly rather than an approximation of it.

The fold keeps what it did on the leg (`tier_formula_share`, the share of the year left on
the formula, and `tier_base`, what the tranche adds to the base), because the signing-rate
step's factor and base are the formula the card prints, not the blend. A pair typed there
is folded the same way (`_manual_energy_leg`), so typing the card's own pair changes
nothing and a negotiated one keeps the tranche; replacing the blend with it billed the whole
year on the formula, -24 to +104 EUR a year at 3.500 kWh. Edit settings shows the card's
pair beside the boxes (`_card_figures`), where it used to show the blend, which the card
prints nowhere (0,5766 and 0,0648 at 3.500 kWh), also to a household inside the tranche.

The index is the Flanders RLP curve: the card names "het rekenkundig gemiddelde van de
RLP-verbruiksprofielen stroom van de verschillende distributienetbeheerders van
Vlaanderen", and every Flemish sub-area shares one Synergrid curve, so the mean over them
is that curve. That is the same `rlp_blend="flanders"` Energy Knights Essentia bills on.
The GRS card names Belpex-RLP-M and Belpex-SPP-M without defining either and points at the
same published parameter page, so it inherits that blend rather than being given one; if
EnergyVision ever defines a Brussels profile, that is what changes.

### Wallonia publishes the tiered shape too

`EV-<MMYY>-GS1800V-WAL-fr.pdf` is the same product on the separate French publication, and
it needs the `*_fr` anchors in front of the same body, which is why `_tiered_legs` takes
its patterns as arguments: the two publications share no wording, and merging them into
bilingual alternations would cost each set the fail-loud guarantee it gives on its own
card. Three things are the Walloon card's own:

- **Its own standing charge.** Flanders and Brussels print 50 €/yr; the Walloon card was
  50 in March 2026, "Frais fixes 0 €/an" from April to September and 70 from October. Read
  off each month's card like any other figure, and a zero is a figure to read, not a row to
  treat as missing.
- **The blend is not readable off it.** It says only "les différents gestionnaires de
  réseau de distribution", naming no region, where the Dutch cards say "van Vlaanderen".
  Settled by the figures rather than the prose: EnergyVision publishes its Belpex-RLP-M
  month table in both languages and the two are identical value for value, so there is one
  index for the country and the Dutch card defines it.
- **The thousand is grouped differently.** The excise row reads "0 & 3 000 kWh" here and
  "0 & 3.000 kWh" on the 1-year fixed cards, same month and same rate. `_EXCISE_FR_RE`
  accepts either; pinned to the dot it lost the whole tax block on this publication, and
  with it every archived Walloon month of this contract. The tranche row followed in
  November 2026, "Électricité verte (<1 800 kWh – tarif fixe)" where October had
  "<1.800", so both tranche patterns read their bound through `_TIER_BOUND`, which takes
  the dot or the space.

The DSO table and the rest of the tax block are the ones the 1-year fixed card already
carries, so `_extract_dsos_fr` and `_extract_taxes_fr` read them unchanged, Impact bands
and all.

### GRS bills no tranche

Brusol's "Groene stroom" prints one variable rate and the same monthly formula behind it,
with nothing in front: `1,12 x Belpex-RLP-M + 38 EUR/MWh`, a 250 €/yr standing charge,
injection `0,6 x Belpex-SPP-M - 30 EUR/MWh` and no minimum, where GS1800V guarantees
1 c€/kWh.

It is also the one card in the registry whose standing charge is lower for a direct-debit
payer, up to the September 2026 card: "De vaste vergoeding bedraagt € 250 . Indien je kiest
voor domiciliëring dan krijg je een extra korting van € 20 , zodat je totale vaste
vergoeding € 230 bedraagt." The October 2026 card, in both languages, still marks "Vaste vergoeding
250 €/jaar (*)" but dropped the footnote, so it parses to no reduction. The registry flag
stays: the months up to September still bill on cards that print it, so the answer is
still needed.
`_direct_debit_discount` reads the REDUCTION rather than the reduced total, so it cannot
silently disagree with the standing charge beside it, and checks its own reading against
the third figure the same sentence states: a footnote that stops adding up is a re-render
this parser has misread, and billing a household a discount taken off the wrong number is
worse than billing it none. `Contract.direct_debit_discount` is what makes the config flow
ask, and the two halves are held against each other in
`test_the_registry_flag_and_the_parsed_reduction_agree`.

`_ContractDef.tranche` says so, and `_extract_tiered` takes it as an argument rather than
deciding from whether the row was found. That is the whole point of the flag: a GS1800V
card that stopped printing its tranche has drifted and must fail loud, not quietly bill
every kWh at the indexed rate. The live check asserts it both ways for the same reason.

Two per-card differences are worth knowing, because both broke the first parse:

- **GSVI3 fixes its feed-in price** ("Injectie - vast 4,00 €cent/kWh") and prints no
  Belpex-SPP-M formula, where its two siblings print "Injectie - variabel" and index the
  credit monthly. `_TIER_INJECTION_RE` accepts either word and `_spp_injection` then finds
  a formula or does not, so the flat card is not left indexed on one it does not carry.
  The card also says "Het injectietarief van 4,00 €cent/kWh ligt vast voor een bepaalde
  duur van 3 jaar", which sets `fixed_for_term`: a signing cohort keeps its own card's
  figure for the term.
- **GSLP words its GSC/WKC levy differently**: "Kosten GSC en WKC *bedragen* 1,554
  €cent/kWh" where every other card says "geldig voor". Same levy and same figure, and
  pinning one verb cost the laadpunt card its entire tax overlay. From November 2026 it
  spells the second certificate WKK ("Kosten GSC en WKK bedragen 1,554"), as the heading
  above it does, so `_GSC_WKC_RE` takes either spelling.

The allowance is stated per year and charged pro rata per day (footnote a), split 900/900
across a day/night meter and not applied to an exclusive-night register. The 900/900 split
does not reach the pricing engine, because footnote f's *Voordeelzekerheid* settles the
year so the full tranche lands at the flat rate whenever the volume allowed it; the
exclusive-night exclusion does, through `resolve_volume_tier`'s meter argument.

## The withdrawn Goedkope stroom (GS)

The original "Goedkope stroom" (issue #168) is a combined electricity and gas card for
Flanders, of which only the electricity is read. It was sold until September 2025: its
issues are `EV-GS-<MMYY>-01.pdf` in `inline-files`, the code first and a version after
("Versie EV-GS-1124-01"), for November and December 2024 and January, March, June and
September 2025, and October 2025 answers 404. So the contract carries
`withdrawn=date(2025, 10, 1)`, its own `file_name` and `last_card=date(2025, 9, 1)`.

`last_card` is the one card read. `fetch` and `probe` take the newest upload of it
(`_current_upload`; the plain name, `_0` and `_1` are byte for byte the same file, all of
1 September 2025), so an entry is priced from its first tick and needs neither the card
archive nor a card it held. `fetch_for_month` reads it for September 2025 and answers
`None` for every other month without asking the site, so each of those is billed on the
last card standing in, with its own month's index, federal levies and, from 2026, the
network of its year off Fluvius's sheet (`past_last_card`, `snapshot_resolve.py`). The
months of 2025 keep the card's own 2025 table.

The earlier issues are not read:

- 1124 and 1224 print the ten Fluvius areas before the merger (Gaselwest, Imewo, Intergem,
  Iveka, Iverlek, PBE, Sibelgas beside Antwerpen, Limburg and West), which match no
  network key one to one, in a table whose columns differ from 2025's: two data
  management columns and no maximumtarief. Read with today's reader, only Antwerpen,
  Limburg and West come out, each with 13,95 EUR a year read as a ceiling of 0,1395
  EUR/kWh, and 1124's "Kosten GSC en WKC geldig voor november 2024: 1,582" stops the tax
  block. Energy Knights refuses its 2024 cards for the same areas (`_ARCHIVE_HORIZON`).
- 0125 and 0325 print both network tables as pictures, with no text to read them from.
- 1224 and 0325 leave page 1's indicative prices, the feed-in figure and the welcome
  credit blank, and print their month nowhere in the text.
- 0625 reads, but its network table, tax block, tranche, formulas and standing charge are
  0925's figure for figure (compared on 7 November 2026), so reading it would change
  nothing June 2025 is billed on but the printed feed-in estimate, which the month's own
  Belpex-SPP-M replaces.

The price is the same on every issue, which is what makes one card enough: the year's
first 1.000 kWh at 9,54 c/kWh including VAT, "geldig voor 10 jaar", the rest on
`1,05 x Belpex-RLP-M + 15 EUR/MWh` excluding VAT, the feed-in on
`0,6 x Belpex-SPP-M - 15 EUR/MWh`, and 50 EUR a year. The same parser as GS1800V reads
them (`_extract_tiered`), and `resolve_volume_tier` folds the tranche in.

The terms are not the same on every issue, though. The 1 c/kWh floor under the feed-in,
condition 5, "Bij ons is zonne-energie nooit waardeloos ... dan garanderen wij in elk
geval 1 €cent/kWh", came with the June 2025 card: 1124, 1224, 0125 and 0325 list
conditions 1 to 4 and no floor. So the contract carries `feed_in_floor_from=date(2025, 6,
1)`, and `resolve_signed_feed_in_floor` (`signing_month.py`, wired into
`_resolve_snapshot`) drops the floor for a household whose signing month, the tariff card
month or else the contract start date (`_tariff_card_month`), is before June 2025. One
that signed from June 2025 on keeps it, and so does one whose signing month is not known,
since those are the terms of the card read. Every month and every path bills the entry
through the resolver, so the answer is the same on all of them.

A household supplied from June 2025 or later that signed before June, on an earlier card,
should set the **tariff card month** to the month it signed: a supplier switch takes about
a month, and with only the start date set the signing month reads as June or later and the
floor is credited although the card signed printed none.

The wording of the tranche also moved. 1124, 1224, 0125 and 0325 give it to "je
enkelvoudig tarief of je dag tarief (niet van toepassing op nacht en exclusief nacht
tarief)", and 0625 and 0925 to "verbruik tijdens de zonne-uren", the wording of GSVI3 and
GSLP. Two things in footnote a differ from GS1800V's, and the fold is inexact on both:

- **The tranche is not every register's.** It is the single or day register's on the
  issues up to March 2025 and the solar hours' from June 2025. The fold measures it
  against the entry's whole yearly volume and drops it on an exclusive-night entry. Both
  registers pay the one formula, so a day/night meter is billed exactly while the kWh the
  tranche counts reach 1.000 a year; under that, the tranche is credited to the other kWh
  too, (1.000 - those kWh) x (formula - 9,54) a year too little.
- **There is no Voordeelzekerheid.** GS1800V, GSVI3, GSLP and GGS settle the year so the whole
  tranche lands at the fixed rate whenever the volume allowed it; this card does not, and
  spreads the 1.000 kWh pro rata per day (1124, 1224 and 0125) or over the months on the
  solar profile (0325, 0625 and 0925). A month that uses less than its share loses the rest, which the
  fold does not see: it assumes the whole tranche used.

Page 1's 11,59 and 1,75 c/kWh are an estimate "volgens methodologie Vlaamse
Nutsregulator": EnergyVision's Indexatieparameters give that method's August 2025 values
as 89,891 EUR/MWh for Belpex-RLP-M and 54,235 for Belpex-SPP-M, and the parsed
coefficients give back 11,5949 and 1,7541 at them
(`test_the_formula_gives_back_the_printed_indicatives`). November 2024's 11,31 and 2,15
come back the same way from October 2024's 87,334 and 60,809.

No welcome credit is read off the card (see below).

## Welcome credit

Goedkope stroom is the exception: its last card prints "Eenmalige welkomstkorting 125 €
(*)", the figure for a household paying by direct debit, 105 otherwise, and each issue
printed its own, so with only the last read no credit is granted (`welcome_credit_eur`
`None`) rather than one off a card the household did not sign.

Four of the seven cards print an `Eenmalige welkomstkorting` above the standing charge:
180 EUR on GSDYN, 240 on GS3JV, 200 on GS1800V, 50 on GSVI3. `_welcome_credit` reads it
into `SupplierSnapshot.welcome_credit_eur`, and unlike the standing charge a missing row
is not an error: GSLP prints none, GGS's footnote f describes one with no amount, and the Walloon card carries footnote e describing the
credit while printing no amount for it, so there is nothing to grant.

Footnote e (d on the dynamic card and Brusol's Groene stroom) is the whole rule, and it changed in July
2026. It applies **only during the first subscription year for that product version**,
comes off **energy, the standing charge and the green electricity / WKK contribution
only**, never touches network tariffs, taxes or levies, and does not stack with other
promotions. When it is paid depends on the card:

| cards | when | cap |
| --- | --- | --- |
| November 2025 to March 2026 | *"De korting wordt pas toegekend na één ononderbroken jaar verbruik en wordt toegepast op de afrekeningsfactuur"*: a lump at the first anniversary | none stated |
| April to June 2026, on the cards that print an amount | the same lump | *"Indien de som van deze componenten lager is dan de vermelde welkomstkorting, wordt de korting beperkt tot maximaal het bedrag van deze som"* |
| July to September 2026 | *"De korting wordt toegekend pro rata per dag over de facturatie periode"* | the same sentence |
| October 2026 | the footnote names neither (the GS1800V card), or the pro-rata one without the cap | none stated |

The laadpunt card and Brusol's 1.800 kWh card kept the March wording a little longer, but
print no amount. `_welcome_credit_rule` reads the footnote alone, from its opening sentence to the next
footnote's letter, because the cards up to June also print "pro rata per dag" in footnotes
a and 4 (the 1.800 kWh allowance and energy sharing). The anniversary sentence makes the
card `welcome_credit_kind = "anniversary"`, anything else is pro rata, and the cap sentence
beside either sets `welcome_credit_lump_capped`. Pro rata covers the October GS1800V
card, which states no timing: it is the rule the cards before it stated. The other October cards keep the pro-rata sentence
without the cap and grant nothing. The anniversary lump's cap is what the first contract
year itself charged, from the start date to the day before the anniversary. That year
straddles 1 January, so no window the lump lands in holds it; the year-to-date walk and the
backfill walk it on its own (`lump_held_to_first_year`, `welcome_credit.py`, through
`first_year_charges`, `first_year.py`), stretching only the days they could not price, and
hold the lump to that figure in every window, so it keeps one value after the anniversary
and the months of that year add up to it. Measured on the window instead, stretched to a
year, a 200 EUR lump signed in May 2026 by a 1.000 kWh household came to 187,20 EUR in May
2027 against a first year of 171,73 and then moved every month. Once that year is over its
charges are kept on the coordinator for as long as the cards of its months and the profiles
it was priced on stay the same, rather than walked again on every tick to 31 December; not
from a walk a busy recorder did not answer in full, which is asked again on the next tick. A
quote of the coming year, which cannot walk a year that is not over, measures it on the year
it quotes. It binds only on a small connection.
The Walloon cards word the same rules in French (*"accordée après douze (12) mois complets
de consommation ininterrompue"*) but print no amount, so nothing reads them.

`_welcome_credit_eur` (`welcome_credit.py`) implements exactly that, and the year-to-date engine
subtracts it through the one finaliser every branch returns by. Four gates matter:

- **No contract start date, no credit.** There is no first year to place it in, so every
  entry that sets no date is unaffected.
- **It belongs to the product version signed.** EnergyVision moved this figure four times
  between March and September 2026 (300, 200, 250, 200), so the amount is read off the
  SIGNING month's card through `signing_month_snapshot`, not today's. A March cohort
  reading September's card would be credited 200 where its own card promised 300.
- **Credited on both sides of a comparison.** The compare page credits a card being quoted
  what a customer signing it today is granted over the coming year, and in the year-to-date
  column what it would have granted from the day the household's own contract is credited
  from (`credited_from`), while the household's own row carries whatever is left of its
  first year. Crediting one side only put the real bill beside alternatives priced as though
  the credit did not exist.
- **Existing customers get it too**, each time they choose a card: *"zowel verkregen bij het
  afsluiten van het contract door een nieuwe klant als door een bestaande klant"*. The year
  is the first *"voor deze productversie"*, so on a supply that began before the card typed
  it counts from that card's month (`Contract.renewal_credit_from`).

## Month archive

`fetch_for_month` builds a past month's filename, `EV-<MMYY>-<CODE>-<token>.pdf`. The plain
name resolves for every month a
product existed (measured across GSDYN / GS3JV / GS1800V / GSVI3 / GSLP for March to
September 2026), but it is the FIRST upload of that month's card. EnergyVision corrects a
card by uploading it again, Drupal files the reissue as `<name>_0.pdf`, then `_1`, `_2`,
and never removes the earlier files, and the listing shows the newest. The drafts differ:
GS3JV March 2026 prints 285 EUR of welcome credit on the plain file and 300 on the
reissues, April 200 against 250, July 230 against 240, and GS1800V Flanders August 200
against 250. So `_uploads_newest_first` walks the suffixes up with HEAD requests until one
is missing, at most `_MAX_REUPLOADS`, and the uploads are read newest first, the plain
name last; the first one `archive_validity_check` accepts for the month wins. The most
measured is eight reissues of one card (`EV-0126-GS1800V-nl_0` to `_7`).

Only uploads made while the month ran count: EnergyVision also uploads a month's cards
again after it has ended (every February 2026 card on 7 March, every January one on
2 February), and those are not what the month was sold on. On 1 April the Walloon March
1.800 kWh card went back to the plain file's 50 EUR standing charge where the uploads made
during March print none. What is read is therefore the card the listing showed when the
month closed, which is not always the one it opened with: the February GS3JV card printed
165 EUR of welcome credit until 11 February and 285 after. The cut-off is midnight in
Brussels at the end of the month, read
against each upload's `Last-Modified` (`head_or_raise` returns it); an upload the server
dates with no header is kept. A transient HEAD failure is raised like a failed download,
so the month is asked again rather than settled on a draft.

For a month before October 2026 the listing's script names the file it shows. Where that
file is not an upload of the month's own name, `_archive_card_urls` names it after the
month's own (`_LISTED`) and its uploads are walked the same way. GSVI3's January 2026 card
answers only as `EV-0126-GSVI3-nl PDF.pdf`, put up on 1 January, and its uploads of 5
January (twice) and 2 February; the last is the one the listing links and holds the same
file as the last of January. The month's own name answers 404. Without it January was
billed on the current card standing in, and a household that signed then read its signing
card off the current one, which prints no welcome credit where January's prints 100 EUR.
The script's May 2026 GSVI3 file, `EV-0526-GSVI&GSG-nl.pdf`, prints the month's own card
and then the gas card, and the version of 8 May it lists beside the May GS1800V card
("V0805", 300 EUR of welcome credit where the month's card prints 200) is one for
households signing from that day, which this module does not tell apart: neither is asked.
Nor are its names for 2025, which are not checked to read.

Rows the card archive filed `via archive` before this came from the plain file, and a
replay of the archive's stored texts reproduces them (its offline session answers 404 for
the reissues), so they move only when the month is fetched again. A row that read a
reissue replays on it: the offline session answers the HEAD for every earlier upload of
that card, so the walk reaches the one the row holds.

Each product has its own horizon and the site states none: GS1800V reaches back to March
2026, GSDYN only to June. A month before it answers Drupal's 404 page, which is HTML
rather than a PDF, so `fetch_pdf_text_layout` rejects it on the magic bytes and the
`except` turns that into "no archive here". Letting the 404 be the horizon keeps a
constant from going stale behind the site.

Archived months parse the WHOLE card, not just the energy block, which is what makes the
archive safe to wire at all: all six months from March to August 2026 come back with eight
DSO rows, a populated tax overlay and an injection leg. August is the month that would
have shown a gap, since that is when EnergyVision deleted the supplements sub-block and
flattened the excise, and `_extract_taxes` already tries the flat row before the tiered
one. `archive_validity_check` then cross-checks the served card against the month asked
for, on the authoritative `valid_until` tier, because a CDN serving the current card under
an archived name parses perfectly cleanly.

## Wallonia (GS1JV)

The Walloon card is a separate French publication, so it shares no wording with the two
Dutch ones: all ten module-level patterns above were verified to miss it. `parse_snapshot`
branches on the contract's regions into `_parse_wallonia`, which uses the parallel `*_fr`
helpers. Only `parse_valid_until` is shared unchanged, because the shared `_MONTH_NAMES`
map already carries the French months.

| What | Card wording | Result |
| --- | --- | --- |
| Energy | `Électricité verte - tarif fixe 13,57 €cent/kWh` | `FixedRates(single=0.1357)` |
| Standing charge | `Frais fixes 75 €/an` | `yearly_fixed_fee=75.0` |
| Injection | `Injection – variable 2,07 €cent/kWh` | `InjectionRates(current=0.0207)` |
| Federal excise *(to July 2026)* | `Consommation entre 0 & 3.000 kWh 5,03288` | `federal_excise=0.0503288` |
| Federal excise *(from August 2026)* | `Accise spéciale 4,876 €cent/kWh` | `federal_excise=0.04876` |
| Energy contribution *(to July 2026)* | `Contribution énergétique 0,20417` | `energy_contribution=0.0020417` |
| Green certificates | `certificats verts et ... cogénération ... 3,00 €cent/kWh` | `wallonia_renewables=0.03` |
| Connection fee *(to July 2026)* | `Redevance de raccordement 0,07500` | `region_connection_fee=0.00075` |

Seven things a maintainer needs to know about this card:

- **One flat energy rate.** The card prints no bi-horaire or exclusive-night energy price;
  `Compteur mono-horaire`, `Heures pleines/creuses` and `Exclusif nuit` appear only as DSO
  table column headers. So `peak` / `offpeak` / `exclusive_night` stay unset and every meter
  type bills `single`.
- **The standing charge can print above its row.** On the April, May and June 2026 cards
  the "75" of `Frais fixes 75 €/an` sits a few points higher than the rest of the row, so
  the layout text gives it a line of its own: `75`, then `Frais fixes €/an`. `_FEE_FR_RE`
  reads the figure on the row or alone on the line just above, for the fixed and the tiered
  Walloon cards alike (`test_wallonia_fee_printed_above_its_row_is_read`).
- **The 2025 cards print the network table from before Impact.** November and December 2025
  carry seven columns (mono, bi-horaire day and night, exclusive night, transport, data
  management, prosumer) and no Impact bands. `_extract_dsos_fr` reads that row when the
  ten-column one does not match, only where the row ends after its seventh figure, so a
  ten-column row is never read as one, and leaves the three bands unset
  (`test_wallonia_2025_network_table_reads_without_impact_bands`).
- **The Impact bands print in the REVERSE order to DATS 24.** EnergyVision lays the CWaPE
  3-band columns out cheapest-first (ECO | MEDIUM | PIC) while `dats24.py` parses
  PIC | MEDIUM | ECO off the very same regulated numbers. Copying that positional mapping
  swaps peak and off-peak distribution for every Walloon Impact user. Both the unit test
  and the live-check pin the order by value (`eco < medium < pic`) rather than by index.
- **Injection is month-indexed**, exactly like GS3JV and through the same `_spp_injection`
  helper: the French card states the identical `0,6 x Belpex-SPP-M - 15 EUR/MWh` and the same
  "connue qu'à la fin du mois" caveat, so the coefficients are resolved against the delivery
  month's solar-weighted mean and the printed figure is only the fallback. The 1 c€/kWh
  guarantee is monthly too and lands in `minimum`; `floor_at_zero` stays `False`, because it
  is a 1 c€ floor and not a zero floor.
- **The tax block has no GSC/WKC and no energiefonds**, but adds the CV quota cost and the
  connection fee. The CV cost is supplier-specific (EnergyVision prints 3,00 c€/kWh where
  DATS 24 prints 2,860 for the same month), so it is never cross-filled from a sibling card.
- **The August 2026 card rewrote the tax block** (issue #53). EnergyVision deleted the whole
  `Suppléments` sub-block and flattened the excise, on every one of its Walloon cards at
  once, so three of the four rows the parser required vanished:

  | Row | July | August | Handling |
  | --- | --- | --- | --- |
  | Excise | four tiers | one `Accise spéciale` row | flat first, tiered fallback |
  | Energy contribution | `0,20417` | absent | absent means the levy abolished on 2026-08-01, read as 0 |
  | Connection fee | `0,07500` | absent | billed as 0 **and flagged** |
  | Green certificates | `3,00` | `3,00` | still mandatory, raise on a miss |

  The connection fee is the awkward one: Wallonia still levies it and this card's own terms
  keep taxes and redevances "entièrement répercutables sur le client", so 0 is a stand-in and
  not a reading. Failing the fetch instead would strand the entry on its July snapshot, which
  still carries the abolished contribution and the superseded excise — about €12.60/yr of
  over-billing at 3500 kWh against roughly €2.60/yr under-billed by the missing fee. So the
  extractor bills 0, sets `TaxOverlay.region_connection_fee_unavailable`, and the coordinator
  raises the `connection_fee_missing` Repairs card so the gap is disclosed rather than silent.
  It clears itself when EnergyVision prints the row again. Peers that still print it (Engie,
  Mega, Bolt, OCTA+, DATS 24) keep reading it off their own cards, and **the rate is never
  hardcoded** — no regulated billing value is hardcoded anywhere in this integration.

**The January 2026 card's transport is billed as printed.** `EV-0126-GS1JV-WAL-fr` prints the
transport at 3,19 c€/kWh on every Walloon row, where every other card of January 2026, and
EnergyVision's own from February, prints 2,74, so January is billed 0,45 c€/kWh high. Network
figures are billed as each card prints them.

## Quirks and historical bugs (land mines)

- **Dynamic card is EUR/MWh HTVA (Bolt axis).** The `1,05` coefficient is a dimensionless
  Belpex multiplier scaled only by VAT - NOT by 10 like Frank. The base goes EUR/MWh ->
  EUR/kWh (`/1000`). Getting the axis wrong 10x's the energy leg
  (`providers/_energyvision_cards.py`).
- **Injection coefficient is exactly 1,0.** Bolt's `factor < 1.0` injection-row heuristic
  would miss it, so the dynamic row is parsed explicitly by label
  (`providers/_energyvision_cards.py`).
- **GS3JV injection is monthly, not spot.** It is `Belpex-SPP-M` (month-end). Emit the
  coefficients with `spp_indexed` so they resolve against the delivery MONTH's mean, and
  never let them reach the hourly spot (`_spp_injection`).
- **Month-versioned URLs + Drupal dedup suffix.** The card URL carries the pricing month and
  the CMS appends `_0`, `_1` and so on to a card uploaded again; walk the uploads as the
  listing's script does (`_newest_upload`), never take the plain name alone
  (`providers/energyvision.py`).
- **Upper-case Fluvius labels.** EnergyVision prints them in caps, so it needs its own
  `_DSO_ROWS` map, not `FLUVIUS_CARD_LABELS` (`providers/_energyvision_overlays.py`).
- **Two meter tables.** Slice to the digital-meter block before parsing DSO rows, or the
  analog rows leak in (`providers/_energyvision_overlays.py`).
- **GSC + WKC are combined; energiefonds is domiciled.** A single combined renewables value,
  and the domiciled (0 EUR/month) fund row is billed, not the non-domiciled one
  (`providers/_energyvision_overlays.py`).
- **Kempen and Midden-Vlaanderen map to non-obvious keys** (`fluvius_iveka`,
  `fluvius_intergem`).
- **A card costs its length.** Read as two runs of blanks either side of an optional euro
  sign, bracket or gap, a run of blanks after a figure or label was split between them in
  every way before the unit failed; a formula's factor and the VAT rate were tried from every
  digit of a long run; the dynamic formula's gap to its colon, the tranche row's gap to its
  bracket and the Walloon certificates row's gap to its figure ran past the next row name; and
  the listing's script path was read to its end again from every mention of the cards'
  folder. Each now reads its text once, so a crafted card of 100,000 characters takes
  milliseconds where it took seconds to minutes
  (`test_a_crafted_card_is_read_in_time_linear_in_its_length`, `tests/test_energyvision.py`).

## Test fixtures

The fixtures live under `tests/fixtures/`:

| fixture | represents |
| --- | --- |
| `energyvision_dynamic_jul.pdf` | the GSDYN "Goedkope Stroom Dynamisch" card, July 2026 |
| `energyvision_fixed_3y_jul.pdf` | the GS3JV "Goedkope stroom 3 jaar vast" card, July 2026 |
| `energyvision_fixed_3y_nov.pdf` | the same card for November 2026, its energy row without "tarief" |
| `energyvision_fixed_3y_wal_nov.pdf` | the GS3JV Walloon card, November 2026, its first month |
| `energyvision_fixed_5y_nov.pdf` | the GS5JV "Goedkope stroom 5 jaar vast" card, November 2026, its first month |
| `energyvision_fixed_5y_wal_nov.pdf` | the GS5JV Walloon card, November 2026 |
| `energyvision_fixed_1y_wal_jul.pdf` | the GS1JV "Électricité bon marché 1 an fixe" Walloon card, July 2026 |
| `energyvision_fixed_1y_wal_aug.pdf` | the same card for August 2026, carrying the rewritten tax block |
| `energyvision_fixed_1y_wal_apr.pdf` | the same card for April 2026: the standing charge's figure printed above its row |
| `energyvision_fixed_1y_wal_nov2025.pdf` | the same card for November 2025: the seven-column network table from before Impact |
| `energyvision_tiered_1800_sep.pdf` | the GS1800V card for Flanders, September 2026 |
| `energyvision_tiered_1800_feb.pdf` | the same card for February 2026 (the `_4` reissue the archive holds): a welcome credit paid at the anniversary |
| `energyvision_tiered_1800_jun.pdf` | the same card for June 2026: the anniversary lump with its cap |
| `energyvision_tiered_1800_bxl_sep.pdf` | the Brusol GS1800V card for Brussels, same month |
| `energyvision_groene_stroom_bxl_sep.pdf` | the Brusol GRS card, September 2026: the untranched shape |
| `energyvision_groene_stroom_bxl_jan.pdf` | the same card for January 2026, the archive's copy: the degressive excise table on a Brussels card |
| `energyvision_tiered_1800_wal_sep.pdf` | the GS1800V card for Wallonia, same month: the French publication of the tiered shape |
| `energyvision_laadpunt_nov.pdf` | the GSLP card for November 2026: the levy row spelled "GSC en WKK" |
| `energyvision_fixed_injection_3y_jan.pdf` | the GSVI3 card for January 2026, filed as `EV-0126-GSVI3-nl PDF_1.pdf` where the month's own name answers 404: a 100 EUR welcome credit |
| `energyvision_goedkope_groene_stroom_nov.pdf` | the GGS card for November 2026 as reissued (`_0`): 11,66 c EUR/kWh for the first 1.000 kWh |
| `energyvision_tiered_1800_wal_nov.pdf` | the Walloon GS1800V card for November 2026: the tranche bound grouped with a space, "<1 800 kWh" |
| `energyvision_tiered_1800_nov.pdf` | the Flemish GS1800V card for November 2026 as corrected on 2 November, filed in `2026-11` only: 12,72 c EUR/kWh for the first 1.800 kWh, a 35 EUR welcome credit |
| `energyvision_goedkope_stroom_sep2025.pdf` | the GS "Goedkope stroom" card for September 2025, its last issue, electricity and gas: 9,54 c EUR/kWh for the first 1.000 kWh and the 2025 network table |
| `energyvision_<product>_2027-01.pdf` | the cards of January 2027 by product, `_w` the Walloon ones, and their feed-in cards (`energyvision_feed_in_<kind>_2027-01.pdf`), read in plain text by `tests/test_energyvision_2027.py` |

Tests load the older ones through `fixture_text("energyvision_<...>.pdf", layout=True)`, matching
the layout-preserving extraction used in production. Both Walloon fixtures are kept on
purpose: the July one pins the tiered excise and the printed connection fee, the August one
pins the flat excise and the two absent rows, so a future parser change cannot silently
regress either card generation. The two GS1800V fixtures are the same month of the same
product in two regions, and `test_brussels_energy_leg_is_the_flemish_one_figure_for_figure`
compares them: it is what says the Brussels card may keep sharing the Flemish energy
parser, and it will fail the day the two publications diverge.

## When the card changes, look here

| symptom | likely culprit | why |
| --- | --- | --- |
| "could not parse dynamic afname formula" | `_DYN_FORMULA_RE` | the "formule (exclusief btw): ... x Belpex per kwartier ... EUR/MWh" wording or sign chars changed |
| Wrong dynamic per-kWh price | the EUR/MWh conversion in `_extract_dynamic` | EnergyVision switched Belpex units or the VAT treatment changed |
| "could not parse fixed energy price" | `_FIXED_ENERGY_RE` | the "Groene stroom - vast [tarief] ... €cent/kWh" label reworded |
| Solar credit wrong (dynamic) | `_DYN_FORMULA_RE` injection row | the "injectietarief" wording or sign dropped |
| Solar credit wrong (fixed) | `_SPP_FORMULA_RE`, then `_FIXED_INJECTION_RE` | the "x Belpex-SPP-M ... EUR/MWh" prose or the "Injectie – variabel ... €cent/kWh" fallback label reworded |
| Solar credit floored at the wrong value (fixed) | `_GUARANTEE_RE` | the "garanderen wij in elk geval ... €cent/kWh" clause reworded, so `minimum` goes unset |
| "EnergyVision: vaste vergoeding row not found" | `_FEE_RE` | the "Vaste vergoeding ... €/jaar" label reworded |
| Tax under/over-billing or "could not parse tax block" | `_extract_taxes` regexes (-209) | a levy row label or unit changed; energy fund is the only optional one |
| A DSO sub-area missing, or all DSOs missing | `_DSO_ROWS` and the row lookup in `_extract_dsos`; the "Digitale Meter" anchor | a label renamed or the section header changed |
| "HTTP 404 fetching ...: EnergyVision has no card ... for ... or the month before" | `_current_upload` | no card answers for this month or the last: the product was withdrawn, or the listing's script (`/sites/default/files/ftp/tariefkaarten.min.js`) builds its names another way |
| "the card does not say that its price includes the green cost" | `_Words.included` | the sentence under the price is gone or reworded; the Dutch GS3JV and GS5JV cards never had it (`_Words.unsaid`) |
| "HTTP 404 fetching ...: EnergyVision has no feed-in card ..." | `_feed_in_text`, `_ContractDef.feed_in_names` | the product's card is up without the feed-in card of its month, or that one is named another way |
| "EnergyVision: the formula gives its price at ... EUR/MWh" | `_require_index` | a formula of a 2027 card changed its unit, or was read off another product's text |
| "HTTP 404 fetching ...: EnergyVision has no card GS (nl) for 2025-09, its last" | `_current_upload` | Goedkope stroom's last card is gone from `inline-files`: an entry keeps the card it holds, else the card archive's row for September 2025 |
| "EnergyVision: no listing entry for card ..." | `_resolve_card_url` | Brusol's signup page markup or the `EV-<MMYY>-<CODE>-BXL-nl` filename scheme changed |
