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

"""Eneco Belgium tariff card extractor.

Eneco publishes one PDF per contract under

    https://cdn.eneco.be/downloads/nl/general/tk/BC_032_<NNNNNN>_NL_ENECO_POWER_<NAME>.pdf

The 6-digit issue number rotates every month (e.g. ``012604`` for the
April 2026 cards, ``012605`` for May 2026). Stale issues remain served
on the CDN, so we always resolve the live URL from the public listing
page instead of hardcoding it. The PDFs include the publication month
("Tariefkaart mei 2026"); all prices are VAT-inclusive (6 %).

Since January 2027 each region has an issue of its own, ``112701`` in Flanders
and ``212701`` in Wallonia, and its feed-in price a card beside it, ``112701i``
(``_eneco_sheets.py``).

Eneco serves Flanders and Wallonia only (no Brussels).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import date

import aiohttp
from homeassistant.util import dt as dt_util

from ..const import (
    LISTING_MAX_BYTES,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from ._eneco_feed_in import _extract_injection
from ._eneco_index import (
    DOCUMENT_FROM,
    published_index,
    published_injection_index,
    published_quarters,
    settle_on_document,
)
from ._eneco_overlays import _AREAS, _NUM, _extract_dsos, _extract_taxes
from ._eneco_sheets import (
    REGION_DIGITS,
    SHEETS_FROM,
    is_sheet,
    require_sheet,
    sheet_areas,
    sheet_injection,
)
from ._eneco_units import (
    _BULLET,
    _DYNAMIC_UNITS,
    _FIGURE,
    _FLEX_UNITS,
    _QUARTER_FEE_RE,
    _QUARTER_FORMULA_RE,
    _QUARTER_ROW_RE,
    _QUARTER_UNITS,
    _ROW_START,
    _unit_mismatch,
)
from ._included import without_included
from ._links import on_hosts
from ._parse import (
    LINE_BREAK,
    SIGN_CHARS,
    parse_sign,
    require_every_area,
    running_month_short_of_an_area,
    to_float,
)
from ._pdf import (
    NL_MONTHS,
    fetch_pdf_text,
    fetch_text,
    head_or_raise,
    is_transient_fetch_error,
    printed_vat_rate,
    vat_multiplier,
)
from ._rates import (
    Contract,
    DynamicRates,
    EnergyRates,
    FixedRates,
    VariableRates,
    last_card_month,
)
from ._settle import settled_injection
from ._validity import (
    archive_validity_check,
    earlier_network_year,
    label_month_end,
    parse_valid_until,
)
from ._vat_basis import vat_basis
from .base import (
    ExtractorError,
    MinimumFee,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    no_card_listed,
)

_BASE_URL = "https://cdn.eneco.be/downloads/nl/general/tk"
# Where Eneco's cards sit: every card in the archive and on the listing on
# 2026-11-06 came from the host _BASE_URL names.
_CARD_HOSTS = frozenset({"cdn.eneco.be"})
_LISTING_URL = "https://eneco.be/nl/elektriciteit-gas/tariefkaarten"


# Contract id -> the POWER_<NAME> token Eneco uses in its filenames.
_CONTRACT_SLUGS: dict[str, str] = {
    "power_fix": "FIX",
    "power_fix_one": "FIX_ONE",
    "power_flex": "FLEX",
    "power_flex_one": "FLEX_ONE",
    "power_dynamic": "DYNAMIC",
}

# The first day Eneco no longer sold a product (``Contract.withdrawn``): Zon
# & Wind Vast left the listing on 30 October 2026, Fix One being the fixed
# product sold since.
_WITHDRAWN: dict[str, date] = {"power_fix": date(2026, 10, 30)}
# The product sold in a withdrawn one's place, whose card for the month after
# the withdrawn one's last footnotes what that month settles on: every card
# of a month names the same Belpex-injectie, and Eneco's indexation document
# lists one, 174,19 for October 2026 where the November cards print 174,1942.
_SUCCESSORS: dict[str, str] = {"power_fix": "power_fix_one"}


async def fetch(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> SupplierSnapshot:
    """Fetch and parse the Eneco tariff card for ``contract_id``."""
    if contract_id not in _CONTRACT_SLUGS:
        raise ExtractorError(f"unknown Eneco contract {contract_id!r}")
    listing = await _fetch_listing(session)
    url = _resolve_url(listing, contract_id, region)
    if url is None and contract_id in _WITHDRAWN:
        # Off the listing since it was withdrawn: this month's first issue by
        # name, the last card until its month ends, then the CDN's 404, which
        # the coordinator takes for the end of a withdrawn product's cards
        # and keeps the last one.
        yymm = f"{dt_util.now():%y%m}"
        slug = _CONTRACT_SLUGS[contract_id]
        url = f"{_BASE_URL}/BC_032_01{yymm}_NL_ENECO_POWER_{slug}.pdf"
    if url is None:
        raise no_card_listed(
            _LISTING_URL,
            f"Eneco listing page did not advertise a PDF for {contract_id!r}",
            any(_resolve_url(listing, other, region) for other in _CONTRACT_SLUGS),
        )
    feed_in_url = _resolve_url(listing, contract_id, region, feed_in=True)
    text = await fetch_pdf_text(session, url)
    # A card of both regions carries its feed-in page itself.
    feed_in = (
        await fetch_pdf_text(session, feed_in_url)
        if feed_in_url is not None and is_sheet(text)
        else None
    )
    snap = parse_snapshot(text, contract_id, url, region, feed_in)
    # Here and not in the reader: a past month's card keeps a short table.
    require_every_area("Eneco", snap, _card_areas(text, region))
    return snap


def _card_areas(text: str, region: str) -> Iterable[str]:
    """The network areas the card prints."""
    return sheet_areas(region) if is_sheet(text) else _AREAS


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """Fetch the Eneco card for a specific (year, month).

    The CDN keeps every monthly issue indefinitely under the URL pattern
    ``BC_032_<VOLYYMM>_NL_ENECO_POWER_<NAME>.pdf``. ``VOL`` is the
    issue number for that month: ``01`` for the first publication,
    ``02`` and higher for re-issues. Most months only ever have ``01``
    so that's tried first; on 404 or validity-mismatch we walk a
    small range of higher volumes before giving up. Since January 2027 the
    first digit is the region's instead, ``11`` in Flanders and ``21`` in
    Wallonia. Returns ``None``
    when no volume in the range parses to a snapshot whose validity
    covers the requested month.
    """
    slug = _CONTRACT_SLUGS.get(contract_id)
    if slug is None:
        return None
    found = await _archived_card(session, slug, contract_id, region, year_month)
    if found is None:
        return None
    snap, text = found
    if running_month_short_of_an_area(snap.dsos, _card_areas(text, region), year_month):
        return None
    if year_month >= DOCUMENT_FROM:
        return await settle_on_document(session, snap, year_month)
    return await _settle_on_published_index(
        session, slug, contract_id, region, snap, year_month
    )


async def _archived_card(
    session: aiohttp.ClientSession,
    slug: str,
    contract_id: str,
    region: str,
    year_month: date,
) -> tuple[SupplierSnapshot, str] | None:
    """The validated card for ``year_month`` and its text, or ``None``."""
    yymm = f"{year_month.year % 100:02d}{year_month.month:02d}"
    sheets = year_month >= SHEETS_FROM
    digit = REGION_DIGITS[region] if sheets else "0"
    for volume in range(1, 6):
        issue = f"{_BASE_URL}/BC_032_{digit}{volume}{yymm}"
        name = f"_NL_ENECO_POWER_{slug}.pdf"
        url = issue + name
        # HEAD-probe first so a missing volume returns inside the
        # 10s probe budget instead of waiting on the 30s GET timeout
        # for each candidate; missing-month worst-case latency drops
        # from 5 x 30s = 150s to 5 x 10s ~= 50s under sustained CDN
        # issues, and is unchanged in the typical case (HEAD returns
        # 404 instantly).
        try:
            await head_or_raise(session, url)
            text = await fetch_pdf_text(session, url)
            feed_in = (
                await fetch_pdf_text(session, f"{issue}i{name}") if sheets else None
            )
        except ExtractorError as err:
            # A timeout, a reset or a 5xx says nothing about the volume:
            # raise, so the month cache retries the month instead of
            # caching it as absent once the five volumes are tried.
            if is_transient_fetch_error(str(err)):
                raise
            continue
        try:
            snap = parse_snapshot(text, contract_id, url, region, feed_in)
        except ExtractorError:
            continue
        result = archive_validity_check(snap, text, year_month, month_names=NL_MONTHS)
        if result is not None:
            return result, text
    return None


async def _settle_on_published_index(
    session: aiohttp.ClientSession,
    slug: str,
    contract_id: str,
    region: str,
    snap: SupplierSnapshot,
    year_month: date,
) -> SupplierSnapshot:
    """Re-resolve an archived month on the indices Eneco published for it.

    The card for ``year_month`` prints its Maandprijs on the PREVIOUS month's
    Belpex-RLP-M, so billing that figure bills last month's index: measured on
    the 2026 cards, between 1,5 c/kWh over (April) and 2,5 c/kWh under (June)
    on a 13 to 17 c/kWh energy leg. The card for the month after prints what
    the month actually settled at, and that is the figure Eneco invoices, so
    the archived month takes it: ``current`` becomes the card's own formula at
    the realised index and ``index_realised`` records the value.

    The feed-in credit of every card but Dynamic works the same way on its own
    index, Belpex-injectie, which the next card footnotes too, so it is
    settled from the same fetch with the month's own coefficients. That holds
    for Fix and Fix One as well: their energy is fixed, their credit is not.
    Measured on the 2026 cards, the printed credit ran between 1,87 c/kWh
    over and 2,28 c/kWh under the settled one. A withdrawn product's last
    month has no next card of its own and is settled on the one of the
    product sold in its place (``_SUCCESSORS``): left waiting for good, Zon &
    Wind Vast's October 2026 credited 9,04 c/kWh where it settles at 10,41.

    While that next card is not out yet (the running month, or the first days
    after it closes) the printed estimate stands and the snapshot is flagged
    ``provisional`` so the monthly cache asks again after its TTL rather than
    filing the estimate as a closed month's fact. So it is while the next card
    footnotes an earlier month: printed before this month closed, it can be
    uploaded again under its name, as November 2026's was, on September's
    figures on 1 November and on October's by the next day. A next card
    footnoting a later month was printed once that month had closed as well,
    and no card will name this one any more: like one naming no month, it
    leaves the estimate standing, where flagged the month would be asked for
    good and never filed in the card archive.
    """
    energy = snap.energy
    # A quarterly card is on its quarter, which no month's footnote settles.
    settles_energy = (
        isinstance(energy, VariableRates)
        and not energy.quarter_indexed
        and energy.formula_factor is not None
        and energy.formula_base is not None
    )
    injection = snap.injection
    settles_injection = injection is not None and injection.month_indexed
    if not settles_energy and not settles_injection:
        return snap
    following = date(
        year_month.year + (year_month.month == 12), year_month.month % 12 + 1, 1
    )
    asked = (slug, contract_id)
    successor = _SUCCESSORS.get(contract_id)
    withdrawn = _WITHDRAWN.get(contract_id)
    if successor and withdrawn and year_month == last_card_month(withdrawn):
        asked = (_CONTRACT_SLUGS[successor], successor)
    found = await _archived_card(session, *asked, region, following)
    if found is None:
        return replace(snap, provisional=True)
    published = published_index(found[1]) if settles_energy else None
    if (
        isinstance(energy, VariableRates)
        and energy.formula_factor is not None
        and energy.formula_base is not None
        and published is not None
        and published[0] == year_month
    ):
        index = published[1]
        snap = replace(
            snap,
            energy=replace(
                energy,
                current=energy.formula_factor * index + energy.formula_base,
                index_realised=index,
            ),
        )
    feed_in = published_injection_index(found[1]) if settles_injection else None
    if injection is not None and feed_in is not None and feed_in[0] == year_month:
        snap = replace(snap, injection=settled_injection(injection, feed_in[1]))
    early = any(p is not None and p[0] < year_month for p in (published, feed_in))
    return replace(snap, provisional=True) if early else snap


async def probe(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> str | None:
    """Cheap freshness probe: the current PDF URL for ``contract_id``.

    Eneco's listing returns a per-request ETag (``Cache-Control: no-store``)
    so a header-only probe is unusable. The cheapest reliable probe is
    therefore "scrape the listing and return the resolved URL" - the
    issue number rotates monthly so the URL is the freshness signal, with the
    feed-in card's beside it where there is one.
    """
    if contract_id not in _CONTRACT_SLUGS:
        return None
    try:
        listing = await _fetch_listing(session)
    except ExtractorError:
        return None
    url = _resolve_url(listing, contract_id, region)
    feed_in_url = _resolve_url(listing, contract_id, region, feed_in=True)
    return url if url is None or feed_in_url is None else f"{url} {feed_in_url}"


async def discover(session: aiohttp.ClientSession) -> set[str]:
    """Return the set of POWER_* product slugs from Eneco's listing page.

    Eneco's tariefkaarten page links every product as a direct PDF.
    Extract every ``BC_..._NL_ENECO_POWER_<NAME>.pdf`` and lower-case
    to match the registry's contract id (``power_fix``, etc.).

    The product token accepts underscores. A bare ``[A-Z]+`` matched the
    three single-word slugs and nothing else, so Zon & Wind Flex One
    (``POWER_FLEX_ONE``) stayed invisible here for as long as it was sold
    while every catalog check reported green. Discovery has to be looser
    than the resolver, never narrower.

    The product token stops at the next file name it runs into: run on over
    a page of names glued together with no ".pdf" after them, it was read to
    the end again from each.
    """
    try:
        listing = await _fetch_listing(session)
    except ExtractorError:
        return set()
    return {
        f"power_{name.lower()}"
        for name in re.findall(
            r"BC_[\d_]+_NL_ENECO_POWER_"
            r"((?:(?!BC_[\d_]+_NL_ENECO_POWER_)[A-Z_])+)\.pdf",
            listing,
        )
    }


async def _fetch_listing(session: aiohttp.ClientSession) -> str:
    return await fetch_text(session, _LISTING_URL, limit=LISTING_MAX_BYTES)


# A full link lies in one run of characters with no blank, quote or angle
# bracket, and starts at the first scheme in that run: from any later one it
# reaches no file the first does not. Searched from every scheme instead, a
# run of them with no file after was read to its end again from each.
_LINK_TOKEN_RE = re.compile(r"[^\s\"'<>]+")
_SCHEME_RE = re.compile(r"https?://")


def _resolve_url(
    listing_html: str, contract_id: str, region: str, *, feed_in: bool = False
) -> str | None:
    """Pick the live PDF URL for ``contract_id`` in ``region`` out of the
    listing page, or that of its feed-in card.

    The page may carry either bare filenames (``BC_..._POWER_FLEX.pdf``)
    or full hrefs; we accept both and reconstruct the absolute URL when
    only the filename is present. When several issues appear we keep the
    first match: the listing page only ever advertises one issue at a
    time, but a defensive single-shot keeps a future duplicate from
    silently switching to a stale revision. A full href off
    ``_CARD_HOSTS`` is passed over, so a filename only it carries is read
    as a bare one, on Eneco's own host.
    """
    slug = _CONTRACT_SLUGS.get(contract_id)
    if slug is None:
        return None
    # A name of no issue read here is taken for a card of both regions. Its
    # feed-in card is named by none.
    other = "2" if region == REGION_FLANDERS else "1"
    file = (
        rf"BC_\d+_(?!{other})[\d_]+{'i' if feed_in else ''}_NL_ENECO_POWER_{slug}\.pdf"
    )
    name = re.compile(rf"/{file}")
    for token in _LINK_TOKEN_RE.finditer(listing_html):
        scheme = _SCHEME_RE.search(listing_html, token.start(), token.end())
        if scheme is None:
            continue
        found = name.search(listing_html, scheme.end() + 1, token.end())
        if found is None:
            continue
        url = on_hosts(listing_html[scheme.start() : found.end()], _CARD_HOSTS)
        if url is not None:
            return url
    bare = re.search(file, listing_html)
    if bare:
        return f"{_BASE_URL}/{bare.group(0)}"
    return None


# "Alle prijzen en tarieven zijn inclusief 6% btw". The card's other rate,
# "(3) inclusief 21% btw", is written without "zijn" and reads the same, so
# the first match is taken, which is the residential footer on every card.
_VAT_RE = re.compile(r"inclusief\s*(\d+)\s*%\s*btw", re.IGNORECASE)
# "In het geval u kiest voor het tarief IMPACT ... zullen de “ECO”-uren
# overeenkomen met de nachturen": see FixedRates.day_night_under_impact.
_IMPACT_PAIR_RE = re.compile(r"ECO\W+uren\s+overeenkomen\s+met\s+de\s+nachturen")


def parse_snapshot(
    text: str,
    contract_id: str,
    source_url: str,
    region: str,
    feed_in: str | None = None,
) -> SupplierSnapshot:
    """Parse already-extracted PDF text. Exposed for unit tests.

    Up to December 2026 ``region`` reaches the tax overlay only: one card serves
    both regions and the Flemish energy fund is the single row on it a Walloon
    customer does not pay. Since, each region has its card, whose feed-in card's
    text is ``feed_in``.
    """
    if contract_id not in _CONTRACT_SLUGS:
        raise ExtractorError(f"unknown Eneco contract {contract_id!r}")
    sheet = is_sheet(text)
    if sheet:
        require_sheet(text, region, feed_in=False)
    energy = _extract_energy(text, contract_id)
    if _IMPACT_PAIR_RE.search(text) and isinstance(energy, (FixedRates, VariableRates)):
        energy = replace(energy, day_night_under_impact=True)
    # The dynamic formula prints its own multiplier ("x 1,06") and is grossed
    # by that, so only the variable one is grossed by the footer's rate.
    card_vat, assumed_vat = vat_basis(
        printed_vat_rate(text, _VAT_RE),
        energy,
        grossed=not isinstance(energy, DynamicRates),
    )
    taxes = replace(
        _extract_taxes(text, region, sheet=sheet),
        card_vat_rate=card_vat,
        assumed_vat_rate=assumed_vat,
    )
    if sheet:
        energy, taxes = _green_cost_apart(energy, taxes, region)
    label = _extract_publication_month(text)
    return SupplierSnapshot(
        supplier="eneco",
        contract=contract_id,
        energy=energy,
        dsos=_extract_dsos(text, quarter_hourly=isinstance(energy, DynamicRates)),
        taxes=taxes,
        source_url=source_url,
        publication_label=label,
        valid_until=parse_valid_until(text),
        injection=(
            sheet_injection(text, feed_in, contract_id, region)
            if sheet
            else _extract_injection(text, contract_id)
        ),
        minimum_fee=_minimum_fee(text, energy),
        # The Walloon cards of January 2027 print ORES's and AIEG's prices of
        # the first 2027 grids, which the CWaPE replaced on 10 December 2026:
        # 12,33 c/kWh for 13,41 and 11,10 for 11,60. Billed off its grid, which
        # the other areas' rows agree with.
        network_year=(
            earlier_network_year(label_month_end(label))
            if region == REGION_WALLONIA
            else None
        ),
    )


def _green_cost_apart(
    energy: EnergyRates, taxes: TaxOverlay, region: str
) -> tuple[EnergyRates, TaxOverlay]:
    """The prices of a card of one region without the green energy cost they
    include (``_eneco_sheets.py``), and the taxes that bill it beside them.

    A contract signed on the card keeps the figure it was priced with. The
    Flemish card prints none, so there the cost stays in the prices, and a
    contract signed before pays December's.
    """
    green = (
        taxes.flanders_renewables
        if region == REGION_FLANDERS
        else taxes.wallonia_renewables
    )
    if not green:
        if region == REGION_WALLONIA:
            raise ExtractorError("Eneco: the Walloon card prints no green cost")
        return energy, replace(taxes, renewables_in_energy=True)
    return (
        without_included(energy, green, green),
        replace(taxes, renewables_signed=True),
    )


# "Deze vaste vergoeding is forfaitair en integraal verschuldigd vanaf levering
# tenzij de wetgeving beperkingen oplegt of anders bepaalt."
_WHOLE_FEE_RE = re.compile(r"integraal\s+verschuldigd\s+vanaf\s+levering", re.I)


def _minimum_fee(text: str, energy: EnergyRates) -> MinimumFee | None:
    """What the clause above has a new customer who leaves early pay: the
    first year of a fixed product, and six months of any other, all the law
    lets a variable contract charge, as Eneco's page on its prices puts it."""
    if _WHOLE_FEE_RE.search(text) is None:
        return None
    months = 12 if isinstance(energy, FixedRates) else 6
    return MinimumFee(months=months, new_customer=True)


