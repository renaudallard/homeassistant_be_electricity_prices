# Provider framework

This document is the reference for the per-supplier extractor layer under
`custom_components/be_electricity_prices/providers/`. It covers the extractor
protocol (`SupplierExtractor` and its three callable contracts), every shared
dataclass that a snapshot is built from, the registry that the coordinator and
config flow read, and the shared PDF toolkit (`providers/_pdf.py`) that every
card-parsing provider builds on. The guiding invariant of the whole layer is
that no EUR value lives in Python source: every number in a `SupplierSnapshot`
comes from a live fetch of the supplier's own published tariff card
(`providers/base.py`).

Related docs:

- [architecture.md](architecture.md): where this layer sits in the whole integration.
- [coordinator.md](coordinator.md): who calls `fetch` / `probe` / `fetch_for_month`, and when.
- [pricing-model.md](pricing-model.md): how `compute_breakdown` consumes the dataclasses documented here.
- [config-flow.md](config-flow.md): how contracts and regions drive the setup wizard.
- [ci-and-testing.md](ci-and-testing.md): how `scripts/live_check.py` exercises every extractor daily.
- [glossary.md](glossary.md): Belgian-energy and HA terms used throughout.
- The per-supplier docs under [providers/](providers/) each document one concrete extractor.

## Layer overview

Each supplier is a self-contained module (for example `providers/bolt.py`) that
exposes exactly one top-level name, `EXTRACTOR`, of type `SupplierExtractor`
(`providers/base.py`). The module's job is to turn the
supplier's live publication (a PDF card, an HTML listing, or a small API) into a
`SupplierSnapshot`: the energy formula plus a network/tax/capacity overlay for
every DSO sub-area the supplier operates in. The coordinator then picks the one
DSO the user configured and hands the snapshot to `pricing.compute_breakdown`.

```
        supplier publication (PDF / HTML / API)
                     |
                     v
   providers/<supplier>.py   EXTRACTOR.fetch / probe / fetch_for_month
                     |  (uses providers/_pdf.py helpers)
                     v
             SupplierSnapshot  ── energy: EnergyRates
                               ── dsos:   {dso_key: DsoOverlay}
                               ── taxes:  TaxOverlay
                               ── injection: InjectionRates | None
                     |
                     v
   coordinator picks user's DSO + meter  ->  pricing.compute_breakdown
```

The registry (`providers/__init__.py`) is the only place that names all
suppliers; `get()` and `all_extractors()` are the two lookups the rest of the
integration uses.

## The extractor protocol

### SupplierExtractor

The registry entry for one supplier (`providers/base.py`). It is a frozen,
keyword-only dataclass.

```python
@dataclass(frozen=True, kw_only=True)
class SupplierExtractor:
    id: str
    label: str
    contracts: tuple[Contract, ...]
    fetch: SnapshotFetcher
    probe: SnapshotProbe | None = None
    fetch_for_month: ArchivedSnapshotFetcher | None = None
    one_card_for_all: bool = False
    may_pay_no_feed_in: bool = False
    def regions(self) -> frozenset[str]: ...
```

| Field | Type | Meaning |
| --- | --- | --- |
| `id` | `str` | Stable machine key. Stored verbatim in config entries and used as the `EXTRACTORS` dict key, so it must never change once shipped. |
| `label` | `str` | Human-facing supplier name shown in the config flow. |
| `contracts` | `tuple[Contract, ...]` | Every product this supplier sells; drives the contract-selection step. |
| `fetch` | `SnapshotFetcher` | Mandatory. Fetches and parses the current card into a `SupplierSnapshot`. |
| `probe` | `SnapshotProbe \| None` | Optional cheap freshness check; `None` means "no probe, use TTL only". |
| `fetch_for_month` | `ArchivedSnapshotFetcher \| None` | Optional historical fetch for time-correct yearly-cost billing; `None` means "no archive". |
| `archive_covers` | `Callable[[str, str, date], bool] \| None` | The contract, region and month `fetch_for_month` can answer for, where the supplier's archive does not cover them all: TotalEnergies keeps each product's cards from its own first month, and the parser reads them from January 2026 in Wallonia and from April 2026 for myDynamic in Brussels (`_card_kept`). Read through `month_fetcher`, which the month cache, the signing cohort, the comparison and the card archive's walk ask, so a month the archive does not cover is asked of neither archive. `None` covers every month. |
| `fetch_on_day` | `ArchivedSnapshotFetcher \| None` | The card in force on one day, for a supplier that issued more than one card within a month: the signing card of an entry, on the day it signed or, where it does not say, the day its supply began in that month (`signing_card.py`). Answers None for a month with one card, so the month's card stands, a None the store keeps; any failure raises, a card found that does not parse included, so the day is asked again. Bolt (`bolt.fetch_on_day`, its fixed cards of March 2026), EnergyVision (`energyvision.py`) and Mega (`mega.py`). |
| `settles_on_next_card` | `bool` | Set where `fetch_for_month` settles a month-indexed month on the card that follows it and flags it provisional until then (Aspiravi, Belvus, Cociter, Eneco up to November 2026, EBEM, Trevion, Mega, Engie), or on the supplier's own published index series (Elegant, Eneco from December 2026), or on the month's own card where the live capture of it is unsettled (Ecopower, whose definitive card prints the month's settled index and SPP). Luminus, TotalEnergies, Bolt, Elegant and the social tariff set it too, beside `settle_month`, which settles it in place instead. Only these are asked again about a closed month the card archive caught while it ran, at runtime and by the daily archive run; any other supplier answers with the same card, and asking cost the compare page a supplier fetch per candidate after every restart. |
| `settle_month` | `MonthSettler \| None` | Set where a month is settled IN PLACE (Luminus, TotalEnergies, Bolt, Elegant, the social tariff's feed-in): the card held for a closed month, live capture or archive answer, keeps every field and only its month-indexed rates are re-priced on the index the next card names (Elegant publishes it apart from its cards; TotalEnergies' names none, and its rates are solved for it; Bolt's variable cards are re-priced a quarter at a time, each register on the index the next quarter's card prints for it, `settled_registers`), with `index_realised` recorded (`providers/_settle.py`). `fetch_for_month` is then never asked to replace a held card, at runtime or by the daily archive run, because Luminus's archive serves a month without its campaign. TotalEnergies' next card is the live one while its month runs and the copy kept beside it after (`_card_url`), so a row caught while its month ran settles later too, at runtime and in the daily archive run, but for December 2025, whose next card was issued again at January's own index (`_REISSUED`), and a withdrawn product's last month settles on myComfort's next card (`_SETTLES_WITHDRAWN`). Provisional while the next card is not out, and at TotalEnergies while its feed-in card still names the month before, its feed-in card's monthly block is not read, or no two cards of the range are printed at one index (`_range_index`), the other leg settling meanwhile; a card misprinted or with its block unread settles its energy on the index two other cards agree on. |
| `quarter_indices` | `QuarterIndexFetcher \| None` | Set where a quarter-indexed card's index is published apart from the cards: every month the supplier lists, with its quarter's index and its own month's, in EUR/kWh. Eneco's Flex cards up to March 2023 bill the quarter's Belpex-RLP, which only its indexation document lists (`providers/_eneco_index.py`). A contract signed on such a card and billed on a month's card that is not quarter-indexed takes each month's value off that list (`quarter_indices.py`), held to the month's card: the month's own index on the list has to lie within 5 % of the one the card says the month settled at. Read at most once a day while a month asked is missing, every half hour after a failed read. |
| `month_registers` | `bool` | Set where a quarter-indexed card is billed each month on that month's own index per meter register (Bolt's variable cards): an entry with a day-ahead source has the card rebuilt on them (`month_registers.py`). |
| `may_pay_no_feed_in` | `bool` | Set where a card that prints no feed-in price can be one that pays none, and not one whose price is stated elsewhere: the social tariff and DATS 24. Its household gets no `feed_in_not_printed` notice and its ranking row no `NO FEED-IN` tag (`providers.feed_in_unstated`). |
| `one_card_for_all` | `bool` | Set where every customer on a product is billed the card of the month, whenever they signed: the social tariff, and Wase Wind, whose cards apply to the year of use. No signing card holds a price then and no signing rate is asked for (`holds_signing_card`, `providers/__init__.py`). |
| `deprecated_until` | `date \| None` | Set when the supplier has announced it is leaving the residential market: the date its contracts stop being supplied. Drops the supplier from the config flow's new-setup and compare pickers, and raises the `supplier_deprecated` Repairs card on every entry using it. Hiding takes effect as soon as the flag ships, ahead of the date, because you cannot sign up today for a contract being transferred away. The date itself is compared to the clock in two places once it passes: the coordinator stops asking the supplier for a card and swaps the Repairs card for the supply-ended variant, and the archive walk drops the supplier from its targets. |
| `deprecated_successor` | `str \| None` | Registry id of the supplier taking the contracts over; named in the Repairs card so the user knows what to switch to. It is only named when it has a contract in the entry's own region: a withdrawal names one successor nationally, while our coverage is per region, so an entry we cannot route anywhere gets the `supplier_deprecated_no_successor` variant instead of advice the config flow would refuse. |

A withdrawn supplier keeps working: `fetch` and `probe` are untouched, and
`providers.get()` still resolves it, so existing entries carry on pricing off the
supplier's card until it stops publishing. Only the pickers and the Repairs card
react. Do NOT filter withdrawn suppliers out of `EXTRACTORS` or
`all_extractors()` -- that would also hide them from the live-check's registry
diff and from every entry that still needs to price.

`regions()` (`providers/base.py`) returns the union of `Contract.regions`
across all this supplier's contracts. The config flow uses it to decide whether
a supplier should be offered for the region the user picked.

### The three callable contracts

The three callables share the first three positional arguments: an
`aiohttp.ClientSession`, plus two `str` arguments. By convention (used across
the concrete providers and the coordinator) the two strings are the user's
selected contract id and region, letting one extractor serve products that
differ per region. All three are defined as bare `Callable` type aliases so a
provider can implement them as plain module-level `async def` functions and
assign them to the dataclass fields.

#### SnapshotFetcher

```python
SnapshotFetcher = Callable[
    [aiohttp.ClientSession, str, str], Awaitable[SupplierSnapshot]
]
```

Defined at `providers/base.py`. The mandatory current-card fetch. It must
return a fully populated `SupplierSnapshot` or raise `ExtractorError`
(`providers/base.py`) on any fetch or parse failure. It never returns
`None`: a missing current card is an error, not an absence.

#### SnapshotProbe

```python
SnapshotProbe = Callable[
    [aiohttp.ClientSession, str, str], Awaitable[str | None]
]
```

Defined at `providers/base.py`. A cheap freshness key. The coordinator calls
it hourly and only re-runs `fetch` when the returned key changes from the cached
one. Semantics of the return value:

- A stable string that stays the same across calls means the cached snapshot is
  still valid (skip the expensive `fetch`).
- A different string means the card changed; refetch.
- `None` means the supplier has no probe path the coordinator can rely on
  (for example energie.be/Engie/Luminus API endpoints, replaced in place
  within the month). The coordinator then falls
  back to its time-based TTL.

