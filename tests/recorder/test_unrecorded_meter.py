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

"""A wired meter Home Assistant records nothing for is named on the register
Repairs card.

The recorder records no state and compiles no statistic of a sensor its
filter excludes, or one disabled, and a sensor renamed in the entity
registry takes its history to the new id while the entry still holds the
old one. Every read then answers no rows and nothing reads live today, so
the year was billed at the fees floor and no check named the meter.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from tests import make_entry
from tests.harness import async_wait_recording_done, do_adhoc_statistics

# The statistics written here took a few seconds on the x86 runner; the
# thread method ends a worker that hangs in the recorder's teardown.
pytestmark = pytest.mark.timeout(120, method="thread")

EXCLUDED = "sensor.grid_excluded"
TOTAL = {
    "device_class": "energy",
    "state_class": "total_increasing",
    "unit_of_measurement": "kWh",
}


@pytest.fixture
def recorder_config() -> dict[str, Any]:
    return {"exclude": {"entities": [EXCLUDED]}}


async def _record(hass: HomeAssistant, freezer: Any, entity_id: str) -> None:
    """1 kWh an hour for three days from 3 December 2026, compiled hourly."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    assert await async_setup_component(hass, "sensor", {})
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 12, 3)))
    for hour in range(3 * 24):
        slot = start + timedelta(hours=hour, minutes=55)
        freezer.move_to(slot + timedelta(seconds=30))
        hass.states.async_set(entity_id, str(5000.0 + hour), TOTAL)
        await async_wait_recording_done(hass)
        freezer.move_to(slot + timedelta(minutes=5, seconds=10))
        do_adhoc_statistics(hass, start=slot)
        await async_wait_recording_done(hass)
    freezer.move_to(start + timedelta(days=3, hours=12))


async def _named(hass: HomeAssistant, entity_id: str) -> str:
    entry = make_entry(consumption_kwh=entity_id, solar_regime="none")
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    assert await coordinator._find_meter_faults(dt_util.now().date())
    return coordinator._register_pair_fault


async def test_a_meter_the_recorder_excludes_is_named(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    await _record(hass, freezer, EXCLUDED)
    assert await _named(hass, EXCLUDED) == EXCLUDED


async def test_a_meter_renamed_since_it_was_picked_is_named(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """Renamed in the entity registry after it was picked: the recorder
    keeps its history under the new id (recorder/entity_registry.py), and
    the entry still reads the old one, which neither the registry nor the
    state machine knows any more."""
    registry = er.async_get(hass)
    picked = registry.async_get_or_create(
        "sensor", "test", "grid", suggested_object_id="grid"
    )
    registry.async_update_entity(picked.entity_id, new_entity_id="sensor.grid_renamed")
    await hass.async_block_till_done()
    await _record(hass, freezer, "sensor.grid_renamed")
    assert await _named(hass, "sensor.grid_renamed") == ""
    assert await _named(hass, picked.entity_id) == picked.entity_id


async def test_a_disabled_meter_is_named(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    registry = er.async_get(hass)
    meter = registry.async_get_or_create(
        "sensor",
        "test",
        "grid_off",
        suggested_object_id="grid_off",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    assert await _named(hass, meter.entity_id) == meter.entity_id
