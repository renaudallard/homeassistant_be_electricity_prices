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

"""EBEM's household cards from January 2027, one per product and feed-in.

"Sinds 1/01/2027 zijn tariefkaarten voor afname en injectie verplicht
gescheiden": Groen Variabel, Groen B@sic+ and Groen Dyn@mic each have a card
of their own, and the feed-in one for the first two and one for the third.
Every row is a formula on an index in c€/kWh, then its price at last month's
plain mean of that index and at the regulator's estimate for the year, both
excluding and including VAT:

    Enkelvoudige teller 1,100 * Index + 3,720 23,8949 25,3286 18,7263 19,8499
    De rekenkundig gemiddelde waarde van de index voor de voorbije maand was
    18,3408 c€/kWh. De voorspelling van de VNR voor de komende 12 maanden
    bedraagt 13,642103 c€/kWh.

"De prijsformule is sinds 1/01/2027 inclusief de kost van de GSC en
WKK-verplichting, resp. 1,10c€/kWh en 0,42c€/kWh excl. BTW": the rates here are
without them, and ``ebem.py`` bills them beside, so 3,720 reads as December's
2,2 and 1,52.

``_ebem_cards.py`` reads the cards before, whose formulas take the index in
EUR/MWh.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import NamedTuple

from ._ebem_cards import _RLP_BLEND
from ._parse import (
    SIGN_CHARS,
    excise_tier_bands,
    formula_gives,
    parse_sign,
    to_float,
)
from ._pdf import vat_multiplier
from ._rates import DynamicRates, EnergyRates, InjectionRates, VariableRates
from .base import ExtractorError

# "Tariefkaart EBEM Groen Variabel 27_01 particulieren", where the cards before
# shout "TARIEFKAART". A card for a business names another customer, and bears
# 21% VAT.
_TITLE_RE = re.compile(r"Tariefkaart EBEM ([^\n]{1,40}?) \d{2}_\d{2} ([^\n]{1,60})")
_CUSTOMER = "particulieren"
_PRODUCTS = {
    "ebem_variable": "Groen Variabel",
    "ebem_basic_plus": "Groen B@sic+",
    "ebem_dynamic": "Groen Dyn@mic",
}
_FEED_INS = {
    "ebem_variable": "Injectie",
    "ebem_basic_plus": "Injectie",
    "ebem_dynamic": "Injectie Dyn@mic",
}

_FIGURE = r"(\d+(?:[.,]\d+)?)"
_LAST_MONTH_RE = re.compile(
    rf"index voor de voorbije maand was\s+{_FIGURE}\s+c€/kWh", re.IGNORECASE
)
_YEAR_AHEAD_RE = re.compile(
    r"voorspelling van de VNR voor de komende 12 maanden bedraagt\s+"
    rf"{_FIGURE}\s+c€/kWh",
    re.IGNORECASE,
)
# A price a row prints, or the "n.v.t." of one that does not apply.
_PRICE_RE = re.compile(rf"(?<!\S)(?:n\.v\.t\.|([{SIGN_CHARS}]?)\s?{_FIGURE})(?!\S)")
# How far off the index a price may have been worked out, in c€/kWh: the
# ``_INDEX_SLACK`` of the cards before, 0,25 EUR/MWh.
_INDEX_SLACK = 0.025

_GREEN_RE = re.compile(
    r"prijsformule is sinds 1/01/2027 inclusief de kost van de GSC en"
    rf"\s+WKK-verplichting, resp\. {_FIGURE}\s?c€/kWh en {_FIGURE}\s?c€/kWh"
    r" excl\. BTW",
    re.IGNORECASE,
)
_VAT_RE = re.compile(r"incl\. (\d+)% BTW", re.IGNORECASE)
# The subscription and the one of a night circuit, each excluding and including
# VAT under one heading. The dynamic card prints a third pair, for sharing
# energy, which a household pays only when it does.
_FEES_RE = re.compile(
    r"VASTE VERGOEDING \(€/jaar\)\s+VASTE VERGOEDING Ex\. NACHT \(€/jaar\)[^\n]*"
    r"\n(?:excl\. BTW\s+incl\. \d+% BTW\s+){2,3}"
    rf"{_FIGURE}\s+{_FIGURE}\s+{_FIGURE}\s+{_FIGURE}(?!\S)"
)
# The feed-in card's own subscription, owed by who buys nothing from EBEM.
_FEED_IN_FEE_RE = re.compile(
    r"Wanneer niet in combinatie met een afnamecontract voor hetzelfde"
    r"\s+aansluitpunt\s+wordt\s+volgende\s+vaste\s+vergoeding\s+aangerekend",
    re.IGNORECASE,
)
_EXCISE_RE = re.compile(rf"(?<!\S)0 [–-] [\d.]+ kWh {_FIGURE} c€/kWh")
_CONTRIBUTION_RE = re.compile(
    rf"ENERGIEBIJDRAGE\s+klanttype tarief \(0% BTW\) {_FIGURE} c€/kWh"
)


def is_sheet(text: str) -> bool:
    """Whether ``text`` is a card of the layout read here."""
    return _TITLE_RE.search(text) is not None


def _require_title(text: str, product: str) -> None:
    """Refuse a card of another product or for another customer: B@sic+, the
    dynamic card and both feed-in cards name their one row alike."""
    title = _TITLE_RE.search(text)
    if title is None or title.groups() != (product, _CUSTOMER):
        found = None if title is None else " ".join(title.groups())
        raise ExtractorError(f"EBEM {product}: the card is titled {found!r}")


class _Row(NamedTuple):
    """A row's formula and two of the prices beside it, in c€/kWh: last
    month's including VAT, where one is printed, and the year's excluding it."""

    factor: float
    base: float
    last_month: float | None
    year_ahead: float


def _row(text: str, product: str, label: str) -> _Row:
    """The row ``label`` (a pattern), held to the prices beside its formula.

    Each has to be the formula at the index the card names for it, so a
    formula or an index restated in another unit is refused."""
    match = re.search(
        rf"{label}\s+{_FIGURE} \* Index ([{SIGN_CHARS}]) {_FIGURE}([^\n]*)", text
    )
    if match is None:
        raise ExtractorError(f"EBEM {product}: no formula row for {label!r}")
    factor = to_float(match.group(1))
    base = parse_sign(match.group(2)) * to_float(match.group(3))
    prices = [
        parse_sign(sign or "+") * to_float(price) if price else None
        for sign, price in _PRICE_RE.findall(match.group(4))
    ]
    if len(prices) != 4 or _PRICE_RE.sub("", match.group(4)).strip():
        raise ExtractorError(f"EBEM {product}: the prices beside {label!r} do not read")
    year_ahead = prices[2]
    if year_ahead is None:
        raise ExtractorError(f"EBEM {product}: no estimate for the year on {label!r}")
    for price, index_re in ((prices[0], _LAST_MONTH_RE), (year_ahead, _YEAR_AHEAD_RE)):
        if price is None:
            continue
        index = index_re.search(text)
        if index is None:
            raise ExtractorError(
                f"EBEM {product}: the index its prices are worked out at is not printed"
            )
        at = to_float(index.group(1))
        if not formula_gives(
            price, factor, at, base, tolerance=0.0, floor=factor * _INDEX_SLACK
        ):
            raise ExtractorError(
                f"EBEM {product}: {label!r} gives {factor * at + base:.4f} at the "
                f"printed index {at}, the card prints {price}"
            )
    return _Row(factor, base, prices[1], year_ahead)


def _green_excluding_vat(text: str) -> float:
    match = _GREEN_RE.search(text)
    if match is None:
        raise ExtractorError(
            "EBEM: the green certificate and WKK costs the formula includes"
            " are not printed"
        )
    return to_float(match.group(1)) + to_float(match.group(2))


def sheet_green_cost(text: str) -> float:
    """The green certificate and WKK costs the card's prices include, in
    EUR/kWh, VAT included."""
    return _green_excluding_vat(text) * vat_multiplier(text, _VAT_RE) / 100.0


def _fees(text: str) -> tuple[float, float]:
    """The subscription and a night circuit's, a year and VAT included."""
    match = _FEES_RE.search(text)
    if match is None:
        raise ExtractorError("EBEM: the 'VASTE VERGOEDING' figures do not read")
    return to_float(match.group(2)), to_float(match.group(4))


