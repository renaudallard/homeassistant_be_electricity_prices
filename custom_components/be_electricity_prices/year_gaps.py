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

"""What the bill of a year lacks to be the right one.

A month whose card or whose index is not held still makes a figure: on another
month's card, at a rate worked out on an earlier month's index, or with its
energy left out. That can be tens of euro, beside years that are right, so a
year is asked here what it lacks before a comparison sets it against another:
the year to quote on another contract before it is walked (:func:`year_gaps`),
the household's own after it (:func:`billed_gap`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .cohort import _cohort_legs, _month_snapshot_cache
from .cohort_legs import month_index_leg
from .const import (
    CONF_DSO,
    CONF_REGION,
    CONF_SOLAR_REGIME,
    SOLAR_REGIME_INJECTION,
    SUPPLIER_CUSTOM,
)
from .injection import _injection_is_spot_formula
from .month_registers import registers_from, walk_registers
from .providers import after_last_card
from .providers._rates import DynamicRates, SpotMonthlyRates
from .providers._settle import _leg_settled, credits_registers
from .providers.base import SupplierExtractor, SupplierSnapshot
from .snapshot_store import _monthly_snapshots
from .spot_stats import _injection_on_month_mean, quarter_start, spots_available
from .synergrid import RlpWeights, SppWeights

# What a year lacks, as a ranking row and its sensor attribute name it: the
# card of a month, or what a month's card bills it on.
YTD_NO_CARD = "card"
YTD_NO_INDEX = "index"

# Hours billed without their price that leave a year out. The exchange can
# miss one or two, and those are cents of a year.
_HOURS_LEFT_OFF = 24


def archived_months_present(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    months: Sequence[date],
) -> set[tuple[int, int]]:
    """Which of ``months`` this contract has a REAL archived card for.

    Read-only over the cache ``_snapshot_for_month`` already fills, so it costs
    nothing beyond the walk that has happened anyway.

    The distinction matters because ``fetch_for_month is not None`` is a
    property of the SUPPLIER, not of the contract or the month, and seventeen
    candidate contracts pass it and then have no month-addressable card:
    Bolt's whole variable folder returns None before any I/O because its cards
    carry a version suffix rather than a date, and the year-to-date path
    silently substitutes the current card for every past month. That reads as
    a real figure and is 8,5% to 23,3% out - against a row-to-row gap of about
    16 EUR, enough to move a row several places in a column the user can sort,
    with nothing on screen to tell the two kinds of row apart.

    A month is present only when the cache holds an actual snapshot for it.
    A cached ``None`` is the proxy case and is deliberately not counted,
    except after a withdrawn product's last card (``after_last_card``), which
    bills every later month for good: no card is ever held for one, and
    counting it out took the year-to-date figure off every candidate the
    comparison holds to that contract's months."""
    cache = _monthly_snapshots(hass)
    out: set[tuple[int, int]] = set()
    for month in months:
        key = (supplier, contract, region, f"{month.year:04d}-{month.month:02d}")
        if cache.get(key) is not None or after_last_card(supplier, contract, month):
            out.add((month.year, month.month))
    return out


def _spots_cover(spots: Mapping[datetime, float], start: date, today: date) -> bool:
    """Whether ``spots`` holds some hour of every local day from ``start`` to
    the day before ``today``: a cache kept for the window, not one that
    happens to hold a few days of it. Today is still being filled in.

    A window that is today alone (1 January, or a contract's first day) has
    no closed day to check, and an empty cache passed it: it is covered only
    by today's own hours."""

    def held(day: date) -> bool:
        midnight = dt_util.start_of_local_day(day).astimezone(UTC)
        # Every local day has at least these, the shortest one 23.
        return any(midnight + timedelta(hours=hour) in spots for hour in range(23))

    if start >= today:
        return held(today)
    return all(
        held(start + timedelta(days=past)) for past in range((today - start).days)
    )


def _next_month(month: date) -> date:
    """The first day of the month after ``month``'s."""
    return (month.replace(day=1) + timedelta(days=32)).replace(day=1)


