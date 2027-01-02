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

"""Aspiravi Energy tariff card extractor.

Aspiravi Energy sells one residential product, Eco Plus Flex, to members of
its partner cooperatives, in Flanders only. Its energy is indexed on the
arithmetic mean of the Belpex day-ahead quarter-hour prices of the delivery
month, with one formula per meter register, and the card prints the rates at
the previous month's mean. The feed-in credit is indexed on the same mean. The
next card prints the mean a month closed at, which settles it.

The current card is linked as "Huidige tariefkaart" from the downloads page,
and every past card from the tariff page under a label naming its month. File
names follow no pattern a URL could be built from, so both are scraped.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date

import aiohttp

from ..const import FLUVIUS_CARD_LABELS, LISTING_MAX_BYTES, REGION_FLANDERS
from ._links import on_page_site
from ._markup import strip_tags
from ._parse import (
    SIGN_CHARS,
    formula_gives,
    numeric_row,
    parse_sign,
    regional_tax_overlay,
    require_every_area,
    running_month_short_of_an_area,
    stated_unit,
    to_float,
)
from ._pdf import (
    NL_MONTHS,
    fetch_pdf_text,
    fetch_text,
    head_freshness_key,
    is_transient_fetch_error,
    printed_vat_rate,
    vat_multiplier,
)
from ._rates import Contract, InjectionRates, VariableRates
from ._settle import settled_energy, settled_injection
from ._validity import archive_validity_check, end_of_month
from .base import (
    DsoOverlay,
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
    with_vat_basis,
)

_SUPPLIER = "aspiravi"
_CONTRACT_ID = "aspiravi_eco_plus_flex"
_DOWNLOADS_URL = "https://aspiravi-energy.be/downloads/"
_ARCHIVE_URL = "https://aspiravi-energy.be/tariefkaarten/"

# Every tariff card is a PDF named after the product's code, 900027 for
# Eco Plus Flex, whatever else the file name says. A code no contract carries
# is a product the registry does not know yet.
_PRODUCT_CODES = {"900027": _CONTRACT_ID}
_PRODUCT_CODE_RE = re.compile(r"(?:^|[_-])(\d{6})[_-]")
# Both pages link the terms and forms too, and the terms are filed under a
# date ("231026_Algemene_Voorwaarden"), which reads as a product code. A card
# is the downloads page's current card or an archive link, whose label opens
# with the product code.
_CARD_LABEL_RE = re.compile(r"^(?:huidige tariefkaart$|\d{6}\s)", re.I)

# A link to a PDF: an anchor whose last href ends in .pdf, and its label up
# to the first </a>. A tag ends at its first > and holds no <, so a tag is
# known to close before any href in it is tried, and no tag scan runs past
# the next one.
_LINK_RE = re.compile(r'<a\b(?=[^<>]*>)[^<>]*\bhref="([^"<>]+\.pdf)"[^<>]*>', re.I)
_LINK_END_RE = re.compile(r"</a>", re.I)
# "900027 eco plus flex (huishoudelijk) aug 26": the month, spelled out or cut
# short, and a two-digit year. The two labels naming a year alone ("eco plus
# flex 2023") are cards of an older layout and match nothing.
_ARCHIVE_LABEL_RE = re.compile(r"\(huishoudelijk\)\s+([a-z]+)\s+(\d{2})$", re.I)
# The months by their first three letters, which is how the price table and
# the archive labels both abbreviate them; "mrt" is the table's March.
_MONTHS = {name[:3]: index for index, name in enumerate(NL_MONTHS, 1)} | {"mrt": 3}

_NUM = r"(\d+(?:[.,]\d+)?)"
_FORMULA = rf"{_NUM}\s*\*\s*Belpex\s*([{SIGN_CHARS}])\s*{_NUM}"
_MONO_RE = re.compile(rf"Enkelvoudige dagmeter\s+{_FORMULA}")
_PEAK_RE = re.compile(rf"Tweevoudige meter\s+Dag\s+{_FORMULA}")
# Capitalised and followed by the formula, so the "Exclusief nachtmeter" row
# below it never matches.
_OFFPEAK_RE = re.compile(rf"\bNacht\s+{_FORMULA}")
_NIGHT_RE = re.compile(rf"Exclusief nachtmeter\s+{_FORMULA}")
_INJECTION_RE = re.compile(rf"Terugleververgoeding\s+{_FORMULA}")
# Every row ends in the unit its formula gives, "0,116 * Belpex + 2 (c€/kWh)",
# its closing bracket 9 characters after the base on every archived card from
# April 2024 on, and the next row's statement is 39 characters further at the
# nearest. The readers scale every formula for that unit, so a row stating
# another one, or none, is refused rather than billed ten or a hundred times
# out. The unit is compared with its whitespace folded: the same card prints
# it "(c€/ kWh)" in its price table's heading.
_FORMULA_UNIT_RE = re.compile(r"\(([^()]*)\)")
_FORMULA_UNIT_REACH = 20
# The last row of the "Energiekost van de afgelopen 12 maanden" table: the
# month the printed rates were computed on, its Belpex mean and the four
# rates. It is what dates the card, and its mean settles that month. The sentence naming the month the card is
# for, and the start of the period its formulas hold for, were both left on
# the previous month on the September 2025 and March 2026 cards, while this
# row moved on every time.
#
# Its rates are not read: they are a copy of the front page's, and the copy
# has been typed wrong. The March 2026 row prints 12,558 for the single meter
# where the front page prints 12,588, which is what the formula gives at the
# row's own 85,13 (0,116 x 85,13 + 2, grossed by 6%, is 12,5876), and every
# later card's table repeats the typo.
_INDEX_ROW_RE = re.compile(
    rf"^([A-Za-z]{{3}})/(\d{{2}})\s+{_NUM}\s+{_NUM}\s+{_NUM}\s+{_NUM}\s+{_NUM}\s*$",
    re.M,
)
# The means are in the unit their column heading states, "De gemiddelde
# Belpex (€/MWh)" on every archived card from April 2024 on. It starts 629
# to 651 characters ahead of the last row's mean, with the rate columns'
# "(c€/kWh)" headings between, so it is matched by its own words. That
# heading is a two-line cell, pypdf joins the cells of its row with one or
# two spaces (two after "Dagtarief") and the last of them prints
# "(c€/ kWh)", so the words take any whitespace and the unit is compared
# with its whitespace folded. The heading is the card's only one, so the
# reach is wide: 2000 characters leave room for some 35 more rows of about 38
# characters, or a wider table, before a correct card is refused.
_INDEX_UNIT_RE = re.compile(r"De\s+gemiddelde\s+Belpex\s*\(([^()]*)\)")
_INDEX_UNIT_REACH = 2000
# The front page prints every row's rate at the table's last mean, grossed
# by the VAT for consumption and before it for the feed-in: (0,116 x 129,32
# + 2) x 1,06 is the 18,021 printed for the single meter in September 2026. A
# row's own unit states only what its formula gives, which a formula moved
# onto another Belpex unit leaves true, so a formula that no longer gives its
# printed rate is refused. Over every archived card from April 2024 on the
# rates sit within 0,02 % of their formulas, the worst the May 2025 card's
# dual meter day at 12,503 for 12,505, while a factor or a base read
# ten times out, as zero or with its sign flipped misses by 7 % at the least.
# The floor is for a feed-in rate printed near zero in a month of low prices,
# above both the half thousandth of a cent the rates are rounded to and the
# 0,004 the October 2026 card is off by.
_PRINTED_FIT = 0.001
_PRINTED_FLOOR = 0.01
# The four printed rates on the front page, one row per register:
# "Energiekosten dag (c€/kWh) incl. BTW  18,021 20,417" carries the single
# meter and a dual meter's day, the two rows under it the night and the
# exclusive night meter.
_DAY_RATES_RE = re.compile(
    rf"Energiekosten dag \(c€/kWh\) incl\.\s*BTW\s+{_NUM}\s+{_NUM}"
)
_NIGHT_RATE_RE = re.compile(rf"Energiekosten nacht \(c€/kWh\) incl\.\s*BTW\s+{_NUM}")
_EXCL_NIGHT_RATE_RE = re.compile(
    rf"Energiekosten excl\.\s*nacht \(c€/kWh\) incl\.\s*BTW\s+{_NUM}"
)
_FEE_RE = re.compile(
    rf"Vaste vergoeding \(€/jaar\) incl\.\s*BTW\s+{_NUM}\s+{_NUM}\s+{_NUM}"
)
_INJECTION_PRINTED_RE = re.compile(
    rf"Terugleververgoeding \(c€/kWh\) excl\.\s*BTW\s+{_NUM}"
)
# The charity contribution, 1 EUR/MWh before VAT on every meter. The card says
# it is part of the energy price, while its formulas and its printed rates both
# leave it out: 0,116 x 129,32 + 2 grossed by 6% is the 18,021 printed for
# August 2026, without it.
_CHARITY_RE = re.compile(rf"goed doel incl\.\s*BTW\s+{_NUM}")
_VAT_RE = re.compile(r"incl\.\s*(\d+)\s*%\s*BTW", re.I)
_EXCISE_RE = re.compile(rf"Verbruik tussen 0\s*[{SIGN_CHARS}]\s*20\.000 kWh\s+{_NUM}")
_CONTRIBUTION_RE = re.compile(rf"Bijdrage op de energie \(c€/kWh\)\s+{_NUM}")
_FUND_RE = re.compile(rf"Laagspanning residentieel\s+{_NUM}")
_GSC_RE = re.compile(rf"Kosten Groene stroom excl\.\s*BTW\s+{_NUM}")
_WKK_RE = re.compile(rf"Kosten WKK excl\.\s*BTW\s+{_NUM}")


def _links(page: str, page_url: str) -> list[tuple[str, str]]:
    """``(url, label)`` for every PDF the page at ``page_url`` links on
    Aspiravi's own site (:func:`on_page_site`), the label as read.

    The next link is looked for past the last one's ``</a>``, and one with
    none after it ends the page, since no later link can have one either.
    As one pattern with the label in it, that link was read to the end of
    the page and so was every later one, and a page of ``<a`` with no ``>``
    was read to its end from each: the square of the page.
    """
    out: list[tuple[str, str]] = []
    pos = 0
    while (link := _LINK_RE.search(page, pos)) is not None:
        end = _LINK_END_RE.search(page, link.end())
        if end is None:
            break
        label = strip_tags(page[link.end() : end.start()])
        url = on_page_site(page_url, link.group(1))
        if url is not None:
            out.append((url, " ".join(label.split())))
        pos = end.end()
    return out


async def _current_card_url(session: aiohttp.ClientSession) -> str:
    page = await fetch_text(session, _DOWNLOADS_URL, limit=LISTING_MAX_BYTES)
    for url, label in _links(page, _DOWNLOADS_URL):
        if label.lower() == "huidige tariefkaart":
            return url
    raise ExtractorError(f"Aspiravi: no current card linked at {_DOWNLOADS_URL}")


def _archive_month(label: str) -> date | None:
    """The month an archive link's label names, or ``None``."""
    match = _ARCHIVE_LABEL_RE.search(label)
    if match is None:
        return None
    month = _MONTHS.get(match.group(1).lower()[:3])
    return None if month is None else date(2000 + int(match.group(2)), month, 1)


