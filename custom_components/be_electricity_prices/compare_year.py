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
own year is the one the current_year_cost sensor bills, with what it stands on
instead where a month lacks its card or its index, and left out only where the
sensor's bill is short of days. Another contract's is right or left out: a
month whose card or whose index is not held still makes a figure, tens of euro
out beside rows that are right, so both are asked of every month before the
year is walked, and what is missing is handed back for the page to say.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cohort_legs import month_index_leg
from .compare_household import _HouseholdMixin
from .compare_inputs import (
    _coordinator_rlp_weights,
    _coordinator_spp_weights,
    _keyless_stale_spots,
    _own_rlp_index_weights,
    _sells_export,
    _what_if_load_shape,
)
from .const import (
    CONF_CONTRACT,
    CONF_SOLAR_REGIME,
    CONF_SUPPLIER,
    SOLAR_REGIME_COMPENSATION,
)
from .coordinator_profiles import month_index_weights
from .month_registers import on_month_registers
from .pricing import MeterType
from .providers import get as get_extractor
from .providers._rates import DynamicRates, SpotMonthlyRates
from .providers.base import SupplierExtractor, SupplierSnapshot
from .spot_stats import (
    _energy_is_rlp_indexed,
    _injection_on_month_mean,
    index_window_start,
    own_day_ahead,
    quarter_start,
)
from .synergrid import RlpWeights
from .year_gaps import (
    YTD_NO_CARD,
    YTD_NO_INDEX,
    _credits_each_hour,
    _spots_cover,
    billed_gap,
    first_of,
    left_off,
    year_gaps,
)

_LOGGER = logging.getLogger(__name__)