def _credits_each_hour(card: SupplierSnapshot) -> bool:
    """Whether ``card`` credits an exported hour at its own day-ahead price."""
    inj = card.injection
    return (
        inj is not None
        and _injection_is_spot_formula(inj, card.energy)
        and (inj.hour_indexed or not isinstance(card.energy, SpotMonthlyRates))
    )


def _index_held(
    card: SupplierSnapshot,
    start: date,
    today: date,
    spots: Mapping[datetime, float],
    solar: SppWeights | None,
    *,
    sells: bool,
    reprices: bool = True,
) -> bool:
    """Whether the days of ``card``'s month from ``start`` can be billed on
    what the card bills them on: a price it states, the value its month or
    quarter settled at, or else the day-ahead of every day of that period so
    far. The Synergrid load curve that weighs it is a question of its own
    (:func:`_on_load_curve`).

    ``sells`` is whether the household sells its export: the feed-in index
    moves no other bill. ``reprices`` is whether the walk puts a rate printed
    at an earlier index on the month's own.
    """
    month = start.replace(day=1)
    after = min(today, _next_month(month))
    energy = card.energy
    indexed = month_index_leg(card)
    leg = indexed or energy
    if not _leg_settled(energy):
        if indexed is not None and not reprices:
            return False
        if isinstance(leg, DynamicRates):
            if not _spots_cover(spots, start, after):
                return False
        elif isinstance(leg, SpotMonthlyRates):
            first, until = month, after
            if leg.quarter_indexed:
                # The whole quarter, or as much of it as has gone by: a
                # quarter is 90 to 92 days, so 100 land in the next one.
                first = quarter_start(month)
                until = min(today, quarter_start(first + timedelta(days=100)))
            if not _spots_cover(spots, first, until):
                return False
        elif getattr(energy, "rlp_indexed", False):
            # An index named and no formula printed to put on it: the rate is
            # an earlier month's and nothing says this one's (Mega's pro Smart
            # Flex in Flanders since October 2026).
            return False
    inj = card.injection
    if not sells or inj is None:
        return True
    if _credits_each_hour(card):
        return _spots_cover(spots, start, after)
    if _leg_settled(inj):
        return True
    if credits_registers(card):
        # Figures per register still at the quarter before's indices.
        return False
    if _injection_on_month_mean(replace(card, energy=leg)) and (
        inj.factor is not None or inj.factor_peak is not None
    ):
        return _spots_cover(spots, month, after) and (
            not inj.spp_indexed or bool(solar)
        )
    return True


def _on_load_curve(card: SupplierSnapshot) -> bool:
    """Whether ``card``'s month, not settled yet, is billed on a mean that a
    Synergrid load curve weighs."""
    leg = month_index_leg(card) or card.energy
    return (
        isinstance(leg, SpotMonthlyRates)
        and leg.rlp_indexed
        and not _leg_settled(card.energy)
    )


async def year_gaps(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    card: SupplierSnapshot,
    entry: ConfigEntry,
    *,
    start: date,
    end: date,
    today: date,
    sells: bool,
    spots: dict[datetime, float],
    rlp: RlpWeights | None,
    solar: SppWeights | None,
    card_raw: SupplierSnapshot,
    every: bool = False,
    reprices: bool = True,
) -> tuple[set[str], bool]:
    """What the months between ``start`` and ``end`` lack, ``YTD_NO_CARD`` or
    ``YTD_NO_INDEX``: the first gap found alone, or with ``every`` each kind.
    Empty where each month is billed on its own card and index. With it,
    whether one of them is on a mean that a load curve weighs
    (:func:`_on_load_curve`), for the caller to ask of the curve it bills with.

    Each month is judged on the card the walk of the same arguments bills it
    on (``cohort._month_snapshot_cache``). The running one first, on ``card``:
    it rules out many a year with nothing to read, where each closed month may
    be a card to fetch. The custom supplier's card is typed and stands for any
    month.
    """
    region, dso = entry.data.get(CONF_REGION, ""), entry.data.get(CONF_DSO, "")
    running = today.replace(day=1)
    snap_for = _month_snapshot_cache(
        hass, session, extractor, contract, region, card, entry, current_raw=card_raw
    )
    gaps: set[str] = set()
    curve = False
    months = [running] if end >= running else []
    month = start.replace(day=1)
    while month <= end and month < running:
        months.append(month)
        month = _next_month(month)
    legs = await _cohort_legs(hass, session, extractor, contract, region, entry, card)
    # On the source the walk resolves a Bolt month on.
    with registers_from(walk_registers(entry, card, spots, today, rlp, solar)):
        for month in months:
            first = max(month, start)
            billed = legs.splice(card) if month == running else await snap_for(first)
            if dso not in billed.dsos or (
                month < running
                and extractor.id != SUPPLIER_CUSTOM
                and not archived_months_present(
                    hass, extractor.id, contract, region, [month]
                )
            ):
                gaps.add(YTD_NO_CARD)
                if not every:
                    break
            if not _index_held(
                billed, first, today, spots, solar, sells=sells, reprices=reprices
            ):
                gaps.add(YTD_NO_INDEX)
                if not every:
                    break
            curve = curve or _on_load_curve(billed)
    return gaps, curve