def _extract_publication_month(text: str) -> str:
    match = re.search(r"Tariefkaart\s+([a-zA-Z]+\s+\d{4})", text)
    return match.group(1) if match else ""


def _extract_energy(text: str, contract_id: str) -> EnergyRates:
    if contract_id in ("power_fix", "power_fix_one"):
        # Fix One is the one-year twin of Fix on the same card layout.
        return _extract_fixed(text)
    if contract_id in ("power_flex", "power_flex_one"):
        # Flex One is the same variable card with its own base and fee
        # (1,462 against Flex's 3,001 on the September 2026 cards), so it
        # parses on the same block.
        return _extract_variable(text)
    if contract_id == "power_dynamic":
        return _extract_dynamic(text)
    raise ExtractorError(f"unknown contract {contract_id!r}")


def _extract_fixed(text: str) -> FixedRates:
    # The blanks after the header are one run: as two runs with the line
    # breaks between them, a run of blank lines was split between the three in
    # every way before the row failed. The Walloon card heads the two columns
    # with the CWaPE bands they bill as well, since January 2027.
    pattern = re.compile(
        r"DAG\s+(?:MEDIUM,\s*PIC\s*\(\*\)\s+)?NACHT\s*(?:ECO\s*\(\*\)\s*)?"
        + _FIGURE * 4
        + _NUM,
        re.S,
    )
    match = pattern.search(text)
    if not match:
        raise ExtractorError("could not parse Eneco fixed energy block")
    yearly_fee, single, day, night, exclusive = (
        to_float(match.group(i)) for i in range(1, 6)
    )
    return FixedRates(
        single=single / 100.0,
        peak=day / 100.0,
        offpeak=night / 100.0,
        exclusive_night=exclusive / 100.0,
        yearly_fixed_fee=yearly_fee,
    )