async def fetch(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,  # Aspiravi only sells in Flanders.
) -> SupplierSnapshot:
    """Fetch and parse the current Eco Plus Flex card."""
    if contract_id != _CONTRACT_ID:
        raise ExtractorError(f"unknown Aspiravi contract {contract_id!r}")
    url = await _current_card_url(session)
    snap = parse_snapshot(contract_id, await fetch_pdf_text(session, url), url)
    # Here and not in the reader: a past month's card keeps a short table.
    require_every_area("Aspiravi", snap, FLUVIUS_CARD_LABELS.values())
    return snap


async def probe(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,  # Aspiravi only sells in Flanders.
) -> str | None:
    """The current card's ``Last-Modified``.

    The downloads page sends no freshness header, so it is read to find the
    card and the card itself is asked. A new card is a new upload, so its
    header moves with it.
    """
    if contract_id != _CONTRACT_ID:
        return None
    try:
        url = await _current_card_url(session)
    except ExtractorError:
        return None
    return await head_freshness_key(session, url)


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,  # Aspiravi only sells in Flanders.
    year_month: date,
) -> SupplierSnapshot | None:
    """The card published for ``year_month``, settled on the next card, or
    ``None``.

    The cards before April 2024 use another layout and do not parse, which
    leaves those months to the proxy.
    """
    if contract_id != _CONTRACT_ID:
        return None
    try:
        page = await fetch_text(session, _ARCHIVE_URL, limit=LISTING_MAX_BYTES)
    except ExtractorError as err:
        # A timeout, a reset or a 5xx says nothing about the month: raise,
        # so the month cache retries it instead of caching it as absent.
        if is_transient_fetch_error(str(err)):
            raise
        return None
    month = year_month.replace(day=1)
    found = await _card_for_month(session, page, month)
    if found is None or running_month_short_of_an_area(
        found[0].dsos, FLUVIUS_CARD_LABELS.values(), month
    ):
        return None
    return await _settle_on_next_card(session, page, month, found[0])


