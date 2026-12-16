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

"""The rows a meter read already held answers a narrower read with.

Split out of ``energy_meters``: what the recorder would return for a window
an earlier read of the same meter covers, the daily rows included, which it
builds out of the hours the way Home Assistant does.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.util import dt as dt_util


def _held_rows(
    held: Iterable[tuple[str, date, date, list[Any]]],
    start: date,
    end: date,
    period: str,
    wanted: frozenset[str],
) -> list[Any] | None:
    """The rows the recorder would return for ``start`` to ``end``, taken
    from a read ``held`` that covers them, or ``None`` when none does.

    Home Assistant seeds a window's first change from the last row before
    it and every later one from the row before, so the rows of a narrower
    window are the same rows, change included, as long as the wider read
    holds everything from its own start. A daily window is rebuilt from the
    hours where the read can say which row precedes it.

    A daily query runs a day past ``end``: Home Assistant moves its end to
    the midnight after the one it is handed, which is already the one after
    ``end`` (:func:`energy_meters._query_rows`). The hours have to reach
    that far, which those read up to today do, since no row lies ahead of
    the clock.
    """
    first = dt_util.start_of_local_day(start).timestamp()
    reach = end + timedelta(days=2 if period == "day" else 1)
    stop = dt_util.start_of_local_day(reach).timestamp()
    today = dt_util.now().date()
    for held_period, held_start, held_end, rows in held:
        if held_start > start or held_end < end:
            continue
        if held_period == period:
            return [row for row in rows if first <= row["start"] < stop]
        if (
            period == "day"
            and held_period == "hour"
            and "sum" in wanted
            and (held_end > end or held_end >= today)
        ):
            days = _days_from_hours(rows, first, stop)
            if days is not None:
                return days
    return None


def _days_from_hours(rows: list[Any], first: float, stop: float) -> list[Any] | None:
    """The daily rows Home Assistant builds out of these hours from
    ``first`` to ``stop``, or ``None`` when they cannot say what it would.

    Its own two steps, done the same way on the same figures: each local
    day takes the sum and state of its last hour (``_reduce_statistics``), and its
    change is that sum less the one before it, the first day's taken from
    the last row before the window (``_augment_result_with_change``). That
    row has to be among the hours: one further back, or none at all, is
    something only the recorder knows. A missing sum is left to it too.
    """
    inside = [row for row in rows if first <= row["start"] < stop]
    if not inside:
        return []
    before = [row for row in rows if row["start"] < first]
    if not before or any(row.get("sum") is None for row in (before[-1], *inside)):
        return None
    local = partial(datetime.fromtimestamp, tz=dt_util.get_default_time_zone())
    days: list[dict[str, Any]] = []
    for row in inside:
        midnight = local(row["start"]).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        if not days or days[-1]["start"] != midnight.timestamp():
            days.append(
                {
                    "start": midnight.timestamp(),
                    "end": (midnight + timedelta(days=1)).timestamp(),
                }
            )
        days[-1]["sum"] = row["sum"]
        if "state" in row:
            days[-1]["state"] = row["state"]
    prev = before[-1]["sum"]
    for day in days:
        day["change"] = day["sum"] - prev
        prev = day["sum"]
    return days
