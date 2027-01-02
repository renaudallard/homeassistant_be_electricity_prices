# Copyright (c) 2026, Renaud Allard <renaud@allard.it>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""Mega Belgium tariff card extractor.

Mega publishes monthly tariff cards under predictable filenames at:

    https://my.mega.be/resources/tarif/Mega-FR-EL-B2C-<REGION>-<MMYYYY>-<SUFFIX>.pdf

The MMYYYY rolls every month and the product SUFFIX (e.g. ``Smart0104``,
``Smart2204-Fixed``, ``Cosy1306``) carries an internal launch-date code
that drifts when Mega launches new product variants. To resolve a stable
``(contract, region)`` pair to its current PDF without hardcoding any
suffix, the extractor scrapes the public listing page at
``mega.be/fr/energie/cartes-tarifaires``: every product card carries a
``data-product-element="<Product Name>"`` anchor pointing at that
month's PDF, so finding the right URL is a simple regex match. When the
listing drops one product's block for a single region while the card
itself stays published (as it did for Dynamic Wallonia in July 2026,
#42), the resolver rewrites a sibling region's URL, since the three
regional editions differ only by the ``-B2C-<REGION>-`` filename
segment; parse_snapshot then re-checks the card's own region header so a
wrong guess fails loud instead of mis-pricing.

All eleven residential electricity products are registered. Mega
serves all three regions (Flanders, Wallonia, Brussels) for every
product except Off-peak Impact, which is Wallonia-only because it
requires the CWaPE Tarif réseau IMPACT plus an SMR3 smart meter
(both Wallonia-specific). The Tarif Social variant is not a product
here: the social tariff is the CREG's and is priced by the social tariff
supplier (social.py).

Ten professional editions are registered alongside them, all addressed by
built filename rather than by scraping: Mega links only the SME pair from
the listing, and the resolver pins the B2C segment, so even those two are
built. The listing entry still matters for discovery, which is what
``_ContractDef.advertised`` records.

The Dynamic formula uses a different convention than Engie/Luminus:
``Day Ahead Epex Spot * 1.05 + 1.35 c€/kWh`` where the spot is already
in c€/kWh, so factor and base need no unit scaling. The result is
excluding VAT, as the card's own table shows (it prints the formula at
the forecast plus 6%), so a residential card is grossed by its rate.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import date, timedelta

import aiohttp
from homeassistant.util import dt as dt_util

from ..const import (
    REGION_BRUSSELS,
    REGION_DSO_KEYS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    VAT_RATE_STANDARD,
)
from ._mega_cards import (
    _FR_MONTH_NAMES,
    _VAT_PATTERNS,
    _extract_energy,
    _extract_injection,
    _extract_publication_month,
    _extract_valid_until,
    _injection_vat_applies,
    _realized_rates,
)
from ._mega_contracts import (
    _CONTRACTS,
    _CONTRACTS_BY_ID,
    _DIRECT_DEBIT_RISTOURNE,
    _FIRST_READ,
    _KNOWN_UNSUPPORTED_PRODUCTS,
    _RENEWALS_CREDITED_FROM,
    _ContractDef,
)
from ._mega_days import (
    card_on_day,
    days_listed,
    holds_a_listed_card,
    in_month_of,
    is_filed,
    issued_cards,
    issued_on,
    linked_first,
    listed_cards,
    month_segment,
    next_month,
    with_undated,
)
from ._mega_feed_in import (
    _REGION_CARD_LABELS,
    _assert_card_region,
    feed_in_cards,
    feed_in_url,
    fetch_feed_in,
    read_feed_in,
)
from ._mega_green import with_green_cost
from ._mega_overlays import (
    _extract_brussels_dsos,
    _extract_connection_fee,
    _extract_energy_contribution,
    _extract_energy_fund,
    _extract_federal_excise,
    _extract_flanders_dsos,
    _extract_pro_excise_tiers,
    _extract_supplier_prosumer,
    _extract_wallonia_dsos,
    bonus_kind,
    extract_injection_bonus,
    extract_ristourne,
    feed_in_apart,
    injection_bonus_years,
    ristourne_kind,
    ristourne_requires_direct_debit,
    ristourne_rest_on_leaving,
    ristourne_wait_months,
)
from ._mega_settle import _settled_energy, _settled_injection
from ._minimum_fee import minimum_fee
from ._parse import (
    require_contract,
    require_every_area,
    running_month_short_of_an_area,
    tier_bound_kwh,
    to_float,
)
from ._pdf import (
    fetch_pdf_text,
    fetch_text,
    is_transient_fetch_error,
    printed_vat_rate,
)
from ._rates import Contract, VariableRates, last_card_month
from ._settle import settled_as
from ._validity import (
    archive_validity_check,
    end_of_month,
    parse_valid_until,
)
from .base import (
    CardNotReadableError,
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    no_card_listed,
    with_vat_basis,
)