async def _card_for_month(
    session: aiohttp.ClientSession, page: str, year_month: date
) -> tuple[SupplierSnapshot, str] | None:
    """The card the archive page links for ``year_month``, and its text.

    Every link labelled with the month is tried, because two months carry a
    second link to a card of another year, and the first that proves to be
    the month's card wins.
    """
    for url, label in _links(page, _ARCHIVE_URL):
        if _archive_month(label) != year_month:
            continue
        try:
            text = await fetch_pdf_text(session, url)
            snap = parse_snapshot(_CONTRACT_ID, text, url)
        except ExtractorError as err:
            if is_transient_fetch_error(str(err)):
                raise
            continue
        checked = archive_validity_check(snap, text, year_month)
        if checked is not None:
            return checked, text
    return None


async def _settle_on_next_card(
    session: aiohttp.ClientSession,
    page: str,
    year_month: date,
    snap: SupplierSnapshot,
) -> SupplierSnapshot:
    """Settle a month on the Belpex mean the next card prints for it.

    The card prints its rates at the previous month's mean and the contract
    bills the delivery month's, so a closed month billed on its own card runs
    one mean behind: over January to September 2026, 25 EUR under on 3500 kWh
    and 4 EUR under on 1000 kWh of feed-in. The next card names the month and
    its mean ("Voor augustus 2026 was de gemiddelde prijs (Belpex) 129,32
    EUR/MWh", and the last row of its table), and both legs are rebuilt on it.

    While that card is not out the printed rates stand and the month is
    provisional, so the monthly cache asks again. A next card whose table ends
    on another month settles nothing.
    """
    following = date(
        year_month.year + (year_month.month == 12), year_month.month % 12 + 1, 1
    )
    found = await _card_for_month(session, page, following)
    if found is None:
        return replace(snap, provisional=True)
    month, mean = _last_index(found[1])
    if month != year_month:
        return snap
    injection = snap.injection
    return replace(
        snap,
        energy=settled_energy(snap.energy, mean),
        injection=None if injection is None else settled_injection(injection, mean),
    )


