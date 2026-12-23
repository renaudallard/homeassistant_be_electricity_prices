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

"""A meter outage's energy, shared out over the days it has no statistics for.

Home Assistant resumes a total_increasing sensor's sum from the last
five-minute row it compiled, so the first day back after an outage holds the
energy of the days without rows as well as its own. Counted as one day of a
window scaled across the days missing, that energy counted twice. An outage
longer than purge_keep_days has lost its last row: the sum starts over, the
first day back reads a negative change that ``_read_deltas`` drops, and that
energy is gone, so its days stay missing.

The share is counted from the day on record before the outage, so a window
that begins inside one is read from ``LEAD_DAYS`` earlier. Read from its own
first day, the first day back held the whole outage, the days before the
window with it, and nothing to share it from.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from itertools import pairwise

from homeassistant.components.sensor import ATTR_STATE_CLASS, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

# How many days ahead of a measured window are read with it, for the day on
# record before an outage the window begins in. An outage carried for longer
# is one Home Assistant sat out stopped: a meter away while it runs loses
# its sum past purge_keep_days, ten by default.
LEAD_DAYS = 31

# The local days a daily read dropped, for a negative change or for a first
# bucket holding what came before the read, inside a noting_restarts block.
_RESTARTS: ContextVar[set[date] | None] = ContextVar("_RESTARTS", default=None)


@contextmanager
def noting_restarts() -> Iterator[set[date]]:
    """Collect the days the daily reads inside this block dropped: for a
    negative change, a sum the recorder started over, or as a first bucket
    that carried energy from before the read. Either way what the days
    before it used is not known, and nothing is shared out over them."""
    restarts: set[date] = set()
    token = _RESTARTS.set(restarts)
    try:
        yield restarts
    finally:
        _RESTARTS.reset(token)


# The first and last day of the window a read wider than it is made for:
# what the read drops outside them is no part of the window, and is not
# logged.
_WINDOW: ContextVar[tuple[date, date] | None] = ContextVar("_WINDOW", default=None)


@contextmanager
def reading_for_window(days: tuple[date, date]) -> Iterator[None]:
    """Read inside this block for the window ``days``, its first and last
    day: a first bucket dropped before it, or a restart outside it, is not
    reported (``energy_meters._read_deltas``)."""
    token = _WINDOW.set(days)
    try:
        yield
    finally:
        _WINDOW.reset(token)


def window_days() -> tuple[date, date] | None:
    return _WINDOW.get()


# The days whose dropped energy each meter was logged for in this run, and why.
_LOGGED: set[tuple[str, str, date]] = set()


def drop_level(entity_id: str, why: str, days: Collection[date]) -> int:
    """The level to log ``entity_id``'s energy dropped on ``days`` at: a
    warning the first time, then debug. Every tick reads the same days several
    times, until they leave the year."""
    new = {(entity_id, why, day) for day in days} - _LOGGED
    _LOGGED.update(new)
    return logging.WARNING if new else logging.DEBUG


# Whether a measured read also looks before its window, from LEAD_DAYS, for
# the day on record before a gap the window begins in, and after it, to
# past_end, for the reading that closes a gap the window ends in.
_SPAN: ContextVar[tuple[bool, bool]] = ContextVar("_SPAN", default=(True, False))


@contextmanager
def reading_span(*, before: bool, after: bool) -> Iterator[None]:
    """Measure inside this block with the days ``before`` each window read
    too, and those ``after`` it (``meter_daily._daily_kwh``). Neither reads
    the window's days alone, a gap inside them still shared out, which is
    what a walk that takes the days as recorded reads."""
    token = _SPAN.set((before, after))
    try:
        yield
    finally:
        _SPAN.reset(token)


def read_span() -> tuple[bool, bool]:
    return _SPAN.get()


def past_end(end: date) -> date:
    """The last day a read past ``end`` reaches: ``LEAD_DAYS`` after it,
    yesterday bounding, and never before ``end``."""
    yesterday = dt_util.now().date() - timedelta(days=1)
    return max(end, min(end + timedelta(days=LEAD_DAYS), yesterday))


def note_restart(day: date) -> None:
    restarts = _RESTARTS.get()
    if restarts is not None:
        restarts.add(day)


def carries_outages(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether the meter's statistics carry its count across an outage: a
    total_increasing sensor's do. Another meter may have lost it, as a total
    starting a new cycle, or a statistic some integration imports. Until the
    meter's own integration has loaded there is no state yet, and the class
    is read from what the entity registry kept of it."""
    state = hass.states.get(entity_id)
    if state is not None:
        state_class = state.attributes.get(ATTR_STATE_CLASS)
    else:
        entry = er.async_get(hass).async_get(entity_id)
        capabilities = None if entry is None else entry.capabilities
        state_class = (
            None if capabilities is None else capabilities.get(ATTR_STATE_CLASS)
        )
    return state_class == SensorStateClass.TOTAL_INCREASING


def spread_outages(
    days: Mapping[date, float], restarts: Collection[date]
) -> dict[date, float]:
    """``days`` with the energy of each outage shared out over its days.

    The first day back's figure is split evenly over the days missing
    before it and itself, from the day on record before them. A day in
    ``restarts`` had a row whose own figure is not known: nothing is shared
    back across it, since the energy before it is lost, but an outage after
    it is shared out from it. A read ahead's first reading is such a day,
    and with readings a month apart it is the only one before the window:
    the next reading kept the whole month as one day. The days before the
    first one on record stay missing.
    """
    out = dict(days)
    for before, after in pairwise(sorted({*days, *restarts})):
        missed = (after - before).days - 1
        if missed <= 0 or after not in days:
            continue
        share = days[after] / (missed + 1)
        for n in range(1, missed + 2):
            out[before + timedelta(days=n)] = share
    return out