_LOGGER = logging.getLogger(__name__)

_LISTING_URL = "https://www.mega.be/fr/energie/cartes-tarifaires"

_REGION_TO_CODE: dict[str, str] = {
    REGION_FLANDERS: "VL",
    REGION_WALLONIA: "WL",
    REGION_BRUSSELS: "BX",
}

# The region code is the only part of a card's filename that differs
# between the three regional editions of one product, so a missing listing
# block can be resolved off a sibling region's URL. Anchor on the fixed
# -B2C-<CODE>-<MMYYYY>- shape, the same grammar fetch_for_month's month
# rewrite relies on.
_REGION_SEGMENT_RE = re.compile(r"(?<=-B2C-)(?:BX|VL|WL)(?=-\d{6}-)")


# ---- listing HTML -> PDF URL --------------------------------------------------


def _resolve_pdf_url(
    listing_html: str, product_name: str, region_code: str
) -> str | None:
    """The current PDF URL for product+region, via the listing.

    Mega intermittently drops a single (product, region) block from the
    listing while still publishing the card: in July 2026 the Dynamic
    Wallonia block vanished overnight and its PDF was untouched (#42). The
    three regional editions differ only by the -B2C-<CODE>- segment, so
    rewrite a sibling's URL rather than dead-ending a healthy entry.

    The rewrite is only a guess at the URL. parse_snapshot re-checks the
    card's own region header, and a product genuinely not published in the
    region resolves to the CDN's HTML stub, which fetch_pdf_text rejects,
    so a wrong guess fails loud instead of mis-pricing.
    """
    cards = listed_cards(listing_html)
    url = cards.get((product_name, region_code))
    if url is not None:
        return url
    for sibling_code in _REGION_TO_CODE.values():
        sibling_url = cards.get((product_name, sibling_code))
        if sibling_url is None:
            continue
        rewritten = _REGION_SEGMENT_RE.sub(region_code, sibling_url, count=1)
        _LOGGER.warning(
            "Mega listing has no %s block for %r; resolved %s from the %s edition",
            region_code,
            product_name,
            rewritten,
            sibling_code,
        )
        return rewritten
    return None


async def _fetch_listing_html(session: aiohttp.ClientSession) -> str:
    return await fetch_text(session, _LISTING_URL)


async def discover(session: aiohttp.ClientSession) -> set[str]:
    """Return every ``data-product-element`` value from Mega's listing,
    minus the products this integration deliberately doesn't model.

    Best-effort catalog discovery for the daily live-check: the diff
    against ``{c.product_name for c in _CONTRACTS}`` flags any new Mega
    product that should be added to the registry. Filtering out
    :data:`_KNOWN_UNSUPPORTED_PRODUCTS` keeps prepaid (topup-card)
    products from re-opening the same catalog issue every day.
    """
    try:
        listing = await _fetch_listing_html(session)
    except ExtractorError:
        return set()
    found = set(re.findall(r'data-product-element="([^"]+)"', listing))
    return found - _KNOWN_UNSUPPORTED_PRODUCTS


# ---- top-level fetch + parser -------------------------------------------------


_CDN_BASE = "https://my.mega.be/resources/tarif/"


# Days into a month during which a professional card still missing for it
# may be stood in for by last month's. Mega publishes them before the month
# opens (the October 2026 cards are dated 28 to 30 September) and its lag has
# been a day or two; past this, a missing card is reported, not rolled back.
# The live check reads the same figure.
_PRO_PUBLICATION_GRACE_DAYS = 5

# Last month's professional cards read during that grace, as (text, url) by
# contract, region and last day. Superseded, so they cannot change, and a card
# fetched already expired is asked for again every hour to notice this
# month's: without this each of those asks downloaded last month's whole card
# again. Only the latest month is kept.
_ROLLED_BACK: dict[tuple[str, str, date], tuple[str, str, str | None]] = {}