async def discover(session: aiohttp.ClientSession) -> set[str]:
    """The contract ids of every product whose card either page links.

    A product code no contract carries surfaces as ``aspiravi_<code>``.
    """
    out: set[str] = set()
    for page_url in (_DOWNLOADS_URL, _ARCHIVE_URL):
        try:
            page = await fetch_text(session, page_url)
        except ExtractorError:
            continue
        for url, label in _links(page, page_url):
            if _CARD_LABEL_RE.match(label) is None:
                continue
            match = _PRODUCT_CODE_RE.search(url.rsplit("/", 1)[-1])
            if match is not None:
                code = match.group(1)
                out.add(_PRODUCT_CODES.get(code, f"{_SUPPLIER}_{code}"))
    return out


# ---- pure parser -------------------------------------------------------------


def parse_snapshot(
    contract_id: str, text: str, source_url: str = _DOWNLOADS_URL
) -> SupplierSnapshot:
    """Parse one Eco Plus Flex card."""
    if contract_id != _CONTRACT_ID:
        raise ExtractorError(f"unknown Aspiravi contract {contract_id!r}")
    index, mean = _last_index(text)
    card_month = date(index.year + (index.month == 12), index.month % 12 + 1, 1)
    vat = vat_multiplier(text, _VAT_RE)
    taxes = regional_tax_overlay(
        text,
        supplier="Aspiravi",
        region=REGION_FLANDERS,
        excise=(_EXCISE_RE,),
        renewables=(_GSC_RE, _WKK_RE),
        contribution=_CONTRIBUTION_RE,
        fund=_FUND_RE,
    )
    return with_vat_basis(
        SupplierSnapshot(
            supplier=_SUPPLIER,
            contract=contract_id,
            energy=_extract_energy(text, _printed_rates(text), vat, mean),
            injection=_extract_injection(text, mean),
            dsos=_extract_dsos(text),
            # The card prints its green power and WKK costs before VAT, unlike
            # the rest of the block.
            taxes=replace(taxes, flanders_renewables=taxes.flanders_renewables * vat),
            source_url=source_url,
            publication_label=f"{NL_MONTHS[card_month.month - 1]} {card_month.year}",
            valid_until=end_of_month(card_month.year, card_month.month),
        ),
        printed_vat_rate(text, _VAT_RE),
    )


