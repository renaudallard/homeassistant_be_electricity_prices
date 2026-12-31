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

"""The Synergrid load and production profiles, and the means they weight.

Two annual workbooks published per DSO blend, shared across every entry that
names the same blend and persisted so a restart does not re-download tens of
megabytes. What they buy is a weighted monthly mean: a household on an
RLP-indexed card is not billed the plain average of the month's spots but
the average weighted by when a Belgian home actually draws power.

Note the deliberate name shadows: the module-level _rlp_weighted_month_mean
and _spp_weighted_month_mean in spot_stats and the methods of the same names
here. They are imported plainly rather than aliased so the call sites read
unchanged.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import CONF_CONTRACT, CONF_REGION, CONF_SUPPLIER, DOMAIN
from .migrating_store import _MigratingStore
from .month_registers import RegisterSource, registers_for
from .providers import EnergyRates, SupplierSnapshot
from .providers.base import SupplierExtractor
from .snapshot_months import month_row
from .snapshot_store import cached_month_card
from .spot_stats import (
    _energy_is_rlp_indexed,
    _rlp_blend_for,
    _rlp_weighted_month_mean,
    _spp_weighted_month_mean,
)
from .synergrid import (
    RLP_BLENDS,
    RlpWeights,
    SppWeights,
    fetch_spp_weights,
)
from .synergrid_rlp import fetch_rlp_blends

_LOGGER = logging.getLogger(__name__)


def month_rlp_blend(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    snapshot: SupplierSnapshot | None,
    energy: EnergyRates,
    start: date,
    end: date,
) -> str | None:
    """The load profile blend the months from ``start`` to ``end`` are indexed
    on, or None: the one ``energy``, the leg priced today, names, else that of
    a month billed on a card naming one.

    Luminus moved BasicFlex off the weighted Belpex on its November 2026 card,
    and no card prints October's index: without the profile October went to
    the plain mean from 1 November. Read off the month cards held, today's
    ``snapshot`` standing in for a month without one, as the walk bills them:
    a caller that can wait reads them first.
    """
    if _energy_is_rlp_indexed(energy):
        return _rlp_blend_for(energy)
    month = start.replace(day=1)
    while month <= end:
        card = (
            cached_month_card(
                hass,
                data[CONF_SUPPLIER],
                data[CONF_CONTRACT],
                data.get(CONF_REGION, ""),
                month,
            )
            or snapshot
        )
        leg = None if card is None else card.energy
        if _energy_is_rlp_indexed(leg) and getattr(leg, "index_realised", None) is None:
            return _rlp_blend_for(leg)
        month = (month + timedelta(days=32)).replace(day=1)
    return None


async def month_index_weights(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    entry: ConfigEntry,
    snapshot: SupplierSnapshot,
    start: date,
    end: date,
    held: Callable[[str], RlpWeights | None],
) -> RlpWeights | None:
    """The load curve the months of ``contract`` from ``start`` to ``end`` are
    indexed on (:func:`month_rlp_blend`), as ``held`` gives it by blend, for a
    walk that is not the entry's own: an earlier contract's, or a card a
    comparison quotes.

    That index belongs to the card, not to the household: Eneco's Belpex-RLP-M
    is the equal mean of the three regional curves, energie.be's Belpex_RLP the
    column-weighted one, Energy Knights' and Trevion's the Fluvius curve alone,
    and all of them sit in one Flanders ranking. ``None`` where no card names
    one or nothing holds it, which leaves the walk the household's own curve,
    or the plain mean where the entry holds none.

    Where ``snapshot``, the card priced today, names none, the months' cards
    are read first, which the walk handed this curve reads after it.
    """
    region = entry.data.get(CONF_REGION, "")
    month = start.replace(day=1)
    while month <= end and not _energy_is_rlp_indexed(snapshot.energy):
        await month_row(hass, session, extractor, contract, region, month, entry)
        month = (month + timedelta(days=32)).replace(day=1)
    data = {CONF_SUPPLIER: extractor.id, CONF_CONTRACT: contract, CONF_REGION: region}
    blend = month_rlp_blend(hass, data, snapshot, snapshot.energy, start, end)
    return held(blend) if blend else None


class _ProfilesMixin:
    """Mixed into _SpotsMixin."""

    # State the concrete class owns, declared as BARE annotations with no
    # value: a valued class attribute would change hasattr() and instance-dict
    # behaviour. __init__ over there is what actually creates these.
    _rlp_blend: str
    _walk_rlp_blend: str | None
    _rlp_blend_weights: dict[str, RlpWeights]
    _rlp_failed_at: datetime | None
    _rlp_fetched_at: datetime | None
    _rlp_weights: Any
    _rlp_weights_year: int | None
    _session: aiohttp.ClientSession
    _spp_failed_at: datetime | None
    _spp_fetched_at: datetime | None
    _spp_weights: Any
    _spp_weights_year: int | None
    _historical_spots: dict[datetime, float]
    _spot_generation: int
    _register_merged: tuple[tuple[Any, ...], dict[datetime, float]] | None
    _tick_spots: dict[datetime, float]
    hass: HomeAssistant

    if TYPE_CHECKING:
        # Provided by the spots mixin, which extends this one, so it is
        # declared for the type checker: inheriting it back would be a cycle.
        def _billable_spots(
            self, extra_spots: dict[datetime, float]
        ) -> dict[datetime, float]: ...

    async def _shared_profile(
        self,
        kind: str,
        year: int,
        blend: str,
        refresh_days: int,
        fetch: Any,
        *args: Any,
    ) -> tuple[Any, datetime]:
        """Fetch one Synergrid profile at most once per process, per key.

        The running year's callers own their own freshness and back-off
        state, which is per entry and persisted; this layer is only about not
        downloading the same national curve twice. A cached row is re-used
        while it is younger than the caller's own refresh window, so a second
        entry starting a month later still gets a fresh file rather than the
        first entry's. A closed year's row is re-used whatever its age, and a
        failed download of that year waits (``_row_stands``,
        ``_failed_lately``), since nothing else backs it off.

        The lock is what makes the deferral in ``_update_body`` safe: several
        entries schedule their background fill at the same moment, and without
        it a Raspberry Pi would run N downloads and N xlsb parses at once.
        """
        key = (kind, year, blend)
        cache = _profile_cache(self.hass)
        now = dt_util.utcnow()
        closed = year < dt_util.now().year
        async with _profile_lock(self.hass, key):
            row = cache.get(key)
            if row is not None and _row_stands(closed, row[1], now, refresh_days):
                # Handed back with the row's own stamp: the caller stamped an
                # adopted row as fetched today, so a row adopted on its 29th
                # day was held for 30 more and a revised profile reached that
                # entry a month late.
                return row[0], row[1]
            if closed and _failed_lately(self.hass, key, now):
                return {}, now
            weights = await fetch(self._session, *args)
            _note_fetch(self.hass, key, now, complete=bool(weights))
            if weights:
                cache[key] = (weights, now)
                await _save_profile_cache(self.hass)
            return weights, now

    async def _ensure_spp_weights(self) -> None:
        """Refresh the Synergrid SPP profile for the current year if stale.

        Only called for an entry whose injection is SPP-weighted (a card
        indexed on Belpex_SPP, or a custom entry that opted in). The ex-ante
        file is revised in-year, so re-fetch monthly. Soft-fail: on error keep
        whatever we already have (the opt-in caller then degrades to the plain
        arithmetic mean, an SPP-indexed card to its printed indicative) and
        back off ``_SPP_RETRY_TTL`` so a persistent failure
        doesn't re-download the 52 MB workbook every tick. Holding nothing,
        as after a restart, it takes the newest year the shared store keeps
        (``_stored_year``).
        """
        now = dt_util.utcnow()
        year = dt_util.now().year
        fresh = (
            self._spp_weights_year == year
            and self._spp_fetched_at is not None
            and (now - self._spp_fetched_at) < timedelta(days=_SPP_REFRESH_DAYS)
        )
        if fresh:
            return
        if (
            self._spp_failed_at is not None
            and (now - self._spp_failed_at) < _SPP_RETRY_TTL
        ):
            return
        weights, fetched_at = await self._shared_profile(
            "spp", year, "", _SPP_REFRESH_DAYS, fetch_spp_weights, year
        )
        if weights:
            self._spp_weights = weights
            self._spp_weights_year = year
            self._spp_fetched_at = fetched_at
            self._spp_failed_at = None
        else:
            self._spp_failed_at = now
            stored = _stored_year(self.hass, "spp", year, "")
            if not self._spp_weights and stored is not None:
                cache = _profile_cache(self.hass)
                self._spp_weights, self._spp_fetched_at = cache[("spp", stored, "")]
                self._spp_weights_year = stored

    async def _shared_rlp_blends(
        self, year: int
    ) -> tuple[dict[str, RlpWeights], dict[str, datetime]]:
        """Every RLP blend for ``year``, downloaded at most once per process.

        The sibling of :meth:`_shared_profile` for the one profile that has
        more than one reduction. All of them come out of a single download and
        a single workbook read (``fetch_rlp_blends``), so holding the two the
        entry does not itself bill on costs a few seconds of CPU rather than
        another 3,4 MB. The compare page needs them: it prices foreign cards,
        and a card is billed on the index its own card names.

        One lock for the file rather than one per blend, so two entries
        starting together still share the single download. A closed year's
        rows stand whatever their age and its failed download waits, as in
        :meth:`_shared_profile`.
        """
        cache = _profile_cache(self.hass)
        now = dt_util.utcnow()
        closed = year < dt_util.now().year
        key = ("rlp", year, "")
        async with _profile_lock(self.hass, key):
            held: dict[str, RlpWeights] = {}
            stamps: dict[str, datetime] = {}
            missing: list[str] = []
            for blend in RLP_BLENDS:
                row = cache.get(("rlp", year, blend))
                if row is not None and _row_stands(
                    closed, row[1], now, _RLP_REFRESH_DAYS
                ):
                    held[blend] = row[0]
                    stamps[blend] = row[1]
                else:
                    missing.append(blend)
            if missing and not (closed and _failed_lately(self.hass, key, now)):
                fetched = await fetch_rlp_blends(self._session, year, missing)
                _note_fetch(
                    self.hass, key, now, complete=all(b in fetched for b in missing)
                )
                for blend, weights in fetched.items():
                    cache[("rlp", year, blend)] = (weights, now)
                    held[blend] = weights
                    stamps[blend] = now
                if fetched:
                    await _save_profile_cache(self.hass)
            return held, stamps

    async def _ensure_rlp_weights(self, blend: str = "distinct") -> None:
        """Refresh the Synergrid RLP profile for the current year if stale.

        Called for an entry whose ENERGY leg resolves against the RLP-weighted
        month mean (Eneco Flex on the distinct-curve mean, Energy Knights on
        the Fluvius curve, energie.be on the column mean) and for every entry
        on the compensation regime, whose yearly net is spread over the year by
        the profile. ``blend`` names the entry's own reduction, which is the one
        every sensor beside it reads; the others come off the same read and are
        held for the compare page. Soft-fail like the SPP profile: on error keep
        what is held, back off ``_RLP_RETRY_TTL``, and the caller prices the
        plain mean, or the metered slices, meanwhile. Holding nothing for the
        blend, as after a restart, it takes the newest year the shared store
        keeps (``_stored_year``).
        """
        now = dt_util.utcnow()
        year = dt_util.now().year
        fresh = (
            self._rlp_weights_year == year
            and self._rlp_blend == blend
            and self._rlp_fetched_at is not None
            and (now - self._rlp_fetched_at) < timedelta(days=_RLP_REFRESH_DAYS)
        )
        if fresh:
            return
        if (
            self._rlp_blend == blend
            and self._rlp_failed_at is not None
            and (now - self._rlp_failed_at) < _RLP_RETRY_TTL
        ):
            return
        held, stamps = await self._shared_rlp_blends(year)
        if held.get(blend):
            self._rlp_blend_weights = held
            self._rlp_weights = held[blend]
            self._rlp_weights_year = year
            self._rlp_blend = blend
            # The row's own stamp, not now (see _shared_profile).
            self._rlp_fetched_at = stamps[blend]
            self._rlp_failed_at = None
        else:
            self._rlp_failed_at = now
            stored = _stored_year(self.hass, "rlp", year, blend)
            if not (self._rlp_blend == blend and self._rlp_weights) and (
                stored is not None
            ):
                cache = _profile_cache(self.hass)
                self._rlp_blend_weights = {
                    b: row[0]
                    for b in RLP_BLENDS
                    if (row := cache.get(("rlp", stored, b))) is not None and row[0]
                }
                self._rlp_weights, self._rlp_fetched_at = cache[("rlp", stored, blend)]
                self._rlp_weights_year = stored
                self._rlp_blend = blend

    def rlp_weights_for_blend(self, blend: str) -> RlpWeights | None:
        """The held RLP curve for ``blend``, or ``None`` when it is not held.

        A card is billed on the index its own card names, so the compare page
        asks for the blend of the side it is pricing rather than reading the
        entry's own. ``None`` means this process has not loaded that reduction.
        A yearly figure then falls back to the plain arithmetic mean exactly as
        an entry with no profile at all does: a foreign blend is a different
        index, not a coarser one, and standing in for it understates or
        overstates that card alone. A walk of the days billed takes the
        household's own curve, where the entry holds one
        (:func:`month_index_weights`).

        The entry's own blend answers from ``_rlp_weights`` when the map has
        not been filled, so asking for it is never worse than reading that
        attribute directly.
        """
        held = self._rlp_blend_weights.get(blend)
        if not held and blend == self._rlp_blend:
            held = self._rlp_weights
        return held or None

    def walk_index_weights(self) -> RlpWeights | None:
        """The curve the entry's own months are indexed on as the last tick
        found it (:func:`month_rlp_blend`), or ``None``: what its walks take
        beside the load shape a net is spread over."""
        blend = self._walk_rlp_blend
        return self.rlp_weights_for_blend(blend) if blend else None

    async def rlp_weights_for_year(self, year: int, blend: str) -> RlpWeights | None:
        """The ``blend`` curve a month of ``year`` is weighted on: that year's
        own for a year before the one held, else the one held.

        The curve is keyed by local (month, day, hour) without its year, and a
        load profile follows its year's calendar: on 2026's curve the days of
        2025 took another weekday's weight, and their months' indices moved
        by 0,3 to 7,8% by blend. A backfill reaching into an earlier year
        therefore fetches that year's file, as the Brugel and Fluvius readers
        fetch a past year's sheet. The held curve is the running year's, or
        the newest the store keeps while Synergrid has not published that one
        (``_stored_year``), and stands in for a later year and for an earlier
        one whose file cannot be had. An earlier year's row stands whatever
        its age, since its file no longer changes (``_row_stands``).
        """
        curve, _own = await self.rlp_year_curve(year, blend)
        return curve

    async def rlp_year_curve(
        self, year: int, blend: str
    ) -> tuple[RlpWeights | None, bool]:
        """:meth:`rlp_weights_for_year`'s curve, and whether it is ``year``'s
        own rather than the held one standing in, for a caller that says
        which years were weighted on another year's weekdays."""
        held = self.rlp_weights_for_blend(blend)
        if self._rlp_weights_year is None or year >= self._rlp_weights_year:
            return held, held is not None and year == self._rlp_weights_year
        curves, _stamps = await self._shared_rlp_blends(year)
        own = curves.get(blend)
        return (own, True) if own else (held, False)

    def rlp_weights_held_for_year(self, year: int) -> RlpWeights | None:
        """The entry's blend of ``year``'s load curve as the installation
        holds it, or ``None``, downloading nothing.

        For the hourly tick's walk of a first contract year that began the
        year before (``first_year._year_pieces``): the shared store keeps that
        year's curve (``_kept_year``), and :meth:`rlp_weights_for_year`, which
        a backfill asks, would download a year the store does not hold, and
        retry that download twice a day while it cannot be had.
        """
        if year == self._rlp_weights_year:
            return self._rlp_weights or None
        row = _profile_cache(self.hass).get(("rlp", year, self._rlp_blend))
        return row[0] if row is not None and row[0] else None

    async def spp_weights_for_year(self, year: int) -> SppWeights | None:
        """The solar curve the hours of ``year`` are weighted on: that year's
        own for a year before the one held, else the one held.

        Keyed by UTC (month, day, hour) without its year, like the load
        profile (:meth:`rlp_weights_for_year`), and Synergrid estimates the
        curve again every year: on 2026's the months of 2025 came out 0,01 to
        0,14 EUR/MWh off the Belpex-SPP-M Energy Knights published, which
        2025's own reproduces to 0,004. The held curve stands in for a later
        year and for an earlier one whose file cannot be had or read.
        """
        curve, _own = await self.spp_year_curve(year)
        return curve

    async def spp_year_curve(self, year: int) -> tuple[SppWeights | None, bool]:
        """:meth:`spp_weights_for_year`'s curve, and whether it is ``year``'s
        own rather than the held one standing in."""
        held: SppWeights | None = self._spp_weights or None
        if self._spp_weights_year is None or year >= self._spp_weights_year:
            return held, held is not None and year == self._spp_weights_year
        weights, _stamp = await self._shared_profile(
            "spp", year, "", _SPP_REFRESH_DAYS, fetch_spp_weights, year
        )
        return (weights, True) if weights else (held, False)

    def quoted_rlp_weights(self, blend: str) -> RlpWeights | None:
        """The RLP curve a comparison weights a card's index by, or ``None``.

        :meth:`rlp_weights_for_blend` first, so a card on the entry's own blend
        is priced on what its sensors read. A blend the entry does not hold is
        taken from the installation: every curve any entry fetched, and the
        ones the nightly ranking fetches (:meth:`fetch_quoted_profiles`), are
        kept in one cache and store for all of them. An entry whose own card
        names no RLP index holds none, and every RLP-indexed card on its
        comparison pages fell back to the plain mean: 14 to 28 EUR a year low
        at October 2026's prices.
        """
        return self.rlp_weights_for_blend(blend) or _held_curve(self.hass, "rlp", blend)

    def month_register_source(self) -> RegisterSource:
        """The tick's register source (``month_registers``): the hours it bills
        the running month's index on, the cache with the curve it fetched
        (``_billable_spots``, the ``elif rlp_weighted`` mean of
        ``_tick_month_means``), and the curves it weighs them on, the
        entry's own: none while it holds none, as after a restart, when the
        tick takes the plain mean and the card is not rebuilt."""
        spots, today = self._register_hours()
        return registers_for(
            spots,
            today,
            self._rlp_weights or None,
            self._spp_weights or None,
            self._rlp_blend,
        )

    def _register_hours(self) -> tuple[dict[datetime, float], date]:
        """The tick's billed hours and the day, merged again only when the
        cache's generation or size, the tick's curve or the day moved: a merge
        of a year is about 24 ms of a Raspberry Pi 4, and a tick that resolves
        its card again asks for these a dozen times."""
        today = dt_util.now().date()
        stamp = (
            self._spot_generation,
            len(self._historical_spots),
            frozenset(self._tick_spots.items()),
            today,
        )
        if self._register_merged is None or self._register_merged[0] != stamp:
            self._register_merged = (stamp, self._billable_spots(self._tick_spots))
        return self._register_merged[1], today

    def quoted_spp_weights(self) -> SppWeights | None:
        """The solar curve a comparison credits an SPP-indexed feed-in on, or
        ``None``: the entry's own, else the installation's, as
        :meth:`quoted_rlp_weights` does for the load profile."""
        held: SppWeights | None = self._spp_weights or _held_curve(self.hass, "spp", "")
        return held

    async def fetch_quoted_profiles(self, *, spp: bool) -> None:
        """Fetch the curves the nightly ranking weights other cards' indices on.

        Every RLP blend, which is one download and one workbook read, and the
        solar curve when ``spp``, which only a household on the injection
        tariff is credited on. Kept for the whole installation and refreshed
        by the same monthly rule as an entry's own (:meth:`_shared_profile`),
        so a night whose curves are fresh fetches nothing. The comparison
        dialog never calls this and reads what is held: a download of up to
        52 MB has no place behind a page someone is waiting on. Never raises;
        a failure leaves the rows on what is held.
        """
        year = dt_util.now().year
        try:
            await self._shared_rlp_blends(year)
            if spp:
                await self._shared_profile(
                    "spp", year, "", _SPP_REFRESH_DAYS, fetch_spp_weights, year
                )
        except Exception as err:  # the ranking still prices without them
            _LOGGER.debug("Synergrid profiles for the ranking unavailable: %s", err)

    def _rlp_weighted_month_mean(
        self,
        year: int,
        month: int,
        extra_spots: dict[datetime, float],
        blend: str | None = None,
    ) -> float | None:
        """RLP-weighted mean of the delivery month's Day-Ahead spots, or None.

        Weights each hourly price by the residential load profile's share for
        its local clock hour, which is Eneco's Belpex-RLP-M. Same
        local-delivery-month filter as :meth:`_monthly_spot_mean`; ``None``
        when the profile or the month's spots are unavailable, and the caller
        falls back to the plain mean.

        ``blend`` names which reduction to weight by, for a caller pricing a
        card other than the entry's own; the default is the entry's.
        """
        weights = (
            self._rlp_weights if blend is None else self.rlp_weights_for_blend(blend)
        )
        if not weights:
            return None
        return _rlp_weighted_month_mean(
            self._billable_spots(extra_spots), weights, year, month
        )

    def _spp_weighted_month_mean(
        self, year: int, month: int, extra_spots: dict[datetime, float]
    ) -> float | None:
        """SPP-weighted mean of the delivery month's Day-Ahead spots, or None.

        Weights each hourly price by the Synergrid solar production profile so
        the injection index matches an SPP-indexed contract. Uses the same
        local-delivery-month filter as :meth:`_monthly_spot_mean`. Returns
        ``None`` (caller falls back to the plain mean) when the profile or the
        month's spots are unavailable.
        """
        if not self._spp_weights:
            return None
        return _spp_weighted_month_mean(
            self._billable_spots(extra_spots), self._spp_weights, year, month
        )