def _extract_variable(text: str) -> VariableRates:
    # The yearly fixed fee (VASTE VERGOEDING, €/jaar) prints as a
    # standalone number on the line directly above the energy rate row
    # that ends in "Geschatte jaarprijs". Anchor on those two stable
    # tokens rather than counting a fixed number of header lines between
    # them: a single extra header line on a future card used to break
    # the rigid four-newline skip and take Power Flex offline. The gap steps
    # over a run of blanks whole and the fee's line break is read from where
    # the run starts: free to end at each line break of a run of blank lines,
    # the gap read the rest of the run again from every one. It stops at the
    # next "(€/jaar)", which reads the same fee.
    yearly_fee_match = re.search(
        r"\(€/jaar\)(?:\s++|(?!\(€/jaar\))\S)*?"
        + LINE_BREAK
        + _NUM
        + r"\s*\n[^\n]*Geschatte\s+jaarprijs",
        text,
        re.S,
    )
    # Fix and Flex reprint the same "<figures> > Maandprijs" row on the
    # injection side, and the optional bullet lets this anchor reach it: on
    # the June 2021 Flex card the only match in the whole document sits on
    # the injection page. So search the consumption side alone, cutting at
    # whichever injection heading the card prints, "AFNAME EN INJECTIE" on
    # the modern layout and the btw exemption line on the 2021 two-page one.
    # Measured over the 143 archived cards: the cut moves no match and drops
    # only that one. Five 2020/2021 cards print neither heading, and none of
    # them carries an injection section at all.
    injection = re.search(
        r"AFNAME\s+EN\s+INJECTIE|Injectietarieven\s+zijn\s+vrijgesteld", text
    )
    consumption = text[: injection.start()] if injection else text
    monthly_match = re.search(
        rf"{_ROW_START}{_FIGURE * 4}{_BULLET}Maandprijs", consumption
    )
    if monthly_match is None:
        quarterly = _extract_quarterly(text, consumption)
        if quarterly is not None:
            return quarterly
    # Accept any sign character between the BELPEX factor and the base
    # so a future card flipping to '-' or to a Unicode minus doesn't
    # silently drop the formula display string, and an integer base as
    # the dynamic and injection formulas do: the card already prints
    # "0,077 X BELPEX -3", and a missed formula here parses cleanly
    # while dropping the month indexing. A formula on a unit the card no
    # longer states is dropped the same way, and the printed Maandprijs bills.
    formula_match = re.search(
        rf"\((0,\d+)\s*X\s*BELPEX[\w\-]+\s*([{SIGN_CHARS}])\s*(\d+(?:,\d+)?)\)",
        text,
    )
    if formula_match and _unit_mismatch(text, formula_match.span(1), _FLEX_UNITS):
        formula_match = None
    if not yearly_fee_match or not monthly_match:
        raise ExtractorError("could not parse Eneco variable energy block")
    # Numeric coefficients, VAT-baked to EUR/kWh like the dynamic path
    # (snapshot vat_rate is 0). The variable formula does not print its VAT
    # multiplier, so read it from the card header ("inclusief 6% btw").
    #
    # The card is month-indexed on Belpex-RLP-M, the RLP-weighted mean of the
    # DELIVERY month's Belpex quotations, known only at month end; the printed
    # Maandprijs is the formula at the PREVIOUS month's value and the footnote
    # says so. So the coefficients are what the contract bills: the coordinator
    # resolves them against the running month's RLP-weighted mean (Synergrid's
    # profile, reproducing Eneco's published values to the cent), and an
    # archived month is settled on the value the next card prints.
    f_factor: float | None = None
    f_base: float | None = None
    if formula_match:
        vat_mult = vat_multiplier(text, _VAT_RE)
        f_factor = to_float(formula_match.group(1)) * vat_mult * 10.0
        f_base = (
            parse_sign(formula_match.group(2))
            * to_float(formula_match.group(3))
            * vat_mult
            / 100.0
        )
    return VariableRates(
        current=to_float(monthly_match.group(1)) / 100.0,
        yearly_fixed_fee=to_float(yearly_fee_match.group(1)),
        formula=formula_match.group(0) if formula_match else None,
        formula_factor=f_factor,
        formula_base=f_base,
        month_indexed=f_factor is not None,
        # Belpex-AVG-M, since January 2027, is the plain mean.
        rlp_indexed=formula_match is not None
        and "BELPEX-AVG-M" not in formula_match.group(0),
    )