def _pro_pdf_url(
    c: _ContractDef, region_code: str, year_month: date, variant: str | None = None
) -> str:
    """Build the professional card's URL for a month.

    Mega serves the B2B cards from the same CDN as the residential ones
    but links only the SME pair from the public listing, so none is scraped
    from it: the filename is the residential grammar with the B2B segment,

        Mega-FR-EL-B2B-<REGION>-<MMYYYY>-<Family>01<MM>[-<Variant>].pdf

    where the 01<MM> is the day the card came out: the first of its month,
    the later ones being found from it (``issued_cards``). A month Mega has
    not published resolves to the CDN's HTML stub, which fetch_pdf_text
    rejects, so a wrong guess fails loud.
    """
    mm = f"{year_month.month:02d}"
    if variant is None:
        variant = c.file_variant
    return (
        f"{_CDN_BASE}Mega-FR-EL-B2B-{region_code}-{mm}{year_month.year}-"
        f"{c.file_family}01{mm}{variant}.pdf"
    )


def _pro_pdf_urls(c: _ContractDef, region_code: str, year_month: date) -> list[str]:
    """Every URL the professional card for a month may sit under, likeliest first.

    Mega spells the fixed variant two ways and moves a product between them:
    Off-peak has always been "-Fix" and the rest "-Fixed", until the October
    2026 pro Zen Fixed card came out as "-Fix" while "-Fixed" answered the
    CDN's HTML stub. So the registry's spelling is tried first and the other
    one after it. The SME pair is filed in two editions at one price, "-ND"
    without the first-year ristourne and one with it: the listing linked "-ND"
    until the first days of October 2026, and the other since.
    """
    variants = [c.file_variant]
    if c.file_variant.endswith("-Fixed"):
        variants.append(c.file_variant[: -len("ed")])
    elif c.file_variant.endswith("-Fix"):
        variants.append(c.file_variant + "ed")
    if c.b2b_listed:
        undiscounted = [f"-ND{v}" for v in variants]
        first_linked = year_month < date(2026, 10, 1)
        variants = undiscounted + variants if first_linked else variants + undiscounted
    return with_undated([_pro_pdf_url(c, region_code, year_month, v) for v in variants])


async def _card_in_force(
    session: aiohttp.ClientSession,
    urls: list[str],
    until: date,
    days: set[int] | None = None,
) -> tuple[str, str]:
    """The text of the newest card Mega issued in ``until``'s month up to that
    day (``issued_cards``), and its address. Where it issued none, the CDN's
    answer for the last of ``urls`` raises as for any card that is not there."""
    issued = await issued_cards(session, urls, until, days)
    url = issued[max(issued)] if issued else urls[-1]
    return await fetch_pdf_text(session, url), url


async def _pro_card_in_force(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    region_code: str,
    until: date,
) -> tuple[str, str, set[int] | None]:
    """``contract``'s professional card in force on ``until``, today or the
    last day of the month before, and its address. Only the days the listing
    shows are asked for, or every one where it cannot be read or shows another
    month, and an SME card it links is asked for first. They come back too, for
    the feed-in card."""
    try:
        listing = await _fetch_listing_html(session)
    except ExtractorError:
        listing = ""
    urls = linked_first(listing, _pro_pdf_urls(contract, region_code, until), until)
    days = days_listed(listing, until)
    text, url = await _card_in_force(session, urls, until, days)
    return text, url, days