def _profile_cache(
    hass: HomeAssistant,
) -> dict[tuple[str, int, str], tuple[Any, datetime]]:
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_PROFILE_CACHE_KEY, {})  # type: ignore[no-any-return]


def _held_curve(
    hass: HomeAssistant, kind: str, blend: str
) -> dict[tuple[int, int, int], float] | None:
    """The newest curve of ``kind`` and ``blend`` the installation holds, up to
    the running year, or ``None``: the year an entry falls back on when its own
    fetch fails (``_stored_year``)."""
    year = _stored_year(hass, kind, dt_util.now().year, blend)
    if year is None:
        return None
    weights: dict[tuple[int, int, int], float] = _profile_cache(hass)[
        (kind, year, blend)
    ][0]
    return weights


def _stored_year(hass: HomeAssistant, kind: str, year: int, blend: str) -> int | None:
    """The newest year up to ``year`` the shared store holds a curve for.

    Whatever its age: this is only read after a download failed with nothing
    held. A process that never restarted keeps the curve it last fetched, so
    a restarted one has to find the same curve rather than drop to the plain
    mean, and Synergrid has moved each year's file so far, which made the
    first restart of a new year lose last year's curve though the store still
    had it. The caller keeps that year as the one held, so its freshness
    check goes on asking for the current one.
    """
    years = [
        held_year
        for (k, held_year, b), row in _profile_cache(hass).items()
        if k == kind and b == blend and held_year <= year and row[0]
    ]
    return max(years, default=None)