def _extract_quarterly(text: str, consumption: str) -> VariableRates | None:
    """The quarterly Flex block of a card up to March 2023, or None: a formula
    per column, single, day, night and exclusive night, each grossed by the
    multiplier it prints, which has to be the footer's. Flagged
    ``quarter_indexed``, as Bolt's, to bill the delivery quarter's index."""
    fee = _QUARTER_FEE_RE.search(consumption)
    row = _QUARTER_ROW_RE.search(consumption)
    formulas = list(_QUARTER_FORMULA_RE.finditer(consumption))
    if fee is None or row is None or len(formulas) != 4:
        return None
    vat = vat_multiplier(text, _VAT_RE)
    if any(abs(to_float(f.group(4)) - vat) > 1e-9 for f in formulas):
        return None
    if _unit_mismatch(text, formulas[0].span(1), _QUARTER_UNITS):
        return None
    rates = [to_float(n) / 100.0 for n in re.findall(_NUM, row.group(0))]
    pairs = [
        (
            to_float(f.group(1)) * vat * 10.0,
            parse_sign(f.group(2)) * to_float(f.group(3)) * vat / 100.0,
        )
        for f in formulas
    ]
    return VariableRates(
        current=rates[0],
        peak=rates[1],
        offpeak=rates[2],
        exclusive_night=rates[3],
        yearly_fixed_fee=to_float(fee.group(1)),
        formula=" ".join(formulas[0].group(0).split()),
        formula_factor=pairs[0][0],
        formula_base=pairs[0][1],
        formula_factor_peak=pairs[1][0],
        formula_base_peak=pairs[1][1],
        formula_factor_offpeak=pairs[2][0],
        formula_base_offpeak=pairs[2][1],
        formula_factor_exclusive_night=pairs[3][0],
        formula_base_exclusive_night=pairs[3][1],
        rlp_indexed=True,
        quarter_indexed=True,
    )


