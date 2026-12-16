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

"""A meter history imported into the recorder by hand.

Readings typed in once or twice a month, or the hours worked out between
them and imported as deltas, which the import_statistics integration turns
into sums worked back from the first row the meter itself recorded: its
first row then sits an hour before the first delta, below zero.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_import_statistics,
)
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import energy_meters
from tests.harness import async_wait_recording_done

# Importing these hours into a real recorder took about a second on the x86
# runner. A test stopped by its timeout while a worker waits on the recorder
# can hang in its teardown, so the thread method ends the process instead.
pytestmark = pytest.mark.timeout(120, method="thread")

METER = "sensor.p1_import"
ATTRIBUTES = {
    "device_class": "energy",
    "state_class": "total_increasing",
    "unit_of_measurement": "kWh",
}


def _hour(day: date, hour: int = 0) -> datetime:
    return dt_util.start_of_local_day(day).astimezone(UTC) + timedelta(hours=hour)


async def _brussels(hass: HomeAssistant) -> None:
    """Before any row is built: the rows sit on Brussels days."""
    await hass.config.async_set_time_zone("Europe/Brussels")


async def _import(hass: HomeAssistant, rows: list[tuple[datetime, float]]) -> None:
    """``rows`` of (hour, sum) as the meter's statistics, the state the sum."""
    assert await async_setup_component(hass, "sensor", {})
    await hass.async_block_till_done()
    hass.states.async_set(METER, "0", ATTRIBUTES)
    meta = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=None,
        source="recorder",
        statistic_id=METER,
        unit_class="energy",
        unit_of_measurement="kWh",
    )
    async_import_statistics(
        hass,
        meta,
        [StatisticData(start=when, state=total, sum=total) for when, total in rows],
    )
    await async_wait_recording_done(hass)


def _delta_import(first: date, days: int, per_hour: float, ref: float) -> list[Any]:
    """What a delta import of ``per_hour`` kWh an hour from ``first`` writes,
    worked back from a row of sum ``ref`` right after it: an extra row an
    hour before the first delta, then one an hour."""
    hours = days * 24
    start = _hour(first)
    return [
        (start + timedelta(hours=n - 1), ref - (hours - n) * per_hour)
        for n in range(hours + 1)
    ]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == energy_meters.__name__ and r.levelno >= logging.WARNING
    ]


async def test_the_first_row_of_a_delta_import_is_no_restart(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Five days of 1 kWh an hour from 5 January, worked back from a sum of
    10: the first row, at 23:00 on the 4th, holds a sum of -110, and Home
    Assistant counts its change from zero. Read over a window holding it,
    that was a 110 kWh negative change, logged as a recorder that started
    its sum over. It is nothing of the meter's and is dropped quietly."""
    await _brussels(hass)
    await _import(hass, _delta_import(date(2026, 1, 5), 5, 1.0, 10.0))
    freezer.move_to(_hour(date(2026, 1, 20), 12))
    caplog.set_level(logging.WARNING)
    days = await energy_meters._recorder_daily_kwh(
        hass, METER, date(2026, 1, 4), date(2026, 1, 9)
    )
    assert days == {date(2026, 1, 5) + timedelta(days=n): 24.0 for n in range(5)}
    hours = await energy_meters._recorder_hourly_kwh(
        hass, METER, date(2026, 1, 4), date(2026, 1, 9)
    )
    assert sum(hours.values()) == 120.0
    assert len(hours) == 120
    assert _warnings(caplog) == []


async def test_the_first_day_of_a_delta_import_is_not_known_by_the_day(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Deltas from 01:00 on 5 January: the first row, at 00:00, shares the
    day with 23 of them, and by the day Home Assistant counts the whole day
    from zero, below it. What the day used is not known, so it goes with
    the row, quietly; by the hour only the first row does."""
    await _brussels(hass)
    rows = _delta_import(date(2026, 1, 5), 5, 1.0, 10.0)
    await _import(hass, [(when + timedelta(hours=1), total) for when, total in rows])
    freezer.move_to(_hour(date(2026, 1, 20), 12))
    caplog.set_level(logging.WARNING)
    days = await energy_meters._recorder_daily_kwh(
        hass, METER, date(2026, 1, 4), date(2026, 1, 10)
    )
    assert days == {
        **{date(2026, 1, 6) + timedelta(days=n): 24.0 for n in range(4)},
        date(2026, 1, 10): 1.0,
    }
    hours = await energy_meters._recorder_hourly_kwh(
        hass, METER, date(2026, 1, 4), date(2026, 1, 10)
    )
    assert sum(hours.values()) == 120.0
    assert _warnings(caplog) == []
