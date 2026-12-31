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

"""Energy Knights' cards from January 2027, the offtake's and the feed-in's.

The offtake card states one formula per row, then what it is made of:

    Dynamisch kwartier Belpex_15 × 1,03 + 2,2578 17,15
    Vaste energiecomponent + 0,7420
    Bijdrage groene stroom + 1,1554
    Bijdrage WKK + 0,3604

all in c€/kWh "incl. 6% btw", the index too: 17,15 is the formula at a reference
price of "14,461 c€/kWh incl. 6% btw", the feed-in card's 13,642 and VAT. So
1,03 multiplies the day-ahead price and its VAT, and 0,7420 is the 7 EUR/MWh
excluding VAT of the cards before. The two contributions, a block of their own
up to December 2026, are in the formula.

Essentia Online's index is "Belpex" for both legs, "het rekenkundig gemiddelde
van de Belgische day-ahead marktprijzen per kwartier gedurende de betrokken
maand", where the cards before weight it by a profile, BelpexRLP for the
offtake and BelpexSPP for the feed-in.

``energyknights.py`` reads the cards before, and the rest of these.
"""

from __future__ import annotations

import re

from ._energyknights_formulas import _ROW_LABELS
from ._energyknights_overlays import _H, _NUM
from ._parse import SIGN_CHARS, formula_gives, parse_sign, to_float
from ._rates import InjectionRates
from ._validity import parse_valid_until
from .base import ExtractorError

# The heading only these cards print.
_BREAKDOWN_RE = re.compile(r"Opbouw\s+van\s+de\s+energieprijs", re.IGNORECASE)

# "Belpex_15 × 1,03 + 2,2578 17,15": the index, the formula and its price.
_FORMULA = (
    rf"(Belpex[A-Za-z_0-9]*){_H}*×{_H}*{_NUM}{_H}*([{SIGN_CHARS}]){_H}*{_NUM}"
    rf"{_H}+{_NUM}(?!\S)"
)
_DYNAMIC_ROW = (("single", "dynamisch", r"Dynamisch\s+(?:kwartier|uur)"),)
_FEED_IN_RE = re.compile(rf"^{_H}*{_FORMULA}", re.MULTILINE)

# The regulator's yearly estimate the prices are worked out at, including VAT
# on the offtake card and with none on the feed-in card.
_REFERENCE = rf"(?<!\S){_NUM}\s+c€/kWh\s+"
_MONTH = r"\(\d{4}-\d{2}\)"
_OFFTAKE_REFERENCE_RE = re.compile(rf"{_REFERENCE}incl\.\s+(\d+)%\s+btw\s+{_MONTH}")
_FEED_IN_REFERENCE_RE = re.compile(rf"{_REFERENCE}{_MONTH}")
# What a price rounded to 0,01 c€/kWh may be off its formula at a reference
# rounded to 0,001, and a sum of components off a base rounded to 0,0001.
_PRICE_SLACK = 0.006
_SUM_SLACK = 0.0003

_COMPONENTS = (
    "Vaste energiecomponent",
    "Bijdrage groene stroom",
    "Bijdrage WKK",
)
_PREMIUM = "Groene stroom (100% Belgisch)"

_TITLE_RE = re.compile(r"Tariefkaart\s+(\d{4}-\d{2})")
_FEED_IN_TITLE_RE = re.compile(r"Tariefkaart\s+teruglevering\s+(\d{4}-\d{2})")
# "uitsluitend beschikbaar in combinatie met een afnamecontract voor Agilior
# Online of Agilior Online Green."
_SOLD_WITH_RE = re.compile(
    r"in\s+combinatie\s+met\s+een\s+afnamecontract\s+voor\s+([^.]{1,200})\."
)
_FEED_IN_FEE_RE = re.compile(
    rf"Afzonderlijke\s+vaste\s+vergoeding\s+voor\s+teruglevering\s+€\s*{_NUM}/jaar"
)


def is_sheet(text: str) -> bool:
    """Whether ``text`` is an offtake card of the layout read here."""
    return _BREAKDOWN_RE.search(text) is not None


def read_sheets(
    text: str,
    beside: str,
    contract: str,
    product: str,
    index: str,
    *,
    monthly: bool,
    premium: bool,
    vat: float,
    green_cost: float,
) -> tuple[dict[str, tuple[float, float, float]], InjectionRates]:
    """The rows of the offtake card ``text`` (``_rows``) and the credit off the
    feed-in card ``beside``, which has to be for the same days. ``contract``
    names both in an error."""
    card, feed_in = (
        None if title is None else (title[1], parse_valid_until(page))
        for title, page in (
            (_TITLE_RE.search(text), text),
            (_FEED_IN_TITLE_RE.search(beside), beside),
        )
    )
    if card is None or card[1] is None or card != feed_in:
        of_card, of_feed_in = (
            "no month" if days is None else f"{days[0]} until {days[1]}"
            for days in (card, feed_in)
        )
        raise ExtractorError(
            f"{contract}: the card is for {of_card}, its feed-in card for {of_feed_in}"
        )
    return (
        _rows(
            text,
            contract,
            index,
            monthly=monthly,
            premium=premium,
            vat=vat,
            green_cost=green_cost,
        ),
        _injection(beside, contract, product, index, monthly=monthly),
    )