def _row_stands(
    closed: bool, stamp: datetime, now: datetime, refresh_days: int
) -> bool:
    """Whether a held row is used without asking Synergrid again: a closed
    year's whatever its age, else one younger than ``refresh_days``.

    A year's file is revised while it runs and not after. Refreshed on the
    running year's monthly rule, the curve of the year before was downloaded
    again each month a backfill or bill_cost reached into it, and a failed
    download set the held row aside for the running year's curve, whose
    weekdays are not that year's.
    """
    return closed or now - stamp < timedelta(days=refresh_days)


def _failed_lately(
    hass: HomeAssistant, key: tuple[str, int, str], now: datetime
) -> bool:
    """Whether the download of profile ``key`` failed within
    ``_CLOSED_YEAR_RETRY_TTL``. Read for a closed year only: nothing else
    backs that download off, while the running year's is backed off per
    entry (``_rlp_failed_at``, ``_spp_failed_at``)."""
    failed = _profile_failures(hass).get(key)
    return failed is not None and now - failed < _CLOSED_YEAR_RETRY_TTL


def _note_fetch(
    hass: HomeAssistant, key: tuple[str, int, str], now: datetime, *, complete: bool
) -> None:
    """Remember a download of profile ``key`` that came back short, or forget
    the last one once a download brings everything asked for."""
    failures = _profile_failures(hass)
    if complete:
        failures.pop(key, None)
    else:
        failures[key] = now