async def probe(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> str | None:
    """Cheap freshness probe: the resolved PDF URL for (contract, region).

    Mega's listing has neither Last-Modified nor ETag, so the cheapest
    reliable probe is a listing GET + filename match. The URL contains
    the publication month (MMYYYY) so it changes whenever Mega rotates.
    The feed-in card's follows once the CDN holds it, which the listing says
    before it is so.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    region_code = _REGION_TO_CODE.get(region)
    if contract is None or region_code is None:
        return None
    if contract.professional:
        # The listing links only the SME pair of them, and the built URL
        # only changes at a month boundary - returning it would pin the
        # snapshot for a whole month and swallow a mid-month re-publish.
        # Fall back to the time-based TTL instead.
        return None
    try:
        listing = await _fetch_listing_html(session)
        url = _resolve_pdf_url(listing, contract.product_name, region_code)
        if url is None:
            return None
        listed = listed_cards(listing, feed_in=True)
        beside = listed.get((contract.product_name, region_code), feed_in_url(url))
        return f"{url} {beside}" if await is_filed(session, beside) else url
    except ExtractorError:
        return None


async def fetch(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> SupplierSnapshot:
    """Fetch the configured region's PDF for ``contract_id``."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Mega")
    region_code = _REGION_TO_CODE.get(region)
    if region_code is None:
        raise ExtractorError(f"Mega: unknown region {region!r}")

    today = dt_util.now().date()
    if contract.professional:
        try:
            text, pdf_url, days = await _pro_card_in_force(
                session, contract, region_code, today
            )
        except CardNotReadableError:
            # Downloaded fine but has no text layer: not an unpublished
            # card, so it must surface rather than silently roll back a
            # month. Three of these professional contracts are variable
            # and one is dynamic, so last month's card carries last
            # month's index: the prices would be wrong, not just old.
            raise
        except ExtractorError as err:
            # Early in a month Mega can lag a day or two before the new
            # card lands; the one still in force is last month's. Only that
            # case, which answers 404, takes the previous month: a timeout,
            # a reset or a 5xx says nothing about which card is in force,
            # and falling back on it served last month's index, overlays
            # and taxes as this month's for the 24 h TTL, with no error
            # recorded, where every other supplier surfaces the failure.
            #
            # And only early: a card still missing past the grace has moved
            # rather than lagged, which is what the October 2026 pro Zen
            # Fixed did, and rolling back then served September's card all
            # month with nothing to show for it. Past the grace it raises,
            # so the entry keeps what it holds and says why.
            if is_transient_fetch_error(str(err)):
                raise
            if today.day > _PRO_PUBLICATION_GRACE_DAYS:
                raise
            previous = today.replace(day=1) - timedelta(days=1)
            key = (contract_id, region_code, previous)
            held = _ROLLED_BACK.get(key)
            if held is None:
                text, pdf_url, days = await _pro_card_in_force(
                    session, contract, region_code, previous
                )
                beside = await fetch_feed_in(session, text, pdf_url, previous, days)
                held = text, pdf_url, beside
                for older in [k for k in _ROLLED_BACK if k[2] != previous]:
                    del _ROLLED_BACK[older]
                _ROLLED_BACK[key] = held
            text, pdf_url, beside = held
        else:
            # Outside the try: a feed-in card that fails must not put last
            # month's card in the place of the energy card just read.
            beside = await fetch_feed_in(session, text, pdf_url, today, days)
        return _live_card(contract_id, text, region, pdf_url, beside)

    listing = await _fetch_listing_html(session)
    listed_url = _resolve_pdf_url(listing, contract.product_name, region_code)
    if listed_url is not None:
        text = await fetch_pdf_text(session, listed_url)
    elif contract.last_card:
        # Off the listing: this month's card by its name. For a product Mega
        # still sells that is this month's card. For a withdrawn one it is the
        # last card until its month ends, then the CDN's stub for a card it
        # never published, which the coordinator takes for the end of a
        # withdrawn product's cards and keeps the last one.
        first = issued_on(_last_card_url(contract, region_code), today.replace(day=1))
        text, listed_url = await _card_in_force(
            session, [first], today, days_listed(listing, today)
        )
    else:
        cards = listed_cards(listing)
        raise no_card_listed(
            _LISTING_URL,
            f"Mega {contract_id}: no listing entry for region {region!r}",
            any((other.product_name, region_code) in cards for other in _CONTRACTS),
        )
    until = in_month_of(listed_url, today)
    days = days_listed(listing, until)
    beside = await fetch_feed_in(session, text, listed_url, until, days)
    return _live_card(contract_id, text, region, listed_url, beside)


def _live_card(
    contract_id: str, text: str, region: str, url: str, beside: str | None
) -> SupplierSnapshot:
    """The live card read, refused where it lacks a network area: the Walloon
    cards of March and April 2025 printed nothing for the Régie de Wavre."""
    snap = parse_snapshot(contract_id, text, region, url, beside)
    # Here and not in the reader: a past month's card keeps a short table.
    require_every_area("Mega", snap, REGION_DSO_KEYS[region])
    return snap


async def _archive_pdf_urls(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    region_code: str,
    year_month: date,
    *,
    allow_current: bool = False,
) -> list[str]:
    """The CDN URLs ``contract``'s card of the 1st of one month may sit under,
    or none.

    Professional cards are not read off the public listing: they take the
    same built filenames ``fetch`` tries with the requested month. Residential
    ones take the name the listing links, or the last one it linked where it
    no longer links the product, moved to that day (``issued_on``). The day
    the listing shows is its newest card's and says nothing about another
    month: with the listing on Cosy0809, the February card was asked for as
    Cosy0802, which does not exist. A month's later cards are found from the
    one of the 1st (``issued_cards``).
    """
    if contract.professional:
        return _pro_pdf_urls(contract, region_code, year_month)
    try:
        listing = await _fetch_listing_html(session)
    except ExtractorError as err:
        # A timeout, a reset or a 5xx says nothing about the month: raise,
        # so the month cache retries it instead of caching it as absent.
        if is_transient_fetch_error(str(err)):
            raise
        return []
    current_url = _current_url(listing, contract, region_code)
    month = None if current_url is None else month_segment(current_url)
    if current_url is None or month is None:
        return []
    # The month the listing shows is the running one. fetch_for_month refuses
    # that, so a current card can never be served as a historical month. The
    # realized-rate lookup wants it though: for the most recently completed
    # month, the card carrying its billed figures is precisely the current
    # one. And a withdrawn product's last card is that of the month its name
    # gives, a past one, and no current card.
    if (
        month[0] == f"-{year_month:%m%Y}-"
        and not allow_current
        and contract.withdrawn is None
    ):
        return []
    urls = [issued_on(current_url, year_month)]
    if (
        contract.contract_id == "mega_zen_fixed"
        and _ZEN_TWICE[0] <= year_month <= _ZEN_TWICE[1]
    ):
        urls.insert(0, urls[0].replace("-Fix.pdf", "-Fixed.pdf"))
    return with_undated(urls)


# The months Mega served two residential Zen Fixed cards of, "-Fixed" and
# "-Fix", at one energy price and with another ristourne: September 2026's
# grants 74,2 and 106 EUR without direct debit. The listing linked "-Fixed"
# then, and has "-Fix" alone since.
_ZEN_TWICE = (date(2026, 2, 1), date(2026, 9, 1))


def _last_card_url(contract: _ContractDef, region_code: str) -> str:
    """The last card the listing linked for ``contract`` in ``region_code``."""
    return f"{_CDN_BASE}Mega-FR-EL-B2C-{region_code}-{contract.last_card}.pdf"


def _current_url(
    listing_html: str, contract: _ContractDef, region_code: str
) -> str | None:
    """The card the listing links for a residential ``contract``, else the
    last one it linked, for a product it no longer lists."""
    url = _resolve_pdf_url(listing_html, contract.product_name, region_code)
    if url is None and contract.last_card:
        return _last_card_url(contract, region_code)
    return url


async def _realized_rates_for_month(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    region: str,
    region_code: str,
    year_month: date,
) -> tuple[dict[str, float], SupplierSnapshot] | None:
    """Month ``year_month``'s BILLED rates, read off the NEXT month's card,
    and that card as parsed.

    A variable or Impact card's headline table is a 12-month simulation, and
    the "derniers prix constates ... pour le mois de <month>" sentence that
    overrides it names the month BEFORE the card's own: the June card reports
    May's regularisation figures. That is the only choice on the live path,
    where the current month's index does not exist yet, but on the archive
    path it shifted every past month of the year-to-date walk by one, billing
    June at May's rate while June's real rate sat unread on the July card.

    So read the sentence from the M+1 card. Returns None when that card is
    not out yet (M is the current month) or does not resolve, and an empty
    mapping when it is out and states no figure for M: the caller keeps the M
    card's own figures either way, but only the first can still change. The
    card comes back beside the figures because they are its own formulas at
    M's index. A
    timeout or a 5xx says nothing about the card and is raised, so the month
    cache retries it rather than file the estimate.
    """
    following = next_month(year_month)
    if following > date(dt_util.now().year, dt_util.now().month, 1):
        return None
    # The card of the 1st: one issued later in the month states the same
    # figures for this month.
    urls = await _archive_pdf_urls(
        session, contract, region_code, following, allow_current=True
    )
    if not urls:
        return None
    try:
        text, url = await _card_in_force(session, urls, following)
        following_snap = parse_snapshot(contract.contract_id, text, region, url)
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
        return None
    # Confirm the fetched card really is the following month's before trusting
    # its sentence: the same validity check the main path runs, so a CDN stub
    # or a stale issue served under a historical URL cannot shift the rates by
    # another month instead of simply not applying.
    if (
        archive_validity_check(
            following_snap, text, following, month_names=_FR_MONTH_NAMES
        )
        is None
    ):
        return None
    return _realized_rates(text), following_snap


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """Fetch the Mega card for a specific ``(year, month)``.

    Mega's CDN keeps every card it issued, several in some months
    (``_mega_days``), and the month's is the newest: the one in force on its
    last day, or today in the running month. The card archive files a running
    month's card as the listing shows it and asks here once the month has
    closed, to settle it. Taking the card of the 1st, that put back what a
    later card had replaced: the 2,65 c/kWh off a first year on Cosy Flex in
    November 2026, 6,36 from the 17th.

    The professional cards do not take their name from the listing, as the
    residential ones do, but the one ``fetch`` builds, with the requested
    month. Resolving them through the listing matched the
    residential card of the same product name and billed a B2B contract at
    residential rates.

    Returns ``None`` when Mega has no card for the month (its CDN answers
    with a web page), the parse fails, or the card found is another month's.
    A transient fetch failure is raised instead, so the month cache retries
    the month rather than caching it as absent.
    """
    if contract_id not in _CONTRACTS_BY_ID:
        return None
    contract = _CONTRACTS_BY_ID[contract_id]
    region_code = _REGION_TO_CODE.get(region)
    if region_code is None or year_month < contract.first_card_in(region):
        return None
    urls = await _archive_pdf_urls(session, contract, region_code, year_month)
    if not urls:
        return None
    until = min(end_of_month(year_month.year, year_month.month), dt_util.now().date())
    try:
        text, url = await _card_in_force(session, urls, until)
        beside = await fetch_feed_in(session, text, url, until)
        snap = parse_snapshot(contract_id, text, region, url, beside)
    except ExtractorError as err:
        # Deliberately no previous-month retry, unlike fetch(): a month Mega
        # never published must resolve to None so the caller falls back to the
        # current-card proxy, not to a neighbouring month's card silently
        # billed as this one's. A timeout, a reset or a 5xx says nothing about
        # the month, though: raise, so the month cache retries it instead of
        # caching it as absent.
        if is_transient_fetch_error(str(err)):
            raise
        return None
    # Cross-check the parsed card actually covers the requested month; if Mega
    # ever serves a current PDF under a historical URL, the validity / title
    # check rejects it instead of mis-billing past consumption at current
    # rates. Same shape as eneco / cociter / ebem.
    checked = archive_validity_check(
        snap, text, year_month, month_names=_FR_MONTH_NAMES
    )
    if checked is None or running_month_short_of_an_area(
        checked.dsos, REGION_DSO_KEYS[region], year_month
    ):
        return None
    return await _apply_realized_for_month(
        session, contract, region, region_code, year_month, checked
    )


async def fetch_on_day(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    day: date,
) -> SupplierSnapshot | None:
    """The card in force on ``day``, for a month Mega issued more than one card
    in, or None where the month's own lookup answers: a month with one card, or
    with none on file.

    None is kept for good, so any failure raises and the day is asked again, a
    card that does not read included, and so does a product the listing has
    dropped, whose card has no known name until its ``last_card`` is set. A
    month with no card is one only where the CDN holds the card the listing
    links: a site answering every name with a web page would look the same.
    The card is not settled on the next one as a month's is, since a contract
    takes its formulas and its discount off the card it was signed on, never
    its index.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    region_code = _REGION_TO_CODE.get(region)
    if contract is None or region_code is None or day < contract.first_card_in(region):
        return None
    first = day.replace(day=1)
    urls = await _archive_pdf_urls(
        session, contract, region_code, first, allow_current=True
    )
    last = end_of_month(day.year, day.month)
    issued = await issued_cards(session, urls, last)
    if not urls or not (
        issued or await holds_a_listed_card(session, await _fetch_listing_html(session))
    ):
        raise ExtractorError(f"Mega: could not look for the card in force on {day}")
    # Either of the two cards may have come out again without the other.
    card = next(iter(issued.values()), None)
    beside_it = {} if card is None else await feed_in_cards(session, card, last)
    if len(issued) < 2 and len(beside_it) < 2:
        return None
    url, _ = card_on_day(issued, day)
    _, sold_on = card_on_day(beside_it | issued, day)
    text = await fetch_pdf_text(session, url)
    beside = None
    if beside_it:
        # The first one, for a contract signed before it was up.
        feed_in, _ = card_on_day(beside_it, max(day, min(beside_it)))
        beside = await fetch_pdf_text(session, feed_in)
    snap = archive_validity_check(
        parse_snapshot(contract_id, text, region, url, beside),
        text,
        first,
        month_names=_FR_MONTH_NAMES,
    )
    if snap is None:
        raise ExtractorError(f"Mega: the card in force on {day} did not read")
    return replace(snap, publication_label=sold_on)


# The variable product a withdrawn one's last month settles on. The November
# 2026 cards of Smart, Cosy and Online Flex state one index for October.
_SETTLES_WITHDRAWN = "mega_smart_flex"


async def _apply_realized_for_month(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    region: str,
    region_code: str,
    year_month: date,
    snap: SupplierSnapshot,
) -> SupplierSnapshot:
    """Swap in the rates Mega actually billed for ``year_month``.

    The card FOR a month reports the previous month's regularisation figures,
    so the archive walk was billing each past month at the month before it.
    The figures that bill month M are printed on the M+1 card; take them from
    there and splice them onto M's own DSO and tax overlays.

    Only the energy and injection legs move. The overlays, the yearly fee and
    the cohort coefficients stay M's, because those really are properties of
    M's card. When the M+1 card is not out yet, M keeps its own figures, the
    best available for the newest month, and is flagged ``provisional`` so the
    month cache asks again rather than keep last month's figures as M's for
    good, which is what it did at midnight on the 1st. A next card that is out
    and states no figure for M leaves it alone: retrying cannot conjure a
    sentence the card does not print.

    The stated figures are the M+1 card's formulas at M's index, so they are
    billed as they stand and that index is solved through that card's pairs
    (``_settled_energy``, ``_settled_injection``). A band the sentence leaves
    out is re-priced from one it states through the same pairs
    (``_with_unstated_bands``) rather than kept: on this path the M card's own
    figure for it is the month before's.
    """
    if contract.kind not in ("variable", "tou_impact"):
        return snap
    if contract.withdrawn is not None and year_month.replace(day=1) == last_card_month(
        contract.withdrawn
    ):
        # No card of its own follows. The variable cards state one index for
        # the month, so it settles on the one another of them does.
        other = await fetch_for_month(session, _SETTLES_WITHDRAWN, region, year_month)
        if other is None or other.provisional:
            return replace(snap, provisional=True)
        return settled_as(snap, other)
    following = await _realized_rates_for_month(
        session, contract, region, region_code, year_month
    )
    if following is None:
        return replace(snap, provisional=True)
    realized, card = following
    if not realized:
        return snap
    injection = snap.injection
    if injection is not None and realized.get("injection") is not None:
        injection = _settled_injection(injection, realized["injection"], card.injection)
    energy = _settled_energy(snap.energy, realized, card.energy)
    if (
        isinstance(energy, VariableRates)
        and energy.settled_as_stated
        and energy.index_realised is None
    ):
        # The card states its prices and prints no formula, as Flanders' pro
        # Smart Flex since October 2026. The index is one for every region, so
        # it is read off the next card of another.
        near = REGION_BRUSSELS if region == REGION_WALLONIA else REGION_WALLONIA
        elsewhere = await _realized_rates_for_month(
            session, contract, near, _REGION_TO_CODE[near], year_month
        )
        if elsewhere is not None:
            stated = _settled_energy(energy, elsewhere[0], elsewhere[1].energy)
            index = getattr(stated, "index_realised", None)
            energy = replace(energy, index_realised=index)
        elif next_month(year_month) == dt_util.now().date().replace(day=1):
            # Not out yet, so the month is asked again like one of its own.
            snap = replace(snap, provisional=True)
    return replace(snap, energy=energy, injection=injection)


def parse_snapshot(
    contract_id: str,
    text: str,
    region: str,
    source_url: str = _LISTING_URL,
    beside: str | None = None,
) -> SupplierSnapshot:
    """Pure parser exposed for unit tests. ``beside`` is the text of the
    feed-in card that goes with a card printing no feed-in price."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Mega")

    _assert_card_region(text, region)

    professional = contract.professional
    energy = _extract_energy(text, contract.kind, professional=professional)
    feed_in = text if beside is None else beside
    injection = (
        _extract_injection(text, contract.kind)
        if beside is None
        else read_feed_in(beside, text, region, contract.kind)
    )
    if injection is not None:
        injection = replace(
            injection, vat_applies=_injection_vat_applies(feed_in, professional)
        )
    elif not feed_in_apart(text):
        raise ExtractorError("Mega: feed-in price not found")
    publication_label = _extract_publication_month(text)
    excise_bands: tuple[tuple[float, float], ...] | None = None
    if professional:
        tiers = _extract_pro_excise_tiers(text)
        excise_bands = tuple(
            (tier_bound_kwh(upper), to_float(rate) / 100.0)
            for _lower, upper, rate, _contrib in tiers
        )
        federal_excise = excise_bands[0][1]
        energy_contribution = to_float(tiers[0][3]) / 100.0
    else:
        federal_excise, excise_bands = _extract_federal_excise(text)
        energy_contribution = _extract_energy_contribution(text)
    region_connection_fee = (
        _extract_connection_fee(text) if region == REGION_WALLONIA else 0.0
    )

    energy, renewables = with_green_cost(
        text, energy, region, _REGION_CARD_LABELS[region], professional=professional
    )
    if region == REGION_FLANDERS:
        dsos = _extract_flanders_dsos(text)
    elif region == REGION_WALLONIA:
        dsos = _extract_wallonia_dsos(text)
    else:
        dsos = _extract_brussels_dsos(text)

    # Mega grants a first-year ristourne on most of its range and states it in
    # prose under the tariff table. Until October 2026 it was granted "apres
    # douze mois ininterrompus", or thirteen or fourteen on some cards, and
    # paid on the first regularisation invoice after that, the anniversary
    # shape; the October residential cards pay it pro rata from the first
    # advance invoice. ristourne_kind reads which.
    ristourne = extract_ristourne(text)
    bonus_alone = beside is not None and not any(ristourne.values())
    return with_vat_basis(
        SupplierSnapshot(
            supplier="mega",
            contract=contract_id,
            energy=energy,
            dsos=dsos,
            taxes=TaxOverlay(
                federal_excise=federal_excise,
                energy_contribution=energy_contribution,
                federal_excise_bands=excise_bands,
                **renewables,
                region_connection_fee=region_connection_fee,
                energy_fund_eur_per_month=_extract_energy_fund(
                    text, region, professional=professional
                ),
                # The professional card prints HTVA throughout; _resolve.apply_vat
                # resolves it for the entry.
                vat_rate=VAT_RATE_STANDARD if professional else 0.0,
            ),
            source_url=source_url,
            publication_label=publication_label,
            valid_until=parse_valid_until(text) or _extract_valid_until(text),
            injection=injection,
            supplier_prosumer_eur_per_kva_year=_extract_supplier_prosumer(
                text, region, contract.kind
            ),
            welcome_credit_eur=ristourne["welcome_credit_eur"],
            welcome_credit_eur_per_kwh=ristourne["welcome_credit_eur_per_kwh"],
            welcome_credit_injection_eur_per_kwh=extract_injection_bonus(feed_in),
            welcome_credit_injection_years=injection_bonus_years(feed_in),
            welcome_credit_cap_eur=ristourne["welcome_credit_cap_eur"],
            welcome_credit_direct_debit_eur=ristourne[
                "welcome_credit_direct_debit_eur"
            ],
            welcome_credit_requires_direct_debit=ristourne_requires_direct_debit(text),
            welcome_credit_after_months=ristourne_wait_months(text),
            welcome_credit_kind=(
                bonus_kind(feed_in) if bonus_alone else ristourne_kind(text)
            ),
            welcome_credit_rest_on_leaving=ristourne_rest_on_leaving(text),
            minimum_fee=minimum_fee(text),
        ),
        None if professional else printed_vat_rate(text, *_VAT_PATTERNS),
        professional=professional,
    )