def _formula(
    who: str, match: re.Match[str], index: str, reference: re.Match[str] | None
) -> tuple[float, float, float]:
    """(price, coefficient, base) of a formula row, in c€/kWh as printed, held
    to its index and to the price it gives at the printed reference."""
    if match.group(1).casefold() != index.casefold():
        raise ExtractorError(
            f"{who} is indexed on {match.group(1)!r}, expected {index!r}"
        )
    if reference is None:
        raise ExtractorError(f"{who}: the price it is worked out at is not printed")
    coefficient = to_float(match.group(2))
    base = parse_sign(match.group(3)) * to_float(match.group(4))
    price, at = to_float(match.group(5)), to_float(reference.group(1))
    if not formula_gives(price, coefficient, at, base, tolerance=0, floor=_PRICE_SLACK):
        raise ExtractorError(
            f"{who} gives {coefficient * at + base:.4f} at the printed {at}, the "
            f"card prints {price}"
        )
    return price, coefficient, base


def _component(text: str, label: str, columns: int) -> list[float] | None:
    """The figures of one row of the breakdown, one per column of prices."""
    row = re.search(
        rf"^{_H}*{re.escape(label)}((?:{_H}+[{SIGN_CHARS}]{_H}*{_NUM})+){_H}*$",
        text,
        re.MULTILINE,
    )
    if row is None:
        return None
    figures = [
        parse_sign(sign) * to_float(figure)
        for sign, figure in re.findall(rf"([{SIGN_CHARS}]){_H}*{_NUM}", row.group(1))
    ]
    return figures if len(figures) == columns else None


def _rows(
    text: str,
    contract: str,
    index: str,
    *,
    monthly: bool,
    premium: bool,
    vat: float,
    green_cost: float,
) -> dict[str, tuple[float, float, float]]:
    """Per register (price EUR/kWh, coefficient, offset EUR/MWh), as the rows
    of the cards before give them: the coefficient and the offset excluding
    VAT, and without ``green_cost``, the two contributions in EUR/kWh.

    The components have to add up to the base of every row, which is what says
    that the contributions are in it, and that nothing else is.
    """
    labels = _ROW_LABELS if monthly else _DYNAMIC_ROW
    reference = _OFFTAKE_REFERENCE_RE.search(text)
    if reference is not None and abs(1 + int(reference.group(2)) / 100 - vat) > 1e-9:
        raise ExtractorError(
            f"{contract}: the reference price bears "
            f"{reference.group(2)}% VAT, the card {vat - 1:.0%}"
        )
    names = (*_COMPONENTS, *((_PREMIUM,) if premium else ()))
    parts: dict[str, list[float]] = {}
    for name in names:
        figures = _component(text, name, len(labels))
        if figures is None:
            raise ExtractorError(f"{contract}: {name!r} row does not read")
        parts[name] = figures
    out: dict[str, tuple[float, float, float]] = {}
    for column, (slot, wording, anchor) in enumerate(labels):
        who = f"{contract}: the {wording} row"
        match = re.search(rf"{anchor}{_H}+{_FORMULA}", text, re.IGNORECASE)
        if match is None:
            raise ExtractorError(f"{who} was not found")
        price, coefficient, base = _formula(who, match, index, reference)
        total = sum(figures[column] for figures in parts.values())
        if abs(total - base) > _SUM_SLACK:
            raise ExtractorError(
                f"{who} adds {base}, its components add up to {total:.4f}"
            )
        green = parts["Bijdrage groene stroom"][column] + parts["Bijdrage WKK"][column]
        if abs(green - green_cost * 100) > _SUM_SLACK:
            raise ExtractorError(
                f"{who} holds {green:.4f} of green costs, the first {green_cost * 100}"
            )
        out[slot] = (price / 100, coefficient, (base - green) / vat * 10)
    return out


def _injection(
    text: str, contract: str, product: str, index: str, *, monthly: bool
) -> InjectionRates:
    """The feed-in leg off its own card, which bears no VAT.

    One card serves a product and its green twin, and names both as the
    contracts it is sold with. Its subscription is owed by a feed-in contract
    left alone, which none here is; one charged beside the offtake's is not
    modelled, so a card that prices it is refused.
    """
    who = f"{contract}: the feed-in card"
    sold = _SOLD_WITH_RE.search(text)
    names = [] if sold is None else re.split(r"\s+of\s+", " ".join(sold[1].split()))
    if product not in names:
        raise ExtractorError(f"{who} is sold with {names}, not with {product!r}")
    fee = _FEED_IN_FEE_RE.search(text)
    if fee is None or to_float(fee.group(1)) != 0:
        raise ExtractorError(f"{who} does not say that it bears no fee of its own")
    match = _FEED_IN_RE.search(text)
    if match is None:
        raise ExtractorError(f"{who} states no formula")
    price, coefficient, base = _formula(
        who, match, index, _FEED_IN_REFERENCE_RE.search(text)
    )
    return InjectionRates(
        # The regulator's estimate for the year, for a month whose mean is not
        # to be had. A dynamic credit has no use for one.
        current=price / 100 if monthly else None,
        factor=coefficient,
        base=base / 100,
        month_indexed=monthly,
        formula=f"{index} * {coefficient} {base:+} c€/kWh",
    )
