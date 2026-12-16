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

"""Sharing a meter outage's energy out over its days."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import energy_meters
from custom_components.be_electricity_prices.meter_daily import _daily_kwh
from custom_components.be_electricity_prices.meter_outages import (
    LEAD_DAYS,
    carries_outages,
    note_restart,
    noting_restarts,
    spread_outages,
)
from custom_components.be_electricity_prices.year_ahead import YEAR_AHEAD, YearAhead


def test_the_first_day_back_is_shared_over_the_outage() -> None:
    days = {date(2026, 1, n): 10.0 for n in range(1, 11) if n not in (4, 5)}
    days[date(2026, 1, 6)] = 30.0
    assert spread_outages(days, set()) == {date(2026, 1, n): 10.0 for n in range(1, 11)}


def test_an_outage_is_shared_out_from_a_day_whose_figure_was_dropped() -> None:
    """A read ahead's first reading is dropped for what it carried from
    before the read, and with readings a month apart it is the only day on
    record before the next one, which kept the whole month on its own day.
    Shared out from it, each day of the month holds its share."""
    days = {date(2026, 2, 20): 310.0}
    shared = spread_outages(days, {date(2026, 1, 20)})
    assert shared == {date(2026, 1, 20) + timedelta(days=n): 10.0 for n in range(1, 32)}


def test_an_outage_whose_sum_started_over_stays_missing() -> None:
    """A restart inside the outage lost its energy, and the days before the
    first one on record are none of an outage's."""
    days = {date(2026, 1, n): 10.0 for n in range(3, 11) if n not in (5, 6, 7)}
    assert spread_outages(days, {date(2026, 1, 7)}) == days


