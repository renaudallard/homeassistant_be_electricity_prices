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

"""The meter reads behind the yearly volume and the register card.

Split out of coordinator_snapshot.py. Reads the household's meters once a
day: the yearly volume the card's levies are banded on, and the meters the
bill is short of, which the register Repairs card names."""

from __future__ import annotations

import contextlib
import logging
from datetime import date, timedelta
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState
from homeassistant.util import dt as dt_util

from .cohort import ytd_window_start
from .const import (
    CONF_SOLAR_REGIME,
    MEASURED_FULL_YEAR_DAYS,
    SOLAR_REGIME_NONE,
)
from .coordinator_persist import settings_digest
from .energy_meters import (
    _bills_injection,
    _kwh_sensor_ids,
    meter_settings,
    noting_failed_reads,
    unrecorded_meters,
)
from .meter_daily import MeasuredKwh, _measured_kwh
from .meter_hourly import _metered_sides

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def _billed_meters(
    ids: tuple[str | None, str | None, str | None], measured: MeasuredKwh
) -> list[str | None]:
    """The meters of a side its kWh are billed off, or all of them where it
    measured nothing: the totals sensor beside a working register pair, and
    the pair it stands in for, leave the cost as it is."""
    day_id, night_id, total_id = ids
    if not measured.days_with_data:
        return list(ids)
    if day_id and night_id and not measured.covered:
        return [day_id, night_id]
    return [total_id]