def _profile_failures(
    hass: HomeAssistant,
) -> dict[tuple[str, int, str], datetime]:
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_PROFILE_FAILED_KEY, {})  # type: ignore[no-any-return]


def _profile_lock(hass: HomeAssistant, key: tuple[str, int, str]) -> asyncio.Lock:
    """One lock per profile so concurrent entries fetch it once, not N times."""
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    locks: dict[tuple[str, int, str], asyncio.Lock] = bucket.setdefault(
        _PROFILE_LOCKS_KEY, {}
    )
    if key not in locks:
        locks[key] = asyncio.Lock()
    return locks[key]


def _profile_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """The one file both Synergrid profiles are kept in.

    Per HASS, not per entry, because the curves are national: every entry that
    wants one wants the same bytes. They used to ride the per-entry cache, then
    rewritten whole on every hourly tick, so a 193 KB curve that changes once
    a month was written 24 times a day, once per entry that held it. With three
    RLP blends kept for the compare page that had reached 771 KB a tick and 18 MB
    a day on hardware that is usually a Raspberry Pi writing to an SD card.

    Here it is written only when a profile is actually fetched, which is monthly,
    and shared rather than copied per entry.
    """
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    store = bucket.get(_PROFILE_STORE_KEY)
    if store is None:
        store = _MigratingStore(hass, _PROFILE_STORE_VERSION, f"{DOMAIN}_profiles")
        bucket[_PROFILE_STORE_KEY] = store
    return store


