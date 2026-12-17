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

"""energie.be's price row on the November 2026 template and on the cards
put up from 16 December 2026, split out of ``energiebe.py`` to keep it under
the package's module size limit.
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


# The cards put up on 16 December 2026 print the row without its feed-in,
# which has a page of its own after the network and the levies, under
# "Terugleververgoeding":
#
#   Energieprijs Vaste vergoeding GSC WKK
#   20,87 / c€/kWh / 35 / €/jaar / 1,17 / c€/kWh / 0,39 / c€/kWh
#   ...
#   Terugleververgoeding / 4,41 / c€/kWh
#
# The fixed card prints the levies above the price and the standing charge,
# which the layout reading gives as two lines with no column to them, while
# the plain one gives "WKKEnergieprijs" there and "Vaste vergoeding GSC"
# sixteen lines on. So that row is read off the words' positions: each value
# and its unit are the first two words under their head, within _COLUMN_X of
# its left edge (the heads stand 103 points or more apart, a value at most 9
# off its head's edge) and within _ROW_DEPTH of it.
_FEED_IN_RE = re.compile(
    rf"^[ \t]*Terugleve(?:r|rings)vergoeding[ \t]*\n[ \t]*+([{SIGN_CHARS}]?)[ \t]*"
    rf"({_ROW_VALUE})[ \t]*\n[ \t]*(\S*)",
    re.MULTILINE,
)
_WORD_HEADS = (("Energieprijs",), ("Vaste", "vergoeding"), ("GSC",), ("WKK",))
_COLUMN_X = 20.0
_ROW_DEPTH = 60.0
_ROW_VALUE_RE = re.compile(rf"{_ROW_VALUE}")


class _Word(NamedTuple):
    top: float
    x0: float
    text: str


def _words_of(words: str) -> list[_Word]:
    """The words of ``words``, the word-position reading of the first page,
    split as it was joined: a word holding a character ``splitlines`` breaks
    on, a form feed or U+2028, stays whole."""
    out: list[_Word] = []
    for line in words.split("\n"):
        try:
            top, x0, text = line.split("\t", 2)
            out.append(_Word(float(top), float(x0), text))
        except ValueError as err:
            raise ExtractorError(f"energie.be: a word read as {line!r}") from err
    return out


def _head(words: list[_Word], names: tuple[str, ...]) -> _Word:
    """The first word starting ``names`` with the rest of them after it."""
    for i, word in enumerate(words):
        if word.text != names[0]:
            continue
        rest = tuple(w.text for w in words[i + 1 : i + len(names)])
        if rest == names[1:]:
            return word
    raise ExtractorError(f"energie.be: price row head {' '.join(names)!r} not found")


def price_row_by_position(words: str, plain: str) -> PriceRow:
    """The price row of a card put up from 16 December 2026: the four
    prices off ``words``, the card's word-position reading, by their heads'
    columns, and the feed-in off ``plain``, its plain reading; refused
    where a head, a value or a unit is not the card's."""
    page = _words_of(words)
    heads = {" ".join(names): _head(page, names) for names in _WORD_HEADS}
    tops = [head.top for head in heads.values()]
    if max(tops) - min(tops) > 3.0:
        raise ExtractorError("energie.be: the price row's heads are not on one line")
    values: dict[str, float] = {}
    for name, head in heads.items():
        below = sorted(
            (
                w
                for w in page
                if abs(w.x0 - head.x0) <= _COLUMN_X
                and head.top < w.top <= head.top + _ROW_DEPTH
            ),
            key=lambda w: w.top,
        )
        if len(below) < 2 or not _ROW_VALUE_RE.fullmatch(below[0].text):
            raise ExtractorError(f"energie.be: no price under {name!r}")
        unit = below[1].text
        if not unit.endswith(_ROW_UNITS[name]):
            raise ExtractorError(
                f"energie.be: the price row is in {unit!r} for {name}, "
                f"expected {_ROW_UNITS[name]!r}"
            )
        values[name] = to_float(below[0].text)
    feed_in = _FEED_IN_RE.search(plain)
    if feed_in is None:
        raise ExtractorError("energie.be: the feed-in price not found")
    if feed_in.group(3) != "c€/kWh":
        raise ExtractorError(
            f"energie.be: the feed-in price is in {feed_in.group(3)!r}, "
            "expected 'c€/kWh'"
        )
    return PriceRow(
        energy=values["Energieprijs"],
        fee=values["Vaste vergoeding"],
        feed_in=parse_sign(feed_in.group(1)) * to_float(feed_in.group(2)),
        gsc=values["GSC"],
        wkk=values["WKK"],
    )