class _MeterReadsMixin:
    """Mixed into BePricesCoordinator."""

    # Entry-owned state, declared as bare annotations as in the snapshot
    # mixin; __init__ in the concrete class creates these.
    entry: ConfigEntry
    _annual_kwh: float | None
    _annual_kwh_full_year: bool
    _annual_kwh_day: date | None
    _annual_injection_kwh: float | None
    _meter_results_inputs: str | None
    _register_pair_fault: str
    _register_pair_covered: bool

    if TYPE_CHECKING:
        hass: HomeAssistant

    async def _ensure_annual_volume(self) -> None:
        """Measure how much this household uses in a year, once a day.

        Three legs price against a yearly volume (the excise band, the Flemish
        network ceiling, a volume-tiered energy card) and the config flow only
        ever asks a professional entry for one, so without this they all fell
        back to the 3.500 kWh default. Measured through ``_annual_volume``, the
        same read the compare page quotes its rows from, so a tiered card is
        split against the volume the ranking beside it used.

        Daily, not per tick: a trailing year moves by at most one day of kWh
        between two hourly ticks, and the read walks a year of recorder
        statistics. Kept as ``None`` while the meter has under 90 days of
        history, which is what hands the answer back to the typed estimate
        rather than to a winter quarter scaled by four.

        Whether the figure covers a FULL year is recorded beside it, because
        the two bands do not outrank the same things. A full year of meter
        beats anything a business typed; a quarter scaled up to a year does
        not, and a professional entry that stated its contracted volume was
        having its excise band decided by a seasonally uncorrected
        extrapolation of its winter.

        Soft-fail like the profile fetches around it: the recorder can be busy
        or mid-purge, and a yearly volume is not worth failing a tick over.
        """
        from .compare_quote import _annual_volume, _covers_a_year, _full_year_kwh

        today = dt_util.now().date()
        if self._annual_kwh_day == today:
            return
        # The settings the read starts under, which is what its figures are
        # stored with: an edit saved while it runs reloads the entry, but
        # this read finishes first.
        inputs = settings_digest(self.entry)
        # Stamped on success only, so a recorder that was busy this tick is
        # asked again on the next one rather than leaving the entry on the
        # default, or on nothing measured, for the rest of the day. A busy
        # recorder seldom raises: every read answers it with no rows, which
        # is why the failed reads are collected.
        with noting_failed_reads() as failed:
            try:
                volume = await _annual_volume(
                    self.hass,
                    self.entry,
                    today - timedelta(days=MEASURED_FULL_YEAR_DAYS - 1),
                    today,
                )
            except Exception as err:  # never fail a tick over this
                _LOGGER.debug(
                    "%s: annual volume unavailable: %s", self.entry.entry_id, err
                )
                return
            # The same trailing year read for the injection side: sold, it is
            # what a first-year feed-in bonus multiplies
            # (entry_annual_injection_kwh), and netted, what a volume tranche
            # does not fill (entry_annual_netted_kwh). An entry without solar
            # pays nothing for it.
            injection: float | None = None
            if self.entry.data.get(CONF_SOLAR_REGIME, SOLAR_REGIME_NONE) != (
                SOLAR_REGIME_NONE
            ):
                with contextlib.suppress(Exception):
                    injection = _full_year_kwh(
                        await _measured_kwh(
                            self.hass,
                            self.entry,
                            today - timedelta(days=MEASURED_FULL_YEAR_DAYS - 1),
                            today,
                            side="injection",
                        )
                    )
        if failed:
            _LOGGER.debug(
                "%s: annual volume unavailable, the recorder did not answer for %s",
                self.entry.entry_id,
                meter_settings(self.hass, failed),
            )
            return
        self._annual_kwh = volume.kwh if volume.measured else None
        self._annual_kwh_full_year = volume.measured and _covers_a_year(
            volume.days_with_data
        )
        self._annual_injection_kwh = injection
        self._meter_results_inputs = inputs
        if await self._find_meter_faults(today):
            self._annual_kwh_day = today

    async def _find_meter_faults(self, today: date) -> bool:
        """Name the meters the bill is short of, for the Repairs card.

        Read over the window the bill reads, not the trailing year of the
        volume: a register rewired last autumn short-changes this year to date
        only until 1 January, and a card read off the trailing year stayed up
        for months after the bill had recovered. Once a day, with the volume,
        and the one read that logs what a broken pair did to the bill.

        The entry's own wiring is read from the day its contract started:
        once a switch is recorded the window opens on 1 January, and the
        days before the switch were billed on the earlier contract's wiring,
        which ``previous_meter_faults`` checks. Reading the current sensors
        over them named a register rewired at the switch.

        False, with the verdict left as it was, when the recorder did not
        answer for some meter: a read it failed looks like a register that
        reported nothing, and the card would name, or stop naming, the wrong
        sensors until the next day.
        """
        from .contract_periods import current_period_start, previous_meter_faults

        start = current_period_start(
            self.entry.data, ytd_window_start(self.entry, today)
        )
        faults: list[str] = []
        # Registers whose side the totals sensor bills in full: named, but
        # on their own wording, since the cost does not move.
        covered: list[str] = []
        with noting_failed_reads() as failed, contextlib.suppress(Exception):
            measured = await _measured_kwh(
                self.hass, self.entry, start, today, warn=True
            )
            (covered if measured.covered else faults).append(measured.pair_fault)
            # And the meters Home Assistant records nothing for any more: with
            # all of an entry's gone at once, as when their integration is
            # replaced, no other meter carries on to compare them with, and
            # the cost stood still with nothing said.
            gone = unrecorded_meters(
                self.hass,
                _billed_meters(_kwh_sensor_ids(self.entry, "consumption"), measured),
            )
            # The injection pair too, the one injection wiring whose half can
            # go silent. Not without a solar regime: the bill does not read
            # those meters, so a broken one leaves nothing short.
            ids = _kwh_sensor_ids(self.entry, "injection")
            if _bills_injection(self.entry) and any(ids):
                injected = await _measured_kwh(
                    self.hass, self.entry, start, today, side="injection", warn=True
                )
                if ids[0] and ids[1]:
                    (covered if injected.covered else faults).append(
                        injected.pair_fault
                    )
                gone += unrecorded_meters(self.hass, _billed_meters(ids, injected))
            if gone and self.hass.state is not CoreState.running:
                # A sensor with no registry entry has no state until its
                # integration is up: asked again on the next tick.
                return False
            faults += gone
            # And a side that went silent under the other, which the pair
            # check cannot see: the walks leave a silent consumption meter's
            # days out of both sides and a silent injection meter's feed-in
            # out, so the running cost reads low or high with nothing else to
            # say why.
            sides = await _metered_sides(self.hass, self.entry, start, today)
            if sides is not None:
                faults.extend(sides.silent)

        # Once each: a consumption meter with no statistics is both a volume
        # read on today alone and the silent side under a working feed-in.
        # The covered registers are named only while nothing moves the cost,
        # so the card's wording is true of every sensor it names.
        def _names(found: list[str]) -> list[str]:
            return [name for fault in found for name in fault.split(", ") if name]

        # And the meters each contract held earlier in the year kept, each
        # entry already naming its contract, so it is not split like the rest.
        previous: list[str] = []
        with noting_failed_reads() as failed_before, contextlib.suppress(Exception):
            previous = await previous_meter_faults(self.hass, self.entry, today)
        if failed or failed_before:
            return False
        names = _names(faults) + previous
        self._register_pair_covered = not names
        self._register_pair_fault = ", ".join(dict.fromkeys(names or _names(covered)))
        return True
