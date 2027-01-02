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


"""The card Mega puts its feed-in price on, since January 2027.

Every card up to December 2026 prints the price beside the energy's. From
January 2027 "les conditions tarifaires applicables a l'injection figurent dans
la carte tarifaire d'injection correspondante", filed under the name of the
card it goes with and "_Inj":

    Mega-FR-EL-B2C-VL-012027-Smart0101-Fixed.pdf
    Mega-FR-EL-B2C-VL-012027-Smart0101-Fixed_Inj.pdf

It came out on 2 January for the residential products, a day after the energy
one, so a card can be without it for a while.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import aiohttp

from ..const import REGION_BRUSSELS, REGION_FLANDERS, REGION_WALLONIA
from ._mega_cards import _extract_injection, _extract_valid_until
from ._mega_days import issued_cards, issued_on
from ._mega_overlays import feed_in_apart
from ._parse import fold_accents
from ._pdf import OUT_OF_STEP, fetch_pdf_text
from ._rates import InjectionRates, TariffKind
from .base import ExtractorError

# The header label each regional edition prints under "Carte tarifaire".
# _assert_card_region uses it to reject a card whose region does not match
# the one requested, since parse_snapshot applies region-specific DSO and
# levy overlays.
_REGION_CARD_LABELS: dict[str, str] = {
    REGION_FLANDERS: "Flandre",
    REGION_WALLONIA: "Wallonie",
    REGION_BRUSSELS: "Bruxelles",
}


def _assert_card_region(text: str, region: str) -> None:
    """Reject a card that is not the requested region's edition.

    parse_snapshot applies region-specific DSO and levy overlays, so a
    wrong-region card mis-prices silently. Every card prints "Carte
    tarifaire / Client résidentiel - <Flandre|Wallonie|Bruxelles>"; the
    three region names also all appear in the cross-region "Cotisation
    Verte" table on every card, so anchor on that header label rather than
    on a bare region name. Fold accents and collapse whitespace so a
    re-render that splits or de-accents the line still matches.
    """
    label = fold_accents(_REGION_CARD_LABELS[region])
    haystack = fold_accents(re.sub(r"\s+", " ", text))
    if not re.search(
        rf"client\s+(?:residentiel|professionnel)\s*[-–]\s*{label}", haystack
    ):
        raise ExtractorError(f"Mega: card is not the {region} edition")


def feed_in_url(url: str) -> str:
    """The name of the feed-in card of the energy card at ``url``."""
    return f"{url.removesuffix('.pdf')}_Inj.pdf"


# The month of the first cards that leave the feed-in to another.
_FIRST_APART = date(2027, 1, 1)


async def feed_in_cards(
    session: aiohttp.ClientSession,
    url: str,
    until: date,
    days: set[int] | None = None,
) -> dict[date, str]:
    """The feed-in cards of the energy card at ``url`` that Mega issued in
    ``until``'s month up to that day, by the day each came out.

    Looked for from the 1st like the energy card (``issued_cards``), since
    either may come out again without the other, and under every later day
    while none is found, since the first may come out after it. ``days`` are
    the only ones to ask for beside the 1st, where they are known.
    """
    if until < _FIRST_APART:
        return {}
    first = until.replace(day=1)
    month = [first + timedelta(days=n) for n in range(until.day)]
    names = [
        feed_in_url(issued_on(url, day))
        for day in month
        if day == first or days is None or day.day in days
    ]
    return await issued_cards(session, list(dict.fromkeys(names)), until, days)


async def fetch_feed_in(
    session: aiohttp.ClientSession,
    text: str,
    url: str,
    until: date,
    days: set[int] | None = None,
) -> str | None:
    """The text of the feed-in card in force on ``until`` beside the energy
    card ``text`` read at ``url``, or None where the card prints its own price
    or Mega has not put the other up. A failure that does not say the card is
    missing raises."""
    if not feed_in_apart(text):
        return None
    issued = await feed_in_cards(session, url, until, days)
    return await fetch_pdf_text(session, issued[max(issued)]) if issued else None


def read_feed_in(
    beside: str, text: str, region: str, kind: TariffKind
) -> InjectionRates:
    """The price of the feed-in card ``beside`` the energy card ``text``,
    refused where it is another region's or month's."""
    _assert_card_region(beside, region)
    # The printed month, not the label: a card issued again says "V2 avril 2026"
    # beside it, and the other may not have been.
    month, energy_month = _extract_valid_until(beside), _extract_valid_until(text)
    # A month that cannot be read is a layout change, which no retry heals.
    if month is None or energy_month is None:
        card = "feed-in" if month is None else "energy"
        raise ExtractorError(f"Mega: no month on the {card} card")
    if month != energy_month:
        raise ExtractorError(
            f"{OUT_OF_STEP}: Mega: the feed-in card is valid until {month}, "
            f"the energy card until {energy_month}"
        )
    if kind in ("fixed", "variable"):
        registers = re.search(
            r"mono-horaire\s+(\S+)\s+Compteur\s+bi-horaire\s+Tarif jour\s+(\S+)\s+"
            r"Tarif nuit\s+(\S+)",
            beside,
        )
        # One credit is kept for every register.
        if registers is None or len(set(registers.groups())) > 1:
            raise ExtractorError("Mega: no one feed-in price for every register")
    injection = _extract_injection(beside, kind, own_card=True)
    if injection is None:
        raise ExtractorError("Mega: feed-in price not found")
    return injection
