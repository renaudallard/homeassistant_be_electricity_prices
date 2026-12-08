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

"""The automatic backfill's probe on a real recorder.

It reads two days of rows from the anchor asking for the mean, and it asks
the running cost too, a series with a sum and no mean. The recorder drops a
column the series cannot have and still answers with its rows
(``_existing_stat_window``); were it to answer nothing, every start would walk
the year again.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.recorder.models import StatisticData
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.be_electricity_prices.backfill_window import (
    _existing_stat_window,
)
from tests.harness import async_wait_recording_done
from tests.recorder.test_backfill_year_join import META, OLD, SID


async def test_the_probe_finds_the_running_cost_by_its_rows(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    assert await async_setup_component(hass, "sensor", {})
    await hass.async_block_till_done()
    assert await _existing_stat_window(hass, SID, OLD) is False
    rows = [
        StatisticData(
            start=OLD + timedelta(hours=hour), state=0.2 * hour, sum=0.2 * hour
        )
        for hour in range(1, 4)
    ]
    async_import_statistics(hass, META, rows)
    await async_wait_recording_done(hass)
    assert await _existing_stat_window(hass, SID, OLD) is True
    # Rows after the two days are not the anchor's.
    assert await _existing_stat_window(hass, SID, OLD - timedelta(days=2)) is False
