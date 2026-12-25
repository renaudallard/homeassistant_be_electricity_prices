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

"""What this year so far cost the household, and would have on another contract.

Both comparison pages show the two side by side, so both read them here. The
own year is the one the current_year_cost sensor bills. Another contract's is
right or left out: a month whose card or whose index is not held still makes a
figure, tens of euro out beside rows that are right, so both are asked of every
month before the year is walked, and what is missing is handed back for the
page to say.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cohort_legs import month_index_leg
from .compare_household import _HouseholdMixin
from .compare_inputs import (
    _coordinator_rlp_weights,
    _coordinator_spp_weights,
    _keyless_stale_spots,
    _needs_missing_spots,
    _own_rlp_index_weights,
    _sells_export,
    _spots_cover,
)
from .compare_table import YTD_NO_CARD, YTD_NO_INDEX
from .const import (
    CONF_CONTRACT,
    CONF_DSO,
    CONF_REGION,
    CONF_SUPPLIER,
    SUPPLIER_CUSTOM,
)
from .coordinator_profiles import month_index_weights
from .injection import _injection_is_spot_formula
from .month_registers import registers_from, walk_registers
from .pricing import MeterType
from .providers import get as get_extractor
from .providers._rates import DynamicRates, SpotMonthlyRates
from .providers._settle import _leg_settled, credits_registers
from .providers.base import SupplierExtractor, SupplierSnapshot
from .spot_stats import (
    _injection_on_month_mean,
    index_window_start,
    own_day_ahead,
    quarter_start,
)
from .synergrid import RlpWeights, SppWeights

# A day-ahead cache and the quarters of its hours.
YearSpots = tuple[dict[datetime, float], dict[datetime, list[float]]]


def _next_month(month: date) -> date:
    """The first day of the month after ``month``'s."""
    return (month.replace(day=1) + timedelta(days=32)).replace(day=1)


def _index_held(
    card: SupplierSnapshot,
    start: date,
    today: date,
    spots: Mapping[datetime, float],
    load: RlpWeights | None,
    solar: SppWeights | None,
    *,
    sells: bool,
) -> bool:
    """Whether the days of ``card``'s month from ``start`` can be billed on
    what the card bills them on: a price it states, the value its month or
    quarter settled at, or else the day-ahead of every day of that period so
    far, weighed by the Synergrid curve the card names.

    ``sells`` is whether the household sells its export: the feed-in index
    moves no other bill.
    """
    month = start.replace(day=1)
    after = min(today, _next_month(month))
    energy = card.energy
    leg = month_index_leg(card) or energy
    if not _leg_settled(energy):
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
            if not _spots_cover(spots, first, until) or (leg.rlp_indexed and not load):
                return False
        elif getattr(energy, "rlp_indexed", False):
            # An index named and no formula printed to put on it: the rate is
            # an earlier month's and nothing says this one's (Mega's pro Smart
            # Flex in Flanders since October 2026).
            return False
    inj = card.injection
    if not sells or inj is None:
        return True
    if _injection_is_spot_formula(inj, energy) and not isinstance(
        energy, SpotMonthlyRates
    ):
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


