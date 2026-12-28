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

"""The price history written again once a month's index has settled.

The price sensors' long-term statistics hold what the sensors showed at the
time. While a month, or a quarter, runs, an indexed contract shows a
provisional rate: the card's printed one, or the day-ahead's mean to date,
until the supplier publishes the index (Eneco lists a quarter's Belpex-RLP
only once it is over). The year-to-date walk and the backfill then bill the
settled price, and the recorder kept the provisional one.

Once a day each closed month of the last twelve whose energy or feed-in is
indexed is checked, on the cards the backfill prices it on
(``_month_snapshot_cache``, the signing cohort spliced in). A month whose
every indexed leg now carries what its period settled at (``is_settled``, the
rule the month cache asks again by), and whose settlement (``settlement``,
those figures alone) is not the one its history was last written on, has its
price sensors written again by the backfill, where the recorder holds rows
for it; the running cost already bills the settled price and is left alone,
except a year's last month or quarter on an entry with no day-ahead source,
which settles after the sensor restarted: bill_cost alone gives that one.
Some cards never name what their month settled at: a feed-in on the month's
solar-weighted mean (OCTA+, Frank, Energy Knights), which the integration
works out from the day-ahead itself. So a month still to settle two weeks
after it closed is written on what is known then, and again once it settles;
a month written settled is never written back to a provisional rate (an index
list that did not read after a restart). A mean the integration works out is
taken as written only once the day-ahead the write fetched covers the month,
so a month written while the transparency platform lacked some of it is
written again the next day. A feed-in leg counts only on an entry on the
injection regime, the only one with a feed-in price, and not where it is
credited per slot, as a Bolt variable card's is when settled per
quarter-hour. The figures are kept once each price series holding the month
is written for every hour of it, with no day left out.

Only the months on the entry's present terms are written: none before the
watch began (the running month when it first ran, or the month after any
setting was edited), nor before the first whole month of the contract (its
start date, the card it was signed on, the last switch recorded). A month
billed on today's card standing in for its own is never written: today's card
says nothing of it.

A month weighted on a Synergrid curve that failed to download is written once
the curve is in, and so are those a backfill wrote without it meanwhile, before
the watch began as well, and on today's card while it is the one that run used.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import energy_meters
from .backfill import _INJECTION_PRICE_SENSOR_KEY, _PRICE_SENSOR_KEYS, backfill_range
from .backfill_cost import _compiled
from .backfill_window import (
    _BACKFILL_FIRST_MONTH,
    _BackfillContext,
    _existing_stat_window,
    _stat_id,
)
from .bill_check import has_own_card
from .cohort import _month_snapshot_cache
from .const import (
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_REGION,
    CONF_SIGNED_ON_CARD_DATE,
    CONF_SOLAR_REGIME,
    CONF_SUPPLIER,
    CONF_TARIFF_CARD_DATE,
    DOMAIN,
    SOLAR_REGIME_INJECTION,
)
from .contract_periods import current_period_start
from .month_registers import on_month_registers
from .providers import get as get_extractor
from .providers._rates import EnergyRates, InjectionRates, SpotMonthlyRates
from .providers._settle import _leg_settled, has_unsettled_index, is_settled
from .providers.base import SupplierSnapshot
from .snapshot_codec import _snapshot_to_dict
from .snapshot_months import month_card_failed
from .snapshot_stand_ins import month_after, month_before
from .spot_stats import (
    _energy_is_rlp_indexed,
    _spp_weighting_enabled,
    spots_available,
)

if TYPE_CHECKING:
    from .coordinator import BePricesCoordinator

_LOGGER = logging.getLogger(__name__)

# The closed months watched: a quarter's index comes out in the weeks after
# it, so a year covers it whatever month it closes in.
WATCHED_MONTHS = 12
# How long after its end a month still to settle waits before it is written
# on what is known: the next card names a month's index in its first days.
UNSETTLED_AFTER = timedelta(days=14)
# How many of a month's hours may lack a day-ahead price, as the transparency
# platform leaves an hour out now and then, for a mean worked out on it to
# stand.
DAY_AHEAD_SHORT = 6
# The marks a month's figures are kept under.
_SETTLED, _OPEN = "settled ", "open "
# Kept in their place for a month a backfill wrote without its Synergrid curve,
# before a digest of the card in hand that day (``_no_curve``).
_NO_CURVE = "no curve "
_NO_STAMP = datetime.fromtimestamp(0, UTC)


def first_whole_month(day: date) -> date:
    """The first month ``day`` covers whole."""
    return day if day.day == 1 else month_after(day)


def watched_months(today: date, since: date | None = None) -> list[date]:
    """The closed months checked on ``today``, oldest first, none before
    ``since``."""
    first = max(_BACKFILL_FIRST_MONTH, since or _BACKFILL_FIRST_MONTH)
    months: list[date] = []
    month = today.replace(day=1)
    while len(months) < WATCHED_MONTHS:
        month = month_before(month)
        if month < first:
            break
        months.append(month)
    return months[::-1]


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def terms_start(data: Mapping[str, Any]) -> date:
    """The first month the entry's present contract covers whole: after its
    start date, the card it was signed on (the month of the tariff card date,
    or its day where the entry signed on that day) and the last switch
    recorded."""
    days = [current_period_start(data, _BACKFILL_FIRST_MONTH)]
    start = _date(data.get(CONF_CONTRACT_START_DATE))
    if start is not None:
        days.append(start)
    card = _date(data.get(CONF_TARIFF_CARD_DATE))
    if card is not None:
        days.append(card if data.get(CONF_SIGNED_ON_CARD_DATE) else card.replace(day=1))
    return first_whole_month(max(days))


def priced_legs(card: SupplierSnapshot, feed_in: bool) -> SupplierSnapshot:
    """``card`` as the entry's price sensors read it: without its feed-in
    where the entry has no feed-in price, or where the quarter-hour settlement
    of a Bolt variable contract credits it per slot, which settles on nothing
    later: rewritten, its hours lost their own minimum and maximum."""
    leg = card.injection
    if leg is None or (feed_in and not (leg.spp_redistributed and leg.slot_indexed)):
        return card
    return replace(card, injection=None)


def indexed(card: SupplierSnapshot) -> bool:
    """Whether ``card`` bills a leg its month or quarter settles: one on an
    index the supplier names (``_settle``), or on the day-ahead's mean."""
    return (
        isinstance(card.energy, SpotMonthlyRates)
        or is_settled(card)
        or has_unsettled_index(card)
    )


