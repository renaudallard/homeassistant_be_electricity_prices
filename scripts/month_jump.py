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

"""Find the figures a card moved far from its own card of the month before.

A misread seldom lands near the figure it stands for: a value taken from
the next row or the wrong line is off by a factor. energie.be's December
2026 Dynamisch card read 7,78 for its WKK levy where it prints 0,39 (#188),
and Mega's May 2025 cards read 90,75, the next row's energy-sharing
forfait, for a PV forfait of 7. Both parsed and passed every bound. The card
archive keeps each contract's card per month, so each figure is held to the
same contract's figure the month before, and one that moved by more than a
factor is shown to a person, who decides whether the supplier changed it.

Only the comparison lives here. Which rows are compared, and what is allowed,
is the live check's business (``_check_month_jumps``).
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

# A figure that moved by more than this factor, either way, is a jump.
FACTOR = 3.0

# And it has to move by at least this much, in its own unit. Formula bases a
# few tenths of a cent wide halve and double when a supplier reprices:
# OCTA+'s went 0,0012 to 0,0045 EUR/kWh in August 2026.
MIN_CHANGE = 0.01

# Figures that follow an index or a campaign month by month, so moving far is
# their nature: the printed feed-in estimates, the index a month settled at
# and the welcome credits. And the two federal levies, which the law sets and
# the federal checks hold to the law and to every other card each month.
_MOVES_EVERY_MONTH = re.compile(
    r"^injection\.(?:current|peak|offpeak|transition|eco|medium|pic|impact_\w+)$"
    r"|(?:^|\.)index_realised$"
    r"|^welcome_credit"
    r"|^taxes\.(?:federal_excise|energy_contribution)$"
)


# The green cost, which reads zero once a card carries it in its energy price
# (``TaxOverlay.renewables_in_energy``).
_GREEN_COST = re.compile(r"^taxes\.\w+_renewables$")


@dataclass(frozen=True)
class Jump:
    """One figure of a card, as the month before's card and this one hold it."""

    field: str
    before: float
    after: float


def figures(row: Mapping[str, Any], prefix: str = "") -> Iterator[tuple[str, float]]:
    """Every number of an archive row, by its dotted path.

    Keys starting with ``_`` are the archive's own bookkeeping, and a flag is
    no figure, though Python counts a bool as an int.
    """
    for key, value in row.items():
        if key.startswith("_"):
            continue
        path = f"{prefix}{key}"
        if isinstance(value, Mapping):
            yield from figures(value, f"{path}.")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            yield path, float(value)


def _green_cost_in_price(row: Mapping[str, Any]) -> bool:
    taxes = row.get("taxes")
    return isinstance(taxes, Mapping) and bool(taxes.get("renewables_in_energy"))


def jumps(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[Jump]:
    """The figures of ``after`` that moved far from ``before``.

    A figure is compared only where both cards hold it. It jumped when it
    changed by at least ``MIN_CHANGE`` and went to or from zero, changed
    sign, or moved by more than ``FACTOR``. The green cost is not compared
    where either card has it in the energy price: every card did that from
    January 2027, and the cost went to zero with it.
    """
    held = dict(figures(before))
    in_price = _green_cost_in_price(before) or _green_cost_in_price(after)
    out: list[Jump] = []
    for field, now in figures(after):
        was = held.get(field)
        if was is None or _MOVES_EVERY_MONTH.search(field):
            continue
        if in_price and _GREEN_COST.search(field):
            continue
        if abs(now - was) < MIN_CHANGE:
            continue
        # A figure going to or from zero moved more than any factor.
        low, high = sorted((abs(was), abs(now)))
        if (was > 0) != (now > 0) or high > FACTOR * low:
            out.append(Jump(field, was, now))
    return out
