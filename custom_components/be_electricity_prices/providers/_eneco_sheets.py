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

"""Eneco's cards from January 2027: one per region, and one for its feed-in.

    BC_032_112701_NL_ENECO_POWER_FLEX   consumption in Flanders
    BC_032_112701i_NL_ENECO_POWER_FLEX  feed-in in Flanders
    BC_032_212701_NL_ENECO_POWER_FLEX   consumption in Wallonia
    BC_032_212701i_NL_ENECO_POWER_FLEX  feed-in in Wallonia

The first digit of the issue is the region, 0 on the cards before, which serve
both regions and carry their own feed-in page.

The prices include the region's green energy cost, which no sentence of the
card says. Every product of January 2027 costs 1,15 c/kWh more in Wallonia,
1,085 before VAT in its formula: the 2,66 the Walloon card prints less the 1,51
of December's Flemish customers, which the Flemish card no longer prints.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date

from ..const import REGION_FLANDERS, REGION_WALLONIA
from ._eneco_feed_in import _extract_injection
from ._eneco_overlays import _FLUVIUS_LABELS, _WALLONIA_LABELS
from ._pdf import OUT_OF_STEP
from ._rates import InjectionRates
from .base import ExtractorError

SHEETS_FROM = date(2027, 1, 1)
# The digit each region's issues start with.
REGION_DIGITS = {REGION_FLANDERS: "1", REGION_WALLONIA: "2"}
_REGION_NAMES = {REGION_FLANDERS: "Vlaanderen", REGION_WALLONIA: "Wallonië"}

# "Tariefkaart versie 112701 voor Vlaanderen. / Geldig van 1 januari 2027",
# with an I after the issue on a feed-in card. Dynamic's cards before October
# 2026 name Flanders alone as well, on an issue starting with 0.
_ISSUE_RE = re.compile(r"Tariefkaart\s+versie\s+([12]\d{5})(I?)\s+voor\s+(\w+)\.")
_FEED_IN_HEADING_RE = re.compile(r"Injectievergoeding")


def is_sheet(text: str) -> bool:
    """Whether ``text`` is a card of the layout read here."""
    return _ISSUE_RE.search(text) is not None


def sheet_areas(region: str) -> Iterable[str]:
    """The network areas ``region``'s card prints."""
    labels = _FLUVIUS_LABELS if region == REGION_FLANDERS else _WALLONIA_LABELS
    return labels.values()


def _title(text: str) -> str:
    """The product a card names on its first line."""
    return text.lstrip().partition("\n")[0].strip()


def require_sheet(text: str, region: str, *, feed_in: bool) -> str:
    """Refuse a card of the other region, or the other one of the pair, and
    return the issue it bears."""
    found = _ISSUE_RE.search(text)
    wanted = (REGION_DIGITS[region], "I" if feed_in else "", _REGION_NAMES[region])
    if found is None or (found[1][0], found[2], found[3]) != wanted:
        named = "no issue" if found is None else found.group(0)
        raise ExtractorError(
            f"Eneco: {named!r} is not the {'feed-in' if feed_in else 'consumption'}"
            f" card of {region}"
        )
    return found[1]


def sheet_injection(
    text: str, feed_in: str | None, contract_id: str, region: str
) -> InjectionRates:
    """The feed-in leg of the card ``text``, off its own card ``feed_in``."""
    if feed_in is None:
        raise ExtractorError("Eneco: the card's feed-in card is not linked")
    issues = (
        require_sheet(text, region, feed_in=False),
        require_sheet(feed_in, region, feed_in=True),
    )
    if _title(text) != _title(feed_in):
        raise ExtractorError(
            f"Eneco: the feed-in card of {_title(text)!r} is {_title(feed_in)!r}'s"
        )
    # The volume may differ, one of the two being issued again, not the month.
    if issues[0][2:] != issues[1][2:]:
        raise ExtractorError(
            f"{OUT_OF_STEP}: Eneco: consumption card {issues[0]}, feed-in {issues[1]}"
        )
    return _extract_injection(feed_in, contract_id, _FEED_IN_HEADING_RE)
