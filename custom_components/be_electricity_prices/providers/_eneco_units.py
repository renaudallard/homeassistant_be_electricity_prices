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

"""The priced rows of an Eneco card, and the units it states for its formulas.

``eneco.py`` reads the energy rows with these and ``_eneco_feed_in.py`` the
feed-in ones.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from ._eneco_overlays import _NUM, _WS
from ._parse import BRACKETED_UNIT, LINE_BREAK, SIGN_CHARS, stated_unit

# Eneco prefixed every priced row label with a ">" bullet until the
# June 2025 issue ("10,67 10,67 10,67 10,67 > Maandprijs"); the July
# 2025 redesign dropped it. Accept it optionally so the archive stays
# readable: with the bullet rejected, fetch_for_month discarded the 27
# Flex issues from April 2023 to June 2025 outright and left
# injection.current empty on 26 Fix and 23 Dynamic issues the CDN
# still serves.
_BULLET = rf"(?:>{_WS}*)?"
# A figure of a priced row, taken whole with the blanks after it, and where
# such a row starts: at the start of a number's digits, never inside a run of
# digits or after the separator of a grouped number. Tried from every digit of
# a long run or every group of a grouped number, and free to split a grouped
# number or a run of blanks between two figures, a row was read again from
# each place in it.
_ROW_START = r"(?<!\d)(?<!\d[\xa0\u2009\u202f])"
_FIGURE = rf"(?>{_NUM})\s++"

# Every formula's column heading states the unit it gives: "VERBRUIK(*)" or
# "VERBRUIK" over "(€cent/kWh)" for consumption, on one line as "VASTE
# VERGOEDING + VERBRUIK (€cent/kWh)" until June 2025, and "INJECTIE" over
# "(€cent/kWh)" on the feed-in page. Every issue from November 2023 to
# November 2026 spells it so. A formula is held to its own heading rather
# than to the nearest unit: until June 2025 the fixed fee's "(€/jaar)" sits
# between the consumption heading and the formulas. The heading starts at
# most 191 characters ahead of a Flex factor, 85 ahead of a Dynamic one and
# 312 ahead of a feed-in one, each reach allowing some 70 to 90 more, and
# neither pattern matches anything else on any card.
_UNIT = "€cent/kWh"
_ENERGY_UNIT_RE = re.compile(rf"VERBRUIK(?:\(\*\))?\s*{BRACKETED_UNIT}")
_INJECTION_UNIT_RE = re.compile(rf"INJECTIE\s*{BRACKETED_UNIT}")
# That heading stays true when only the index is restated: a feed-in
# formula on Belpex in c€/kWh, "0,76 X BELPEX -3", gives c€/kWh too and
# would be read at ten times the credit. The footnote naming the index
# states its unit with the figure, "Belpex-RLP-M (10/2026: €181,2137/MWh)",
# "Belpex-injectie (...)" for the feed-in, plain "Belpex (...)" on the Fix and
# Flex cards up to April 2024's, and "Belpex-H (€180,0312/MWh)" on Dynamic,
# spelled "€<figure>/MWh" on every issue. It follows the formula: the
# consumption one ends at most 3730 characters after a Flex factor and 3096
# after a Dynamic one, the feed-in one 1156 after a feed-in factor. Each reach
# allows about a fifth more and stops short of another formula's statement:
# Dynamic's feed-in Belpex-H starts 7334 or more after its consumption factor.
_INDEX_UNIT = "€/MWh"
_FIGURE_RE = re.compile(r"\d+(?:[.,]\d+)*")


def _footnote_re(name: str) -> re.Pattern[str]:
    """The footnote naming the index ``name``, with the bracket after it, the
    month it was known in left out, as its first group: "€181,2137/MWh",
    which reads "€/MWh" once its figure is taken out. The bracket is bounded,
    so a name with no closing bracket after it costs a few characters."""
    return re.compile(rf"{name}\s*\((?:\d{{2}}/\d{{4}}:\s*)?([^()\n]{{1,40}})\)")


class _Statements(NamedTuple):
    """Where a formula's card states the units it is read on."""

    heading: re.Pattern[str]
    heading_reach: int
    footnote: re.Pattern[str]
    footnote_reach: int


# "Belpex-AVG-M", the plain month mean, since January 2027.
_FLEX_UNITS = _Statements(
    _ENERGY_UNIT_RE, 260, _footnote_re("Belpex-(?:RLP|AVG)-M"), 4500
)
# Until March 2023 Flex was indexed per quarter: a "Kwartaalprijs" row, and a
# formula per register on the quarter's Belpex-RLP, footnoted "Belpex-RLP (3de
# kwartaal 2022: €375,9488/MWh)", sometimes over two lines. The cards of February
# 2022 to March 2023 read so. January 2022 wraps its connection fee's label,
# and the cards before are on Belpex-S21.
_QUARTER_FEE_RE = re.compile(
    r"\(€/jaar\)(?:\s++|(?!\(€/jaar\))\S)*?" + LINE_BREAK + _NUM + r"[^\S\n]*\n"
)
_QUARTER_ROW_RE = re.compile(rf"{_ROW_START}{_FIGURE * 4}{_BULLET}Kwartaalprijs")
_QUARTER_FORMULA_RE = re.compile(
    rf"\((0,\d+)\s*X\s*BELPEX-RLP\s*([{SIGN_CHARS}])\s*(\d+(?:,\d+)?)\)"
    r"\s*X\s*(\d+,\d+)"
)
_QUARTER_UNITS = _Statements(
    _ENERGY_UNIT_RE,
    260,
    re.compile(
        r"Belpex-RLP\s*\((?:\d(?:ste|de)\s+kwartaal\s+\d{4}:\s*)?([^()\n]{1,40})\)"
    ),
    4500,
)
_DYNAMIC_UNITS = _Statements(_ENERGY_UNIT_RE, 260, _footnote_re("Belpex-H"), 4500)
_INJECTION_UNITS = _Statements(
    _INJECTION_UNIT_RE, 400, _footnote_re(r"Belpex(?:-injectie|-AVG-M|-H)?"), 1400
)


def _unit_mismatch(
    text: str, figure: tuple[int, int], statements: _Statements
) -> str | None:
    """None where the card states the formula whose factor sits at
    ``figure`` in €cent/kWh and its index in €/MWh, the units every issue
    has printed, else what it states instead, no unit included."""
    unit = stated_unit(
        text, statements.heading, figure, before=statements.heading_reach
    )
    if unit != _UNIT:
        return f"formula stated in {unit or 'no unit'}, expected {_UNIT}"
    index = stated_unit(
        text, statements.footnote, figure, after=statements.footnote_reach
    )
    if index is None or _FIGURE_RE.sub("", index, count=1) != _INDEX_UNIT:
        return f"index stated in {index or 'no unit'}, expected {_INDEX_UNIT}"
    return None
