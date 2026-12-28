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
"""Bolt's variable cards, billed each month on that month's own indices.

The card prints its rates at the last closed quarter's indices, "Belpex Q3
2026", one per meter register and CWaPE band, and states that the bill is
"calcule sur la base du prix du marche de l'electricite de ce mois-ci": each
month is billed on its own. The household's invoices of July, August and
September 2026 (issue #223) moved every month, and their feed-in figures are
the card's formula at each month's SPP-weighted register means to about
1 EUR/MWh.

Each register's index is the RLP-weighted mean of the day-ahead over that
register's hours for the energy, and the SPP-weighted one for the feed-in,
on the schedule the card's one table for all three regions is computed on:
the weekday 07:00-22:00 day (``day_night.is_offpeak`` in Flanders), and the
CWaPE bands (``pricing.dso_impact_band``). Over the third quarter of 2026
that reproduces the card's table, 139,36 / 147,78 / 132,12 for the meter
registers, to 0,1 to 0,6 EUR/MWh from the hourly cache, where the Walloon
day and night give 164,39 / 120,16.

Only with a day-ahead source: an entry without one bills the printed rates
and settles the quarter on the next quarter's card (``bolt.settle_month``).
A closed month whose day-ahead is too thin to average keeps that
settlement, or with a day-ahead source the quarter's mean on the card's
spreads.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from functools import wraps
from inspect import signature
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.util import dt as dt_util

from .const import CONF_REGION, DAY_START, REGION_FLANDERS, REGION_WALLONIA
from .day_night import is_offpeak
from .entry_answers import _quarter_hourly
from .pricing import dso_impact_band
from .providers import bills_register_months
from .providers._rates import VariableRates
from .providers._settle import (
    _REGISTERS_AND_BANDS,
    _register_indices,
    settled_energy,
    settled_registers,
    settled_spp_registers,
    settles_registers,
)
from .providers.base import SupplierSnapshot
from .spot_stats import (
    _bucket_by_local_month,
    _month_is_thinly_cached,
    _rlp_hour_weight,
    _SpotMonthBucket,
    spots_available,
)
from .synergrid import RlpWeights, SppWeights, spp_hour_weight


@dataclass(frozen=True, eq=False)
class RegisterSource:
    """The hours and the curves a Bolt variable month's register indices are
    taken on: one walk's, the tick's, or a quote's, so that each register's
    spread rides on the single index the same caller bills. ``blend`` is the
    load curve's own: a card naming another is not rebuilt on it.

    ``memo`` keeps each month's means: a walk resolves every month of the
    year on each tick, about 8 ms a month and curve on a Raspberry Pi 4, and
    a source is kept for as long as its inputs stand (:func:`registers_for`).
    """

    bucket: _SpotMonthBucket
    today: date
    rlp: RlpWeights | None
    spp: SppWeights | None
    blend: str
    memo: dict[tuple[int, int, bool], dict[str, float] | None] = field(
        default_factory=dict
    )

    def indices(self, year: int, month: int, *, solar: bool) -> dict[str, float] | None:
        """:func:`register_means` of (year, month) on the solar curve where
        ``solar``, else on the load curve; ``None`` without that curve."""
        weights = self.spp if solar else self.rlp
        if not weights:
            return None
        key = (year, month, solar)
        if key not in self.memo:
            self.memo[key] = register_means(
                self.bucket,
                year,
                month,
                self.today,
                (lambda ts, _local: spp_hour_weight(weights, ts))
                if solar
                else (lambda _ts, local: _rlp_hour_weight(weights, local)),
            )
        return self.memo[key]

    def gives_both(self, month: date) -> bool:
        """Whether it answers for ``month`` on the load curve and on the solar
        one, so a card can bill its energy and credit its feed-in on it."""
        return all(
            self.indices(month.year, month.month, solar=solar) is not None
            for solar in (False, True)
        )


# The sources lately asked for, the latest first, with the hours each was
# built on; a source holds its curves, so no ``id`` of theirs is taken over.
_HELD: list[tuple[tuple[Any, ...], RegisterSource]] = []
_HELD_SOURCES = 8


def registers_for(
    spots: dict[datetime, float],
    today: date,
    rlp: RlpWeights | None,
    spp: SppWeights | None,
    blend: str,
) -> RegisterSource:
    """The source of ``spots``, the curves and the day, built again only when
    one of them moved: the hours and their prices, compared in full, as a
    dict the caller holds can change in place, and the curves by identity.
    The tick and the walks over the same hours share one: on a Raspberry Pi 4
    about 1 ms to compare a year, against 30 ms to bucket it and 8 ms a month
    and curve to take its indices.

    A source of an earlier day is not asked for again, and is dropped when
    another is built."""
    hours = (tuple(spots), tuple(spots.values()))
    for at, (held_hours, held) in enumerate(_HELD):
        if (
            held.rlp is rlp
            and held.spp is spp
            and held.today == today
            and held.blend == blend
            and held_hours == hours
        ):
            _HELD.insert(0, _HELD.pop(at))
            return held
    source = RegisterSource(_bucket_by_local_month(spots), today, rlp, spp, blend)
    kept = [pair for pair in _HELD if pair[1].today >= today]
    _HELD[:] = [(hours, source), *kept][:_HELD_SOURCES]
    return source


_SOURCE: ContextVar[RegisterSource | None] = ContextVar("register_source", default=None)


@contextmanager
def registers_from(source: RegisterSource | None) -> Iterator[None]:
    """Inside this block, a card is resolved on ``source``: a walk's own, or a
    quote's. ``None`` leaves the one in force as it is."""
    if source is None:
        yield
        return
    token = _SOURCE.set(source)
    try:
        yield
    finally:
        _SOURCE.reset(token)