# A day-ahead cache and the quarters of its hours.
YearSpots = tuple[dict[datetime, float], dict[datetime, list[float]]]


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

    async def own_year(
        self, hh: Any, coord: Any, held: YearSpots | None = None
    ) -> tuple[float | None, str]:
        """The household's own year (:meth:`_own_bill`), or ``None`` where it
        cannot be made: the rows beside it stand without it."""
        try:
            return await self._own_bill(hh, coord, held)
        except Exception as err:
            _LOGGER.debug("the household's own year to date: %s", err)
            return None, YTD_NO_CARD

    def _load_shape(self, hh: Any, coord: Any) -> tuple[RlpWeights | None, bool]:
        """The household's load curve, and whether a net of its is left without.

        Its own, which for a home on compensation is the one its sensor nets
        on, and none where that holds none: another curve on the rows beside
        it set two ways of netting against each other. Compensation picked on
        the page takes the installation's, as such a home loads none.
        """
        shape = _coordinator_rlp_weights(self.config_entry)
        if hh.quote_entry.data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_COMPENSATION:
            return shape, False
        if hh.overridden and not shape:
            shape = _what_if_load_shape(coord)
        return shape, not shape

    async def _own_bill(
        self, hh: Any, coord: Any, held: YearSpots | None
    ) -> tuple[float | None, str]:
        """The household's own year as the current_year_cost sensor prices it,
        and what it is no exact bill for want of (``billed_gap``): a month on
        another month's card, or at the figure its card prints.

        The entry's contract from the day it started, plus the contracts it
        held before it in the window, on the entry's own day-ahead: never on
        what the page fetched with a typed key, which the sensor cannot see.
        A solar regime picked on the page is one no sensor bills, and a home on
        compensation need not hold any day-ahead: there ``held`` is what the
        contract quoted is priced on, for this one too, or a contract quoted
        on itself does not cost what it costs.
        ``None`` where the sensor's figure is short of a day or more of its
        energy or its feed-in: a dynamic contract's months without their
        prices, or a solar home's bill with no solar in it, beside figures
        that have theirs. And where it has none, for an earlier contract that
        cannot be priced, or for compensation picked on this page without a
        load curve to spread the net on.
        """
        from .contract_periods import current_period_start, previous_as_quoted
        from .ytd_cost import _compute_current_year_cost

        current = self.config_entry.data
        today = hh.today_local
        spots = dict(getattr(coord, "_historical_spots", None) or {})
        quarters = dict(getattr(coord, "_historical_spot_quarters", None) or {})
        if held is None:
            spots = own_day_ahead(current, spots)
            quarters = own_day_ahead(current, quarters)
        else:
            # The contracts before it are priced on the coordinator's, which
            # an entry with no source of its own holds for their days alone.
            coord = copy.copy(coord)
            coord._historical_spots = {**spots, **held[0]}
            coord._historical_spot_quarters = {**quarters, **held[1]}
            spots, quarters = held
        session = async_get_clientsession(self.hass)
        extractor = get_extractor(current[CONF_SUPPLIER])
        started = current_period_start(current, hh.ytd_from)
        shape, as_metered = self._load_shape(hh, coord)
        if as_metered and hh.overridden:
            return None, YTD_NO_INDEX
        # As the sensor's walk takes it, an earlier month's card included
        # (month_rlp_blend).
        load = _own_rlp_index_weights(self.config_entry)
        solar = _coordinator_spp_weights(
            self.config_entry, hh.current_snapshot, own_entry=hh.quote_entry
        )
        walked: dict[str, float] = {}
        own = await _compute_current_year_cost(
            self.hass,
            session,
            extractor,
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
            spot_quarters=quarters,
            billed_peak_kw=hh.peak_kw,
            monthly_peaks=hh.monthly_peaks,
            rlp_weights=shape,
            rlp_index_weights=load,
            spp_weights=solar,
            # From the day the entry's contract started when it recorded a
            # switch; the contracts before it are added below.
            window_start_override=started if started != hh.ytd_from else None,
            # The day the household was read on, for every row: past midnight
            # on 31 December the own row counted the new year beside
            # candidates counting the old one.
            today=today,
            snapshot_raw=hh.parsed_snapshot,
            breakdown=walked,
        )
        # After the walk, which has read the cards it asks about.
        gap, short = await billed_gap(
            self.hass,
            session,
            extractor,
            current[CONF_CONTRACT],
            hh.raw_snapshot,
            hh.quote_entry,
            walked,
            start=started,
            end=today,
            today=today,
            spots=spots,
            rlp=shape if load is None else load,
            solar=solar,
            card_raw=hh.parsed_snapshot,
        )
        if own is None or short:
            return None, gap or YTD_NO_CARD
        gaps = {gap}
        if as_metered:
            # As its sensor bills it.
            gaps.add(YTD_NO_INDEX)
        for before in await previous_as_quoted(
            self.hass,
            session,
            coord,
            self.config_entry,
            # Quoted as it is, the contracts before it cost what the sensor
            # adds, however this page was told the household pays.
            hh.quote_entry if hh.overridden else self.config_entry,
            window_start=hh.ytd_from,
            today=today,
        ):
            if before.cost is None or before.short:
                return None, before.gap or YTD_NO_CARD
            own += before.cost
            gaps.add(before.gap)
        return own, first_of(gaps)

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
        and what it lacks (``year_gaps``).

        ``card`` is its card resolved for ``entry``, the quote's proxy, and
        before any index of the running month is put on it; ``parsed`` the
        same before the entry's facts were. ``held`` is the day-ahead the page
        has for the window, to which the running month and the one before, or
        the quarter, that the page fetches once with a source of its own are
        added where ``contract`` is billed on them.

        ``own`` is the household's own contract on its own settlement: billed
        as its sensor bills it, stand-ins included, so a quote that changes
        nothing reads zero, and left out where that one is (``own_year``). The
        days before a recorded switch to it have no such bill, and are asked
        about like another contract's.
        """
        from .contract_periods import current_period_start
        from .ytd_cost import _compute_current_year_cost

        session = async_get_clientsession(self.hass)
        today = hh.today_local
        running = today.replace(day=1)
        never_billed = today
        if own:
            held_from = current_period_start(self.config_entry.data, hh.ytd_from)
            never_billed = held_from - timedelta(days=1)
        sells = _sells_export(hh)
        shape, as_metered = self._load_shape(hh, coord)
        if as_metered and (hh.overridden or not own):
            return None, YTD_NO_INDEX
        spots, quarters = held
        on_index = replace(card, energy=month_index_leg(card) or card.energy)
        # From the month before: what it settled at is on the card after it,
        # which its supplier publishes some days into this month.
        since = max(hh.ytd_from, (running - timedelta(days=1)).replace(day=1))
        fetch = not own and any(self._page_day_ahead())
        if fetch and not (
            isinstance(on_index.energy, SpotMonthlyRates)
            or (sells and _injection_on_month_mean(on_index))
        ):
            # Billed on the price of each hour the year takes all its days, so
            # only where these are the ones it still lacks.
            fetch = (
                (
                    isinstance(card.energy, DynamicRates)
                    or (sells and _credits_each_hour(card))
                )
                and not _spots_cover(spots, since, today)
                and (since == hh.ytd_from or _spots_cover(spots, hh.ytd_from, since))
            )
        if fetch:
            first = index_window_start(since, on_index, entry.data)
            if on_month_registers(entry, card):
                # Each month on its own indices, until the quarter's next card
                # settles them all.
                first = quarter_start(first)
            view = await self._page_month(coord, hh.spot_dict, first)
            spots = {**spots, **view._historical_spots}
            quarters = {**quarters, **view._historical_spot_quarters}
        # On the card the walk bills, resolved for the entry: a Bolt variable
        # card credits figures per register only once its settlement is.
        solar = _coordinator_spp_weights(
            self.config_entry, card, own_entry=None, quoted_for=entry
        )
        # The curve of the index the contract's months settle on. Where today's
        # card names none each month's is read for it, so not before the year
        # is known to have them all.
        weights = partial(
            month_index_weights,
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
        load = await weights() if _energy_is_rlp_indexed(card.energy) else None
        curve = False
        if never_billed >= hh.ytd_from:
            gaps, curve = await year_gaps(
                self.hass,
                session,
                extractor,
                contract,
                card,
                entry,
                start=hh.ytd_from,
                end=never_billed,
                today=today,
                sells=sells,
                spots=spots,
                rlp=shape if load is None else load,
                solar=solar,
                card_raw=parsed,
            )
            if gaps:
                return None, gaps.pop()
            # Asking may have read a year of cards, and the walk opens by
            # sorting a year of metered hours into days.
            await asyncio.sleep(0)
        load = load or await weights()
        if curve and not load:
            return None, YTD_NO_INDEX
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
        # A month of another kind of card than today's, which the walk leaves
        # out whole, and with ``own`` what its sensor's bill is short of too.
        off = left_off(walked)
        return None if off else cost, off