def _last_index(text: str) -> tuple[date, float]:
    """The month the printed rates were computed on and its Belpex mean, in
    EUR/kWh."""
    rows = list(_INDEX_ROW_RE.finditer(text))
    if not rows:
        raise ExtractorError("Aspiravi: price table of the past 12 months not found")
    last = rows[-1]
    unit = _unit(text, _INDEX_UNIT_RE, last.span(3), before=_INDEX_UNIT_REACH)
    if unit != "€/MWh":
        raise ExtractorError(
            f"Aspiravi: price table means in {unit or 'no stated unit'}, expected €/MWh"
        )
    name, year, mean = last.group(1, 2, 3)
    month = _MONTHS.get(name.lower())
    if month is None:
        raise ExtractorError(f"Aspiravi: unknown month {name!r} in the price table")
    return date(2000 + int(year), month, 1), to_float(mean) / 1000.0


def _unit(
    text: str,
    pattern: re.Pattern[str],
    figure: tuple[int, int],
    *,
    before: int = 0,
    after: int = 0,
) -> str | None:
    """The unit :func:`stated_unit` finds for ``figure``, its whitespace
    folded."""
    unit = stated_unit(text, pattern, figure, before=before, after=after)
    return None if unit is None else "".join(unit.split())


def _printed_rates(text: str) -> list[float]:
    """The single, day, night and exclusive night rates the front page
    prints, c€/kWh."""
    day = _DAY_RATES_RE.search(text)
    night = _NIGHT_RATE_RE.search(text)
    excl_night = _EXCL_NIGHT_RATE_RE.search(text)
    if day is None or night is None or excl_night is None:
        raise ExtractorError("Aspiravi: printed energy rates not found")
    return [
        to_float(value)
        for value in (*day.groups(), night.group(1), excl_night.group(1))
    ]


def _formula(
    pattern: re.Pattern[str],
    text: str,
    label: str,
    printed: tuple[float, float, float],
) -> tuple[float, float]:
    """The ``factor * Belpex + base`` of one row, as printed: c€/kWh per EUR/MWh
    and c€/kWh, before VAT.

    ``printed`` is the rate the front page prints for the row, in c€/kWh,
    the VAT multiplier it carries and the mean it is worked out at, in
    EUR/kWh.
    """
    match = pattern.search(text)
    if match is None:
        raise ExtractorError(f"Aspiravi: {label} formula not found")
    unit = _unit(
        text, _FORMULA_UNIT_RE, (match.start(1), match.end()), after=_FORMULA_UNIT_REACH
    )
    if unit != "c€/kWh":
        raise ExtractorError(
            f"Aspiravi: {label} formula in {unit or 'no stated unit'}, expected c€/kWh"
        )
    factor = to_float(match.group(1))
    base = parse_sign(match.group(2)) * to_float(match.group(3))
    rate, vat, mean = printed
    if not formula_gives(
        rate,
        factor * vat,
        mean * 1000.0,
        base * vat,
        tolerance=_PRINTED_FIT,
        floor=_PRINTED_FLOOR,
    ):
        raise ExtractorError(
            f"Aspiravi: {label} formula gives "
            f"{(factor * mean * 1000.0 + base) * vat:.3f} c€/kWh at the table's "
            f"last mean, the card prints {rate:.3f}"
        )
    return factor, base


