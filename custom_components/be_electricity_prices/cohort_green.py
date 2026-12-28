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

"""The green energy cost a signed leg pays beside it, on a card that carries
that cost in its energy row instead.

Luminus folded the cost into the prices of contracts signed from November
2026 and bills it on top to the others, at one figure a quarter for every
customer whenever they signed: its cards printed it up to October. So a leg
signed earlier, or typed off such a contract, pays the figure of the newest
card that still printed it. A leg signed on a TotalEnergies card, whose prices
include the cost, keeps the figure that card names. Split out of ``cohort.py``,
which splices it on (``_CohortLegs.taxes_on``).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import NamedTuple

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .cohort_legs import _leg_vat
from .providers.base import SupplierExtractor, SupplierSnapshot, TaxOverlay
from .snapshot_months import (
    _month_card_retrievable,
    month_card,
    month_card_cached,
    month_card_failed,
)
from .snapshot_stand_ins import month_before
from .snapshot_store import _month_held


class _Found(NamedTuple):
    """What the look-back found: the card billing the green energy cost
    beside its energy row and its month, None where none, and the month whose
    card could not be read just now, None where every read worked."""

    card: SupplierSnapshot | None
    month: date | None
    unread: date | None


async def _green_cost_card(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    entry: ConfigEntry,
    delivery_month: date,
    start: date,
) -> _Found:
    """The newest card of ``contract`` before ``delivery_month``, back to
    ``start``, the month a leg was signed in, that bills the green energy
    cost beside its energy row.

    Past a month whose card could not be read just now, the look-back
    fetches nothing rather than pass over a card it could not see, a fetch
    pair a month inside setup. It carries on through the rows the month cache
    holds, which lead to the card without a gap, and stops at the first it
    does not: going on would land on an older year's figure, the signing
    card's 1,63 c/kWh for one signed in 2024.
    """
    today = dt_util.now().date()
    month = delivery_month.replace(day=1)
    unread: date | None = None
    while month > start:
        month = month_before(month)
        if not _month_card_retrievable(
            hass, extractor, contract, region, month, today, entry
        ):
            continue
        if unread is not None and not month_card_cached(
            hass, extractor.id, contract, region, month, entry
        ):
            break
        card = await month_card(
            hass,
            session,
            extractor,
            contract,
            region,
            month,
            entry,
            cached_only=unread is not None,
        )
        if card is None:
            if unread is None and month_card_failed(
                hass, extractor.id, contract, region, month
            ):
                unread = month
        elif not card.taxes.renewables_in_energy:
            return _Found(card, month, unread)
    return _Found(None, None, unread)


def _renewables_of(
    card: SupplierSnapshot,
    month: date,
    delivery: SupplierSnapshot,
    delivery_month: date,
) -> TaxOverlay:
    """``card``'s taxes, its renewables moved onto ``delivery``'s VAT."""
    old, new = _leg_vat(card, month), _leg_vat(delivery, delivery_month)
    ratio = 1.0 if old is None or new is None else (1.0 + new) / (1.0 + old)
    taxes = card.taxes
    return replace(
        taxes,
        flanders_renewables=taxes.flanders_renewables * ratio,
        wallonia_renewables=taxes.wallonia_renewables * ratio,
        brussels_renewables=taxes.brussels_renewables * ratio,
    )


async def green_cost_beside(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    entry: ConfigEntry,
    delivery: SupplierSnapshot,
    delivery_month: date,
    start: date,
    signing: SupplierSnapshot | None = None,
) -> tuple[TaxOverlay | None, date | None]:
    """The taxes of the card a leg signed in ``start`` and billed on
    ``delivery`` takes its green energy cost from (``_green_cost_card``),
    the renewables put on ``delivery``'s VAT, and the month whose card the
    look-back could not read just now, None where every read worked.

    No taxes where ``delivery`` bills the cost beside its own energy row, so
    the leg pays that card's, where no card from ``start`` on prints it, so
    the leg was signed on prices that carry it, and while a card on the way
    cannot be read and no row held behind it leads to one. The month not read
    goes to the walks that keep what they price (``_CohortLegs.green_unread``).
    A contract signed in 2024 on a card printing 1,63 c/kWh in Flanders pays
    the 1,56 of 2026 like everyone else.

    Unless ``signing``, its signing card, printed prices that include the
    figure it names (``renewables_signed``): TotalEnergies fixes a price "qui
    comprend la Contribution Energie Verte", so the leg keeps that figure.
    Following the later cards, an October 2026 contract in Brussels was billed
    25,39 c/kWh from November where its card prints 25,62.
    """
    if signing is not None and signing.taxes.renewables_signed:
        return _renewables_of(signing, start, delivery, delivery_month), None
    if not delivery.taxes.renewables_in_energy:
        return None, None
    card, month, unread = await _green_cost_card(
        hass, session, extractor, contract, region, entry, delivery_month, start
    )
    if card is None or month is None:
        return None, unread
    return _renewables_of(card, month, delivery, delivery_month), unread


def green_cost_months(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    start: date | None,
    before: date,
) -> list[date]:
    """The months before ``before`` whose rows the look-back of a leg signed
    in ``start`` reads, as the month cache holds them: back from ``before``
    to the first card that prints the green energy cost beside its energy
    row. Kept on disk, so a restart reads none of them again inside setup.

    Read off the cache rather than off the last look-back, so a save before
    one lands keeps the rows restored from disk, and past a month not held,
    whose read failed, to the rows the look-back carries on through. None
    unless a held row carries the cost in its energy row, so a year the
    cards printed it keeps no older card. In January 2027 that is October to
    December 2026, and a year's months more each year no card prints the
    cost again, which the look-back reads all of.
    """
    months: list[date] = []
    folded = False
    month = before
    while start is not None and month > start:
        month = month_before(month)
        held, card = _month_held(hass, supplier, contract, region, month)
        if not held:
            continue
        months.append(month)
        if card is not None and not card.taxes.renewables_in_energy:
            break
        folded = folded or card is not None
    return months if folded else []