async def test_only_a_total_increasing_meter_carries_an_outage(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("sensor.a", "1", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.b", "1", {"state_class": "total"})
    assert carries_outages(hass, "sensor.a")
    assert not carries_outages(hass, "sensor.b")
    assert not carries_outages(hass, "sensor.c")


async def test_a_meter_not_loaded_yet_is_judged_on_its_registry_entry(
    hass: HomeAssistant,
) -> None:
    """At startup the meter's integration may not have written a state yet:
    the class its registry entry kept says whether it carries an outage."""
    registry = er.async_get(hass)
    carrying = registry.async_get_or_create(
        "sensor", "p1", "import", capabilities={"state_class": "total_increasing"}
    )
    cycling = registry.async_get_or_create(
        "sensor", "p1", "cycle", capabilities={"state_class": "total"}
    )
    assert hass.states.get(carrying.entity_id) is None
    assert carries_outages(hass, carrying.entity_id)
    assert not carries_outages(hass, cycling.entity_id)
    # A state, once written, is what the meter says now.
    hass.states.async_set(carrying.entity_id, "1", {"state_class": "total"})
    assert not carries_outages(hass, carrying.entity_id)


async def test_a_restart_read_off_last_year_lands_on_the_day_read(
    hass: HomeAssistant,
) -> None:
    """On a read ahead, 3 January 2027 is read off 3 January 2026, and a sum
    started over on the latter starts it over on the former."""

    async def read(
        _hass: Any, _entity_id: str, start: date, _end: date, _period: str
    ) -> list[tuple[datetime, float]]:
        if start.year == 2026:
            note_restart(date(2026, 1, 3))
        return []

    ahead = YearAhead(pivot=date(2027, 1, 1), card=cast(Any, None))
    token = YEAR_AHEAD.set(ahead)
    try:
        with (
            patch.object(energy_meters, "_read_deltas", new=read),
            patch.object(energy_meters, "_read_ahead", return_value=True),
            noting_restarts() as restarts,
        ):
            await energy_meters._recorder_deltas(
                hass, "sensor.a", date(2027, 1, 1), date(2027, 1, 5), "day"
            )
    finally:
        YEAR_AHEAD.reset(token)
    assert restarts == {date(2027, 1, 3)}


async def test_a_carrying_meter_is_read_from_before_its_window(
    hass: HomeAssistant,
) -> None:
    """The meter went away during 31 December and came back on 4 January: a
    window from 1 January is read from LEAD_DAYS before it, so the 31st is
    on record and the 4th is shared out over the three days without rows.
    Only the window's days come back. A meter that does not carry an outage
    is read from the window's own first day."""
    asked: list[date] = []

    async def read(
        _hass: Any, _entity_id: str, start: date, _end: date
    ) -> dict[date, float]:
        asked.append(start)
        days = {date(2025, 12, n): 10.0 for n in range(25, 32)}
        days |= {date(2026, 1, 4): 40.0, date(2026, 1, 5): 10.0}
        return {day: kwh for day, kwh in days.items() if day >= start}

    hass.states.async_set("sensor.a", "1", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.b", "1", {"state_class": "total"})
    window = (date(2026, 1, 1), date(2026, 1, 5))
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=read),
        patch.object(dt_util, "now", return_value=datetime(2026, 2, 1, tzinfo=UTC)),
    ):
        carried = await _daily_kwh(hass, "sensor.a", *window)
        as_read = await _daily_kwh(hass, "sensor.b", *window)
    assert asked == [date(2026, 1, 1) - timedelta(days=LEAD_DAYS), date(2026, 1, 1)]
    assert carried == {date(2026, 1, n): 10.0 for n in range(1, 6)}
    assert as_read == {date(2026, 1, 4): 40.0, date(2026, 1, 5): 10.0}


async def test_a_first_bucket_dropped_for_what_it_carries_is_noted(
    hass: HomeAssistant,
) -> None:
    """A daily read whose first row holds energy from before the read drops
    it. The days before it are then no outage to share a later day over,
    which matters where rows of another read come ahead of it, as on a read
    ahead."""
    first = dt_util.start_of_local_day(date(2026, 1, 9)).astimezone(UTC)
    rows = [
        {"start": first.timestamp(), "sum": 5_072.0, "change": 72.0},
        {
            "start": (first + timedelta(days=1)).timestamp(),
            "sum": 5_096.0,
            "change": 24.0,
        },
    ]

    async def recorder_rows(*_args: object, **_kwargs: object) -> list[Any]:
        return rows

    with (
        patch.object(energy_meters, "_recorder_rows", new=recorder_rows),
        noting_restarts() as restarts,
    ):
        read = await energy_meters._read_deltas(
            hass, "sensor.a", date(2026, 1, 9), date(2026, 1, 10), "day"
        )
    assert [kwh for _when, kwh in read] == [24.0]
    assert restarts == {date(2026, 1, 9)}
    days = {date(2026, 1, 6): 24.0, date(2026, 1, 10): 24.0}
    assert spread_outages(days, restarts) == days


@pytest.mark.parametrize("change", [0.0, 2.0**-39, -(2.0**-39)])
async def test_a_first_bucket_that_did_not_move_is_kept(
    hass: HomeAssistant, caplog: Any, change: float
) -> None:
    """The first change is the sum less the last one before the window, so
    one within float noise of zero carried nothing from before it: a
    measured zero, not a bucket to drop with its day noted."""
    first = dt_util.start_of_local_day(date(2026, 1, 9)).astimezone(UTC)
    rows = [
        {"start": first.timestamp(), "sum": 5_000.0 + change, "change": change},
        {
            "start": (first + timedelta(days=1)).timestamp(),
            "sum": 5_024.0,
            "change": 24.0,
        },
    ]

    async def recorder_rows(*_args: object, **_kwargs: object) -> list[Any]:
        return rows

    with (
        patch.object(energy_meters, "_recorder_rows", new=recorder_rows),
        noting_restarts() as restarts,
        caplog.at_level("WARNING"),
    ):
        read = await energy_meters._read_deltas(
            hass, "sensor.a", date(2026, 1, 9), date(2026, 1, 10), "day"
        )
    assert [kwh for _when, kwh in read] == [0.0, 24.0]
    assert not restarts
    assert "accumulated before" not in caplog.text


async def test_float_noise_off_zero_is_a_measured_zero(
    hass: HomeAssistant, caplog: Any
) -> None:
    """Adjusted sums leave a day that did not move a float step off zero,
    -2**-39 kWh on a sum near 5000 kWh (issue #205). That day reads zero,
    without a restart or a warning; a real negative change still is one."""
    first = dt_util.start_of_local_day(date(2026, 1, 8)).astimezone(UTC)
    changes = (24.0, -(2.0**-39), 2.0**-39, 24.0, -40.0)
    rows = [
        {"start": (first + timedelta(days=n)).timestamp(), "change": change}
        for n, change in enumerate(changes)
    ]
    total = 5_000.0
    for row in rows:
        total += max(row["change"], 0.0)
        row["sum"] = total

    async def recorder_rows(*_args: object, **_kwargs: object) -> list[Any]:
        return rows

    with (
        patch.object(energy_meters, "_recorder_rows", new=recorder_rows),
        noting_restarts() as restarts,
        caplog.at_level("WARNING"),
    ):
        read = await energy_meters._read_deltas(
            hass, "sensor.a", date(2026, 1, 9), date(2026, 1, 11), "day"
        )
    assert [kwh for _when, kwh in read] == [0.0, 0.0, 24.0]
    assert not restarts
    assert "negative change" not in caplog.text

    with (
        patch.object(energy_meters, "_recorder_rows", new=recorder_rows),
        noting_restarts() as restarts,
        caplog.at_level("WARNING"),
    ):
        read = await energy_meters._read_deltas(
            hass, "sensor.a", date(2026, 1, 9), date(2026, 1, 12), "day"
        )
    assert [kwh for _when, kwh in read] == [0.0, 0.0, 24.0]
    assert restarts == {date(2026, 1, 12)}
    assert "reported -40.0 kWh of negative change" in caplog.text


async def test_an_hourly_window_needs_the_hour_right_before_it(
    hass: HomeAssistant,
) -> None:
    """The sensor recorded the day before until 19:00, then nothing until
    the window opened: Home Assistant puts 20:00 to midnight's 4 kWh in the
    window's first hour. An earlier hour of the day read ahead is no run-up,
    so that hour is dropped rather than billed, and the window is one hour
    short of whole, as an hour that was not read is."""
    first = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    total = 1_000.0
    rows: list[dict[str, float]] = []
    for hour in range(20):
        total += 1.0
        start = first - timedelta(hours=24 - hour)
        rows.append({"start": start.timestamp(), "change": 1.0, "sum": total})
    total += 4.0
    for hour in range(24):
        total += 1.0
        start = first + timedelta(hours=hour)
        change = 5.0 if hour == 0 else 1.0
        rows.append({"start": start.timestamp(), "change": change, "sum": total})

    async def recorder_rows(*_args: object, **_kwargs: object) -> list[Any]:
        return rows

    with patch.object(energy_meters, "_recorder_rows", new=recorder_rows):
        read = await energy_meters._read_deltas(
            hass, "sensor.a", date(2026, 1, 1), date(2026, 1, 1), "hour"
        )
    assert len(read) == 23
    assert sum(kwh for _when, kwh in read) == 23.0

    # With 23:00 recorded, the first hour is measured from it and kept.
    rows.insert(
        20,
        {
            "start": (first - timedelta(hours=1)).timestamp(),
            "change": 4.0,
            "sum": total - 24.0,
        },
    )
    rows[21]["change"] = 1.0
    with patch.object(energy_meters, "_recorder_rows", new=recorder_rows):
        read = await energy_meters._read_deltas(
            hass, "sensor.a", date(2026, 1, 1), date(2026, 1, 1), "hour"
        )
    assert len(read) == 24
    assert sum(kwh for _when, kwh in read) == 24.0