async def _load_profile_cache(hass: HomeAssistant) -> None:
    """Fill the in-process cache from the shared store, once per HASS.

    Under a lock, because entries load in parallel: without it the second entry
    reads the flag before the first has finished reading the file, finds an
    empty cache, and seeds its own legacy blob over rows the store was about to
    supply. The same curve either way, but the stamps differ.
    """
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    async with _profile_lock(hass, ("store", 0, "")):
        if bucket.get(_PROFILE_LOADED_KEY):
            return
        blob = await _profile_store(hass).async_load()
        # Only once read: a setup cancelled meanwhile leaves it to the next.
        bucket[_PROFILE_LOADED_KEY] = True
        if not blob:
            return
        cache = _profile_cache(hass)
        for row in blob.get("profiles", []):
            try:
                key = (str(row["kind"]), int(row["year"]), str(row["blend"]))
                fetched = datetime.fromisoformat(str(row["fetched_at"]))
            except (KeyError, TypeError, ValueError):
                continue
            weights = _parse_curve(row.get("weights"))
            if weights and key not in cache and _kept_year(key[1]):
                cache[key] = (weights, fetched)


def _kept_year(year: int) -> bool:
    """Whether a curve for ``year`` is still worth keeping.

    The running year's, and the previous one's for ``_stored_year`` to fall
    back on while the new year's file is not published. Nothing reads an
    older one, and each year is about 0,77 MB in the shared file and in
    memory.
    """
    return year >= dt_util.now().year - 1