def _extract_dynamic(text: str) -> DynamicRates:
    yearly_fee_match = re.search(
        r"Enkelvoudige meter" + LINE_BREAK + _NUM,
        text,
    )
    # Capture the VAT multiplier the PDF actually applies (e.g. 1,06 for the
    # current 6% residential rate, 1,21 if Belgium reverts to 21% VAT).
    # Accept '+' or '-' between factor*BELPEX and base; the injection
    # branch already does, and a future card with a negative base must
    # not silently 404 the parser.
    formula_match = re.search(
        rf"\((0,\d+)\s*X\s*BELPEX[\w\-]+\s*([{SIGN_CHARS}])\s*(\d+(?:,\d+)?)\)\s*X\s*(\d+,\d+)",
        text,
    )
    if not yearly_fee_match or not formula_match:
        raise ExtractorError("could not parse Eneco dynamic energy block")
    mismatch = _unit_mismatch(text, formula_match.span(1), _DYNAMIC_UNITS)
    if mismatch:
        raise ExtractorError(f"Eneco dynamic {mismatch}")
    factor_pdf = to_float(formula_match.group(1))
    base_pre_vat_cents = parse_sign(formula_match.group(2)) * to_float(
        formula_match.group(3)
    )
    vat_multiplier = to_float(formula_match.group(4))
    # PDF formula yields c€/kWh from BELPEX in €/MWh:
    #   energy_c_eur_kwh = (factor_pdf * BELPEX_eur_mwh + base_cents) * vat_mult
    # ENTSO-E client returns spot in EUR/kWh = BELPEX_eur_mwh / 1000.
    # Convert to: energy_eur_kwh = factor * spot_eur_kwh + base
    #   factor = factor_pdf * vat_mult * 1000 / 100 = factor_pdf * vat_mult * 10
    #   base   = base_cents  * vat_mult / 100
    base_eur_per_kwh = base_pre_vat_cents * vat_multiplier / 100.0
    factor_eur_per_kwh = factor_pdf * vat_multiplier * 10.0
    return DynamicRates(
        factor=factor_eur_per_kwh,
        base=base_eur_per_kwh,
        yearly_fixed_fee=to_float(yearly_fee_match.group(1)),
    )