def _source_for(entry: ConfigEntry) -> RegisterSource | None:
    """The source :func:`registers_from` holds, else the tick's, off the
    entry's coordinator (``month_register_source``)."""
    held = _SOURCE.get()
    if held is not None:
        return held
    read = getattr(getattr(entry, "runtime_data", None), "month_register_source", None)
    return None if read is None else read()


def walk_registers(
    entry: ConfigEntry,
    card: SupplierSnapshot,
    spots: dict[datetime, float] | None,
    today: date,
    rlp: RlpWeights | None,
    spp: SppWeights | None,
) -> RegisterSource | None:
    """The source a walk resolves a Bolt variable month of ``card`` on, built
    from what the walk bills it on: its day-ahead, the load curve it takes the
    month's index on and the solar curve it credits on. ``None`` for any
    other card, and for a walk with no day-ahead."""
    if not spots or not on_month_registers(entry, card):
        return None
    return registers_for(spots, today, rlp, spp, getattr(card.energy, "rlp_blend", ""))


# The arguments of the year walk a source is built from, by name.
_WALK_INPUTS = (
    "entry",
    "snapshot",
    "historical_spots",
    "today",
    "rlp_weights",
    "rlp_index_weights",
    "spp_weights",
)


def walking_registers[**P, R](
    walk: Callable[P, Awaitable[R]],
) -> Callable[P, Awaitable[R]]:
    """``walk``, the year walk (``ytd_cost._compute_current_year_cost``),
    resolving a Bolt variable month on the source of what it is handed
    (:func:`walk_registers`): its card and entry, its day-ahead, the curve
    it takes the month's index on, else its load shape, and its solar curve.
    Refused as ``walk`` is declared, so at import, where it lacks one of
    them (``_WALK_INPUTS``)."""
    params = signature(walk)
    missing = set(_WALK_INPUTS) - set(params.parameters)
    if missing:
        raise TypeError(f"{walk.__qualname__} takes no {', '.join(sorted(missing))}")

    @wraps(walk)
    async def run(*args: P.args, **kwargs: P.kwargs) -> R:
        bound = params.bind(*args, **kwargs)
        bound.apply_defaults()
        given = bound.arguments
        index = given["rlp_index_weights"]
        source = walk_registers(
            given["entry"],
            given["snapshot"],
            given["historical_spots"],
            given["today"] or dt_util.now().date(),
            given["rlp_weights"] if index is None else index,
            given["spp_weights"],
        )
        with registers_from(source):
            return await walk(*args, **kwargs)

    return run


def resolving_on[T](
    source_of: Callable[[date], RegisterSource | None],
    snap_for: Callable[[date], Awaitable[T]],
) -> Callable[[date], Awaitable[T]]:
    """``snap_for``, a walk's month card lookup, resolving each month on the
    source ``source_of`` gives for its day (:func:`walk_registers`), or as
    it is without one."""

    async def on_source(day: date) -> T:
        with registers_from(source_of(day)):
            return await snap_for(day)

    return on_source


def ahead_of(
    source: RegisterSource | None,
    month: date,
    held: RegisterSource | None,
    closed: date,
) -> RegisterSource | None:
    """``source`` answering for ``month`` the indices ``held`` takes for
    ``closed``: the card in hand resolved for a month ahead, billed at the
    last closed month's single index, takes that month's spreads with it,
    and none without them."""
    if source is None:
        return None
    seeded = replace(source, memo={})
    for solar in (False, True):
        seeded.memo[(month.year, month.month, solar)] = (
            None
            if held is None
            else held.indices(closed.year, closed.month, solar=solar)
        )
    return seeded