class _YearMixin(_HouseholdMixin):
    """Mixed into _SweepEngine."""

    def held_day_ahead(self, hh: Any, coord: Any) -> YearSpots:
        """The day-ahead the household holds, for another contract's year.

        Read rather than fetched: the coordinator maintains a year of it for
        any entry whose own pricing needs it, it is the Belgian day-ahead
        whoever the supplier, and a year of it is not a page's to download.
        Read as none where an entry with no source stopped bringing it up to
        date (``_keyless_stale_spots``), asked from the first day of the
        window's quarter, which an index of the month or the quarter the
        window opens in reads from."""
        spots = dict(getattr(coord, "_historical_spots", None) or {})
        quarters = dict(getattr(coord, "_historical_spot_quarters", None) or {})
        if _keyless_stale_spots(
            self.config_entry.data, spots, quarter_start(hh.ytd_from), hh.today_local
        ):
            return {}, {}
        return spots, quarters

    async def own_year(self, hh: Any, coord: Any) -> tuple[float | None, str]:
        """The household's own year as the current_year_cost sensor prices it,
        and ``YTD_NO_CARD`` where a month of it is billed on another month's
        card for want of its own.

        The entry's contract from the day it started, plus the contracts it
        held before it in the window, on the entry's own day-ahead: never on
        what the page fetched with a typed key, which the sensor cannot see.
        ``None`` and ``YTD_NO_INDEX`` where its feed-in follows the spot per
        slot and the entry holds none of it: the sensor's figure is then a
        solar home's bill with no solar in it, beside figures that have theirs.
        """
        from .contract_periods import current_period_start, with_previous_contracts
        from .snapshot_months import archived_months_present
        from .ytd_cost import _compute_current_year_cost

        current = self.config_entry.data
        today = hh.today_local
        spots = own_day_ahead(
            current, dict(getattr(coord, "_historical_spots", None) or {})
        )
        # Judged on the raw card the walk is handed, so the two agree: the
        # cohort splice can turn a spot-monthly leg into a variable one, which
        # answers "no spots needed" for a walk that still needs them.
        if _needs_missing_spots(hh.raw_snapshot, hh.quote_entry, spots):
            return None, YTD_NO_INDEX
        session = async_get_clientsession(self.hass)
        started = current_period_start(current, hh.ytd_from)
        own = await _compute_current_year_cost(
            self.hass,
            session,
            get_extractor(current[CONF_SUPPLIER]),
            # The raw card, which is what the coordinator hands the same
            # function. Handing it the cohort-spliced one is not idempotent,
            # for all that it resolves the cohort itself: the splice has
            # already turned a spot-monthly leg into a variable one, so the
            # month-indexed re-price finds nothing to do and every past month
            # falls back to the figure its card printed, the previous month's
            # index.
            hh.raw_snapshot,
            hh.quote_entry,
            historical_spots=spots,
            spot_quarters=own_day_ahead(
                current, dict(getattr(coord, "_historical_spot_quarters", None) or {})
            ),
            billed_peak_kw=hh.peak_kw,
            monthly_peaks=hh.monthly_peaks,
            rlp_weights=_coordinator_rlp_weights(self.config_entry),
            # As the sensor's walk takes it, an earlier month's card included
            # (month_rlp_blend).
            rlp_index_weights=_own_rlp_index_weights(self.config_entry),
            spp_weights=_coordinator_spp_weights(
                self.config_entry, hh.current_snapshot, own_entry=hh.quote_entry
            ),
            # From the day the entry's contract started when it recorded a
            # switch; the contracts before it are added below.
            window_start_override=started if started != hh.ytd_from else None,
            # The day the household was read on, for every row: past midnight
            # on 31 December the own row counted the new year beside
            # candidates counting the old one.
            today=today,
            snapshot_raw=hh.parsed_snapshot,
        )
        cost = await with_previous_contracts(
            self.hass,
            session,
            coord,
            self.config_entry,
            # Quoted as it is, the contracts before it cost what the sensor
            # adds, however this page was told the household pays.
            hh.quote_entry if hh.overridden else self.config_entry,
            own,
            window_start=hh.ytd_from,
            today=today,
        )
        # The custom supplier's prices are typed, so they stand for any month.
        # Asked after the walk, which is what fills the cache this reads.
        closed = []
        month = started.replace(day=1)
        while month < today.replace(day=1):
            closed.append(month)
            month = _next_month(month)
        complete = current[CONF_SUPPLIER] == SUPPLIER_CUSTOM or len(closed) == len(
            archived_months_present(
                self.hass,
                current[CONF_SUPPLIER],
                current[CONF_CONTRACT],
                current.get(CONF_REGION, ""),
                closed,
            )
        )
        return cost, "" if complete else YTD_NO_CARD

    async def quoted_year(
        self,
        hh: Any,
        coord: Any,
        held: YearSpots,
        extractor: SupplierExtractor,
        contract: str,
        entry: ConfigEntry,
        meter: MeterType,
        card: SupplierSnapshot,
        parsed: SupplierSnapshot,
        *,
        own: bool = False,
    ) -> tuple[float | None, str]:
        """What the year so far would have cost on ``contract``, or ``None``
        and what it lacks: ``YTD_NO_CARD`` or ``YTD_NO_INDEX``.

        ``card`` is its card resolved for ``entry``, the quote's proxy, and
        before any index of the running month is put on it; ``parsed`` the
        same before the entry's facts were. ``held`` is the day-ahead the page
        has for the window, to which the running month, or the quarter, the
        page fetches once with a source of its own is added.

        ``own`` is the household's own contract on its own settlement: billed
        as its sensor bills it, stand-ins included, so a quote that changes
        nothing reads zero, and left out where that one is (``own_year``).
        """
        from .snapshot_months import _snapshot_for_month, archived_months_present
        from .ytd_cost import _compute_current_year_cost

        session = async_get_clientsession(self.hass)
        region = entry.data.get(CONF_REGION, "")
        dso = entry.data.get(CONF_DSO, "")
        today = hh.today_local
        running = today.replace(day=1)
        sells = _sells_export(hh)
        spots, quarters = held
        on_index = replace(card, energy=month_index_leg(card) or card.energy)
        if (
            not own
            and (
                isinstance(on_index.energy, SpotMonthlyRates)
                or (sells and _injection_on_month_mean(on_index))
            )
            and any(self._page_day_ahead())
        ):
            # From the month before: what it settled at is on the card after
            # it, which its supplier publishes some days into this month.
            since = max(hh.ytd_from, (running - timedelta(days=1)).replace(day=1))
            view = await self._page_month(
                coord, hh.spot_dict, index_window_start(since, on_index, entry.data)
            )
            spots = {**spots, **view._historical_spots}
            quarters = {**quarters, **view._historical_spot_quarters}
        shape = _coordinator_rlp_weights(self.config_entry)
        # The curve of the index each of the contract's months settles on,
        # and on the card the walk bills, resolved for the entry: a Bolt
        # variable card credits figures per register only once its settlement
        # is resolved.
        load = await month_index_weights(
            self.hass,
            session,
            extractor,
            contract,
            entry,
            card,
            hh.ytd_from,
            today,
            coord.quoted_rlp_weights,
        )
        solar = _coordinator_spp_weights(self.config_entry, card, own_entry=None)
        if own and _needs_missing_spots(card, entry, spots):
            return None, YTD_NO_INDEX
        if not own:
            # On the source the walk below resolves a Bolt month on.
            with registers_from(
                walk_registers(
                    entry, card, spots, today, shape if load is None else load, solar
                )
            ):
                # The running month first, which no card has to be fetched for.
                if dso not in card.dsos:
                    return None, YTD_NO_CARD
                if not _index_held(
                    card,
                    max(running, hh.ytd_from),
                    today,
                    spots,
                    load,
                    solar,
                    sells=sells,
                ):
                    return None, YTD_NO_INDEX
                month = hh.ytd_from.replace(day=1)
                while month < running:
                    billed = await _snapshot_for_month(
                        self.hass,
                        session,
                        extractor,
                        contract,
                        region,
                        month,
                        card,
                        entry,
                        current_raw=parsed,
                    )
                    if dso not in billed.dsos or not archived_months_present(
                        self.hass, extractor.id, contract, region, [month]
                    ):
                        return None, YTD_NO_CARD
                    if not _index_held(
                        billed,
                        max(month, hh.ytd_from),
                        today,
                        spots,
                        load,
                        solar,
                        sells=sells,
                    ):
                        return None, YTD_NO_INDEX
                    month = _next_month(month)
            # Asking may have read a year of cards, and the walk opens by
            # sorting a year of metered hours into days.
            await asyncio.sleep(0)
        walked: dict[str, float] = {}
        cost = await _compute_current_year_cost(
            self.hass,
            session,
            extractor,
            card,
            entry,
            contract_override=contract,
            meter_override=meter,
            historical_spots=spots,
            spot_quarters=quarters,
            billed_peak_kw=hh.peak_kw,
            monthly_peaks=hh.monthly_peaks,
            # The household's profile for the load shape, the quoted months'
            # own for the index they settle on.
            rlp_weights=shape,
            rlp_index_weights=load,
            spp_weights=solar,
            # The own row's days, which after a recorded switch the entry's
            # settings no longer give.
            window_start_override=hh.ytd_from,
            today=today,
            snapshot_raw=parsed,
            breakdown=walked,
        )
        if not own and walked.get("days_priced", 0.0) < walked.get("days_seen", 0.0):
            # A month of another kind of card than today's, which the walk
            # leaves out whole.
            return None, YTD_NO_CARD
        return cost, ""
