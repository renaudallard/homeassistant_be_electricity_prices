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

"""The backfill against Home Assistant's own recorder, on an in-memory database.

In a module of its own because the recorder has to be set up before ``hass``,
which the fixtures of conftest.py ask for in every test: the two that do are
replaced here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.core import HomeAssistant


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """No integration is loaded here."""


@pytest.fixture(autouse=True)
def _force_brussels_timezone() -> None:
    """No local time is read here."""


async def test_a_clear_empties_the_series_on_the_real_recorder(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    """The recorder deletes statistics on its own thread alone and raises on
    any other, which the stand-ins of test_backfill.py never did: every run
    with clear on stopped there."""
    from homeassistant.components.recorder.statistics import (
        async_import_statistics,
        get_metadata,
    )

    from custom_components.be_electricity_prices.backfill_window import _clear_all

    def metadata(sid: str) -> Any:
        return {
            "source": "recorder",
            "statistic_id": sid,
            "name": None,
            "unit_of_measurement": "EUR/kWh",
            "unit_class": None,
            "has_mean": True,
            "has_sum": False,
            "mean_type": 1,
        }

    row: Any = {"start": datetime(2026, 1, 1, tzinfo=UTC), "mean": 0.3}
    ids = ["sensor.wiped", "sensor.kept"]
    for sid in ids:
        async_import_statistics(hass, metadata(sid), [row])
    await recorder_mock.async_block_till_done()

    def held() -> set[str]:
        return set(get_metadata(hass, statistic_ids=set(ids)))

    assert await recorder_mock.async_add_executor_job(held) == set(ids)
    await _clear_all(hass, ["sensor.wiped"])
    assert await recorder_mock.async_add_executor_job(held) == {"sensor.kept"}