def prints_a_register_quarter(snap: SupplierSnapshot) -> bool:
    """Whether ``snap`` prints a quarter's rates and is billed each month on
    that month's own register indices: a quarter-indexed card with its formula,
    of a supplier that bills each month on its own (Bolt's variable cards)."""
    energy = snap.energy
    return (
        isinstance(energy, VariableRates)
        and energy.quarter_indexed
        and energy.formula_factor is not None
        and bills_register_months(snap.supplier)
    )


def wants_month_registers(entry: ConfigEntry, snap: SupplierSnapshot) -> bool:
    """Whether ``snap`` is billed on its month's own register indices for
    ``entry`` (:func:`prints_a_register_quarter`): one with a day-ahead source
    on its variable settlement. The quarter-hour one bills each slot on its own
    spot (``resolve_settlement_grid``)."""
    return (
        prints_a_register_quarter(snap)
        and spots_available(entry.data)
        and not _quarter_hourly(entry, snap)
    )


def on_month_registers(entry: ConfigEntry, card: SupplierSnapshot) -> bool:
    """Whether ``card``'s months are billed for ``entry`` on their own
    register indices: as parsed (:func:`wants_month_registers`) or rebuilt
    (``register_months``)."""
    return bool(getattr(card.energy, "register_months", False)) or (
        wants_month_registers(entry, card)
    )


def register_means(
    bucket: _SpotMonthBucket,
    year: int,
    month: int,
    today: date,
    weight: Callable[[datetime, datetime], float | None],
) -> dict[str, float] | None:
    """Each register's weighted mean of the (year, month) day-ahead, in
    EUR/kWh, keyed as :data:`_REGISTERS_AND_BANDS`, or ``None``.

    ``weight`` gives an hour's weight from its UTC and local times. ``None``
    for a closed month too thinly cached to average
    (``_month_is_thinly_cached``), one the cache does not hold from its first
    day to its last (cut short by the year's prune or by a fetch that
    stopped), whose mean is another index, or one with a register no hour
    falls in, which then bills on the quarter path: with a day-ahead source
    the quarter's mean on the card's spreads. All three are judged on the
    hours held, not on their weights. A register the running month has no
    hour of yet, the day register over a month's first weekend, and one
    whose hours weigh nothing, as the solar profile weighs the evening Pic
    band of a winter month, stand at the month's single index so far: the
    nearest figure the month holds, and one no kWh is credited on in the
    second case. ``None`` while no hour weighs anything at all.
    """
    if _month_is_thinly_cached(bucket, year, month, today):
        return None
    num = dict.fromkeys(_REGISTERS_AND_BANDS, 0.0)
    den = dict.fromkeys(_REGISTERS_AND_BANDS, 0.0)
    held: set[str] = set()
    days: set[int] = set()
    for ts, price in bucket.get((year, month), ()):
        local = dt_util.as_local(ts)
        days.add(local.day)
        day = (
            "offpeak"
            if is_offpeak(local, REGION_FLANDERS, day_start=DAY_START)
            else "peak"
        )
        share = weight(ts, local)
        for register in ("current", day, f"impact_{dso_impact_band(local)}"):
            held.add(register)
            if share is not None:
                num[register] += price * share
                den[register] += share
    if not den["current"]:
        return None
    mono = num["current"] / den["current"]
    if (year, month) < (today.year, today.month) and (
        len(held) < len(_REGISTERS_AND_BANDS)
        or not {1, monthrange(year, month)[1]} <= days
    ):
        return None
    return {
        register: num[register] / den[register] if den[register] else mono
        for register in _REGISTERS_AND_BANDS
    }


def _month_source(entry: ConfigEntry, card: SupplierSnapshot) -> RegisterSource | None:
    """The source ``card``'s month is rebuilt on for ``entry`` (:func:`_source_for`),
    or ``None``: a card billed on its own register indices, as parsed
    (:func:`wants_month_registers`) or rebuilt, and a source on the load curve
    it names."""
    if not on_month_registers(entry, card):
        return None
    source = _source_for(entry)
    if source is None or source.blend != getattr(card.energy, "rlp_blend", ""):
        return None
    return source


