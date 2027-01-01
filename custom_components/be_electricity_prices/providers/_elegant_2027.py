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

"""Elegant's cards of January 2027 on: Budget Flex and Budget Fix.

Each file holds two cards, "Tariefkaart Afname Elektriciteit" and "Tariefkaart
Injectie Elektriciteit", the second for the feed-in product tied to the first
("Budget Flex Injectie"). The consumption prices include the green power and
WKK costs, "Energieprijs (c€/kWh, incl. groene stroom en WKK)", and no row
prints them apart.

Both cards name EPEXDAMREK, the plain mean, except the copy of Budget Flex the
tariff archive serves for 1 January 2027, whose feed-in is on EPEXDAMSPP, the
solar-weighted one: the file at the stable address was reissued that afternoon
on EPEXDAMREK. So the feed-in index is read off the formula.

The network table, the levies and the fixed fee print as before and stay with
``elegant.py``.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from datetime import date

from ._parse import SIGN_CHARS, parse_sign, to_float
from ._pdf import NL_MONTHS, NUM_NO_THOUSANDS
from ._rates import InjectionRates
from .base import ExtractorError

_NUM = NUM_NO_THOUSANDS
# Horizontal whitespace only, so a row never binds to the next row's figures.
_H = r"[^\S\n]"
_FEED_IN_CARD = "Tariefkaart Injectie Elektriciteit"

# The heading states the unit and what the prices include, and the row under
# the registers' names gives one price for each: "Maandprijs" on the variable
# card, "Vaste prijs" on the fixed one.
_RATES_RE = re.compile(
    r"Energieprijs\s+\(c€/kWh,\s+incl\.\s+groene\s+stroom\s+en\s+WKK\)\s+"
    r"24u\s+Piek\s+Dal\s+Excl\.\s+nacht\s+(?:Maandprijs|Vaste\s+prijs)"
    + rf"{_H}+{_NUM}"
    * 4
)
_FORMULA_UNIT_RE = re.compile(r"Afnameformules(?:\(\d\))?\s+c€/kWh\s")
_FEED_IN_RATES_RE = re.compile(
    r"Injectie\s+24u\s+Piek\s+Dal\s+Maandprijs\s+\(c€/kWh\)"
    + rf"{_H}+([{SIGN_CHARS}]?){_NUM}" * 3
)
_FEED_IN_FORMULA_RES = tuple(
    re.compile(
        rf"^{label}{_H}+\({_NUM}{_H}*[x×*]{_H}*(EPEXDAMREK|EPEXDAMSPP){_H}*"
        rf"([{SIGN_CHARS}]){_H}*{_NUM}\){_H}*c€/kWh",
        re.MULTILINE,
    )
    for label in ("24u", "Piek", "Dal")
)
# "namelijk de waarde van december 2026. Deze bedroeg 18,341 c€/kWh.", or on the
# archive's copy "namelijk december 2026: 20,190 c€/kWh.": the index of the
# printed prices, which each card states for its own.
_INDEX_RE = re.compile(
    rf"namelijk\s+(?:de\s+waarde\s+van\s+)?({'|'.join(NL_MONTHS)})\s+(20\d\d)"
    rf"(?:\.\s+Deze\s+bedroeg|:)\s+{_NUM}\s+c€/kWh\."
)


def split_cards(text: str) -> tuple[str, str] | None:
    """The consumption card and the feed-in card of one file, or ``None`` for
    a card holding both on one sheet, as they did up to December 2026."""
    start = text.find(_FEED_IN_CARD)
    return None if start < 0 else (text[:start], text[start:])


def budget_rates(card: str) -> list[float]:
    """The single, peak, off-peak and exclusive night rates the consumption
    card prints, in EUR/kWh, its green cost included."""
    row = _RATES_RE.search(card)
    if row is None:
        raise ExtractorError("Elegant: printed consumption rates not found")
    return [to_float(value) / 100.0 for value in row.groups()]


def require_formula_unit(card: str) -> None:
    """Refuse a consumption card whose formulas, or the index they multiply,
    are not stated in c€/kWh."""
    if _FORMULA_UNIT_RE.search(card) is None:
        raise ExtractorError("Elegant: consumption formulas not stated in c€/kWh")
    _require_index(card, "consumption")


def _named_index(card: str) -> tuple[date, float] | None:
    """The month a card's prices were computed on and the index it names for
    it, in EUR/kWh."""
    found = _INDEX_RE.search(card)
    if found is None:
        return None
    month = date(int(found[2]), NL_MONTHS.index(found[1]) + 1, 1)
    return month, to_float(found[3]) / 100.0


def _require_index(card: str, what: str) -> None:
    if _named_index(card) is None:
        raise ExtractorError(f"Elegant: {what} index not stated in c€/kWh")


def named_indices(
    consumption: str, feed_in: str
) -> tuple[date, float | None, float] | None:
    """The month both cards' prices were computed on and the index each names
    for it, in EUR/kWh. Budget Fix names none for its consumption; two cards
    naming different months name none together."""
    paid = _named_index(consumption)
    credited = _named_index(feed_in)
    if credited is None or (paid is not None and paid[0] != credited[0]):
        return None
    return credited[0], None if paid is None else paid[1], credited[1]


def one_credit(figures: Sequence[str], formulas: Collection[object]) -> float:
    """The feed-in rate a card prints once per register, in EUR/kWh, from
    each one's sign and figure.

    A field holds one credit for every register, so a card that gives a
    register a rate or one of the ``formulas`` of its own is refused rather
    than credited at the single meter's.
    """
    rates = {
        parse_sign(sign) * to_float(value)
        for sign, value in zip(figures[::2], figures[1::2], strict=True)
    }
    if len(set(formulas)) != 1 or len(rates) != 1:
        raise ExtractorError("Elegant: the feed-in credit differs per register")
    return rates.pop() / 100.0


def budget_feed_in(card: str) -> InjectionRates:
    """The feed-in leg: one formula on the delivery month's index, VAT-exempt,
    with the rate printed at last month's as the fallback."""
    found = [pattern.search(card) for pattern in _FEED_IN_FORMULA_RES]
    formulas = [match.groups() for match in found if match is not None]
    if len(formulas) != len(found):
        raise ExtractorError("Elegant: feed-in formula not found")
    _require_index(card, "feed-in")
    printed = _FEED_IN_RATES_RE.search(card)
    if printed is None:
        raise ExtractorError("Elegant: printed feed-in rate not found")
    current = one_credit(printed.groups(), formulas)
    factor_s, index, sign, base_s = formulas[0]
    factor, base = to_float(factor_s), parse_sign(sign) * to_float(base_s)
    solar = index == "EPEXDAMSPP"
    return InjectionRates(
        current=current,
        factor=factor,
        base=base / 100.0,
        formula=f"{factor} x {index} {base:+} c€/kWh",
        spp_indexed=solar,
        month_indexed=not solar,
    )
