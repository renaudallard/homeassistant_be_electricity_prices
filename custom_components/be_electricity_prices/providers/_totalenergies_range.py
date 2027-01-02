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

"""TotalEnergies: what each card of the variable range said while a month
was settled (``totalenergies.settle_month``), kept for an hour."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from homeassistant.util import dt as dt_util

from ._rates import TimeOfUseRates
from ._totalenergies_cards import _printed_energy_index, monthly_rates_printed
from ._totalenergies_smart import monthly_index
from ._validity import card_valid_until
from .base import SupplierSnapshot

# What a variable card said when read for a settlement: the month it is titled
# for, the index its monthly block is printed at, or None where the block is
# unread or the card is not served, and whether that index is the load profile
# weighted one.
Heard = tuple[date | None, float | None, bool]
# The same of each card, with when it was last read. A card takes 10 to
# 13 s of CPU to read on a Raspberry Pi, and every contract and region settling
# in a refresh asks the same range, 12 cards while it still carries last
# month's title. Kept for an hour, so a refresh reads each card once, while a
# provisional month, asked again the next day, reads them afresh. Keyed on the
# contract, the region and the month of the kept card read, None for the live
# one: the live card says nothing of an older month's.
_RANGE_HEARD: dict[tuple[str, str, date | None], tuple[datetime, Heard]] = {}
_RANGE_HEARD_FOR = timedelta(hours=1)


def _heard(
    contract_id: str,
    region: str,
    card: SupplierSnapshot | None,
    text: str,
    dated: date | None = None,
) -> Heard:
    """The month ``card`` is titled for, the index its monthly block is
    printed at and which index that is, kept in ``_RANGE_HEARD``; ``None``
    for a card not served."""
    said: Heard = (
        (None, None, False)
        if card is None
        else (
            card_valid_until(None, card.publication_label),
            (
                monthly_index(text)
                if isinstance(card.energy, TimeOfUseRates)
                else _printed_energy_index(card.energy)
                if monthly_rates_printed(text)[0]
                else None
            ),
            getattr(card.energy, "rlp_indexed", False),
        )
    )
    _RANGE_HEARD[contract_id, region, dated] = (dt_util.utcnow(), said)
    return said


def _heard_lately(
    contract_id: str, region: str, dated: date | None = None
) -> Heard | None:
    """What ``_heard`` kept of this card within the hour, or ``None``."""
    heard = _RANGE_HEARD.get((contract_id, region, dated))
    if heard is None or dt_util.utcnow() - heard[0] >= _RANGE_HEARD_FOR:
        return None
    return heard[1]
