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

"""What the backfill's clear option leaves of a series, on the real recorder.

The recorder deletes statistics on its own thread alone and raises on any
other, which the stand-ins of test_backfill.py never did: every run with
clear on stopped there.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices.backfill_window import _clear_all

WIPED = "sensor.be_current_price"
KEPT = "sensor.be_energy_price"


async def test_the_rows_imported_after_a_clear_are_all_the_series_holds(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    """The import is queued behind the clear, so it writes on an empty series
    whenever the recorder gets to them, and no other series is touched."""
    first = datetime(2026, 1, 1, tzinfo=UTC)
    later = first + timedelta(days=1)

    def write(sid: str, start: datetime) -> None:
        meta = StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=sid,
            unit_class=None,
            unit_of_measurement="EUR/kWh",
        )
        async_import_statistics(hass, meta, [StatisticData(start=start, mean=0.3)])

    def held() -> dict[str, list[float]]:
        rows = statistics_during_period(
            hass, first, None, {WIPED, KEPT}, "hour", None, {"mean"}
        )
        return {sid: [row["start"] for row in rows[sid]] for sid in rows}

    async def written() -> None:
        """A clear of nothing, queued last, says when all before it is done.
        The queue is empty already while the recorder runs its last task, and
        async_block_till_done comes back then."""
        done = asyncio.Event()
        recorder_mock.async_clear_statistics(
            [], on_done=lambda: hass.loop.call_soon_threadsafe(done.set)
        )
        await done.wait()

    write(WIPED, first)
    write(KEPT, first)
    await written()
    assert await hass.async_add_executor_job(held) == {
        WIPED: [first.timestamp()],
        KEPT: [first.timestamp()],
    }
    _clear_all(hass, [WIPED])
    write(WIPED, later)
    await written()
    assert await hass.async_add_executor_job(held) == {
        WIPED: [later.timestamp()],
        KEPT: [first.timestamp()],
    }