def sheet_energy(text: str, contract_id: str) -> EnergyRates:
    """The energy leg, VAT included and without the green costs its formulas
    hold (``sheet_green_cost``)."""
    product = _PRODUCTS[contract_id]
    _require_title(text, product)
    vat = vat_multiplier(text, _VAT_RE)
    green = _green_excluding_vat(text)
    fee, night_fee = _fees(text)

    # The index is in c€/kWh as the price is, so the factor stands as printed.
    def formula(row: _Row) -> tuple[float, float]:
        return row.factor * vat, (row.base - green) * vat / 100.0

    every_hour = r"Alle tellers [–-] alle uren"
    if contract_id == "ebem_dynamic":
        factor, base = formula(_row(text, product, every_hour))
        # "Bij afrekening worden gemeten volumes per kwartier toegepast".
        return DynamicRates(
            factor=factor, base=base, yearly_fixed_fee=fee, quarter_hourly=True
        )

    def printed(row: _Row) -> float:
        if row.last_month is None:
            raise ExtractorError(f"EBEM {product}: a row has no price for last month")
        return (row.last_month - green * vat) / 100.0

    labels = (
        (every_hour,)
        if contract_id == "ebem_basic_plus"
        else (
            "Enkelvoudige teller",
            r"Dubbele teller [–-] piek",
            r"Dubbele teller [–-] dal",
            "Exclusief nacht",
        )
    )
    rows = [_row(text, product, label) for label in labels]
    mono, *others = rows
    factor, base = formula(mono)
    rates = VariableRates(
        # Last month's price: the delivery month's index is not known yet, and
        # the engine works its RLP0-weighted mean out instead where it can.
        current=printed(mono),
        yearly_fixed_fee=fee,
        yearly_fixed_fee_exclusive_night=night_fee,
        formula=" · ".join(f"{r.factor} * Index {r.base:+}" for r in rows)
        + " c€/kWh ex-VAT",
        formula_factor=factor,
        formula_base=base,
        month_indexed=True,
        rlp_indexed=True,
        rlp_blend=_RLP_BLEND,
    )
    if not others:
        return rates
    peak, offpeak, night = others
    peak_pair, offpeak_pair, night_pair = (
        formula(peak),
        formula(offpeak),
        formula(night),
    )
    return replace(
        rates,
        peak=printed(peak),
        offpeak=printed(offpeak),
        exclusive_night=printed(night),
        formula_factor_peak=peak_pair[0],
        formula_base_peak=peak_pair[1],
        formula_factor_offpeak=offpeak_pair[0],
        formula_base_offpeak=offpeak_pair[1],
        formula_factor_exclusive_night=night_pair[0],
        formula_base_exclusive_night=night_pair[1],
    )