def _extract_energy(
    text: str, printed: list[float], vat: float, mean: float
) -> VariableRates:
    """The four registers' formulas and the rates printed at last month's mean,
    ``mean``, in EUR/kWh.

    Both carry the charity contribution the card leaves out of them. The
    formulas are grossed by the card's VAT onto the EUR/kWh basis the rates
    are in.
    """
    match = _CHARITY_RE.search(text)
    if match is None:
        raise ExtractorError("Aspiravi: charity contribution row not found")
    charity = to_float(match.group(1)) / 100.0
    printed_formulas = {
        label: _formula(pattern, text, label, (rate, vat, mean))
        for (label, pattern), rate in zip(
            (
                ("mono", _MONO_RE),
                ("peak", _PEAK_RE),
                ("off-peak", _OFFPEAK_RE),
                ("excl. night", _NIGHT_RE),
            ),
            printed,
            strict=True,
        )
    }
    mono, peak, offpeak, night = (
        (factor * vat * 10.0, base * vat / 100.0 + charity)
        for factor, base in printed_formulas.values()
    )
    fees = _FEE_RE.search(text)
    if fees is None:
        raise ExtractorError("Aspiravi: yearly fixed fee row not found")
    mono_fee, bi_fee, night_fee = (to_float(fee) for fee in fees.groups())
    if bi_fee != mono_fee:
        # There is no field for a dual meter's own fee, and billing it the
        # single meter's would be a silent error.
        raise ExtractorError("Aspiravi: the dual meter carries its own yearly fee")
    single, day_rate, night_rate, excl_night = (
        rate / 100.0 + charity for rate in printed
    )
    return VariableRates(
        current=single,
        peak=day_rate,
        offpeak=night_rate,
        exclusive_night=excl_night,
        yearly_fixed_fee=mono_fee,
        yearly_fixed_fee_exclusive_night=None if night_fee == mono_fee else night_fee,
        formula=" · ".join(
            f"{label} ({factor} Belpex {base:+}) c€/kWh ex-VAT"
            for label, (factor, base) in printed_formulas.items()
        ),
        formula_factor=mono[0],
        formula_base=mono[1],
        formula_factor_peak=peak[0],
        formula_base_peak=peak[1],
        formula_factor_offpeak=offpeak[0],
        formula_base_offpeak=offpeak[1],
        formula_factor_exclusive_night=night[0],
        formula_base_exclusive_night=night[1],
        month_indexed=True,
    )


def _extract_injection(text: str, mean: float) -> InjectionRates:
    """The feed-in formula on the delivery month's mean, VAT-exempt, with the
    rate printed at last month's mean, ``mean`` in EUR/kWh, as the
    fallback."""
    printed = _INJECTION_PRINTED_RE.search(text)
    if printed is None:
        raise ExtractorError("Aspiravi: printed feed-in rate not found")
    rate = to_float(printed.group(1))
    factor, base = _formula(_INJECTION_RE, text, "feed-in", (rate, 1.0, mean))
    return InjectionRates(
        current=rate / 100.0,
        factor=factor * 10.0,
        base=base / 100.0,
        formula=f"({factor} Belpex {base:+}) c€/kWh",
        month_indexed=True,
    )


def _extract_dsos(text: str) -> dict[str, DsoOverlay]:
    """The digital-meter half of the network table.

    A row reads "Fluvius (Imewo)" then the data management fee, the digital
    meter's distribution and exclusive-night rates and its capacity rate, and
    the classic meter's four columns, of which only the prosumer rate is
    used.

    An area whose row does not read is left out, as is one a 2024 card does
    not print, since those name the areas of that year. ``fetch`` refuses a
    live card short of an area and ``fetch_for_month`` the running month's
    (``require_every_area``), while a past month's card keeps its energy and
    the month cache bills the missing area on the nearest card of the same
    calendar year that prints it. A table nothing could be read from is a
    layout change and raises.
    """
    out: dict[str, DsoOverlay] = {}
    for label, key in FLUVIUS_CARD_LABELS.items():
        printed = label.replace("Fluvius ", "Fluvius (", 1) + ")"
        # The labels share all but the area, so "Fluvius (PBE)" on a 2024
        # card reads as "Fluvius (Kempen)" at the default 0,82 (0,83); no
        # two areas come closer than 0,85, a lost glyph stays above 0,96.
        row = numeric_row(text, printed, 8, threshold=0.9)
        if row is None:
            continue
        data, single, excl_night, capacity, _, _, prosumer, _ = (
            to_float(value) for value in row
        )
        out[key] = DsoOverlay(
            distribution_single=single / 100.0,
            distribution_exclusive_night=excl_night / 100.0,
            transport=0.0,
            data_management_per_year=data,
            capacity_eur_per_kw_year=capacity,
            prosumer_eur_per_kva_year=prosumer,
        )
    if not out:
        raise ExtractorError("Aspiravi: no network row read")
    return out


EXTRACTOR = SupplierExtractor(
    id=_SUPPLIER,
    label="Aspiravi Energy",
    sweep_cost_s=1.3,
    contracts=(
        Contract(
            id=_CONTRACT_ID,
            label="Eco Plus Flex",
            kind="variable",
            regions=frozenset({REGION_FLANDERS}),
            spot_indexed_injection=True,
            month_indexed_energy=True,
        ),
    ),
    fetch=fetch,
    probe=probe,
    fetch_for_month=fetch_for_month,
    settles_on_next_card=True,
)