async def _save_profile_cache(hass: HomeAssistant) -> None:
    """Write the cache back. Called after a fetch, so monthly rather than
    hourly; the rows are national and there is one file for all entries.
    Years no longer kept are dropped first."""
    cache = _profile_cache(hass)
    for key in [key for key in cache if not _kept_year(key[1])]:
        del cache[key]
    await _profile_store(hass).async_save(
        {
            "profiles": [
                {
                    "kind": kind,
                    "year": year,
                    "blend": blend,
                    "fetched_at": fetched.isoformat(),
                    "weights": {
                        ",".join(str(x) for x in slot): value
                        for slot, value in weights.items()
                    },
                }
                for (kind, year, blend), (weights, fetched) in cache.items()
                if weights
            ]
        }
    )


async def async_remove_profile_store(hass: HomeAssistant) -> None:
    """Delete the shared file and forget what was read from it.

    For the removal of the last entry: nothing else ever deletes it, and the
    curves are national, so an entry added later downloads them again.
    """
    await _profile_store(hass).async_remove()
    bucket: dict[str, Any] = hass.data.get(DOMAIN, {})
    for key in (
        _PROFILE_CACHE_KEY,
        _PROFILE_LOADED_KEY,
        _PROFILE_STORE_KEY,
        _PROFILE_FAILED_KEY,
    ):
        bucket.pop(key, None)