def resolve_month_registers(
    snap: SupplierSnapshot, entry: ConfigEntry, month: date
) -> SupplierSnapshot:
    """``snap`` with its rates rebuilt on ``month``'s own register indices,
    for an entry :func:`wants_month_registers` answers for, else as it is.

    The energy leg takes the card's formula at each register's RLP-weighted
    mean (``settled_registers``), the dedicated night circuit the night
    register's, as the card prints one figure for both, and is flagged
    ``register_months``: billed as month indexed, each register on its own
    spread. It records no index (``index_realised``), which drops the quarter
    a row was settled on: the month's single index is the day-ahead's mean,
    which the walks work out from the same hours (``_energy_month_spot``),
    as the price history takes it (``price_history.on_day_ahead``). The feed-in
    figures of the variable settlement take the SPP-weighted means the same
    way (``settled_spp_registers``), where the solar profile is held, and
    keep the card's figures where it is not.
    """
    source = _month_source(entry, snap)
    if source is None:
        return snap
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    year, number = month.year, month.month
    indices = source.indices(year, number, solar=False)
    if indices is None:
        return snap
    settled = settled_registers(
        energy, {**indices, "exclusive_night": indices["offpeak"]}
    )
    if settled is None:
        return snap
    resolved = replace(
        snap,
        energy=replace(
            settled,
            quarter_indexed=False,
            month_indexed=True,
            register_months=True,
            index_realised=None,
        ),
    )
    inj = snap.injection
    if inj is None or not settles_registers(inj):
        return resolved
    feed_in = source.indices(year, number, solar=True)
    if feed_in is None:
        return resolved
    return replace(
        resolved,
        injection=settled_spp_registers(
            inj, feed_in, bands=entry.data.get(CONF_REGION) == REGION_WALLONIA
        ),
    )


def on_own_formulas(card: SupplierSnapshot) -> SupplierSnapshot:
    """``card``, rebuilt on its month's register indices, with every register
    that prints a formula of its own at the month's single index, as an entry
    on the card bills it (``cohort_legs._quarter_leg``): Bolt's cards on sheets
    name one index for every meter. For a candidate alone, whose rates are
    billed as they stand: a contract signed earlier reads its register indices
    off this card (:func:`on_indices_of`)."""
    energy = card.energy
    if not isinstance(energy, VariableRates) or not energy.register_months:
        return card
    single = _register_indices(energy).get("current")
    if single is None:
        return card
    rebuilt = settled_energy(energy, single)
    assert isinstance(rebuilt, VariableRates)
    return replace(card, energy=replace(rebuilt, index_realised=energy.index_realised))


def on_indices_of(card: SupplierSnapshot, held: SupplierSnapshot) -> SupplierSnapshot:
    """``card``, a Bolt variable card, with its register rates rebuilt on its
    own formula at the indices ``held``, a card of the month billed, stands
    at, and ``held``'s period and settled index; ``card`` as it is where
    either is not such a card.

    For a card resolved for another month that stands in for the one
    ``held`` is resolved for: a cohort's signing card, or today's card for a
    month no archive holds. Each figure the caller applied to ``card``, its
    VAT basis or its green option, moved its rates and its formula alike, so
    the rebuild keeps them.
    """
    energy, source = card.energy, held.energy
    if not (
        isinstance(energy, VariableRates)
        and isinstance(source, VariableRates)
        and (energy.quarter_indexed or energy.register_months)
        and (source.quarter_indexed or source.register_months)
    ):
        return card
    settled = settled_registers(energy, _register_indices(source))
    if settled is None:
        return card
    return replace(
        card,
        energy=replace(
            settled,
            quarter_indexed=source.quarter_indexed,
            month_indexed=source.month_indexed,
            register_months=source.register_months,
            index_realised=source.index_realised,
        ),
    )


def bills_own_month(
    entry: ConfigEntry, card: SupplierSnapshot | None, month: date
) -> bool:
    """Whether ``month`` of ``card``'s contract is rebuilt for ``entry`` on
    its own register indices and credited its own feed-in figures, so no
    other card's quarter is wanted for it (``snapshot_feed_in``). ``card`` is
    the contract's card as parsed or as resolved."""
    source = None if card is None else _month_source(entry, card)
    return source is not None and source.gives_both(month)


def register_stamp(coordinator: Any) -> RegisterSource | None:
    """The source the coordinator's card is resolved on (:func:`_source_for`
    of its entry, the tick's ``month_register_source``), which stands for as
    long as its inputs do and compares by identity, so a tick that moved them
    resolves the card again; ``None`` where no card of its is rebuilt."""
    raw = getattr(coordinator, "_snapshot_raw", None)
    if raw is None or not wants_month_registers(coordinator.entry, raw):
        return None
    return _source_for(coordinator.entry)