EXTRACTOR = SupplierExtractor(
    sweep_cost_s=4.0,
    settles_on_next_card=True,
    id="mega",
    label="Mega",
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.label,
            kind=c.kind,
            regions=c.regions,
            professional=c.professional,
            withdrawn=c.withdrawn,
            first_cards=tuple(
                (region, first)
                for region in sorted(c.regions)
                if (first := c.first_card_in(region)) > _FIRST_READ
            ),
            first_read=_FIRST_READ,
            renewal_credit_from=(
                date.max if c.professional else _RENEWALS_CREDITED_FROM
            ),
            # The variable and Impact cards index the feed-in credit on the
            # monthly Epex SPP, which their own energy leg fetches no spots
            # for. Dynamic collects the key via its energy formula; the
            # fixed cards lock the credit for a year and index nothing.
            spot_indexed_injection=c.kind in ("variable", "tou_impact"),
            # And the same two kinds index their ENERGY on the delivery month.
            # Their cards print a formula per meter or per CWaPE band and,
            # beside it, "les derniers prix constates et utilises pour le
            # calcul de votre facture de regularisation pour le mois de
            # <MONTH>": a month they name, and it is the one before the
            # card's own: the April card settles March, the May card April.
            # Billing that figure bills last month's index, so the re-price
            # needs the optional key step on every solar regime.
            month_indexed_energy=c.kind in ("variable", "tou_impact"),
            # Nineteen products have cards that price a direct-debit payer apart,
            # and say so in the ristourne paragraph: "soit une reduction de
            # base de 37.1 EUR + 5.3 EUR supplementaires en cas de paiement
            # par domiciliation bancaire", or, on four of them, by granting
            # the whole ristourne to nobody else. Which of the two is parsed
            # onto the snapshot, and the flow only asks how a household pays
            # when this flag is set, so without it resolve_direct_debit had
            # nothing to apply: 42,40 EUR of a 215,18 EUR credit on Cosy
            # Fixed, and the entire 522,58 EUR on Cosy Flex.
            direct_debit_discount=c.contract_id in _DIRECT_DEBIT_RISTOURNE,
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    fetch_for_month=fetch_for_month,
    fetch_on_day=fetch_on_day,
    probe=probe,
)