def settled(card: SupplierSnapshot) -> bool:
    """Whether every leg ``card`` indexes carries what its period settled at;
    a leg on the day-ahead's mean alone is, its month being closed."""
    return is_settled(card) or not has_unsettled_index(card)


def on_day_ahead(card: SupplierSnapshot) -> bool:
    """Whether a leg of ``card`` is priced on a mean the integration works
    out from the day-ahead itself, which no settled figure stands for."""
    energy, injection = card.energy, card.injection
    return (isinstance(energy, SpotMonthlyRates) and energy.index_realised is None) or (
        injection is not None
        and (injection.spp_indexed or injection.month_indexed)
        and injection.index_realised is None
    )


def day_ahead_hours(spots: Mapping[datetime, float], month: date) -> int:
    """How many of ``month``'s hours have a day-ahead price held."""
    start = dt_util.start_of_local_day(month).astimezone(UTC)
    end = dt_util.start_of_local_day(month_after(month)).astimezone(UTC)
    return sum(1 for hour in spots if start <= hour < end)


def settlement(cards: list[SupplierSnapshot]) -> str:
    """What each of ``cards`` settled at: its energy leg's kind and realised
    index, and its feed-in's, with the mark of feed-in figures per register."""
    return json.dumps(
        [
            [
                type(card.energy).__name__,
                getattr(card.energy, "index_realised", None),
                None if card.injection is None else card.injection.index_realised,
                None if card.injection is None else card.injection.spp_settled,
            ]
            for card in cards
        ]
    )


def _no_curve(coordinator: BePricesCoordinator) -> str:
    """The mark of a month a backfill writes today without its curve. It names
    the card in hand, which stands in for a month with none of its own."""
    card = coordinator._snapshot_raw
    blob = "" if card is None else json.dumps(_snapshot_to_dict(card, _NO_STAMP))
    return _NO_CURVE + hashlib.sha256(blob.encode()).hexdigest()[:16]


def lacks_curve(
    entry: ConfigEntry,
    coordinator: BePricesCoordinator,
    card: SupplierSnapshot,
    ctx: _BackfillContext | None = None,
) -> bool:
    """Whether a month billed on ``card`` is weighted on a Synergrid curve that
    could not be downloaded, with none held to stand in: by the coordinator, or
    by the backfill that built ``ctx``."""
    snapshot = coordinator._snapshot
    if snapshot is None or not spots_available(entry.data):
        return False
    if ctx is None:
        load = bool(coordinator._rlp_weights) or coordinator._rlp_failed_at is None
        solar = bool(coordinator._spp_weights) or coordinator._spp_failed_at is None
    else:
        load, solar = bool(ctx.rlp_index_weights), bool(ctx.spp_weights)
    legs: list[EnergyRates | InjectionRates] = []
    if not load and _energy_is_rlp_indexed(card.energy):
        legs.append(card.energy)
    if not solar and card.injection and _spp_weighting_enabled(entry, card):
        legs.append(card.injection)
    # A Bolt variable month is rebuilt on its own hours, its quarter settled or
    # not.
    return any(
        on_month_registers(entry, snapshot) or not _leg_settled(leg) for leg in legs
    )