def sheet_injection(text: str, contract_id: str) -> InjectionRates:
    """The feed-in leg off its own card, free of VAT.

    Its subscription is for who has no contract for consumption with EBEM on
    the same connection, which every contract here is, so it is not billed, and
    a card that does not say so is refused.
    """
    product = _FEED_INS[contract_id]
    _require_title(text, product)
    if _FEED_IN_FEE_RE.search(text) is None:
        raise ExtractorError(
            f"EBEM {product}: the card does not say who owes its fixed fee"
        )
    row = _row(text, product, r"Alle tellers [–-] alle uren")
    monthly = contract_id != "ebem_dynamic"
    return InjectionRates(
        # Stands in while the month's SPP0-weighted mean is not to be had.
        # Last month's price is worked out on the plain mean of the index, as
        # the consumption's is, which says little of the hours a roof feeds in:
        # the year's estimate takes the regulator's index for the feed-in.
        current=row.year_ahead / 100.0 if monthly else None,
        factor=row.factor,
        base=row.base / 100.0,
        spp_indexed=monthly,
        formula=f"{row.factor} * Index {row.base:+} c€/kWh ex-VAT",
    )


def sheet_federal_taxes(
    text: str,
) -> tuple[float, tuple[tuple[float, float], ...] | None, float]:
    """(excise, its bands where it falls by volume, energy contribution), in
    EUR/kWh."""
    excise = _EXCISE_RE.search(text)
    contribution = _CONTRIBUTION_RE.search(text)
    if excise is None:
        raise ExtractorError("EBEM: federal excise row not found")
    if contribution is None:
        raise ExtractorError("EBEM: federal energy contribution row not found")
    rate = to_float(excise.group(1)) / 100.0
    return (
        rate,
        excise_tier_bands(text, rate, start=excise.start(), within=excise.end()),
        to_float(contribution.group(1)) / 100.0,
    )