_ENECO_REGIONS = frozenset({REGION_FLANDERS, REGION_WALLONIA})
# Where the cards print replaced network prices
# (``parse_snapshot``).
_SHEET_NETWORK = frozenset({REGION_WALLONIA})

EXTRACTOR = SupplierExtractor(
    sweep_cost_s=0.7,
    settles_on_next_card=True,
    id="eneco",
    label="Eneco",
    contracts=(
        Contract(
            id="power_fix",
            label="Eneco Zon & Wind Vast",
            kind="fixed",
            regions=_ENECO_REGIONS,
            earlier_network_cards=_SHEET_NETWORK,
            # Injection indexes on the monthly Belpex-injectie, which needs
            # spots the fixed energy leg never fetches.
            spot_indexed_injection=True,
            withdrawn=_WITHDRAWN["power_fix"],
        ),
        Contract(
            # A one-year fixed card that appeared on the October 2026
            # listing ("een contract van bepaalde duur met een looptijd van 1
            # jaar"), priced apart from Vast: 21,69 against 22,10 c/kWh mono
            # on the same 65,00 EUR fee. Same layout and the same monthly
            # Belpex-injectie formula, hence the same flag.
            id="power_fix_one",
            label="Eneco Zon & Wind Fix One",
            kind="fixed",
            regions=_ENECO_REGIONS,
            earlier_network_cards=_SHEET_NETWORK,
            spot_indexed_injection=True,
        ),
        Contract(
            id="power_flex",
            label="Eneco Zon & Wind Flex",
            kind="variable",
            regions=_ENECO_REGIONS,
            earlier_network_cards=_SHEET_NETWORK,
            spot_indexed_injection=True,
            # Belpex-RLP-M is the delivery month's index, so the key is
            # offered on every solar regime, compensation included.
            month_indexed_energy=True,
        ),
        Contract(
            # A second variable card, not a relabel: its own text sells a
            # "contract van 1 jaar" against Flex's "contract van onbepaalde
            # duur". Same layout and the same 0,102 factor; the base and the
            # fee are its own and move per card. On the September 2026 cards
            # the base was 1,462 against 3,001 on the same 65,00 EUR fee, so
            # it priced 15,98 c/kWh against Flex's 17,61 and a Flex One
            # household forced onto Flex overpaid 57,05 EUR a year at
            # 3500 kWh. Injection is identical, hence the same flag.
            id="power_flex_one",
            label="Eneco Zon & Wind Flex One",
            kind="variable",
            regions=_ENECO_REGIONS,
            earlier_network_cards=_SHEET_NETWORK,
            spot_indexed_injection=True,
            month_indexed_energy=True,
        ),
        Contract(
            # Sold in both regions since the October 2026 card: "enkel
            # beschikbaar in Vlaanderen en Wallonie, en enkel indien u
            # beschikt over een digitale meter en meetregime SMR3". Until
            # September it read "beschikbaar in Vlaanderen" and the Walloon
            # rows it printed were reference only. Those rows carry no Tarif
            # Impact columns, so a Walloon entry on the Impact mode is billed
            # the bi-horaire network rates and told so by the
            # impact_rates_missing repair, up to December 2026 and until the
            # CWaPE's grid, which has the bands, is read for a later month.
            id="power_dynamic",
            label="Eneco Zon & Wind Dynamisch",
            kind="dynamic",
            regions=_ENECO_REGIONS,
            earlier_network_cards=_SHEET_NETWORK,
        ),
    ),
    fetch=fetch,
    probe=probe,
    fetch_for_month=fetch_for_month,
    quarter_indices=published_quarters,
)