async def watch_again(
    entry: ConfigEntry,
    coordinator: BePricesCoordinator,
    hours: list[datetime],
    ctx: _BackfillContext,
) -> None:
    """Leave to the daily check each closed month of a backfill's ``hours``, on
    the present terms, that ``ctx`` prices without its curve.

    One by one, whatever month the watch began with: those between may hold
    prices from before an edit. Stored before the rows are written, so that a
    stop leaves none on the plain mean for good."""
    midnight, end = dt_util.start_of_local_day, hours[-1] + timedelta(hours=1)
    terms = terms_start(entry.data)
    marks = {
        f"{month:%Y-%m}": _no_curve(coordinator)
        for month in watched_months(dt_util.now().date(), terms)
        if hours[0] <= midnight(month)
        and midnight(month_after(month)) <= end
        and lacks_curve(entry, coordinator, await ctx.snap_for(month), ctx)
    }
    if marks:
        if coordinator._price_history_since is None:
            schedule_price_history(coordinator)
        coordinator._price_history |= marks
        await coordinator._save_persistent()


def schedule_price_history(coordinator: BePricesCoordinator) -> None:
    """Start the day's check in the background, at most once a day."""
    today = dt_util.now().date()
    if coordinator._price_history_day == today or coordinator._snapshot is None:
        return
    running = coordinator._price_history_task
    if running is not None and not running.done():
        return
    coordinator._price_history_day = today
    if coordinator._price_history_since is None:
        # The watch begins now: the months before were written by setup's
        # own backfill, or by the live sensors, and are left as they are.
        # The tick saves it straight after (``_update_body``).
        coordinator._price_history_since = today.replace(day=1)
        return
    coordinator._price_history_task = coordinator.entry.async_create_background_task(
        coordinator.hass,
        settle_price_history(coordinator, today),
        f"{DOMAIN}_price_history_{coordinator.entry.entry_id}",
    )


async def _holding(
    hass: HomeAssistant, series: list[tuple[str, str]], month: date, end: datetime
) -> list[tuple[str, str]] | None:
    """The ``series`` the recorder holds rows of in ``month``, or None where
    it did not answer for one."""
    holding: list[tuple[str, str]] = []
    for key, sid in series:
        found = await _held_in(hass, sid, month, end)
        if found is None:
            _LOGGER.debug(
                "price history for %s waits: the recorder did not answer for %s",
                month.strftime("%Y-%m"),
                sid,
            )
            return None
        if found:
            holding.append((key, sid))
    return holding


async def _held_in(
    hass: HomeAssistant, sid: str, month: date, end: datetime
) -> bool | None:
    """Whether the recorder holds rows of ``sid`` at either end of ``month``,
    or None where it did not answer. A month it holds none of is not written
    into: the history is the one it has."""
    first = dt_util.start_of_local_day(month).astimezone(UTC)
    found = await _existing_stat_window(hass, sid, end - timedelta(days=2))
    if found is False:
        found = await _existing_stat_window(hass, sid, first)
    return found