Most PDF providers implement this by delegating to `head_freshness_key()` (see
[_pdf.py helpers](#the-pdf-toolkit-providers_pdfpy) below).

#### ArchivedSnapshotFetcher

```python
ArchivedSnapshotFetcher = Callable[
    [aiohttp.ClientSession, str, str, "date"], Awaitable["SupplierSnapshot | None"]
]
```

Defined at `providers/base.py`. Fetches the card that was published for a
specific `(year, month)` (passed as a `datetime.date`), so the yearly-cost flow
can bill each past month at its own historical rate rather than proxying every
month at the current rate. Return-value semantics:

- A `SupplierSnapshot` for the requested month when the archive resolves.
- An `ExtractorError` for a transient fetch failure (a timeout, a reset, a 5xx,
  an anti-bot 403, per `is_transient_fetch_error`). The month cache
  (`_snapshot_for_month`, `snapshot_months.py`) writes its retry marker only
  when the fetcher RAISES; a `None` is cached as the month's answer for the
  provisional TTL and, through a backfill, can reach the recorder. Every
  provider re-raises such a failure around its network calls, the way
  `dats24.py` always did.
- `None` when the supplier has no accessible archive for that month. This
  applies to the suppliers that overwrite their cards in place and keep no
  archive (Ecofix, Dots Energy; OCTA+ overwrites its live cards too, but its
  site's archive answers for past months, and TotalEnergies keeps each
  month's card beside the live one), the
  running month on a supplier that publishes in arrears (energie.be), and any
  month before the supplier's archive horizon (Engie's 2023 cards predate the
  layout its parser reads, energie.be's mid-2025 cards are page images). The
  month cache asks the repository's own card archive first for a closed month
  (`snapshot_months._archived_card_from_github`, fed daily by
  `scripts/archive_cards.py` and mirroring these archives, see
  [ci-and-testing.md](ci-and-testing.md)); `fetch_for_month` answers for a
  month the archive does not hold, and on `None` from both the current
  snapshot stands in as a proxy. Where the extractor sets
  `settles_on_next_card`, it is also asked over an archive row caught
  live on a card indexed on its own month (`_awaits_settlement`), since that
  row holds the estimate the card printed and the supplier's path is what
  settles the month on the next card: a settled answer replaces the row, one
  still provisional or a failure leaves the row billing but provisional, and
  so does `None` until the month after has closed too, since on the 1st a site
  can still show the month just closed as the running one; from then on `None`
  leaves the row as it is. An extractor with `settle_month` is never asked
  for a replacement: whichever tier gave the month's card, it is re-priced in
  place until its month-indexed legs carry `index_realised` and its feed-in
  figures per register, where the card prints them, `spp_settled`
  (`is_settled`).

An extractor whose `fetch_for_month` field is itself `None` means the supplier
has no archive at all; its past months come from the repository archive alone.
Providers that do implement it typically cross-check the
resolved card with `archive_validity_check()` (see below) so a CDN that silently
substitutes the current card for a withdrawn archive URL does not mis-bill past
months.

## Contract and rate dataclasses

A `SupplierSnapshot.energy` is one of six `EnergyRates` variants
(`providers/_rates.py`) chosen by the contract's `kind`. All rate dataclasses
are `frozen=True, kw_only=True`. EUR values are always populated from a live
fetch, never hardcoded — the one exception is the expert **custom** supplier
(`providers/custom.py`), whose snapshot is built from the config entry the user
filled in rather than a scraped card.

### Contract

`providers/_rates.py`. One product sold by a supplier.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `id` | `str` | required | Stable contract key, stored in the config entry. |
| `label` | `str` | required | Human-facing product name. |
| `kind` | `TariffKind` | required | One of `"fixed"`, `"variable"`, `"dynamic"`, `"tou"`, `"tou_impact"`, `"spot_monthly"` (`providers/_rates.py`). Selects which `EnergyRates` variant the snapshot carries. |
| `regions` | `frozenset[str]` | all three | Regions the product is actually published in. Defaults to `{flanders, wallonia, brussels}`; extractors override per-contract for products that 404 outside their home region (for example TotalEnergies Impact is Wallonia-only). |
| `professional` | `bool` | `False` | `True` when the supplier sells this product to businesses: its card is published excluding VAT and may band the federal excise by annual volume, so the config flow shows a **professional** step asking for the VAT treatment and the yearly consumption. Nothing else keys off it; a professional contract is otherwise an ordinary contract. |
| `spot_indexed_injection` | `bool` | `False` | `True` when a non-dynamic product's feed-in is index-linked and its energy leg fetches no spots, so pricing the injection needs an ENTSO-E key the energy side never asks for. Both index resolutions count: per hour (`_injection_needs_spot`) and a delivery-month mean (`_injection_needs_month_spot`). The config flow reads it to offer the API-key step on the injection regime. Dynamic contracts already collect the key via their energy formula and leave this `False`. The README states the current count and a test derives it from the registry, so it is not repeated here. |
| `month_indexed_energy` | `bool` | `False` | `True` when a non-spot-priced product's ENERGY is indexed on the delivery month's mean and its card prints an earlier month's figure, so the config flow offers the optional ENTSO-E key on every solar regime. The registry twin of the parser's `month_indexed`; the live check holds each fetched card to it (`_expect_month_indexed_registry`). |
| `quarter_hourly_option` | `bool` | `False` | `True` when the supplier sells this product on both settlements, so the flow shows a **settlement** step and `resolve_settlement_grid` applies the answer. Two cases, and they differ in how far the answer reaches. Frank Energie's Dynamisch tiers are `dynamic` either way and only `DynamicRates.quarter_hourly` moves. Bolt's four variable cards, in both segments, settle the same printed formula against the RLP-weighted month or per quarter-hour, which are different `EnergyRates` kinds, so `effective_kind` moves the CONTRACT KIND with the answer and everything the flow decides before it has fetched a card (meter list, mandatory ENTSO-E key, signing-rate boxes, ranking cell) reads it through that. Not for a supplier that sells the two grids as two products (Energy Knights Agilior against Agilis), nor for one whose card fixes the grid and whose parser sets `quarter_hourly` itself. |
| `withdrawn` | `date \| None` | `None` | The first day the supplier no longer sold this product, the contract-level twin of `SupplierExtractor.deprecated_until`. Marks the product with a dagger in the config flow's contract picker, which the step's description explains, so a household still under contract on it can set it up (issue #135); hides it from both compare pages, where it stays only as the entry's own contract through `keep=`; and raises the `contract_withdrawn` Repairs card on every entry using it. `fetch` is untouched, so such an entry keeps pricing on the last card published for the product, a month of a later year taking its network off that year's regulator sheet (`past_last_card`, `snapshot_resolve.py`), and the live check reports that card's failures as expected rather than filing them. Nothing compares the date to the clock in the integration. OCTA+'s Fixed, Fixed Impact, Eco Fixed, Flux and Eco Flux, Trevion's LifePowr and Energy Knights' Optima Online and its Green twin carry 2026-10-01; DATS 24's Groen Variabel carries 2026-08-01, the month after its last card, its supplier carrying no `deprecated_until` so that the households EnergyVision took over on its terms can set it up (issue #169). |
| `signing_cards_from` | `date \| None` | `None` | For a withdrawn product, the first month whose card's formulas the reader reads, energy and feed-in, which is all a signing card gives the cohort; the last is its last card (`Contract.signing_cards`, `last_card_month`, and `signing_cards` in `providers/__init__.py` by registry ids). The contract step refuses a signing month outside, the card month or else the start date (`signing_month_of`), with `card_month_unread` naming both months (`_validate_contract_dates`, `flow_switch.py`): no card would be read for it, and each month would bill on its own card's formulas, the last card's once there is none, without a word. A month the entry already holds on the same contract stands. The card archive's backfill reaches back to the first (`_backfill_depth`, `scripts/archive_cards.py`). DATS 24 carries April 2023. |
| `existing_customers` | `frozenset[str]` | `frozenset()` | The regions where the supplier sells the product only to customers it already has. It can be set up and quoted there, but the ranking leaves it out (`_sweep_candidates`). EnergyVision's 1.800 kWh in Brussels, for homes with EnergyVision or Brusol panels, and its Goedkope groene stroom. |
| `feed_in_floor_from` | `date \| None` | `None` | For a product read off a later card than the one its households signed, the first signing month whose card guarantees the feed-in minimum the card read prints. A household whose signing month (`_tariff_card_month`) is before it is credited no floor (`resolve_signed_feed_in_floor`, `signing_month.py`); one from it, or with no signing month set, keeps the card's. EnergyVision's Goedkope stroom carries 2025-06-01. |
| `first_cards` | `tuple[tuple[str, date], ...]` | `()` | The month of the product's first card per region, for one that came after the supplier's others (Mega's and OCTA+'s). A contract signed before it is granted no welcome credit (`signing_month._signed_as`), and one supplied since before it only that of a card typed in the product's first year, counted from its month (`signing_month.credited_from`), or of any card from `renewal_credit_from` on. |
| `first_read` | `date` | `date.min` | The month of the first card read, where the supplier has earlier ones the reader leaves (Mega's before August 2023). A contract signed before it is granted no welcome credit either (`first_card_read` in `providers/__init__.py`). |
| `renewal_credit_from` | `date` | `date.max` | The month of the first card that does not keep the welcome credit from a customer the supplier already had, each time one is chosen: every card of Bolt's, EnergyVision's, Frank's and OCTA+'s, most naming existing customers (*"que vous soyez un nouveau client ou un client existant choisissant ce nouveau contrat"*) and the rest nobody (Bolt's latest, Frank's HV and JN), and Mega's residential ones since October 2026 (*"à tout client qui choisit le produit"*). DATS 24's exclude a renewal and Luminus's an existing customer. A card month typed after the start date is then the day the credit counts from (`signing_month.credited_from`), whichever month the product is from. |
| `earlier_network_cards` | `frozenset[str]` | `frozenset()` | The regions where some of this product's cards print an earlier year's network table, which the reader marks (`SupplierSnapshot.network_year`). An entry on it there reads its area's sheet (`prints_earlier_network` in `providers/__init__.py`, `_sheet_region`), and a month of a later year than the table's is billed that sheet (`past_last_card`, `snapshot_resolve.py`). Belvus's and Wase Wind's products carry it for Flanders, every Bolt product for Wallonia and Brussels, the OCTA+ ones still sold for both its regions, and Eneco's and EnergyVision's for Wallonia, whose January 2027 cards print prices the CWaPE replaced in December 2026. |
| `direct_debit_discount` | `bool` | `False` | `True` when some of this product's cards price a direct-debit payer differently (Mega's residential ones do up to September 2026), so the flow shows a **direct_debit** step and `resolve_direct_debit` applies the answer. Two uses: Brusol's Groene stroom takes a reduction off the standing charge (`SupplierSnapshot.direct_debit_discount_eur`: 250 EUR/yr, 230 on domiciliëring), and Mega's cards make the first-year ristourne larger for a direct-debit payer, or grant it to nobody else (`welcome_credit_direct_debit_eur`, `welcome_credit_requires_direct_debit`). The euros are read off the card like every other figure, never written here; this flag only decides whether the household is asked. Same registry-versus-parser agreement as the two flags above, and the same failure if they disagree: unset, no step asks, nothing is stored and a parsed reduction is billed to nobody. |
| `loyalty_discount` | `bool` | `False` | `True` when this product's cards take a share of the energy cost off for a customer they keep who pays by direct debit (`SupplierSnapshot.loyalty_discounts`): Luminus's Comfy, Comfy+, ComfyFlex and ComfyFlex+. It decides only whether the flow asks how the household pays (`rewards_loyalty`); the shares are read off the card. Apart from `direct_debit_discount`, because a new customer is owed none of it: the comparison page asks a household on one of them how it pays, and nobody who only has it quoted. The live check holds the flag to the card, both ways. |

`spot_indexed_injection` is a load-bearing invariant: shape (c) and shape (d)
injection must have the spot wired through the live, backfill, and compare paths,
all gated on this flag, or the injection credit drifts. It started as the Cociter
Variable shape and now covers most of the static range across a dozen suppliers,
so do not read it as a one-supplier edge case.

### FixedRates

`providers/_rates.py`. Fixed energy contract: constant EUR/kWh, optionally
bi-hourly.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `single` | `float` | required | Single (mono) meter rate. |
| `peak` | `float \| None` | `None` | Bi-hourly peak rate; `None` falls back to `single`. |
| `offpeak` | `float \| None` | `None` | Bi-hourly off-peak rate; `None` falls back to `single`. |
| `exclusive_night` | `float \| None` | `None` | Rate for a dedicated night-circuit meter. The engine routes the `exclusive_night` meter type through it, falling back to `single` when unpublished. |
| `yearly_fixed_fee` | `float` | `0.0` | Yearly standing charge. |
| `yearly_fixed_fee_exclusive_night` | `float \| None` | `None` | Dedicated yearly fee billed instead of `yearly_fixed_fee` on an exclusive-night entry when the card prints a separate one; `None` means the standard fee applies to every meter type. |

### VariableRates

`providers/_rates.py`. Variable energy contract: the current month's effective
EUR/kWh, re-published monthly.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `current` | `float` | required | This month's single-meter effective rate; the fallback for every meter type. |
| `peak` | `float \| None` | `None` | Per-meter indicative peak rate (suppliers like Cociter publish these); `None` falls back to `current`. |
| `offpeak` | `float \| None` | `None` | Per-meter indicative off-peak rate; `None` falls back to `current`. |
| `exclusive_night` | `float \| None` | `None` | Night-circuit rate; falls back to `current`. Pairs with `DsoOverlay.distribution_exclusive_night`. |
| `yearly_fixed_fee` | `float` | `0.0` | Yearly standing charge. |
| `yearly_fixed_fee_exclusive_night` | `float \| None` | `None` | Dedicated exclusive-night yearly fee (EBEM Groen Variabel prints one); `None` means the standard fee applies. |
| `formula` | `str \| None` | `None` | Indexation expression text for diagnostics, when published. |
| `index_realised` | `float \| None` | `None` | The value the card's index settled at for the card's OWN month, in EUR/kWh, once the supplier published it. Eneco footnotes each month's realised Belpex-RLP-M on the next card up to November 2026 and lists the later ones in its index document, as Aspiravi, Cociter, EBEM, Engie and Trevion print theirs there (Elegant publishes its own monthly series), and Ecopower's definitive card prints its own month's; `fetch_for_month` settles the archived month on it (Luminus in place, `settle_month`, as TotalEnergies does on the index its next card's rates solve to, since its cards name none; Mega's next card states the month's figures, which are that card's own formulas at the index recorded, see `settled_as_stated`) and `current` is then that figure. `None` while the next card is not out. |
| `settled_as_stated` | `bool` | `False` | The rates are the figures the supplier states the month settled at, on formulas other than this card's: Mega's next card states them, its own formulas at the month's `index_realised`. The month's own billing takes them as they stand, keyed or not (`_month_indexed_leg` returns `None`), while the coefficients stay this card's, which a cohort signed in its month locks and bills later months on at their `index_realised`; its own month bills the stated rates for that cohort too (`_effective_snapshot_for_month`). |
| `rlp_indexed` | `bool` | `False` | The index is an RLP-weighted month mean, not the plain one; the coordinator resolves the coefficients against Synergrid's residential load profile. Meaningful only with `month_indexed` or `quarter_indexed`. |
| `rlp_blend` | `RlpBlend` | `"distinct"` | Which DSO reduction of that profile: `"distinct"` (the equal mean of the three regional curves, Eneco's), `"columns"` (the column-weighted mean of energie.be, Mega, Luminus BasicFlex, OCTA+, Ecopower, Belvus, DATS 24, Frank Energie, Ecofix Flexy and, up to December 2026, TotalEnergies), `"flanders"` (the Fluvius curve of Energy Knights, Trevion, EBEM and EnergyVision), or `"wallonia"` (Bolt's, the Walloon DSOs' curve). Read only with `rlp_indexed`. |
| `quarter_indexed` | `bool` | `False` | The card prints its rates at a QUARTER's indices: Bolt's variable cards print "Belpex Q3 2026" and bill each month on its own, which an entry with a day-ahead source is rebuilt on (`register_months`), and Luminus ComfyFlex and ComfyFlex+ index theirs on the quarter's Belpex and bill the quarter. The monthly leg resolves on the quarter's mean, quarter to date while it runs, each register keeping the spread the card prints, or on ComfyFlex the pair it prints per meter (`cohort_legs._quarter_leg`). The re-price keys on it as on `month_indexed`, which such a card leaves `False` so a version without this flag bills the printed rates. A closed quarter's month settles in place on the next quarter's card (`bolt.settle_month`, `luminus.settle_month`), which records the index as `index_realised`. |
| `register_months` | `bool` | `False` | Set on a resolved leg, never on a card as parsed: the rates are the card's formula at the delivery month's own index per meter register and CWaPE band (`month_registers.resolve_month_registers`), and the leg is billed as `month_indexed`, each register on its own spread (`cohort_legs._quarter_leg`). |

### DynamicRates

`providers/_rates.py`. Dynamic energy contract: `factor * spot + base` per
price slot, against the ENTSO-E BE day-ahead spot.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `factor` | `float` | required | Multiplier on the spot price. |
| `base` | `float` | required | Additive term (EUR/kWh). |
| `yearly_fixed_fee` | `float` | `0.0` | Yearly standing charge. |
| `quarter_hourly` | `bool` | `False` | Selects the spot billing grid. `True` keeps ENTSO-E's native 15-minute slots; `False` aggregates to clock hours. |

`quarter_hourly` reflects a real billing-grid difference between suppliers.
Eneco, Energy Knights (Agilis Online), Frank Energie (by default), Luminus, Mega
and TotalEnergies price per clock hour, so the integration aggregates the
15-minute day-ahead curve to hourly and these leave the flag `False`. Belvus
(Dynamisch), Cociter, Dots Energy, EBEM, Ecofix, Ecopower (Dynamische Burgerstroom), energie.be, Energy Knights
(Agilior Online, Optima Online), EnergyVision, Engie, OCTA+, Trevion and Wase Wind (Vol dynamisch,
Vol dynamisch energiedelen, Vast-dynamisch) bill per quarter-hour
(their cards multiply the 15-minute Belpex / eSpot_15 / Epex 15 / EPEX DA spot)
and set it `True`; Bolt and Frank sell one card on both settlements, and
`resolve_settlement_grid` sets the flag from the entry's answer;
that keeps the live price table, current/next-slot sensors and cheapest-window
service on native 15-minute slots. Year-to-date billing stays hourly regardless,
because HA only retains hourly long-term statistics (`providers/_rates.py`).

### TimeOfUseRates and WeekendRule

`providers/_rates.py`. Time-of-use energy contract: three slots by hour-of-day
(`kind = "tou"`). Requires an SMR3 smart meter.

The weekday schedule is shared across products:

```
peak       : 07:00-11:00 + 17:00-22:00
transition : 11:00-17:00 + 22:00-01:00
offpeak    : 01:00-07:00
```

`weekend_rule` (`WeekendRule`, `providers/_rates.py`) selects the weekend
schedule:

- `weekend_offpeak` (generic CWaPE default): Saturday, Sunday and public holidays are entirely off-peak.
- `weekend_no_peak` (Engie Empower Flextime): peak never applies; transition is
  07:00-11:00 + 17:00-01:00; off-peak is 01:00-07:00 + 11:00-17:00.
- `smartflex_seasonal` (Luminus SmartFlex): seasonal bands applied every day; the
  11:00-17:00 midday window is off-peak in spring/summer (21/03-20/09) and
  transition otherwise. See `pricing.tou_slot`.
- `daily_bands` (TotalEnergies myComfort Smart and Smart Fixe): the CWaPE bands every
  day; peak 17:00-22:00, transition 07:00-11:00 + 22:00-01:00, off-peak the rest.

A card weighting its index by the load profile sets `rlp_indexed` and `rlp_blend`, as
on `VariableRates`. A `tou` or `tou_impact` contract registered without
`month_indexed_energy` fixes its bands for the term, so a signing cohort keeps those of
its own card (`bands_are_fixed`, `providers/__init__.py`): OCTA+'s fixed Impact
contracts and TotalEnergies' Smart Fixe.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `peak` | `float` | required | Peak-slot rate. |
| `transition` | `float` | required | Transition-slot rate. |
| `offpeak` | `float` | required | Off-peak-slot rate. |
| `yearly_fixed_fee` | `float` | `0.0` | Yearly standing charge. |
| `formula` | `str \| None` | `None` | Indexation expression, when the supplier publishes one (rates can be re-published monthly). |
| `weekend_rule` | `WeekendRule` | `"weekend_offpeak"` | Which weekend schedule applies. |
| `rlp_indexed` / `rlp_blend` | `bool` / `RlpBlend` | `False` / `"distinct"` | Whether the monthly index is the load-weighted mean, and on which blend. |

### ImpactRates

`providers/_rates.py`. Wallonia Tarif Impact energy contract: three slots on
CWaPE bands (`kind = "tou_impact"`). Distinct from `TimeOfUseRates` because the
schedule is the CWaPE-defined Impact one (every day, no weekend exception),
matching the DSO Impact tariff that gates eligibility. Requires an SMR3
quarter-hourly meter and an opt-in to the DSO Impact tariff.

```
pic    : 17:00-22:00                    (highest)
medium : 07:00-11:00 + 22:00-01:00
eco    : 01:00-07:00 + 11:00-17:00      (lowest)
```

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `pic` | `float` | required | Peak-band rate. |
| `medium` | `float` | required | Medium-band rate. |
| `eco` | `float` | required | Eco-band (lowest) rate. |
| `yearly_fixed_fee` | `float` | `0.0` | Yearly standing charge. |
| `formula` | `str \| None` | `None` | Per-band formula text for diagnostics. |
| `pic_factor` / `pic_base` | `float \| None` | `None` | PIC band's indexation coefficients. |
| `medium_factor` / `medium_base` | `float \| None` | `None` | MEDIUM band's coefficients. |
| `eco_factor` / `eco_base` | `float \| None` | `None` | ECO band's coefficients. |
| `rlp_indexed` / `rlp_blend` | `bool` / `RlpBlend` | `False` / `"distinct"` | Same as on `VariableRates`: the bands' index is the RLP-weighted month mean, in that blend (Mega Off-peak Impact, `columns`); Cociter's trihoraire BELIX keeps the plain mean. |
| `index_realised` | `float \| None` | `None` | Same as on `VariableRates`: the value the card's own month settled at, once the next card names it. Cociter's trihoraire card records the BELIX `settled_energy` rebuilds the three bands at, and the month splice hands it to the banded `SpotMonthlyRates` leg. Mega's Off-peak Impact records the index its next card's stated bands solve to through that card's own formulas, with `settled_as_stated`. |
| `settled_as_stated` | `bool` | `False` | Same as on `VariableRates`. |

The six coefficients are the numeric form of `formula`, on the same basis as the
resolved rates beside them: baked to TVAC EUR/kWh on a residential card, left ex-VAT
on a professional one, since the cards print them in c€/kWh Hors TVA. Each band is
parsed independently, so a card that prints only some of them still contributes what
it has, and `None` means "not published" rather than zero.

With `month_indexed` set they are what the contract bills. Cociter's trihoraire
card prints its bands at the previous month's BELIX and its note (7) settles the
delivery month on its own, so `_cohort_energy_from_archived` (`cohort_legs.py`)
turns the three pairs into a `SpotMonthlyRates` leg carrying `factor_pic` /
`factor_medium` / `factor_eco` and the per-band ceilings, which `energy_eur_per_kwh`
routes by `dso_impact_band`; every month-mean gate then prices it like the variable
card's mono pair. Without the flag (a card that prints resolved bands with no monthly
formula behind them, or one whose formula rows did not all parse) the function
returns `None` and the printed bands bill, since freezing coefficients the card does
not index monthly would pin the signing-month index, the exact bug it exists to avoid.
A contract registered as fixing its bands (`bands_are_fixed`) is the exception: its
signing card's bands are returned as they are.

### SpotMonthlyRates

`providers/_rates.py`. Monthly-indexed energy contract (`kind = "spot_monthly"`):
a single flat rate for the whole delivery month, `factor * monthly_mean(spot) +
base`, where the mean is the arithmetic average of that month's hourly ENTSO-E
day-ahead spots. Used by the expert **custom** monthly-average mode for
group-purchase products (e.g. the Mega iChoosr / Samen Overstappen
*groepsaankoop*) that index the commodity to the realized monthly average. The
coordinator threads the mean through the same `spot_eur_per_kwh` parameter
`DynamicRates` uses, so the mean is computed at pricing time, not stored in the
snapshot. Unlike `DynamicRates` the rate never varies within a month (always the
hourly grid); the current month's mean is a running estimate until the month
closes.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `factor` | `float` | required | Multiplier on the monthly mean spot. |
| `base` | `float` | required | Additive term, EUR/kWh. |
| `yearly_fixed_fee` | `float` | `0.0` | Yearly standing charge. |

The custom mode also fills the per-meter pairs (`factor_peak` / `base_peak`,
`factor_offpeak` / `base_offpeak`, `factor_exclusive_night` /
`base_exclusive_night`) when the entry types them, the bi-hourly pair always
whole since pricing bills it only then, and `rlp_indexed` with the `columns`
blend when its **Belpex RLP** box is ticked (`_build_monthly_energy`,
`providers/custom.py`).

### InjectionRates

`providers/_rates.py`. Solar feed-in compensation, in EUR/kWh. Belgian
residential injection is exempt from VAT, so these values are NEVER VAT-incl
regardless of the consumption snapshot's `vat_rate`. At least one of (`current`,
`factor`+`base`) must be populated.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `current` | `float \| None` | `None` | Supplier's monthly indicative price, used when no live spot is available. An illustrative value that appears in the source comment is Eneco Power Fix's "Maandprijs" of 4.76 c/kWh (`providers/_rates.py`; illustrative only). |
| `factor` | `float \| None` | `None` | Multiplier for the hourly formula `injection = factor * spot + base`. |
| `base` | `float \| None` | `None` | Additive term for that formula. Belgian formulas can produce negative values at low spot (the producer pays to inject) and the engine respects that. |
| `formula` | `str \| None` | `None` | Formula text for diagnostics. |
| `peak` | `float \| None` | `None` | Per-slot injection peak rate for a TOU contract whose feed-in varies by slot (Engie Empower Flextime). When set, the engine selects the slot with the same `tou_slot()` rule as the consumption side. |
| `transition` | `float \| None` | `None` | Per-slot transition injection rate. |
| `offpeak` | `float \| None` | `None` | Per-slot off-peak (super-off-peak) injection rate. |
| `bi_hourly` | `bool` | `False` | The `peak` / `offpeak` pair is the day and night register rate of a bi-hourly meter, not TOU slots (Trevion Groene Energie Vast). The engine credits a two-register meter by register on the entry's day/night schedule (`day_start_for`, `day_night.py`) and a single-register meter at `current`; a pair without the flag on a fixed or variable card is not read. |
| `index_realised` | `float \| None` | `None` | The value the credit's index settled at for the card's OWN month, in EUR/kWh, once the supplier published it. EBEM names the month just closed on the next card ("de SPP0 vorige maand bedroeg 79,11") up to November 2026, Trevion and Eneco ("Belpex-injectie (09/2026: €156,4069/MWh)") name the month outright (Eneco up to November 2026), Elegant, and Eneco from December 2026, publish the month's figure in a series of their own, and Ecopower's definitive card prints its own month's; Mega's next card states the month's credit, its own formula at the index recorded, see `settled_as_stated`. `fetch_for_month` settles the archived month on it, `current` is rebuilt from the card's own coefficients, and the engine bills that figure instead of computing a weighted mean. The `VariableRates` field of the same name does this for the consumption leg; the two indices differ and settle independently. |
| `settled_as_stated` | `bool` | `False` | `current` is the credit the supplier states the month settled at, on a formula other than this card's (Mega's next card, at the month's `index_realised`). The month's own billing credits it as it stands (`_historical_injection_rate`), while `factor` and `base` stay this card's, which a cohort signed in its month locks for later months; the cohort's leg drops the flag. |
| `floor_at_zero` | `bool` | `False` | Opt-in: clamp the resolved injection rate at 0 (the contract guarantees a never-negative feed-in tariff: a custom entry such as the Mega groepsaankoop, or a card stating it, as Ecopower's Groene Burgerstroom has since July 2026). Applied in both the live and historical paths. Leave `False` for a card that does not state the guarantee, which must respect negative formulas. |

When the per-slot triplet is set, `current` stays the single-meter fallback. The
vast majority of contracts leave the triplet `None` (one injection rate across
all hours). A card whose slots are each a monthly formula (Engie Empower Flextime)
sets the three `factor_*` / `base_*` pairs beside the triplet and `month_indexed`;
the triplet is then last month's figure and the coordinator bakes the pairs on the
delivery month's mean. Note the related invariant: a monthly-indexed injection (EBEM
Variabel/B@sic+, Eneco Fix/Fix One/Flex/Flex One, DATS 24, EnergyVision fixed) keeps the
printed indicative as `current`, carries the month formula as `factor`/`base`, and sets
the `month_indexed` or `spp_indexed` flag its card names, so `_injection_needs_spot` and
`_injection_is_spot_formula` (`injection.py`) never price it per hour. Without the flag
the formula would be read as an hourly-spot one, a latent mis-price the indicative masks
while it prints; without the formula the delivery-month re-price is lost.

## Overlay dataclasses

### DsoOverlay

`providers/base.py`. Network + capacity costs for one DSO sub-area, in
EUR/kWh and EUR/kW/yr. One of these is keyed under each DSO in
`SupplierSnapshot.dsos`.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `distribution_single` | `float` | required | Single-meter distribution rate. |
| `distribution_peak` | `float \| None` | `None` | Bi-hourly peak distribution rate. |
| `distribution_offpeak` | `float \| None` | `None` | Bi-hourly off-peak distribution rate. |
| `distribution_exclusive_night` | `float \| None` | `None` | Distribution rate for a separate exclusive-night meter circuit. `None` falls back to `distribution_offpeak` in `pricing.network_eur_per_kwh`. |
| `transport` | `float` | required | Transmission (transport) rate. |
| `data_management_per_year` | `float` | `0.0` | Yearly meter data-management fee. |
| `capacity_eur_per_kw_year` | `float \| None` | `None` | Flanders capacity tariff per kW of monthly peak per year. |
| `brussels_osp_by_tier` | `dict[str, float] \| None` | `None` | Brussels Brugel OSP annual fee keyed by connection-power tier (`le1_44` / `le6` / `le9_6` / `le13` / `le18` / `le36` / `le56` / `gt56`). Only the Sibelga overlay carries it; the user's tier selects the billed value. `None` outside Brussels or when the card omits the table. |
| `prosumer_eur_per_kva_year` | `float \| None` | `None` | Prosumer (compensation-regime) tariff in EUR per kVA of inverter capacity per year. Wallonia DSOs publish it (valid until 2030 per CWaPE); Flanders digital meters do not, so it stays `None` there. |
| `distribution_pic` | `float \| None` | `None` | Tarif Impact peak-band distribution rate (Wallonia only). |
| `distribution_medium` | `float \| None` | `None` | Tarif Impact medium-band distribution rate. |
| `distribution_eco` | `float \| None` | `None` | Tarif Impact eco-band distribution rate. |

The three `distribution_pic/medium/eco` fields carry the Wallonia-only Tarif
Impact bands (`pic` 17:00-22:00, `medium` 07:00-11:00 + 22:00-01:00, `eco`
01:00-07:00 + 11:00-17:00, every day). Wallonia DSOs publish all three on every
supplier card; Brussels (Sibelga) and Flanders (Fluvius) do not, so they stay
`None` there. The canonical DSO sub-area keys used to index `dsos` live in
`const.py` onward (eight Fluvius keys, five Wallonia keys, Sibelga); they are
stable forever because they are stored verbatim in every user's `CONF_DSO`.

### TaxOverlay

`providers/base.py`. Federal and regional levies, all in EUR/kWh except the
energy fund.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `federal_excise` | `float` | required | Federal excise (accijns). |
| `energy_contribution` | `float` | required | Federal energy contribution. |
| `flanders_renewables` | `float` | `0.0` | Flanders cogen + green-energy surcharge. |
| `wallonia_renewables` | `float` | `0.0` | Wallonia green-energy contribution. |
| `brussels_renewables` | `float` | `0.0` | Brussels green-energy levy. |
| `region_connection_fee` | `float` | `0.0` | Regional connection fee. |
| `federal_levies_unread` | `bool` | `False` | The card prints neither federal levy, or prints the excise and heads the energy contribution without its figure (Engie's Basic of January to May 2025), so what it leaves out is a placeholder of 0. The resolver bills what is missing from the law and clears it (`_stand_in_levies` and `resolve_federal_excise`), and the coordinator publishes nothing while it is still set on a running card without its excise (`excise_law_unread`). Residential cards only. Left out of a stored row while `False`. |
| `energy_fund_eur_per_month` | `float` | `0.0` | Monthly energy-fund charge (the one field not per-kWh). It is a Flemish levy, and `fees.py` bills 12 x it with no region check of its own (`fees.py`), so an extractor serving more than one region must return `0.0` outside Flanders. |
| `vat_rate` | `float` | `0.0` | VAT convention. `0.0` means the snapshot's prices are already VAT-incl (the convention for both Cociter and Eneco today). An extractor that ships ex-VAT numbers must set this to the parsed rate explicitly. |
| `card_vat_rate` | `float \| None` | `None` | The VAT rate the card states for its own customers, as a fraction (`0.06` on a residential card printing "6% TVA"), `None` where it states none. Left out of a stored row while `None`. |
| `assumed_vat_rate` | `float \| None` | `None` | The rate a parser grossed an energy formula by because the card states none (the residential `VAT_RATE_REDUCED`): Bolt's variable cards, energie.be's dynamic and variable ones, OCTA+ in the months its header is missing. On a card priced excluding VAT (Ecopower), the rate `vat_rate` was set to for want of one stated. `None` where nothing was put on a guess. Left out of a stored row while `None`. |

Regional renewables differ across the three regions; the pricing engine picks
the right one per region, and an extractor that operates in only one or two
regions leaves the others at `0`. The `vat_rate = 0.0` convention is the common
gotcha: it does not mean "no VAT", it means "prices already include VAT".

### SupplierSnapshot

`providers/base.py`. Everything extracted from one supplier's card, per
`(supplier, contract)`. The coordinator combines it with the user's selected DSO
to produce the all-in price.

```python
@dataclass(frozen=True, kw_only=True)
class SupplierSnapshot:
    supplier: str
    contract: str
    energy: EnergyRates
    dsos: dict[str, DsoOverlay]
    taxes: TaxOverlay
    source_url: str
    publication_label: str = ""
    injection: InjectionRates | None = None
    supplier_prosumer_eur_per_kva_year: float | None = None
    valid_until: date | None = None
    provisional: bool = False
```

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `supplier` | `str` | required | Supplier id (matches `SupplierExtractor.id`). |
| `contract` | `str` | required | Contract id (matches the selected `Contract.id`). |
| `energy` | `EnergyRates` | required | One of the six rate variants above. |
| `dsos` | `dict[str, DsoOverlay]` | required | Network/capacity overlay keyed by canonical DSO sub-area key. |
| `taxes` | `TaxOverlay` | required | Federal + regional levies. |
| `source_url` | `str` | required | URL the snapshot was parsed from (kept in the snapshot cache and the card archive rows, not shown in diagnostics or attributes). |
| `publication_label` | `str` | `""` | Human-readable publication marker (for example the card's month label) for diagnostics. |
| `injection` | `InjectionRates \| None` | `None` | Solar feed-in compensation, or `None` when the contract has no injection. |
| `supplier_prosumer_eur_per_kva_year` | `float \| None` | `None` | Supplier-side compensation-regime prosumer forfait in EUR per kVA per year, billed ON TOP OF the DSO prosumer tariff. Cociter Variable publishes one; most cards do not. Already TVAC, never VAT-scaled. |
| `valid_until` | `date \| None` | `None` | Last calendar day the rates apply to (typically the last day of the pricing month). `None` when the extractor could not parse a validity period; consumers treat `None` as "assume available". |
| `direct_debit_discount_eur` | `float \| None` | `None` | What the card takes off the YEARLY STANDING CHARGE for a household paying by direct debit, or `None` where it offers none, which is every card but Brusol's Groene stroom's of January to September 2026. Held as the REDUCTION rather than the reduced fee, so it cannot silently disagree with `yearly_fixed_fee` beside it and the extractor can check its reading against the total the same sentence prints. Whether this household pays that way is not on the card: `resolve_direct_debit` applies the config flow's answer and clears this field as it goes, so no later reader can apply it twice. |
| `loyalty_discounts` | `tuple[LoyaltyDiscount, ...]` | `()` | What the card takes off the energy cost of a customer it keeps: per step the whole months since the contract's start it asks for (`after_months`), the share (`pct_of_energy`, a fraction) and whether the card denies it to an exclusive-night meter (`excludes_night_meter`). `resolve_loyalty` (`entry_answers.py`) leaves the ones an entry can be owed. |
| `minimum_fee` | `MinimumFee \| None` | `None` | What a customer who leaves early owes of the standing charge: its first `months`, or those of every contract year begun where `each_year`. They count from the contract, or from the household's first with the supplier where `new_customer`, and are owed for another product of the supplier only where `on_change`. Read by `minimum_fee()` (`providers/_minimum_fee.py`), each supplier in its own words; `None` where the card bills the charge by the day. Billed by `minimum_fee_share` (`fees.py`). |
| `network_year` | `int \| None` | `None` | The year of the network tariffs the card prints, where its reader knows it is an earlier one than the card's own, or the year before where the table is one the regulator replaced; `None` for the card's own year. A month of a later year is billed its network off the regulator's sheet of its own year (`past_last_card`, `snapshot_resolve.py`), on a contract carrying `Contract.earlier_network_cards`. |
| `provisional` | `bool` | `False` | The extractor knows this ARCHIVED month's figures can still change (an Eneco month whose next card, carrying the realised index, is not out yet). The monthly snapshot cache re-fetches such a row after its TTL instead of keeping it as a closed month's fact. Never set on a live card. |

The `welcome_credit_*` fields carry a first-year credit the card grants a new
customer (its amount and kind, a per-kWh or percentage leg, a cap, the wait, what
a contract left early is still owed, a
feed-in bonus, its term and the conditions on it); they
are described with the credit itself in
[pricing-model.md](pricing-model.md#welcome-credits).

`valid_until` feeds the `tomorrow_prices_available` binary sensor, which checks
`date.today() < valid_until`. On `None` it falls back to the month the
`publication_label` names (`card_valid_until`, `_validity.py`), and only a card
dated by neither is treated as available (`providers/base.py`).

## The registry (providers/__init__.py)

The registry is the single list of suppliers the integration knows about
(`providers/__init__.py`).

```python
EXTRACTORS: dict[str, SupplierExtractor] = with_moved_fallbacks({
    _ENECO.id: _ENECO,
    _ENGIE.id: _ENGIE,
    _TOTALENERGIES.id: _TOTALENERGIES,
    _TREVION.id: _TREVION,
    _LUMINUS.id: _LUMINUS,
    _MEGA.id: _MEGA,
    _BOLT.id: _BOLT,
    _COCITER.id: _COCITER,
    _DATS24.id: _DATS24,
    _EBEM.id: _EBEM,
    _ECOFIX.id: _ECOFIX,
    _ECOPOWER.id: _ECOPOWER,
    _FRANK.id: _FRANK,
    _ENERGIEBE.id: _ENERGIEBE,
    _ENERGYVISION.id: _ENERGYVISION,
    _ENERGYKNIGHTS.id: _ENERGYKNIGHTS,
    _OCTAPLUS.id: _OCTAPLUS,
    _ASPIRAVI.id: _ASPIRAVI,
    _SOCIAL.id: _SOCIAL,
    _ELEGANT.id: _ELEGANT,
    _DOTS.id: _DOTS,
    _BELVUS.id: _BELVUS,
    _WASEWIND.id: _WASEWIND,
    # Expert escape hatch, listed last so it sorts to the bottom of the
    # supplier dropdown.
    _CUSTOM.id: _CUSTOM,
})
```

Each value's `EXTRACTOR` is imported under a private alias and keyed by its own
`.id`. The id is the stable key: it is what gets stored in every user's config
entry, so it must never change after a supplier ships.

Two lookups are exported (`providers/__init__.py`):

| Function | Signature | Behaviour |
| --- | --- | --- |
| `get` | `get(supplier_id: str) -> SupplierExtractor` | Returns the registered extractor or raises `ExtractorError` (`no extractor registered for supplier ...`) on an unknown id. |
| `all_extractors` | `all_extractors() -> tuple[SupplierExtractor, ...]` | Returns every registered extractor, in insertion order. Used by the config flow (to list suppliers) and by `scripts/live_check.py` (to exercise all of them). |

The `__init__.py` also re-exports the core dataclasses (`Contract`,
`DsoOverlay`, `DynamicRates`, `EnergyRates`, `ExtractorError`, `FixedRates`,
`SupplierExtractor`, `SupplierSnapshot`, `TaxOverlay`, `VariableRates`) for
convenient importing from `providers`.

Registering a new supplier is two edits: add the module (`providers/foo.py`
exposing a top-level `EXTRACTOR`), then add `_FOO.id: _FOO` to `EXTRACTORS`
(with the matching `from .foo import EXTRACTOR as _FOO`).

### A card that moved (providers/_moved.py)

`EXTRACTORS` wraps the `fetch` of Elegant, Engie and Luminus
(`with_moved_fallbacks`). When the usual address answers that it has no card
(`is_missing_card_error`: a 404 or 410, or a web page in its place), or with
a card of a month before the running one, the wrapper asks the supplier's own
pages for the product's card of the running month (`FALLBACKS`: Elegant's
listing, Engie's prices pages, Luminus's product id for the month) and reads
each address with the module's `_read_at`, the read step its `fetch` uses. The first card that names
the running month (`card_month`, by its title or else its stated last day) is
kept and the address logged; with none the usual answer stands, the error or
the older card, and a search that fails is one that found none, whatever it
raised: a page that cannot be read, or one with an entity `html.unescape`
refuses, goes to the debug log. So does a candidate whose read raises
anything but an `ExtractorError`, an `IndexError` off a page the parser does
not expect for one: it is no card, and the next candidate is read. A parse
error or a network failure at the usual address is no sign of a move and is
never searched for.

Only an address that is the product's own card for the month by construction
is read: an Engie sibling under the same family code and Luminus's product
id of the month before are offered by the candidates but marked, and the
wrapper skips them. The October id served a card titled November that
carried October's prices on 1 November 2026 (#147).

A search runs on the event loop over a page of up to 8 MiB, so it does
little per name. The names Elegant's listing gives are compared with the
product's each once, the first hundred at most (`_MAX_LISTED`: the listing
named six cards in November 2026), and decoded one by one once kept. A name
of more than 200 characters is no card's and is passed over: one of 8 MiB
took 8 s to decode. Engie's prices pages are searched as served, since a
document code spells no entity: decoding 8 MiB of entities took seconds, and
comparing 250 000 names over a second.

EnergyVision is not wrapped: its `fetch` already asks every folder its
listing's script asks, newest upload first, and its card page linked the
first edition of a card a corrected upload had replaced in November 2026.

The wrapper keeps the module's own `fetch` as `__wrapped__`, with its name
and module (`functools.wraps`, so `inspect.getmodule` still finds the
supplier). Each module's own `fetch` stays unwrapped, and the live check asks
that, so it keeps failing at the usual address until the extractor reads the
card there; `scripts/card_finder.py` reports from the same candidates where
the card went, the marked ones included. The card archive reads the registry,
so it files a moved card at the month it names.

## The PDF toolkit (providers/_pdf.py)

Every PDF-based provider builds on `providers/_pdf.py`. It centralises fetching,
PDF text extraction (three strategies, which live in `providers/_pdf_render.py`
so that the card archive's render stamp hashes them and not the download code),
Belgian number parsing, VAT and validity parsing, and a couple of
Belgium-specific table parsers. Concentrating the
network and error handling here keeps roughly six lines of boilerplate out of
every provider and makes the transient-vs-permanent error distinction
consistent.

### Fetch and validation

| Symbol | Signature (async unless noted) | Solves |
| --- | --- | --- |
| `USER_AGENT` | module constant | `Home Assistant be_electricity_prices/<version>`, read from `manifest.json` (`_pdf.py`). Sent on every request. |
| `fetch_text` | `fetch_text(session, url, *, params=None, timeout=20, limit=MAX_TEXT_BYTES) -> str` | GET an HTML listing / index / plain-text source. `params` is the query of an endpoint that takes one, `limit` caps the body. Raises `ExtractorError` on non-2xx or network error (`_pdf.py`). |
| `fetch_pdf_text` | `fetch_pdf_text(session, url, *, timeout=30, min_text_chars=_MIN_TEXT_LAYER_CHARS) -> str` | Download a PDF and return concatenated pypdf text; parsing runs in a worker thread so a multi-page card never stalls the HA event loop (`_pdf.py`). |
| `fetch_pdf_text_layout` | `fetch_pdf_text_layout(session, url, *, timeout=30, min_text_chars=_MIN_TEXT_LAYER_CHARS) -> str` | The same download read through `extract_pdf_text_layout` (`_pdf.py`). On all three readers `min_text_chars` is the text a card must give before it counts as having a text layer (600 characters by default, in `_pdf_render.py`); a supplier whose cards run shorter passes its own, as Wase Wind does. |
| `fetch_pdf_text_aligned` | `fetch_pdf_text_aligned(session, url, x_join_threshold=0.0, *, timeout=30, hosts=None, min_text_chars=_MIN_TEXT_LAYER_CHARS) -> str` | Word-coordinate aligned pdfplumber variant, every hop held to `hosts` where given (`_pdf.py`). |
| `regional_tax_overlay` | `regional_tax_overlay(text, *, supplier, region, excise, renewables, levy=None, contribution=None, fund=None) -> TaxOverlay` | The tax block of a single-region, VAT-inclusive card. `region` picks which of the three regional renewables fields the levy lands in and the other two stay zero, which is what such a card actually says; an unknown region raises rather than zeroing all three. Callers pass their own compiled anchors; this holds the POLICY, which is what drifted: excise mandatory (patterns tried in order, so a flat row wins over the tiered one being phased out), renewables mandatory and all summed unless `levy` is passed (the levies in EUR/kWh, read by the caller off a row no pattern pairs alone, as energie.be's price row from November 2026; the renewables patterns are then not searched), contribution optional (absent = the levy abolished on 2026-08-01, not a layout drift), fund optional and in EUR/month so unscaled. Used by Aspiravi, Belvus, Dots, Elegant, energie.be, Energy Knights, EnergyVision (for Flanders and for Brussels) and Frank. |
| `head_freshness_key` | `head_freshness_key(session, url, *, prefer=("Last-Modified", "ETag")) -> str \| None` | Cheap `SnapshotProbe` implementation: HEAD the card and return the first present preferred header, else `None`. EnergyVision prefers `ETag` first on Brusol's pages; everyone else prefers `Last-Modified` (`_pdf.py`). |
| `head_or_raise` | `head_or_raise(session, url, *, timeout=10) -> str \| None` | HEAD the URL and raise `ExtractorError` the way the fetch helpers do (`HTTP <status>` at 400 and above, `expected a PDF, got a web page` for an answer in HTML, which Mega's CDN gives with a 200 for a card it does not hold, `network error fetching` on a client error or timeout), so `is_transient_fetch_error` can tell a card that is not there from a supplier that is down. Returns the answer's `Last-Modified`, or `None` when it sends none, for a lookup that has to tell one upload of a file from a later one. For a lookup that probes before it downloads (Eneco's five volumes a month, EnergyVision's uploads of a card). `head_ok` is the `bool` form of it for `discover()` paths (`_pdf.py`). |

Internals worth knowing:

- `_pdf_text` (`_pdf.py`) sits between the three `fetch_pdf_text*` variants and
  the download, holding the one thing they share besides the bytes: an opt-in
  memo. `memoise_text_fetches` covers `fetch_text` and the PDF readers alike,
  so a block that will read the same document twice reads it once. That is the
  compare sweep: it already collapsed the per-supplier listing GETs, and where
  two products share one card it now also skips the second parse. On a tariff
  card the parse is the expensive half, not the download (a 2,4 MB Bolt
  variable card is about 38 s through pdfplumber on a Pi against well under a
  second to fetch), and Bolt sells each of its four variable cards on both
  settlements. What is memoised is the extracted TEXT, a few kB, not the
  payload; the key carries the variant (and the aligned threshold) because the
  same document read two ways is two different strings and handing one back for
  the other would feed a parser a shape it has no regexes for.
- `download_each_card_once` (`_pdf.py`) is the bytes' counterpart, scoped the
  same way: inside the block a card read two ways is downloaded once, the
  second reading taking the first one's bytes, and a reading the memo holds
  still downloads nothing. energie.be's November 2026 cards are read laid out
  for their tables and plain for their sentences, and each reading had
  downloaded the card again; a coordinator tick runs outside the memo, so only
  this spares it.
- `render_in_thread` (`_render_thread.py`) runs a render in a worker thread,
  as `render_pdf` does for every reader and Brugel's sheet does for itself.
  While it runs, what pypdf logs about the card goes to that module's debug
  log: pypdf warns at every read about what it skips or repairs, a ToUnicode
  entry it cannot decode on energie.be's November 2026 cards (#165), a header
  behind a byte order mark on Luminus's, its advice to install fontTools on
  Engie's and EBEM's, and none of it changes the text or is for the user to
  act on. The
  filter sits on every pypdf module's logger and holds only in the thread of
  one of these renders, so another integration's pypdf reads log as before.
  It lives apart from `_pdf_render.py`, since it changes no text and the
  render stamp would otherwise render every kept card again.
- `_fetch_validated_pdf_bytes` (`_pdf.py`) is shared by the three
  `fetch_pdf_text*` variants. It catches both `aiohttp.ClientError` and
  `TimeoutError` (aiohttp's `ClientTimeout` fires `asyncio.TimeoutError`, which
  is not a `ClientError`) and wraps them with the exact prefix
  `network error fetching`. That prefix is load-bearing: `is_transient_fetch_error`
  keys on it. HTTP >= 400 is wrapped as `HTTP <status> fetching <url>`.
- `error_text` (`_pdf.py`) renders the wrapped exception as `str(err)` or, when
  that is empty, its class name. aiohttp raises its timeouts argless, so without
  it the message ended in a bare colon -- and that message is user-visible on the
  `snapshot_stale` Repairs card, the `last_error` sensor attribute, and in
  diagnostics. A `ClientResponseError`, `TooManyRedirects` among them, is
  rendered as its class and status alone (`ClientResponseError 400`; a status
  of 0, aiohttp's default on `TooManyRedirects`, is left out): on an
  answer aiohttp could not parse, its message quotes the offending status line,
  header or chunk, which is the server's to choose. A `ServerDisconnectedError`
  is rendered as its class alone: when the server hangs up inside its header
  block, it carries the reason phrase and headers aiohttp parsed so far. The
  ENTSO-E client uses it for the same reason (`api.py`). It and every address
  a message here names are cut to 500 characters (`shown_text`): most links
  are read off a supplier's page, and the longest real one,
  Elegant's archive, is 366. The same cut holds every message where last_error
  keeps it, since a parser's message can quote what it read, as long as the
  card or answer makes it: `fetch_shared` (`snapshot_store.py`) cuts the
  failed fetch's message it hands back and caches, the coordinator cuts a
  failed tick's and ENTSO-E's (`coordinator.py`, `coordinator_prices.py`), and
  `_sync_entsoe_auth_issue` the text the `entsoe_auth_failed` Repairs card
  quotes. So do the warnings that log such a message: the excise law's, whose
  error quotes a figure `float()` could not read, and the historical day-ahead
  walk's, whose ENTSO-E error quotes the acknowledgement's reason or the
  document it could not read.
- `_is_pdf_payload` (`_pdf_payload.py`) validates by magic bytes (`%PDF`, allowing a
  leading UTF-8 BOM that OCTA+ prepends and blank space after it, which some
  servers emit), not Content-Type, because some CDNs return 200 + text/html for
  a missing PDF, and Engie's API returns octet-stream for valid PDFs.
  Tolerating the prefix is only half the job, so `_fetch_validated_pdf_bytes`
  and OCTA+'s archive **strip it** (`_strip_pdf_prefix`) before returning: those
  bytes still have to parse, and pdfplumber cannot read them -- it fails such a
  file with `No /Root object! - Is this really a PDF?`, which reads like a
  corrupt card rather than a few stray bytes. pypdf recovers on its own, so this
  is what keeps the `aligned` and `layout` variants working on such a card.
  A payload that is not a PDF raises `expected a PDF, got a web page, at <url>`
  when it opens with a tag past any BOM and blank space, which `is_missing_card_error`
  reads as a card not there, and `expected a PDF, got something else, at <url>`
  otherwise. Both say what came before the address, so the check reads the
  message's start and a cut of the message, where last_error keeps it, cannot
  change the answer. What came
  goes to the debug log only: the message reaches `last_error`, the Repairs
  card and the sensors' attributes, and copying the payload's first 80 bytes
  into it put whatever the server sent there, links and images included.
- `_storage_error_code` (`_pdf_payload.py`) splits one case back out of that
  catch-all. An object store refusing the read answers the proxy in front of it
  with its own XML error document, which the proxy passes through as a 200, so
  the payload is not a PDF and used to report as a permanent parse failure.
  Azure Blob and S3 both shape it as a root `<Error>` carrying a `<Code>`; the
  match is anchored at the start of the payload so an HTML page that merely
  mentions such a block is not caught. The BOM and blank space ahead of a
  payload are counted in its first 1024 bytes only, where Acrobat looks for
  `%PDF`, and the document is matched in the 1024 after: the payload is judged
  on the event loop, and on 64 MiB of blanks the pattern took 5 s. A hit is wrapped as
  `storage error fetching <url>: the store refused the read` and classifies as
  transient, because no code change can fix it; the `<Code>` goes to the debug
  log. Luminus switched anonymous access off on the storage
  account behind `api-next/get-pricelist` on 2026-08-10 and every card came back
  as a 248-byte `PublicAccessNotPermitted` document, which raised the
  `extractor_failed` card on every Luminus entry, asking users to report a layout
  change that had not happened.
- `read_capped` (`_pdf.py`) reads every body, card or page, and refuses one
  past `MAX_RESPONSE_BYTES` (64 MiB, about 12x the largest real card), bounding
  what a broken or hostile server can pull into coordinator memory. The cap
  holds on the bytes as they stream, not only on a declared Content-Length,
  which a chunked answer leaves out and a server can lie about.
  `read_text_capped` reads a page, an API answer or a table under a cap of its
  own, `MAX_TEXT_BYTES` (8 MiB): text is decoded and parsed whole, mostly on
  the event loop, at many times its size in memory, and 8 MiB of JSON took
  1,4 s and 185 MiB to load on a Raspberry Pi where 63 MiB had held the loop
  for 14 to 47 s. Measured on 2026-11-06 the largest real answers are
  energy-charts' from 2015 to November 2026 (2,3 MB, growing 0,6 MB a year),
  the CWaPE document listing (1,9 MB) and an OCTA+ archive sheet, a card in
  base64 (1,6 MB). `read_text_capped` passes it to `read_capped` as its
  `limit`, and the live check's counting wrapper (`_counting_reads`) forwards
  whatever it is called with, so it still sees every body. A caller whose
  document is known to be small passes a tighter `limit` to `fetch_text`: a
  card archive row is held to 256 KiB (`CARD_ARCHIVE_MAX_ROW_BYTES`, the
  largest of 4,894 rows on 5 November 2026 being 11,6 kB) and an archive table
  to 1 MiB (`ARCHIVE_TABLE_MAX_BYTES`, `network.json` the largest at 78 kB).
  The listings slowest to read on the event loop are held to 1 MiB too
  (`LISTING_MAX_BYTES`): those of Aspiravi, Brusol, Cociter, Ecopower, Eneco,
  energie.be, OCTA+'s archive and Trevion, and Synergrid's download page. Most
  read each link as an address, at some 50 µs, so 8 MiB held the loop for 4 to
  7 s, and longer where the links are short; the other listings took under
  2 s. The largest of them was Eneco's, 223 kB on 2 January 2027. All three
  are in `const.py`. `read_text_capped`
  replaces what does not decode, so a mislabelled page is refused by its parser
  as an `ExtractorError` rather than raised as a `UnicodeDecodeError`. It reads
  a page in the charset it declares only when that is UTF-8, Latin-1, cp1252 or
  ASCII (`_charset`, each name normalised through `codecs.lookup`, read off
  the first 256 characters of the Content-Type and not through
  `resp.charset`, which raises on some headers and takes seconds on others),
  and in
  UTF-8 otherwise: Python decodes in any codec it ships, on the event loop
  here, and punycode is quadratic (200 kB took 4,4 s on a Raspberry Pi). On
  2026-11-06 every source declared UTF-8, Justel ISO-8859-1, or nothing. The
  ENTSO-E, energy-charts and SMARD answers, the CREG rate file and Synergrid's
  download page are read through it too, and the Brugel sheets through
  `read_capped`.
- The decode bound (`_pdf_bound.py`, pypdf's and pdfminer's wrappers in
  `_pdf_bound_pypdf.py` and `_pdf_bound_pdfminer.py`) holds what a card's streams may decode
  to, counted on each reader as it reads the card. `read_capped` bounds the
  download, not what it inflates to. pypdf limits each stream (from 6.0.0) but
  not what a whole document decodes to, and pdfminer decompresses with no
  limit at all, both in a worker thread the fetch timeout cannot cancel: a
  20 kB file inflating to 20 MB took 26 s on a Raspberry Pi, and one of 200 kB
  ran away. The total is `_MAX_DECODED_STREAM_BYTES` (32 MiB), and each reader
  is held to it while it reads the card, `bounded_pypdf` around the plain
  reader, from opening the file, and `bounded_pdfminer` around the layout and
  aligned ones: every read of a stream counts, each time it is read, so a
  content stream counts once for each page drawing it, a form once for each
  time it is drawn and a ToUnicode map or font file each time a font is loaded
  from it, since the readers interpret each again (a 2,7 kB file whose one
  stream served 16 pages kept pdfplumber busy for 100 s); each inflate counts,
  every step of a stream inflated more than once, and is held to what is left
  of the bound before it is held, the cross-reference and object streams the
  readers inflate opening the file included; a stream counts what its
  decoding hands back past its last inflate, and its length each time that
  fails, pypdf decoding a form that fails again at each draw (one of 95 kB
  ran past 60 s with nothing counted); and a search pypdf makes of
  the whole file, which it copies and searches for each reference to an
  object its table lacks or misplaces, counts the file's length (2000
  references to an object not defined took 60 s in a file of 2 MB, each
  counting as one object parsed), and so does each copy it makes of the
  file, for each such search and for each line of a cross-reference table
  it cannot read, or once a table from pypdf 6.21.2 (4000 such lines took
  19,9 s in a file of 2 MB); from pypdf 7.3.0 it copies the file once a
  read and scans it for every object at once, and that copy counts; no
  shipped fixture, nor any of the 4879
  cards the archive held on 2026-11-19, has pypdf make either. Each
  rebuild of the cross-reference table, for which pypdf looks through the
  whole file for every object and trailer and reads each, counts the
  file's length too: with strict off pypdf rebuilds the table once for
  each generation of a table not starting at object 0 whose entry it
  cannot read, and only the objects it read counted (30 000 rebuilds of a
  file of 600 kB took 46 s, where the file is now refused at the 56th, in
  0,4 s). A file under 1 kB counts little for each, so the rest of the
  bound and the parse count hold it: a cross-reference stream packing
  32 768 generations into 871 bytes has pypdf rebuild the table 32 768
  times in 12 s, and one of 1233 bytes is refused at the 26 679th
  rebuild, in 10,5 s, where the parse count stopped it at the 47 796th,
  in 18 s. Of the 326 shipped fixtures, 17, Luminus cards of 180 to
  220 kB, have the table rebuilt once and read as before. Each entry a
  section of a table declares counts 200 bytes before pypdf reads it, from
  6.21.2, whose reader asks how many with a method of its own: a table of
  1 000 000 entries, a 20 MB file, held 170 MB more and took 7,3 s. The most
  a shipped fixture declares is 5972, a DATS 24 card.
  A check made beforehand, on a
  reading of the file, missed what the readers do: pypdf counted nothing for a
  page's content written into the page (a 175 kB file decoded 60 MB), a form
  once however often it was drawn (a 934 B file took 77 s) and a ToUnicode map
  pages share once, and pdfminer finds pages and objects its own way (a page
  tree only one reader walks, two cross-reference tables, a font file tagged
  as an image, a filter after DCTDecode, a predictor between two inflates),
  each letting it decode 40 MiB and more uncounted. pypdf also loads every font
  a page or form names each time it is drawn, reading widths and encodings no
  stream holds (a 3 kB file naming one font 200 times in a form drawn 200
  times took 10,8 s), so a font load counts `_FONT_LOAD_BYTES` (1 kB) and
  pypdf loads the same dictionary to a font once a read. pdfminer keeps a
  font it finds by reference, but built one written into the resources
  again for each page or form drawn, its widths with it (100 000 widths
  drawn 400 times took 46,7 s), so it too builds a dictionary into a font
  once a read, and the font it made for each name the resources lack
  (naming one cost 146 us a token on a Raspberry Pi) once a read too. A
  damaged FlateDecode
  stream, cut short or failing its checksum, counts again once for every
  `_DAMAGED_FLATE_UNIT` (16 kB) of the stream under pdfminer, which inflates
  one a byte at a time in a time quadratic in its size. pypdf reads one cut
  short at once, but goes on past a failure, or a gzip header, a byte at a
  time to the end of the stream, so there such a one counts again, its
  length as well. The costliest such stream the archive held on
  2026-10-14, on Bolt's professional Plenty fixed card of June 2026, takes
  12,6 s of CPU on a Raspberry Pi, and under the bound one can cost 52 to
  105 s, where before it was unbounded. On 2026-11-19, across the shipped
  fixtures pdfminer counts at most 9,8 MB and pypdf 7,4 MB, and across the
  4879 cards the archive held the most is 22,3 MB, pdfminer reading Frank's
  variable card for Flanders of April 2025, so the bound leaves about half
  as much again. LZW, run
  length and CCITT fax are refused while a card is read, and under pypdf
  JBIG2, which it hands to an outside program, and Brotli, which hid what
  it decodes to behind a second filter (973 bytes took 28 s): no reader
  decodes an image
  to read text, pdfminer decodes the first three in pure Python with no
  limit (400 bytes of CCITT took 3,4 s), and no card carries one. An
  ASCII85 stream over `_MAX_ASCII85_BYTES` (1 MiB) is refused on both,
  whatever filter made it, since decoding it takes
  about 90 bytes of memory for each (16 MiB of it peaked at 1,7 GiB) and the
  largest a card carries is 2,2 kB. An RC4 decryption, which pdfminer runs a
  byte at a time (1 MiB took 365 s), counts its length times itself over
  `_RC4_UNIT` (16 kB) before it runs, as a damaged inflate does; every
  encrypted card is AES. A PNG predictor whose row is wider than both its
  stream and 16 kB is refused under pdfminer, which holds a row of that width
  before it reads any (64 Mi columns took 581 MiB). What pdfminer lays out
  and holds is held too, since it grows with what the bytes draw rather than
  with the bytes: a 6,5 kB card drawing 488 000 glyphs on one page held
  1,1 GB, pdfplumber's pass dropping duplicate glyphs took 303 s for 40 000
  on a page, 2 MB of saved graphics states held 552 MB, 400 kB of operands
  left waiting took 157 s, and 20 000 empty pages 302 s. A card lists at
  most `_MAX_PAGES` (50) pages, on both readers; pdfminer builds at most
  `_MAX_PAGE_OBJECTS` (120 000) glyphs, forms and images on a page and
  `_MAX_CARD_OBJECTS` (180 000) on the card; no stack of its interpreter or
  of any of its parsers holds more than `_MAX_STACK` (5 000) at once, arrays
  and dictionaries nest at most `_MAX_NESTING` (20) deep, and a path not yet
  painted has at most `_MAX_PATH_SEGMENTS` (450 000) segments. Each is about
  ten times the most any shipped fixture or any of the 2488 cards the
  archive held on 2026-10-15 reaches: 5 pages, 11 213 objects on a page of
  a Luminus card and 17 374 on a Cociter card, 407 on a stack, 2 deep and
  42 987 segments on a page of a Bolt card. On 2026-11-19 the 4879 cards
  the archive held reach 8 pages and 21 637 objects on a card, a DATS 24
  card, so the page and card bounds are six and eight times that; a page
  of 119 000 glyphs holds
  437 MB and takes 56 s on a Raspberry Pi. A font's map reaches 750 on a
  stack, on an OCTA+ card, across the shipped fixtures and the 4879 cards
  the archive held on 2026-11-19. The parsers reading the file itself and
  its object streams are held to `_MAX_FILE_STACK` (20 000) and
  `_MAX_FILE_NESTING` (40) instead, as a card reaches 1824 on a stack
  there, an energie.be one, and nests 5 deep (20 000 numbers in arrays
  nested 800 deep took 23 s, from a 42 kB file). pdfminer.six 20251230
  formats a parser's whole stack at each keyword it reads, for a debug log
  it writes or not, so an array of keywords cost its length squared (8000
  references in a page tree took 124 s, from a 48 kB file): a stack shows
  as nothing while a card is read. No path is painted while a card
  is read, its text being read off its glyphs alone (a page of a Bolt card
  held 123 000 segments), pdfplumber lets go of each page once read rather
  than with the document, and its `dedupe_chars` finds each glyph it keeps
  at once rather than by looking it up in the page's list. What a reader
  parses is held too, counted as it parses, since what the bytes draw costs
  even when it builds nothing: 78 kB inflating to 32 MB of numbers no
  operator takes held pypdf 238 s and 1,2 GB, and 3 MB of paths pdfminer
  does not paint took 45 s. A reader parses at most `_MAX_PARSED`
  (3 000 000) objects of a card: under pdfminer each token but a comment
  of the file, of a content stream for each page drawing it and of a form
  for each draw, and of a font's maps and programs, and each font, colour
  space, form or image and procedure set of the resources it walks for a
  page or a form drawn, the kinds it reads of them, each reference it
  resolves (a 700-byte card naming an object that refers to itself had it
  resolve that for good) and each line it reads backwards from the end of
  the file (2 MB of line ends there took 4,7 s); under pypdf each operand
  and operator of a content stream each time it is interpreted, which
  from 7.0.1 it does only to one that can show text, those pypdf 7.3.0
  matches outside its `read_object` included (it holds a stream to 2
  million tokens but not a read, and a form of 1,9 million drawn ten
  times took 85 s on a Raspberry Pi), each
  element of an array or dictionary, each byte its reader module passes
  over one at a time, the blanks and comments ahead of an object's
  header or of an object an object stream lists (a table pointing 10 000
  entries at one run of 5000 blanks took 28,7 s, from a 5 kB file), each
  field of an entry it reads of a cross-reference stream, which
  writes one in as little as a byte (a million entries took 27,7 s and
  215 MB, from a 1,3 kB file), and each byte it reads again of an object
  stream, all of whose objects it reads each time it reads one of them
  (5000 bytes listed 2000 times took 6,4 s, from a 440-byte file; a
  stream listing each object once, as every shipped fixture's and every
  archived card's does, counts nothing), and each entry of an array or
  dictionary a reference names, each time the reference is followed, since a
  reader copies or walks it again there (one of 19 000 numbers a page's box
  named 3000 times took 57 s and 1,4 GB, from a 62 kB file; the most a
  fixture counts went from 912 887 to 921 000 with them). On 2026-11-19 a shipped fixture
  passed over 17 677 such bytes at most and read 17 703 such fields, and
  the most a fixture counts under pypdf went from 892 347 to 912 876 with
  them (912 887 under pdfminer, a Bolt card of 2,7 MB), while across the
  4879 cards the archive held that day the most went from 1 161 358 to
  1 177 730 (1 177 205 under pdfminer), on a Bolt fixed card of October
  2026 in French. This is about two and a half times that, since what it
  lets through is CPU: a token of a
  Bolt card costs pdfminer about 40 us on a Raspberry Pi, and of 30 kinds
  of operator made up to cost more none costs over a twentieth more but
  one showing a glyph for every four tokens, half as much again, which the
  object bound holds to 180 000 glyphs, so the most it lets through takes
  about 140 s.
  A comment counts nothing: pdfminer passes over one in a time linear in
  its length, the decode bound and the download cap holding how many
  bytes it passes over. A token pdfminer gathers, a comment included, and
  the data of an inline image count once at most but are grown a byte at a
  time, in a time quadratic in their length (1 MB of inline image data
  took 352 s on a Raspberry Pi), so pdfminer gathers none longer than
  `_MAX_TOKEN_BYTES` (16 kB), checked each time it reads through its
  buffer. The longest any card reaches is 1815 bytes, on a TotalEnergies
  card, and no card carries an inline image; 8 MB of strings 16 kB long
  took 29 s on a Raspberry Pi, where the same bytes in strings of 1 kB took
  22 s. pypdf gathers both into growing buffers, in a time linear in their
  length. pdfminer grows a line a buffer at a time the same way, reading
  it forwards as it looks for the end of a stream whose length is wrong
  or for the objects of a file whose table is broken (a stream saying it
  is empty carrying 16 MB with no line end took 47 s), so a line is held
  to `_MAX_TOKEN_BYTES` too, the longest a card reaches being 140 bytes;
  the lines it reads backwards from the end of a file, looking for its
  table, which it grew the same way (16 MB with no line end after its end
  took 46,8 s), are found in the file whole, in a time linear in it.
  pdfminer takes at most `_MAX_STEPS` (8 000 000) steps, a step each time a parser looks at its
  buffer again: most make or end a token, but a NUL byte, a lone `>`,
  each escape in a string or a name and each line a parser reads take one
  each, which the parse count does not see
  (2 MB of NUL bytes took 7,5 s on a Raspberry Pi, in the file itself held
  only by the download cap). On 2026-11-19 the most a shipped fixture
  takes is 2 550 986, a Bolt card of 2,7 MB, and the most an archived card
  takes 3 310 682, that Bolt card of October 2026, and this is about two
  and a half times that: a step costs at most
  about 8,5 us, a line of a stream read to its end, so the most it lets
  through take about 68 s. pypdf reads at most `_MAX_LINES_BACK` (4096) lines
  backwards from the end of a file, looking for its end marker and the
  pointer to its table, a block of 8 kB for each (a file of short lines
  with no end marker took about 9 s a MB on a Raspberry Pi). A card reads
  4 at most, and pypdf itself reads up to 1000 more recovering a broken
  pointer past up to 1000 end markers repeated; 4096 take about 70 ms. pdfminer
  loads at most `_MAX_CMAPS` (4) of the CMaps it ships for a card, each a
  font's encoding or a map it names, counted by name whether it loaded it
  for this card or an earlier one: a load costs up to 7,9 MB, the
  ToUnicode map of Adobe-GB1, and 0,15 s, and a 3 kB card naming all 144
  took 2,9 s and held 135 MB. pdfminer keeps each it loads for good, under
  the name the card gives, which it reads the same file for whatever NUL
  bytes or path it carries, so what a read added to its caches is dropped
  once the read ends. No card names one, every font of theirs naming an identity
  encoding pdfminer makes without loading anything. pdfminer makes each
  name and keyword it reads once and keeps it for good, so that one read
  twice is the same object, which it compares them by: each card naming
  new ones grew its tables, 100 000 of them by about 20 MB, refused or
  not, and 2,9 million by about 500 MB. While a card is read, one its tables lack
  is made once for the read and kept with it rather than in the tables,
  which hold only what pdfminer made importing its modules, and it makes
  at most `_MAX_SYMBOLS` (10 000) for a card. The most a card makes is
  893, all but 35 of them names, on energie.be's dynamic card for Flanders
  of September 2026, and at most 17 are named by no other card; each held
  costs about 200 bytes. A reader builds at most `_MAX_FONT_ENTRIES`
  (1 000 000) entries of a card's fonts, each code a range of a font's
  ToUnicode map, encoding or widths gives, or its program's own tables,
  counted before the range is gone through, and under pypdf each code of
  a ToUnicode map once it is built; a code listed on its own is a token
  parsed. A range takes a line, and
  2,8 kB mapping 2^32 codes ran pdfminer out of memory after 52 s, while
  pypdf held 970 MB for 48 fonts of the 100 000 codes it maps at most for
  one. Under pdfminer an entry of a map counts once more for each
  character past its first it maps to, since a range gives every code of
  it the characters its line names, up to 4 000: a 1 kB card holding one
  font of 65 536 codes so mapped held 500 MB, where the codes alone let 15
  such fonts through. pypdf gives a code of a range at most 8. The most a
  card reaches is 196 659 under pdfminer and 198 676 under
  pypdf, on Energy Knights' cards mapping three fonts of 65 536 codes
  each to a character apiece, the most characters past the first any
  shipped fixture maps being 163, on a Bolt card, and this is about five
  times that, pypdf holding about 180 bytes a code. A reader makes at most
  `_MAX_CHARACTERS` (100 000) characters of text of a card, counted as
  they are made: each glyph's text as pdfminer lays it out, and under
  pypdf each character a font's map gives a code shown, each its encoding
  gives a code past the first, from 7.3.1 the first too where the map
  lacks the code, and each space or line end pypdf puts
  between them. A glyph shows the characters its font maps it to, which
  the glyph and font counts do not see: a ToUnicode map gives a code up
  to 4 000 under pdfminer and 256 under pypdf, and an encoding gives it a
  glyph name as long as the card writes it, so a 4,8 kB card had pypdf
  make 1 024 000 000 characters and hold 1,1 GB, and a 1 kB card had
  pdfplumber lay out 32 000 000 and hold 2,7 GB. pypdf joins what a
  string's codes give only once it has looked them all up, and builds a
  line of many strings before anything reads it, so the characters count
  as a font's encoding or map hands them out. From 7.3.1 pypdf makes the
  text of a string's codes through `Font.get_unicode_characters`, which
  gives a code the map lacks what the encoding gives it, no longer looked
  up in the map, where it counted (40 000 runs of 50 characters of
  Helvetica, which has no map, read to 2 000 000 characters in 7,3 s), so
  what that hands back counts too, less what the map and encoding counted
  handing it out. pypdf also copies all a page
  holds each time it ends a run of text, in a time quadratic in the
  characters, and puts in, uncounted, a space for a wide gap between the
  strings of an array it shows, so a page holds up to twice what is
  counted: 99 000 runs of a glyph and such a space each, the most the
  budget lets through, took 65 s on a busy Raspberry Pi. Checking each
  move or string shown for the line or word it starts, pypdf made the
  page and the line one string to take its last
  character, copying the page each time (on a page holding 400 000
  characters, 20 000 moves that went nowhere took 6,4 s), and a move to
  the right put a space in, one down a line end, with no glyph shown
  (80 000 pairs of moves took 15 s): while a card is read the check is
  handed the page's last character alone, all it reads of it, what it
  appends is put back on the page, and the space or line end counts as a
  character made. The check is wrapped only while it takes the line and
  the page where pypdf 6.7.1 to 7.2.0 hand them, and is left as it is
  otherwise. The most a shipped fixture makes is 17 037 under pdfminer and
  17 321 under pypdf, both on Cociter's dynamic card of April 2026, the
  longest text the archive held on 2026-11-06 being the same card's of
  November 2026, 18 197 characters; on 2026-11-19 the longest the archive
  held is 22 191 characters under pypdf, a DATS 24 card of May 2026, and
  this is about four and a half times that. A
  refusal ends the read where it is made, raised as an error no
  reader catches: pypdf
  catches any error a form raises and goes on to its next draw, logging
  each, 99 984 lines for one file. pypdf reaching one of its own limits is
  refused too, under pypdf's own words for it. The readers are wrapped
  once per process: a second copy of the three modules, as the live check
  loads under a package of its own, finds the wrappers in place by a
  marker they carry and reads through them, held to its own bound, where
  it wrapped them again and had each read counted once for every copy.
  The checks only count, and what they change (a font a reader builds once,
  the paths pdfminer no longer paints, a page let go of once read, a glyph
  found at once, a name made for the read alone, the page's last character
  alone handed to pypdf's check of a move) leaves the text as it was, so a card under the bound
  renders to the same text as before, and only these refuse: a file a
  reader cannot open is left to it to fail on.
  The bound needs pypdf 6.7.1 or later, the first release that maps
  at most 100 000 codes for a font, which the bound counts once the map is
  built, and the manifest asks for 6.21.2, the gas integration's floor
  too (see `docs/architecture.md`); 6.6.0 was the first whose text extraction loads its fonts through
  `Font.from_font_resource`, which the bound counts too. pypdf 6.20.0 moved
  its font module into its `generic` package, and the bound takes it from
  either place.
- `checked_request` (`_pdf.py`) sends the integration's GETs and HEADs: the
  four helpers here (`fetch_text`, `_fetch_validated_pdf_bytes`,
  `head_freshness_key`, `head_or_raise`), the ENTSO-E, energy-charts and SMARD
  clients (`api.py`), the Brugel sheets, the CREG rate file, Synergrid's page
  and workbooks, and the CWaPE and Fluvius workbooks. It turns aiohttp's
  redirects off and follows them itself,
  one hop at a time, checking each address with `_refusal` before it is asked.
  aiohttp sent the request on to wherever a redirect pointed before anything
  could look at it, so a host the integration trusts could make Home Assistant
  GET or HEAD any LAN address, path, query and login included, and checking the
  answer afterwards only kept that answer out of `last_error`. `_refusal`
  refuses an address that is not https, one carrying a login (aiohttp would
  send it as Basic credentials), one whose host holds a control character
  (the resolver reads a host only up to a NUL, so `127.0.0.1`, a NUL and more
  reached 127.0.0.1) and one whose host is an address literal off
  the public internet: private, loopback, link-local, reserved, multicast,
  unspecified or carrier-shared, IPv4 or IPv6, an IPv4 address written as IPv6
  included, and the short or numeric IPv4 spellings the C library reads as an
  address. A name is not looked up: over https the host it leads to still has
  to show a certificate the client trusts for that name. Every card, listing and
  API the extractors read is served over https by a public name, so this refuses
  nothing real. The redirect is not held to the requested site, since a supplier
  legitimately leaves it: energie.be's document API on azurewebsites.net
  answers with a redirect to its storage on blob.core.windows.net. A caller that
  knows where its cards sit passes `hosts`, and every hop is held to those hosts
  as `on_hosts` holds a link (`_refusal`): Dots's card address redirects to the
  month's card on its own site, and `fetch_pdf_text_aligned` takes it. The hops
  share the caller's timeout, a chain of more than `MAX_REDIRECTS` (5) raises
  aiohttp's `TooManyRedirects` as aiohttp's own limit of ten did, and on
  2026-11-06 no source answered with more than one. A refused address raises an
  `ExtractorError` that names the address asked; where a redirect pointed goes
  to the debug log only. The HEAD probes are held to it like the fetches:
  Aspiravi probes the links its listing prints. `head_freshness_key` answers
  `None` there, no signal, `head_or_raise` raises an `ExtractorError` and
  `head_ok` answers `False`. The scripts that request a URL themselves go
  through it as well: the live check's HEAD of Mega's professional cards,
  `scripts/probe_endpoint.py` and the card archive's download of a kept card.
- `_links.py` holds a card link read off a supplier's page or API answer to
  where that supplier's cards sit. `_refusal` alone would let it through to any
  public host with a trusted certificate. `on_hosts(url, hosts)` keeps an https
  address on one of the hosts given, on the default port, and drops any other.
  `on_page_site(page, href)` reads a link a page lists against that page, and
  drops it where it leaves the page's own site. EnergyVision's Brusol cards and
  listing script, Cociter's index, Aspiravi's two pages, Trevion's listing and
  Dots's home page go through `on_page_site`; Ecopower's pages, Eneco's listing,
  energie.be's two APIs and Frank's Sanity answer go through `on_hosts`, each
  with a `_CARD_HOSTS` of its own, and the redirects of Dots's card addresses
  through the `hosts` of `checked_request`. Every card these sources have named, in the card
  archive and live on 2026-11-06, sits there, so a link to another host, even
  over https, is one a changed page or answer carries.
- `is_transient_fetch_error(message: str) -> bool` (`_pdf.py`) classifies an
  `ExtractorError` message: `network error fetching` and `storage error fetching`
  are always transient; among HTTP statuses, 5xx plus 408/429/403 are transient
  (Cloudflare-fronted suppliers intermittently answer with a 403 anti-bot
  challenge or a retryable 429), while 404/410 are permanent (card renamed or
  withdrawn) and must fail fast. A message opening with `OUT_OF_STEP` is
  transient too: a card refused because the card it is read with came from
  another month (Bolt Plenty Online and the Online card), which the next
  fetch pairs again.

### Text extraction strategies

Three extraction strategies exist because Belgian cards render tables three
incompatible ways. All three fail loud (raise `ExtractorError`) when a PDF has
pages but no decodable text, rather than returning blank text that every
downstream regex would miss silently.

| Symbol | Signature (sync) | Solves |
| --- | --- | --- |
| `extract_pdf_text` | `extract_pdf_text(payload: bytes) -> str` | Default pypdf extraction. Logs and skips pages pypdf returns `None` for (undecodable fonts); raises only if every page fails (`_pdf_render.py`). |
| `extract_pdf_text_layout` | `extract_pdf_text_layout(payload: bytes) -> str` | pdfplumber's default `extract_text()`, which rebuilds each row from glyph coordinates (it is not called with `layout=True`), for cards with rotated DSO/tax columns that pypdf drops (TotalEnergies). Runs `dedupe_chars()` first to drop stacked duplicate glyphs (for example `55,,09` rendered instead of `5,09`) (`_pdf_render.py`). |
| `extract_pdf_text_aligned` | `extract_pdf_text_aligned(payload, y_tolerance=3, x_join_threshold=0.0) -> str` | Re-groups `extract_words()` output into visual rows by y-coordinate for column-major cards (OCTA+). `x_join_threshold` is opt-in: leave `0.0` to keep words separate; pass ~1.0pt to glue sub-point-gap glyphs (`5 ,0 3 2 9` into `5,0329`). Pages joined with form-feeds (`_pdf_render.py`). |

### Number, sign and VAT parsing

| Symbol | Signature (sync) | Solves |
| --- | --- | --- |
| `to_float` | `to_float(text: str) -> float` | Parse a Belgian/French decimal (`15,93` or `0.102`). Strips every Unicode space variant used as a thousands separator (NBSP, thin space, NNBSP, line separator) before swapping comma for dot, so `5 029` does not raise (`_parse.py`). A figure that is not finite, `inf`, `nan` or a run of digits too long for a float, raises ValueError, as a figure that does not read does. |
| `finite_number` | `finite_number(value: object) -> float \| None` | A JSON number as a finite float, or `None` for a bool, a string, NaN, an infinity or an integer no float holds, which `float()` raises OverflowError on. The archive's tables read their figures through it (`_parse.py`). |
| `parse_sign` | `parse_sign(char: str) -> float` | Return `-1.0` for any hyphen/dash/Unicode-minus, `+1.0` otherwise. Use as `base = parse_sign(m.group(N)) * to_float(m.group(N+1))` so a card that swaps to U+2212 or flips polarity does not silently break the parser (`_parse.py`). |
| `SIGN_CHARS` | module constant | Character-class string `+\-` plus six dash variants, to drop into a regex as `[` + `SIGN_CHARS` + `]` (`_parse.py`). Supplier PDFs flip silently between these on re-renders. |
| `LINE_BREAK` | module constant | The blanks between two fields that hold a line break, to drop into a regex where `\s*\n\s*` would go: the same text, read one way. Two runs of `\s` either side of the break split a run of blank lines between them in every way before what follows failed, which cost the square of the run (`_parse.py`). |
| `fold_accents` | `fold_accents(text: str) -> str` | Lowercase and strip Latin diacritics, so a literal test for `août` still matches an extraction that lost the accent to `aout`. Fold both haystack and needle (`_parse.py`). |
| `vat_multiplier` | `vat_multiplier(text, *patterns, default=1.06) -> float` | Read the VAT percentage from a card header (each supplier phrases it differently) and return `1 + N/100` via `to_float` (so `21,5%` works). Falls back to `default` (1.06, illustrative current Belgian residential rate) when no pattern matches (`_pdf.py`). |
| `printed_vat_rate` | `printed_vat_rate(text, *patterns) -> float \| None` | The same read without the fallback: the stated rate as a fraction, or `None` (`_pdf.py`). |
| `with_vat_basis` | `with_vat_basis(snapshot, printed, *, professional=False, grossed=None) -> SupplierSnapshot` | Record `card_vat_rate` and `assumed_vat_rate` on the snapshot (`base.py`, through `_vat_basis.vat_basis`). `grossed` says whether the parser grosses this leg's formula by the stated rate; it defaults to whether the leg has formula coefficients (`_vat_basis.vat_grossed_fields`), and a parser passes `False` for a formula printed VAT-inclusive or carrying its own multiplier. |

### Belgium-specific table and date parsers

| Symbol | Signature (sync) | Solves |
| --- | --- | --- |
| `parse_sibelga_row` | `parse_sibelga_row(text: str) -> DsoOverlay \| None` | Build the Brussels overlay from the eight-column Sibelga row, which Engie's French cards and EnergyVision's Dutch Brusol cards print identically: distribution Normal/Pleines/Creuses/Excl Nuit, metering fee, power term at or below 13 kVA, power term above it, transport. Folds the metering fee into each power band, since a connection pays both, and calls `parse_brussels_osp` for the OSP table. `None` when the row is absent, leaving the caller to decide whether that is a card without a Brussels table or a drift to refuse. Bolt, Mega and TotalEnergies print other layouts and keep their own readers (`_parse.py`). |
| `parse_brussels_osp` | `parse_brussels_osp(text: str) -> dict[str, float] \| None` | Parse the Brussels Brugel OSP annual-fee table off a Sibelga card. Anchors on the public-service-obligation block in either language (`Obligations de Service` or the Dutch `Taks openbare dienstverplichtingen`; case-insensitive, since Bolt lowercases the `s`) and each `<bound> kVA <value>` row, returning every band the card prints (`le1_44` through `gt56`) or `None` when absent. A Brussels card one of the eight was not read off is refused where its overlay is built (`brussels_sibelga_overlay`, `providers/base.py`): the homes on that band would be billed no levy, unsaid. The open-ended top row is told apart by the `>` in front of its bound, since `> 36 et <= 56 kVA` and `> 56 kVA` both end in `56 kVA`. Populates `DsoOverlay.brussels_osp_by_tier` (`_parse.py`). |
| `require_every_area` | `require_every_area(supplier, card, keys, *, block=None) -> None` | Raise `ShortNetworkTableError`, an `ExtractorError` carrying the card, naming the areas its network table lacks; the card archive keeps the card for its month (`_published`, `scripts/archive_cards.py`). A partial table is worse than none: a card adopted without one area leaves every entry on it failing each tick while the last good card is gone from the cache, and an empty one lets the backfill skip whole months. Aspiravi, Belvus, Bolt, Cociter, EBEM, Ecopower, Elegant, Eneco, energie.be, Energy Knights, EnergyVision, Engie, Frank, Luminus, Mega, OCTA+, TotalEnergies and Trevion ask it in `fetch` alone, so a past month's card keeps a short table: its energy is still what the month and a signing cohort are billed, and the month cache bills the missing area on the nearest card of the same calendar year that prints it, never another year's, whose network tariffs differ (`_with_nearest_area`, `snapshot_areas.py`). Ecofix and Dots Energy keep no archive of their own and ask it in `fetch` alone (`_parse.py`). |
| `running_month_short_of_an_area` | `running_month_short_of_an_area(out, keys, year_month) -> bool` | Whether `year_month` is still running and its card's network table lacks one of `keys`. The month walk reads the running month through `fetch_for_month`, which is the live card again: Aspiravi, Belvus, Bolt, Cociter, EBEM, Ecopower, Elegant, Eneco, energie.be, Energy Knights, EnergyVision, Engie, Frank, Luminus, Mega, OCTA+, TotalEnergies and Trevion answer `None` on it, so the current card stands in, as it does when `fetch` refuses the same card. A closed month keeps its short table (`_parse.py`). |
| `parse_valid_until` | `parse_valid_until(text: str) -> date \| None` | Best-effort parse of the card's validity date, anchored within ~200 chars after a validity keyword (`geldig`/`valable`/`validit`/`valid `). Tries spelled-out `<day> <month> <year>`, numeric `DD/MM/YYYY` (or `DD/MM/YY`), then bare `<month> <year>` (last day of month). Clamps candidates to a symmetric 5-year horizon around Brussels-local today so a corrupted footer date does not produce a bogus year. Returns the latest match or `None`. Populates `SupplierSnapshot.valid_until` (`_validity.py`). |
| `text_mentions_month` | `text_mentions_month(text, year_month: date, month_names: tuple[str, ...]) -> bool` | Heuristic that `text` references the requested month+year inside an anchored window (first 1000 chars where the card title prints, plus validity-keyword windows). Accent-folds both sides and collapses whitespace so `mei\n2026` matches (`_validity.py`). |
| `archive_validity_check` | `archive_validity_check(snap, text, year_month, *, month_names=None) -> SupplierSnapshot \| None` | Confirm an archived snapshot actually covers `year_month`. Returns `snap` on pass, `None` otherwise, so a provider's `fetch_for_month` can fall back to the proxy rather than mis-bill. Two tiers: authoritative `snap.valid_until` month check when present; otherwise require a textual month mention (when `month_names` given, as eneco/cociter do) or accept on the URL resolver alone (when `None`, as ebem does) (`_validity.py`). |

Two supporting internals back these date parsers: `_MONTH_NAMES` (`_pdf.py`)
maps Dutch, French (with and without accents) and English month names to their
1-12 index, and `_validity_windows` (`_validity.py`) returns the ~200-char
context after each validity keyword so a retrospective month mention elsewhere
in the PDF does not masquerade as a validity statement. `_OSP_BOUND_TO_TIER`
(`_parse.py`) maps kVA upper bounds to the shared tier keys and is kept as
literals so this low-level helper stays decoupled from `const.py` (the keys must
match `const.CONNECTION_KVA_TIER_*`).

## How to implement a new provider

Grounded in the protocol above, a minimal new PDF provider looks like this:

1. Create `providers/<supplier>.py`.
2. Declare the products as `Contract` instances, one per product, with the right
   `kind`. Set `regions` if the product is not sold in all three regions; set
   `spot_indexed_injection=True` whenever the energy leg fetches no spots but the
   feed-in is index-linked, whether the index is per-hour (Cociter Variable) or a
   delivery-month mean (most of the static range).
3. Implement `async def fetch(session, contract_id, region) -> SupplierSnapshot`.
   Use the `_pdf.py` helpers: `fetch_pdf_text` (or the layout/aligned variants
   for rotated or column-major cards), `to_float` / `parse_sign` / `SIGN_CHARS`
   for numbers, `vat_multiplier` for VAT, `parse_valid_until` for `valid_until`,
   `parse_brussels_osp` for a Sibelga card. Build one `DsoOverlay` per DSO
   sub-area the card covers, keyed by the canonical `const.py` DSO keys. Raise
   `ExtractorError` on any parse failure; never invent a EUR value.
4. Populate `TaxOverlay`. Remember `vat_rate=0.0` means "prices are already
   VAT-incl"; only set a non-zero rate if the card ships ex-VAT numbers. Return
   the snapshot through `with_vat_basis(snapshot, printed_vat_rate(text,
   <your pattern>))`, reading the rate with the same pattern the formula is
   grossed by, so the archive can build its VAT consensus from the card and a
   formula grossed on an assumed rate is marked as such.
5. Populate `injection` (`InjectionRates`) if the contract has feed-in. For a
   monthly-indexed injection emit the printed `current` beside the month formula's
   `factor`/`base` and set `month_indexed` or `spp_indexed`, whichever index the
   card names, so it is never priced per hour; emit `factor`/`base` without either
   flag only for a genuine hourly-spot formula; use the per-slot triplet only for a TOU contract
   whose feed-in varies by slot, adding the per-slot coefficient pairs and
   `month_indexed` when each slot is itself a monthly formula. Injection values
   are never VAT-incl.
6. Optionally implement `probe` (usually `functools.partial(head_freshness_key, ...)`
   or a listing GET) returning a stable string, `None` when there is no reliable
   signal.
7. Optionally implement `fetch_for_month` for a supplier with an accessible
   archive; return `None` for months you cannot serve, and wrap the resolved
   snapshot in `archive_validity_check` so a CDN substitution does not mis-bill.
8. Expose a top-level `EXTRACTOR = SupplierExtractor(id=..., label=..., contracts=..., fetch=..., probe=..., fetch_for_month=...)`.
   The `id` is permanent once shipped.
9. Register it: add the import and the `EXTRACTORS` entry in `providers/__init__.py`.
10. Add a fixture-driven test under `tests/` (see [ci-and-testing.md](ci-and-testing.md))
    and a provider doc under [providers/](providers/). `scripts/live_check.py`
    will exercise the real card daily via `all_extractors()`.