def _parse_curve(raw: Any) -> dict[tuple[int, ...], float]:
    """One persisted curve back into slot-keyed weights, skipping bad rows."""
    out: dict[tuple[int, ...], float] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, (int, float)):
            continue
        try:
            out[tuple(int(x) for x in key.split(","))] = float(value)
        except ValueError:
            continue
    return out


def _seed_profile_cache(hass: HomeAssistant, kind: str, blob: dict[str, Any]) -> bool:
    """Adopt a profile from a per-entry blob written before the shared store.

    Carried for one release so an upgrade does not re-download what the entry
    already had. Two shapes have been written: one curve under ``weights``, and
    from 0.23.2 one per blend under ``blends``. Nothing writes either any more.

    A curve already in the cache wins, since that one came from the shared store
    and is what the whole installation agreed on; several entries seed this from
    their own blobs. Returns whether anything was added, so the caller can write
    the shared store once and stop the next restart from downloading again.
    """
    year = blob.get("year")
    fetched = blob.get("fetched_at")
    if not isinstance(year, int):
        return False
    try:
        stamp = datetime.fromisoformat(str(fetched))
    except (TypeError, ValueError):
        return False
    curves: dict[str, Any] = {}
    blends = blob.get("blends")
    if isinstance(blends, dict):
        curves = blends
    else:
        blend = blob.get("blend")
        curves = {blend if isinstance(blend, str) else "": blob.get("weights")}
    cache = _profile_cache(hass)
    seeded = False
    for blend, raw in curves.items():
        if not isinstance(blend, str):
            continue
        weights = _parse_curve(raw)
        if weights and (kind, year, blend) not in cache:
            cache[(kind, year, blend)] = (weights, stamp)
            seeded = True
    return seeded


