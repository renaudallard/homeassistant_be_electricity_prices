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

"""The monthly peaks a DSMR meter recorded before the entry banked any (#222).

An entry averages only the months it banked itself, so for its first year the
capacity charge is billed on fewer months than Fluvius takes. Where the peak
sensor is the meter's own monthly maximum, the recorder's long-term statistics
hold those months: the sensor only rises within a month, so the last hourly
maximum of a month is the quarter-hour peak the meter measured for it. An
instantaneous power sensor gives a spike there instead, which overstates the
peak, so only the meter's entity is read."""

from __future__ import annotations

import math
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import energy_meters

# The registry's name for the dsmr integration's monthly peak entity, which
# the user cannot rename the way they can the entity id.
DSMR_PEAK_KEY: Final = "maximum_demand_current_month"


def is_dsmr_monthly_peak(entry: er.RegistryEntry) -> bool:
    """Whether ``entry`` is a DSMR 5B meter's monthly peak entity."""
    return (
        entry.domain == "sensor"
        and entry.platform == "dsmr"
        and entry.translation_key == DSMR_PEAK_KEY
    )


def reads_dsmr_monthly_peak(hass: HomeAssistant, entity_id: str | None) -> bool:
    """Whether ``entity_id`` is a DSMR 5B meter's monthly peak entity."""
    if not entity_id:
        return False
    entry = er.async_get(hass).async_get(entity_id)
    return entry is not None and is_dsmr_monthly_peak(entry)


def _month_before(month: date) -> date:
    return (month - timedelta(days=1)).replace(day=1)


async def recorded_monthly_peaks(
    hass: HomeAssistant, entity_id: str, first: date, last: date
) -> dict[str, float] | None:
    """The peak of each month from ``first``'s to ``last``'s the recorder holds
    hours of, in kW, keyed by the month's first day; None when the recorder
    could not answer.

    The sensor only rises within a month, so a month's peak is its last
    hour's maximum, not its highest one. An hour can hold a maximum from
    before the meter reset it: the recorder starts each period on the last
    state it holds, and after an unclean stop (a power cut) it fills the
    periods Home Assistant was down for, up to its keep_days, from the state
    before the outage. Coming back on the 1st at 08:10 left every hour of
    that morning at the month before's peak. A later hour is always the
    meter's own.

    The month's first hour is left out, as it can still hold the month
    before's maximum before dsmr writes the reset one. And a month whose every
    hour holds the last maximum read before it was not measured at all, as
    the meter resets each month: Home Assistant was down, or the meter not
    read, for the whole of it.
    """
    end = last.replace(day=monthrange(last.year, last.month)[1])
    rows = await energy_meters._query_rows(
        hass,
        entity_id,
        _month_before(first),
        end,
        "hour",
        frozenset({"max"}),
        {"power": "kW"},
    )
    if rows is None:
        return None
    hours: list[tuple[float, float]] = []
    for row in rows:
        start = row.get("start")
        kw = row.get("max")
        if not isinstance(start, (int, float)) or not isinstance(kw, (int, float)):
            continue
        if math.isfinite(start) and math.isfinite(kw) and kw > 0.0:
            hours.append((float(start), float(kw)))
    months: dict[date, list[float]] = {}
    for start, kw in sorted(hours):
        local = dt_util.as_local(datetime.fromtimestamp(start, UTC))
        if local.day == 1 and local.hour == 0:
            continue
        months.setdefault(local.date().replace(day=1), []).append(kw)
    # The months in order, each held against the last maximum of the latest
    # month before it with any hour: an outage longer than the recorder keeps
    # leaves the months between without rows.
    peaks: dict[str, float] = {}
    previous: float | None = None
    for month, values in months.items():
        carried = previous is not None and all(kw == previous for kw in values)
        previous = values[-1]
        if first <= month <= last and not carried:
            peaks[month.isoformat()] = values[-1]
    return peaks