def left_off(walked: Mapping[str, float]) -> str:
    """What a year's bill was short of where a day or more is not on it, by
    the counts of the walk that made it (its ``breakdown``), or ``""``.

    ``YTD_NO_CARD`` for the days of a month whose card has no rate to bill a
    day at, ``YTD_NO_INDEX`` for hours billed without their energy, or hours or
    days exported without their credit, for want of the day-ahead price.
    """
    if walked.get("days_priced", 0.0) < walked.get("days_seen", 0.0):
        return YTD_NO_CARD
    if walked.get("injection_days_uncredited"):
        return YTD_NO_INDEX
    unpriced = walked.get("hours_seen", 0.0) - walked.get("hours_priced", 0.0)
    if max(unpriced, walked.get("injection_hours_uncredited", 0.0)) < _HOURS_LEFT_OFF:
        return ""
    return YTD_NO_INDEX


async def billed_gap(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    card: SupplierSnapshot,
    entry: ConfigEntry,
    walked: Mapping[str, float],
    *,
    start: date,
    end: date,
    today: date,
    spots: dict[datetime, float],
    rlp: RlpWeights | None,
    solar: SppWeights | None,
    card_raw: SupplierSnapshot,
) -> tuple[str, bool]:
    """What a year of the household's own, already billed, is no exact bill
    for want of, and whether it is short of a day or more of its energy.

    The bill is what the walk of the same arguments makes, ``walked`` its
    counts and ``rlp`` the curve it takes an index on. ``YTD_NO_CARD`` is a
    month on another month's card, ``YTD_NO_INDEX`` one at another index than
    its own, and the card is named where both are.
    """
    gaps, curve = await year_gaps(
        hass,
        session,
        extractor,
        contract,
        card,
        entry,
        start=start,
        end=end,
        today=today,
        # Judged on what the walk read: with nothing exported in these days no
        # feed-in figure moved their bill.
        sells=entry.data.get(CONF_SOLAR_REGIME) == SOLAR_REGIME_INJECTION
        and walked.get("injection_ytd_kwh", 0.0) > 0.0,
        spots=spots,
        rlp=rlp,
        solar=solar,
        card_raw=card_raw,
        every=True,
        # Its energy at the rate each card prints without a source of its own
        # (``cohort_legs._month_indexed_leg``), whatever day-ahead it is given.
        reprices=spots_available(entry.data),
    )
    if curve and not rlp:
        gaps.add(YTD_NO_INDEX)
    if off := left_off(walked):
        # An hourly walk counts the hours of a month whose card has no price
        # for the home with those that have no day-ahead.
        return (YTD_NO_CARD if gaps == {YTD_NO_CARD} else off), True
    return first_of(gaps), False


def first_of(gaps: Collection[str]) -> str:
    """The one of ``gaps`` to name for a year that has several, the card
    first, or ``""``."""
    return next((gap for gap in (YTD_NO_CARD, YTD_NO_INDEX) if gap in gaps), "")
