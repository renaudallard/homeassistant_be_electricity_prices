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

"""energie.be's price row on the November 2026 template, split out of
``energiebe.py`` to keep it under the package's module size limit.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from ._parse import SIGN_CHARS, parse_sign, to_float
from .base import ExtractorError

# From November 2026 the card prints its prices in one row under their
# column heads. The row is read off the plain reading, where each value comes
# with its unit and the values follow the heading line's order, and the
# feed-in follows under a heading of its own:
#
#   Energieprijs Vaste vergoeding GSC WKK         GSC WKKEnergieprijs Vaste vergoeding
#   19,83 / c€/kWh / 15 / €/jaar / 1,17 /         1,17 / c€/kWh / 0,39 /
#   c€/kWh / 0,39 / c€/kWh                        c€/kWh20,83 c€/kWh 35 €/jaar
#   Terugleveringsvergoeding / 8,49 / c€/kWh      Terugleveringsvergoeding / 4,41 / c€/kWh
#
# (dynamic and variable cards, then the fixed one, slashes for line breaks).
# The layout reading lines the values up under the heads, and from December
# 2026 puts one of them on the line under the others: read by position there,
# the dynamic card's feed-in figure was taken for the WKK levy. Each value is
# paired with its head here, by order, and held to its unit; the standing
# charge's is held to "/jaar" alone, so a render dropping its € leaves the
# card read. The feed-in value is signed, as energiebe.py's Zonnestroom one,
# and the blanks before its sign are taken whole: split between the runs
# either side of a sign the card does not print, a long run of them with no
# figure after it took time in its square.
_ROW_VALUE = r"\d+(?:[.,]\d+)?"
_ROW_HEAD = r"Energieprijs|Vaste[ \t]+vergoeding|GSC|WKK"
_ROW_PAIR = rf"({_ROW_VALUE})[ \t\n]*(c€/kWh|[^\s\d/]*/jaar)"
_PLAIN_ROW_RE = re.compile(
    rf"^((?:[ \t]*(?:{_ROW_HEAD})){{4}})[ \t]*\n"
    rf"((?:[ \t\n]*(?>{_ROW_VALUE})[ \t\n]*(?:c€/kWh|[^\s\d/]*/jaar)){{4}})[ \t]*\n"
    rf"[ \t]*Terugleveringsvergoeding[ \t]*\n[ \t]*+([{SIGN_CHARS}]?)[ \t]*"
    rf"({_ROW_VALUE})[ \t]*\n[ \t]*(\S*)",
    re.MULTILINE,
)
_ROW_HEAD_RE = re.compile(_ROW_HEAD)
_ROW_PAIR_RE = re.compile(_ROW_PAIR)
# Each head's unit, the standing charge's matched on its end.
_ROW_UNITS = {
    "Energieprijs": "c€/kWh",
    "Vaste vergoeding": "/jaar",
    "GSC": "c€/kWh",
    "WKK": "c€/kWh",
}


class PriceRow(NamedTuple):
    """The November 2026 template's price row, as printed: c€/kWh, and EUR a
    year for the standing charge."""

    energy: float
    fee: float
    feed_in: float
    gsc: float
    wkk: float


def price_row(plain: str) -> PriceRow:
    """The price row off ``plain``, the card's plain reading, each value
    paired with its head; refused where a head, a value or a unit is not the
    card's."""
    row = _PLAIN_ROW_RE.search(plain)
    if row is None:
        raise ExtractorError("energie.be: price row not found on the plain reading")
    heads = [" ".join(head.split()) for head in _ROW_HEAD_RE.findall(row.group(1))]
    pairs = _ROW_PAIR_RE.findall(row.group(2))
    if sorted(heads) != sorted(_ROW_UNITS) or len(pairs) != len(heads):
        raise ExtractorError(f"energie.be: price row heads {heads!r} not the card's")
    values: dict[str, float] = {}
    for head, (value, unit) in zip(heads, pairs, strict=True):
        if not unit.endswith(_ROW_UNITS[head]):
            raise ExtractorError(
                f"energie.be: the price row is in {unit!r} for {head}, "
                f"expected {_ROW_UNITS[head]!r}"
            )
        values[head] = to_float(value)
    if row.group(5) != "c€/kWh":
        raise ExtractorError(
            f"energie.be: the price row is in {row.group(5)!r} for the feed-in, "
            "expected 'c€/kWh'"
        )
    return PriceRow(
        energy=values["Energieprijs"],
        fee=values["Vaste vergoeding"],
        feed_in=parse_sign(row.group(3)) * to_float(row.group(4)),
        gsc=values["GSC"],
        wkk=values["WKK"],
    )
