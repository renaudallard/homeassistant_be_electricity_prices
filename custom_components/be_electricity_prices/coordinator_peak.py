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

"""The Flemish capacity tariff's monthly peak tracking.

Split out of coordinator.py. Kept separate from the spot mixin: zero calls in
either direction and zero shared state, and a module named for spot prices
containing _billed_peak_kw would be actively misleading.

This file holds the only back-edge to the concrete coordinator,
reset_monthly_peak and bank_recorded_peaks call _save_persistent and
async_tick_in_background, so both stubs live here, with signatures matching the
coordinator exactly."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import TYPE_CHECKING, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from .const import (
    CAPACITY_MODE_FIXED,
    CAPACITY_MODE_SENSOR,
    CONF_CAPACITY_FIXED_KW,
    CONF_CAPACITY_MODE,
    CONF_CAPACITY_PEAK_SENSOR,
)
from .fees import (
    billed_peak_for,
    bills_capacity,
)
from .fluvius import capacity_floor_kw
from .peak_statistics import recorded_monthly_peaks
from .providers.base import SupplierSnapshot
from .snapshot_resolve import analog_meter, analog_replaced_on

_LOGGER = logging.getLogger(__name__)

# The months one mean takes, the running one included. Each of the eleven
# closed months inside it needs a mean of its own (#203), whose windows open 22
# months back.
_BILLED_MONTHS: Final = 12
_RECENT_MONTHS: Final = 2 * (_BILLED_MONTHS - 1)
# How far back an older month is billed on its own mean, as far as the card
# archive keeps a card (#240). The store keeps the months the oldest of those
# takes, and the running one.
_OWN_MEAN_MONTHS: Final = 36
_KEPT_MONTHS: Final = _OWN_MEAN_MONTHS + _BILLED_MONTHS


def _months_before(month: date, months: int) -> date:
    """The first of the month ``months`` before ``month``'s."""
    index = month.year * 12 + month.month - 1 - months
    return date(index // 12, index % 12 + 1, 1)


def _months_between(first: date, last: date) -> int:
    """How many months ``first``'s month is before ``last``'s."""
    return (last.year - first.year) * 12 + last.month - first.month


class _PeakMixin:
    """Mixed into BePricesCoordinator."""

    # Entry-owned state, declared as BARE annotations with no value. A valued
    # class attribute would change hasattr() and instance-dict behaviour;
    # __init__ in the concrete class is what actually creates these.
    entry: ConfigEntry
    _peak_kw: float
    _peak_month: date | None
    _peak_history: dict[str, float]
    _unloaded: bool
    _snapshot: SupplierSnapshot | None
    _snapshot_raw: SupplierSnapshot | None
    _snapshot_fetched_at: datetime | None
    _snapshot_probe_key: str | None
    _last_error: str | None
    _supplier_tuple: tuple[str, str, str]

    if TYPE_CHECKING:
        # Provided by DataUpdateCoordinator and the sibling mixins. Declared
        # for the type checker rather than inherited, so each mixin is checked
        # on its own and BePricesCoordinator's bases say how they compose. The
        # one mixin composed anywhere else is the profiles mixin, which the
        # spots mixin extends.
        hass: HomeAssistant

        async def _save_persistent(self) -> None: ...
        def async_tick_in_background(self, why: str) -> None: ...

    async def reset_monthly_peak(self) -> None:
        """Drop the persisted monthly peak so the next tick rebuilds it.

        Run by the options flow's reset_monthly_peak step, which only an
        administrator can open (config_flow.py). Required when an
        earlier release stored an inflated peak (e.g. a W-unit sensor
        misread as kW pre-0.5.45) and the rolling-max comparison would
        otherwise hold the bad value until the next 1st of the month.
        Persists immediately so the reset survives an HA restart between
        now and the next coordinator tick. The banked history goes too: a
        bad value that has already rolled into a completed month would
        otherwise keep dragging the twelve-month mean for a year.
        """
        self._peak_kw = 0.0
        self._peak_history.clear()
        await self._save_persistent()
        self.async_tick_in_background("peak reset")

    def _unbanked_window(self) -> tuple[date, date]:
        """The first and last closed month the store keeps, none before the
        month the analog meter was replaced in. The first is after the last
        when there is none."""
        running = self._running_month()
        first = _months_before(running, _KEPT_MONTHS - 1)
        replaced = analog_replaced_on(self.entry.data)
        if replaced is not None:
            first = max(first, replaced.replace(day=1))
        return first, _months_before(running, 1)

    async def recorded_peaks(self) -> dict[str, float] | None:
        """The closed months the store keeps and banked no peak for, as the
        peak sensor's statistics recorded them (#222); None when the recorder
        could not answer. Only read off the meter's own monthly peak entity,
        which the options flow checks before it asks."""
        entity_id = self.entry.data.get(CONF_CAPACITY_PEAK_SENSOR)
        first, last = self._unbanked_window()
        if not entity_id or first > last:
            return {}
        found = await recorded_monthly_peaks(self.hass, entity_id, first, last)
        if found is None:
            return None
        return {k: kw for k, kw in found.items() if k not in self._peak_history}

    def bankable_peaks(
        self, peaks: dict[str, float], *, replace: bool = False
    ) -> dict[str, float]:
        """The months of ``peaks`` the store keeps and has no peak for, or
        with ``replace`` another one. Compared to the watt, the finest a meter
        or Fluvius gives, so a sensor in W does not differ by its rounding."""
        if not self._measures_peak() or analog_meter(self.entry.data):
            return {}
        first, last = self._unbanked_window()
        start, end = first.isoformat(), last.isoformat()
        banked = self._peak_history
        return {
            key: kw
            for key, kw in peaks.items()
            if start <= key <= end
            and (
                key not in banked or (replace and round(banked[key], 3) != round(kw, 3))
            )
        }

    async def bank_recorded_peaks(
        self, peaks: dict[str, float], *, replace: bool = False
    ) -> int:
        """Bank what ``bankable_peaks`` takes of ``peaks`` and say how many
        months. One that left the window since the form was shown is skipped,
        and without ``replace`` one banked since: a month the entry measured
        itself only gives way to Fluvius's own figure for it."""
        added = self.bankable_peaks(peaks, replace=replace)
        if not added:
            return 0
        # In place and in date order, so the store reads as a calendar.
        merged = sorted({**self._peak_history, **added}.items())
        self._peak_history.clear()
        self._peak_history.update(merged)
        await self._save_persistent()
        self.async_tick_in_background("recorded peaks")
        return len(added)

    async def _track_monthly_peak(self) -> None:
        if not bills_capacity(self.entry.data) or analog_meter(self.entry.data):
            # Outside Flanders the capacity tariff doesn't apply, an
            # exclusive-night circuit's quarter-hours are billed with the main
            # meter's, on that entry, and an analog meter has no peak to read:
            # it is billed the minimum. Reset any peak left over from a
            # previous config so it doesn't linger in diagnostics or the
            # persistent store. The banked window goes too, or moving back to
            # Flanders later would resume billing on year-old peaks from the
            # previous address, and unticking the analog box once the meter is
            # replaced on months a clamp sensor measured before it was ticked;
            # Fluvius likewise restarts the window when the grid user changes,
            # and a digital meter it has just placed has no months of its own.
            self._peak_kw = 0.0
            self._peak_month = None
            self._peak_history.clear()
            return
        # Roll over on the local 1st-of-month; using UTC would lag CET/CEST
        # users by 1-2 hours on the boundary and miss late-Dec-31 / early-Jan-1.
        local_now = dt_util.now()
        current_month = date(local_now.year, local_now.month, 1)
        if self._peak_month != current_month:
            # Bank the month that just closed before resetting: the capacity
            # tariff bills the mean of the last twelve monthly peaks, not the
            # one being accumulated. A peak of 0 means the month collected no
            # reading at all (fresh entry, or HA down throughout), which is not
            # a measured 0 and must not drag the mean down.
            banked = False
            if self._peak_month is not None and self._peak_kw > 0.0:
                self._peak_history[self._peak_month.isoformat()] = self._peak_kw
                banked = True
            # The completed months _KEPT_MONTHS counts, the eleven the running
            # mean takes among them, pruned by DATE rather than by key count. A month that
            # banked nothing leaves no key, so counting keys keeps a peak from
            # outside the window alive. The means read their months by date
            # too (``_window_terms``), so a peak kept for an older month's
            # mean never drags the running one: one month lost inside an
            # outage once put 0,48 kW on the billed peak, about 22 EUR a year.
            oldest = _months_before(current_month, _KEPT_MONTHS - 1).isoformat()
            for stale in [k for k in self._peak_history if k < oldest]:
                del self._peak_history[stale]
            self._peak_month = current_month
            self._peak_kw = 0.0
            # Written now, not at the end of the tick: the meter has reset its
            # own maximum, and a month closed while ticks fail would otherwise
            # be lost to a restart, which banks the last maximum written.
            if banked:
                await self._save_persistent()

        mode = self.entry.data.get(CONF_CAPACITY_MODE)
        if not self._measures_peak():
            # Nothing is measured, and _billed_peak_kw reads the configured
            # value directly. Writing it here banked it into every closed
            # month as if measured, and after a switch to the peak sensor the
            # running maximum could not come down below it for the rest of
            # the month, nor the mean for a year. With the running month at
            # zero nothing is banked. The measured months stay: fixed mode
            # does not bill on them, and clearing them lost a year of peaks
            # to a single tick in fixed mode.
            self._peak_kw = 0.0
        elif mode == CAPACITY_MODE_SENSOR:
            entity_id = self.entry.data.get(CONF_CAPACITY_PEAK_SENSOR)
            state: State | None = self.hass.states.get(entity_id) if entity_id else None
            # A reading written before this month began cannot be this
            # month's. HA's dsmr integration writes at most every 30 s, so a
            # rollover tick right after midnight still sees last month's
            # maximum, and a running maximum seeded with it never comes back
            # down: the new month billed the old month's peak.
            if (
                state is not None
                and state.state not in ("unknown", "unavailable")
                and state.last_updated >= dt_util.start_of_local_day(current_month)
            ):
                try:
                    value = float(state.state)
                except (TypeError, ValueError):
                    value = 0.0
                # Scale by the source unit: the auto-pick walks back
                # from the Energy dashboard kWh sensor to a Riemann
                # integration source, which is almost always a power
                # sensor in W. Without scaling, 4481 W is stored as
                # 4481 kW and the capacity_cost sensor inflates by
                # 1000x (issue #19). An empty / missing unit is kept
                # as kW for back-compat with sensors that never set
                # the attribute.
                unit = (state.attributes.get("unit_of_measurement") or "").strip()
                if unit in ("W", "VA"):
                    value *= 0.001
                elif unit not in ("", "kW", "kVA"):
                    # Named by its setting: the sensor is one of the
                    # household's own entity ids, which diagnostics redact.
                    _LOGGER.warning(
                        "the %s sensor reports in %r; "
                        "expected kW/W/VA/kVA, ignoring this update",
                        CONF_CAPACITY_PEAK_SENSOR,
                        unit,
                    )
                    value = 0.0
                if value > self._peak_kw:
                    self._peak_kw = value

    def _measures_peak(self) -> bool:
        """Whether this entry reads its monthly peak off a sensor rather than
        stating a fixed one."""
        return self.entry.data.get(CONF_CAPACITY_MODE) != CAPACITY_MODE_FIXED

    def _peak_terms(self) -> list[float]:
        """The monthly peaks that go into the mean, newest last.

        Only count the in-progress month once its peak has reached the mean
        of the others. It is reset to 0 on the local 1st and builds up over
        the month, so what it reads before is not the month's peak: including
        it dropped the mean at every rollover, stepping capacity_cost and
        current_year_cost down for the first days of every month and back up
        as the month accrued, by a fifth in an entry's first months. A month
        that stays under the mean joins it when it closes. This is
        the same rule ``_billed_peak_kw`` documents for a month that was never
        measured, and for the same reason: Fluvius estimates a missing month
        as the mean of the validated ones, and inserting a set's own mean
        leaves the mean unchanged, so leaving the gap out lands on the same
        number.

        The count is published as ``capacity_peak_months``, so it has to come
        from here rather than be recomputed at the call site: reporting
        ``len(self._peak_history) + 1`` claimed a month the mean had not taken
        for as long as the in-progress one stayed out of it. None in fixed
        mode, which bills the configured kW and takes no mean, whatever
        measured months it keeps for a return to the sensor.

        Nor a month before the one the analog meter was replaced in
        (``analog_replaced_on``), kept all the same: a sensor that measured it
        did so on the analog meter, which Fluvius bills the minimum, and only
        the digital meter's own months go into its mean.
        """
        return list(self._peak_window().values())

    def _peak_window(self) -> dict[str, float]:
        """The months ``_peak_terms`` averages, keyed by their first day, in
        date order, as measured: the ``monthly_peaks_kw`` attribute, so the
        mean can be checked month by month."""
        if not self._measures_peak():
            return {}
        month = self._running_month()
        peaks = self._window_peaks(month)
        peaks.pop(month.isoformat(), None)
        if self._peak_kw > 0.0:
            floor = capacity_floor_kw()
            closed = [max(kw, floor) for kw in peaks.values()]
            if not closed or max(self._peak_kw, floor) >= sum(closed) / len(closed):
                peaks[month.isoformat()] = self._peak_kw
        return peaks

    def _running_month(self) -> date:
        """The month the running peak belongs to: between the local 1st and
        the tick that banks it, still the month before."""
        if self._peak_month is not None:
            return self._peak_month
        local_now = dt_util.now()
        return date(local_now.year, local_now.month, 1)

    def _window_terms(self, month: date) -> list[float]:
        """The banked peaks of the twelve months to ``month``, itself
        included, none before the month the analog meter was replaced in.
        The running month is never banked, so for it these are the eleven
        before it."""
        return list(self._window_peaks(month).values())

    def _window_peaks(self, month: date) -> dict[str, float]:
        """``_window_terms`` keyed by each month's first day, in date order."""
        first = _months_before(month, _BILLED_MONTHS - 1)
        replaced = analog_replaced_on(self.entry.data)
        if replaced is not None:
            first = max(first, replaced.replace(day=1))
        start, end = first.isoformat(), month.isoformat()
        return {
            key: kw
            for key, kw in sorted(self._peak_history.items())
            if start <= key <= end
        }

    def _billed_peaks_by_month(self) -> dict[str, float]:
        """The kW the closed months before the running one were billed on, keyed
        by each one's first day, as Fluvius billed it: the mean at that month's
        end (#203). A month not in it bills on ``_billed_peak_kw`` with the
        running one, and so does every month where no mean is taken (fixed
        mode, an analog meter, a connection billed none): empty there.

        For the last eleven, a window that opens before the first month banked
        holds months Fluvius measured and this entry did not, the year before
        it was set up. Each counts at today's mean, the best figure held for a
        month not seen, so a January banked alone is not billed on its own
        winter peak. A month missing inside the history is left out instead, as
        Fluvius leaves out a month it could not read; one missing at the oldest
        month their windows take cannot be told from one never seen, and counts
        at today's mean. A peak older than that is not looked at: it would turn
        the months never seen after it into a gap, and this year's bill with it.

        An older month, up to ``_OWN_MEAN_MONTHS`` back, takes its own mean only
        where all twelve of its peaks are held, which is what it was billed on:
        nothing is estimated for it (#240).
        """
        if not self._measures_peak():
            return {}
        current = self._running_month()
        # The store's keys are read back unchecked: one that is not a date
        # starts no month.
        banked: list[date] = []
        for key in self._peak_history:
            try:
                banked.append(date.fromisoformat(key))
            except ValueError:
                continue
        replaced = analog_replaced_on(self.entry.data)
        if replaced is not None:
            # The digital meter's months only, which is where its window opens.
            banked = [day for day in banked if day >= replaced.replace(day=1)]
        recent = _months_before(current, _RECENT_MONTHS)
        oldest = min((day for day in banked if day >= recent), default=current)
        today_kw = self._household_peak_kw()
        peaks: dict[str, float] = {}
        for back in range(_OWN_MEAN_MONTHS, 0, -1):
            month = _months_before(current, back)
            floor = capacity_floor_kw(month.year)
            terms = [max(kw, floor) for kw in self._window_terms(month)]
            unseen = 0
            if back >= _BILLED_MONTHS:
                if len(terms) < _BILLED_MONTHS:
                    continue
            elif not terms:
                continue
            else:
                first = _months_before(month, _BILLED_MONTHS - 1)
                if replaced is not None:
                    first = max(first, replaced.replace(day=1))
                unseen = max(_months_between(first, oldest), 0)
            mean = (sum(terms) + unseen * today_kw) / (len(terms) + unseen)
            peaks[month.isoformat()] = billed_peak_for(self.entry.data, mean)
        return peaks

    def _billed_peak_kw(self) -> float:
        """The kW the capacity tariff is actually charged on.

        Fluvius bills the "gemiddelde maandpiek", and its own methodology gives
        the formula outright: "Rekenkundig gemiddelde van de Max (Maandpiek
        (m), 2.5) voor elke maand (m) ... Er worden maximaal 12 maanden
        gebruikt." So the regulated minimum lands on EACH month before the
        mean, not on the mean, and one monthly peak is the highest
        quarter-hour offtake of that month. Because every term is then at
        least the floor, the mean is too, and no outer clamp is needed.

        Fewer than twelve months of history means the mean is taken over what
        there is, so a fresh entry starts out billing on this month alone
        (exactly what it did before the window existed) and converges over the
        first year. That also covers a month we never measured: Fluvius
        estimates a missing month as the mean of the validated ones, and
        inserting a set's own mean into it leaves the mean unchanged, so
        simply leaving the gap out lands on the same number. Fixed mode
        bypasses the window entirely: the user is stating a peak, not
        measuring one, so it is read off the entry, which also makes a change
        to it count from the next tick.

        0.0 on a connection billed no charge of its own (``bills_capacity``),
        and the minimum on an analog meter, whatever is stored
        (``billed_peak_for``): every path pricing the charge multiplies this,
        so a night circuit's entry, whose quarter-hours Fluvius bills with the
        main meter's, is charged nothing on any of them.
        """
        return billed_peak_for(self.entry.data, self._household_peak_kw())

    def _household_peak_kw(self) -> float:
        """The peak this household states or measures, at least the minimum:
        what a digital meter on the connection is billed on."""
        floor = capacity_floor_kw()
        if self.entry.data.get(CONF_CAPACITY_MODE) == CAPACITY_MODE_FIXED:
            fixed = self.entry.data.get(CONF_CAPACITY_FIXED_KW, floor)
            return max(float(fixed), floor)
        peaks = self._peak_terms()
        if not peaks:
            # A brand-new entry in the first hours of its first month has
            # nothing measured anywhere; the regulated minimum is the answer.
            return floor
        return sum(max(kw, floor) for kw in peaks) / len(peaks)