async def settle_price_history(coordinator: BePricesCoordinator, today: date) -> int:
    """Write again the price history of each watched month whose index
    settled since, and return how many months were written."""
    hass, entry = coordinator.hass, coordinator.entry
    snapshot = coordinator._snapshot
    if snapshot is None or not energy_meters.recorder_loaded(hass):
        return 0
    # The automatic backfill still has days to write, which it writes whole.
    if coordinator._backfill_retry_from is not None:
        return 0
    feed_in = entry.data.get(CONF_SOLAR_REGIME) == SOLAR_REGIME_INJECTION
    # A contract whose leg the tick prices, its signing terms spliced in, has
    # had nothing indexed for longer than the months watched has no month to
    # settle: no card is read for it, nor a month the cache holds as absent
    # asked again each day. A card that stopped printing its formula while
    # watched (Mega Pro Smart Flex from October 2026) leaves the months
    # before it to settle still.
    if indexed(priced_legs(coordinator._priced or snapshot, feed_in)):
        coordinator._price_history_indexed = today.replace(day=1)
    last = coordinator._price_history_indexed
    watched = watched_months(today)
    held = coordinator._price_history
    unwatched = {key for key, mark in held.items() if mark.startswith(_NO_CURVE)}
    if not unwatched and (last is None or not watched or last < watched[0]):
        return 0
    # Every price series the backfill writes, each probed on its own: one
    # enabled after a month holds none of it while the others hold its
    # provisional rows.
    keys = [*_PRICE_SENSOR_KEYS, *([_INJECTION_PRICE_SENSOR_KEY] if feed_in else [])]
    series = [
        (key, sid)
        for key in keys
        if (sid := _stat_id(hass, entry, key)) is not None and _compiled(hass, sid)
    ]
    if not series:
        return 0
    card_for = _month_snapshot_cache(
        hass,
        coordinator._session,
        get_extractor(entry.data[CONF_SUPPLIER]),
        entry.data[CONF_CONTRACT],
        entry.data.get(CONF_REGION, ""),
        snapshot,
        entry,
        current_raw=coordinator._snapshot_raw,
    )
    terms = terms_start(entry.data)
    since = max(coordinator._price_history_since or today, terms)
    months = [
        month
        for month in watched_months(today, terms)
        if month >= since or f"{month:%Y-%m}" in unwatched
    ]
    kept = {f"{m:%Y-%m}" for m in months}
    for key in [key for key in held if key not in kept]:
        del held[key]
    written = 0
    noted = False
    for month in months:
        if coordinator._unloaded:
            break
        key = f"{month:%Y-%m}"
        following = month_after(month)
        cards: list[SupplierSnapshot] = []
        day = month
        while day < following:
            # Each part of a month on another meter has its own card.
            card = await card_for(day)
            if not any(card is seen for seen in cards):
                cards.append(card)
            day += timedelta(days=1)
        legs = [priced_legs(card, feed_in) for card in cards]
        if not any(indexed(card) for card in legs):
            continue
        # Its rows may be right already, and are no better written without.
        if any(lacks_curve(entry, coordinator, card) for card in legs):
            continue
        figures = settlement(legs)
        if all(settled(card) for card in legs):
            figures = _SETTLED + figures
        elif held.get(key, "").startswith(_SETTLED) or (
            today < following + UNSETTLED_AFTER
        ):
            # Still to settle: written two weeks on, on what is known, and
            # never over a month written settled.
            continue
        else:
            figures = _OPEN + figures
        if held.get(key) == figures:
            continue
        # A backfill's month without its curve or a card of its own is written
        # on the card in hand while that is the one the run billed it on.
        if held.get(key) != _no_curve(coordinator) and not await has_own_card(
            coordinator, month
        ):
            # A read that failed says nothing of whether it has one.
            if key in unwatched and not month_card_failed(
                hass, *coordinator._supplier_tuple, month, entry
            ):
                del held[key]
                noted = True
            continue
        end = dt_util.start_of_local_day(following).astimezone(UTC)
        holding = await _holding(hass, series, month, end)
        if holding is None:
            continue
        if not holding:
            held[key] = figures
            noted = True
            continue
        if coordinator._unloaded:
            break
        result = await backfill_range(hass, entry, month, following, prices_only=True)
        # Kept only once each series holding the month is written for every
        # hour of it, no day left out on a failed read. The feed-in price has
        # no row for an hour with no day-ahead price to credit it on, so it
        # only needs rows, and the days left out are what tells for it.
        hours = (end - dt_util.start_of_local_day(month).astimezone(UTC)) // timedelta(
            hours=1
        )
        counts = result.get("sensors", {})
        if "retry" in result or not all(
            counts.get(sid, 0) > 0
            if series_key == _INJECTION_PRICE_SENSOR_KEY
            else counts.get(sid) == hours
            for series_key, sid in holding
        ):
            continue
        # The write asks for a curve no tick wants.
        if any(lacks_curve(entry, coordinator, card) for card in legs):
            continue
        # A mean the integration works out stood on the day-ahead the write
        # has just fetched: short of the month's hours, it is another mean
        # once they are in, so the month is not taken as written.
        if (
            spots_available(entry.data)
            and any(on_day_ahead(card) for card in legs)
            and day_ahead_hours(coordinator._historical_spots, month)
            < hours - DAY_AHEAD_SHORT
        ):
            continue
        written += 1
        held[key] = figures
        _LOGGER.debug("price history of %s written again for %s", key, entry.entry_id)
        # Kept month by month: a restart midway does not write them again.
        await coordinator._save_persistent()
        noted = False
    if noted:
        await coordinator._save_persistent()
    return written