# The Synergrid ex-ante SPP profile is revised within the year, so re-fetch the
# 52 MB workbook at most this often (weights survive restarts in _profile_store).
_SPP_REFRESH_DAYS = 30
# Back off this long after a failed SPP fetch so a persistent problem (e.g. the
# new-year file not yet published) doesn't re-download 52 MB every hourly tick.
_SPP_RETRY_TTL = timedelta(hours=12)
# The RLP profile is one estimated curve per year, revised rarely; the same
# monthly refresh and failure back-off as the SPP profile apply.
_RLP_REFRESH_DAYS = 30
_RLP_RETRY_TTL = timedelta(hours=12)
# A closed year's failed download waits as long before it is tried again
# (_failed_lately): nothing per entry backs it off, and a backfill or a
# bill_cost call reaching into a year that could not be had tried again on
# every call, up to 52 MB at a time for the solar profile.
_CLOSED_YEAR_RETRY_TTL = timedelta(hours=12)
# One Synergrid profile serves every entry: it is a national curve, keyed by
# year (and, for the RLP, by DSO blend), with nothing per-household in it.
# Each coordinator used to download and parse its own copy: 18 s for the
# 3,4 MB RLP workbook on a Raspberry Pi, and deferring that fetch to a
# background task made it worse rather than better, because every entry then
# started its copy at the same moment instead of one after another. Rows carry
# the instant they were fetched so the freshness rule below is applied to the
# row and a stale one is not handed on.
_PROFILE_CACHE_KEY = "synergrid_profile_cache"
_PROFILE_LOCKS_KEY = "synergrid_profile_locks"
_PROFILE_STORE_KEY = "synergrid_profile_store"
_PROFILE_LOADED_KEY = "synergrid_profile_loaded"
# When a download of each profile last came back short, kept in memory only:
# a restart may ask again at once.
_PROFILE_FAILED_KEY = "synergrid_profile_failed"
# Bumped only if the row shape below changes; a blob from an older version is
# dropped (_MigratingStore) and the profiles are downloaded again, which costs
# one file.
_PROFILE_STORE_VERSION = 1
