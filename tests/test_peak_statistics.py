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


"""Past monthly peaks read off a DSMR meter's statistics (#222)."""

from __future__ import annotations

import math
from contextlib import ExitStack
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.be_electricity_prices import energy_meters
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator_peak import _months_before
from custom_components.be_electricity_prices.peak_statistics import (
    recorded_monthly_peaks,
)
from tests import make_entry
from tests.harness import MockConfigEntry
from tests.test_init import _setup_with_ev_box

_BRUSSELS = ZoneInfo("Europe/Brussels")


def _row(local: datetime, kw: Any) -> dict[str, Any]:
    """An hourly statistics row starting at the Brussels wall time ``local``."""
    return {"start": local.replace(tzinfo=_BRUSSELS).timestamp(), "max": kw}


def _dsmr_peak(hass: HomeAssistant) -> str:
    """The entity HA's dsmr integration creates for a DSMR 5B meter."""
    return (
        er.async_get(hass)
        .async_get_or_create(
            "sensor",
            "dsmr",
            "1234_belgium_maximum_demand_current_month",
            translation_key="maximum_demand_current_month",
            suggested_object_id="p1_maximum_demand_current_month",
        )
        .entity_id
    )


def _flemish(peak: str, **extra: Any) -> MockConfigEntry:
    return make_entry(
        region="flanders",
        dso="fluvius_antwerpen",
        title="Eneco (Flanders)",
        capacity_peak_sensor=peak,
        **{"capacity_mode": "sensor", **extra},
    )


async def test_each_month_takes_its_last_hour(hass: HomeAssistant) -> None:
    """The sensor only rises within a month, so its last hour is the month's
    peak. Hours before it can hold the month before's maximum: the first hour,
    and every hour the recorder filled from the state before an outage, which
    the last hour is never above. The months are Brussels months, and none
    outside the ones asked counts."""
    rows = [
        # September is only read to tell October apart.
        _row(datetime(2026, 9, 30, 23, 0), 7.5),
        _row(datetime(2026, 10, 1, 0, 0), 7.5),
        _row(datetime(2026, 10, 1, 1, 0), 0.8),
        _row(datetime(2026, 10, 25, 2, 0), 6.25),
        # 23:00 CET on 31 October, the month's last hour.
        {"start": datetime(2026, 10, 31, 22, 0, tzinfo=UTC).timestamp(), "max": 6.5},
        # 00:00 CET on 1 November, the first hour of November.
        {"start": datetime(2026, 10, 31, 23, 0, tzinfo=UTC).timestamp(), "max": 6.5},
        # Down from 22:00 on 31 October to 08:10 on 1 November: the recorder
        # filled the morning with October's maximum.
        _row(datetime(2026, 11, 1, 1, 0), 6.5),
        _row(datetime(2026, 11, 1, 7, 0), 6.5),
        _row(datetime(2026, 11, 1, 8, 0), 1.2),
        _row(datetime(2026, 11, 20, 18, 0), 4.75),
        _row(datetime(2026, 11, 21, 3, 0), None),
        _row(datetime(2026, 11, 22, 3, 0), math.nan),
        _row(datetime(2026, 11, 23, 3, 0), math.inf),
        {"max": 99.0},
        # December is not asked for.
        _row(datetime(2026, 12, 1, 1, 0), 3.0),
    ]
    query = AsyncMock(return_value=list(reversed(rows)))
    with patch.object(energy_meters, "_query_rows", query):
        peaks = await recorded_monthly_peaks(
            hass, "sensor.peak", date(2026, 10, 1), date(2026, 11, 1)
        )
    assert peaks == {"2026-10-01": 6.5, "2026-11-01": 4.75}
    assert query.await_args is not None
    assert query.await_args.args == (
        hass,
        "sensor.peak",
        date(2026, 9, 1),
        date(2026, 11, 30),
        "hour",
        frozenset({"max"}),
        {"power": "kW"},
    )


async def test_a_month_holding_only_the_month_befores_peak_was_not_measured(
    hass: HomeAssistant,
) -> None:
    """Down from mid-October to mid-December: the recorder filled November
    from October's last reading, and the meter resets each month, so a
    November that never moves off it was not read. October keeps what was
    read of it, December what the meter gave after the restart."""
    rows = [
        _row(datetime(2026, 10, 2, 12, 0), 3.0),
        _row(datetime(2026, 10, 14, 12, 0), 5.0),
        _row(datetime(2026, 10, 31, 23, 0), 5.0),
        _row(datetime(2026, 11, 1, 1, 0), 5.0),
        _row(datetime(2026, 11, 30, 23, 0), 5.0),
        _row(datetime(2026, 12, 1, 1, 0), 5.0),
        _row(datetime(2026, 12, 15, 9, 0), 2.0),
        _row(datetime(2026, 12, 31, 23, 0), 3.5),
    ]
    with patch.object(energy_meters, "_query_rows", AsyncMock(return_value=rows)):
        peaks = await recorded_monthly_peaks(
            hass, "sensor.peak", date(2026, 10, 1), date(2026, 12, 1)
        )
    assert peaks == {"2026-10-01": 5.0, "2026-12-01": 3.5}


async def test_an_outage_longer_than_the_recorder_keeps_banks_no_carried_month(
    hass: HomeAssistant,
) -> None:
    """Down from 20 September to 3 December after a power cut: the recorder
    fills only the last keep_days, from September's last reading, so October
    has no hour and November only carried ones. November is held against
    September, the latest month before it with any hour."""
    rows = [
        _row(datetime(2026, 9, 10, 12, 0), 3.0),
        _row(datetime(2026, 9, 20, 12, 0), 5.0),
        _row(datetime(2026, 11, 23, 12, 0), 5.0),
        _row(datetime(2026, 11, 30, 23, 0), 5.0),
        _row(datetime(2026, 12, 3, 10, 0), 5.0),
        _row(datetime(2026, 12, 3, 11, 0), 2.0),
    ]
    with patch.object(energy_meters, "_query_rows", AsyncMock(return_value=rows)):
        peaks = await recorded_monthly_peaks(
            hass, "sensor.peak", date(2026, 9, 1), date(2026, 12, 1)
        )
    assert peaks == {"2026-09-01": 5.0, "2026-12-01": 2.0}


async def test_a_month_read_only_in_its_first_hour_has_no_peak(
    hass: HomeAssistant,
) -> None:
    """With no hour before it to hold it against, a month whose only hour is
    its first may still show the month before's maximum."""
    rows = [
        _row(datetime(2026, 10, 1, 0, 0), 7.5),
        _row(datetime(2026, 11, 2, 12, 0), 3.0),
    ]
    with patch.object(energy_meters, "_query_rows", AsyncMock(return_value=rows)):
        peaks = await recorded_monthly_peaks(
            hass, "sensor.peak", date(2026, 10, 1), date(2026, 11, 1)
        )
    assert peaks == {"2026-11-01": 3.0}


async def test_a_month_with_nothing_above_zero_has_no_peak(
    hass: HomeAssistant,
) -> None:
    rows = [
        _row(datetime(2026, 3, 5, 12, 0), 0.0),
        _row(datetime(2026, 3, 6, 12, 0), -1),
    ]
    with patch.object(energy_meters, "_query_rows", AsyncMock(return_value=rows)):
        peaks = await recorded_monthly_peaks(
            hass, "sensor.peak", date(2026, 3, 1), date(2026, 3, 1)
        )
    assert peaks == {}


async def test_a_recorder_that_does_not_answer_reads_as_none(
    hass: HomeAssistant,
) -> None:
    with patch.object(energy_meters, "_query_rows", AsyncMock(return_value=None)):
        peaks = await recorded_monthly_peaks(
            hass, "sensor.peak", date(2026, 3, 1), date(2026, 4, 1)
        )
    assert peaks is None


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_menu_offers_it_only_on_a_dsmr_monthly_peak(
    hass: HomeAssistant,
) -> None:
    """An instantaneous power sensor's hourly maximum is a spike, not the
    quarter-hour peak, so only the meter's own entity is offered, and only
    where a measured peak is billed."""
    peak = _dsmr_peak(hass)
    opts = hass.config_entries.options
    for entry, offered in (
        (_flemish(peak), True),
        (_flemish("sensor.house_power"), False),
        (_flemish(peak, capacity_mode="fixed", capacity_fixed_kw=4.0), False),
        (_flemish(peak, analog_meter=True), False),
        (_flemish(peak, meter="exclusive_night"), False),
        (make_entry(capacity_peak_sensor=peak, capacity_mode="sensor"), False),
    ):
        entry.add_to_hass(hass)
        result = await opts.async_init(entry.entry_id)
        assert ("load_monthly_peaks" in result["menu_options"]) is offered
        opts.async_abort(result["flow_id"])


async def _open(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    opts = hass.config_entries.options
    result = await opts.async_init(entry.entry_id)
    return dict(
        await opts.async_configure(
            result["flow_id"], {"next_step_id": "load_monthly_peaks"}
        )
    )


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_months_with_none_banked_are_banked_once_confirmed(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The form lists what the statistics hold for the closed months with no
    peak banked and banks nothing until it is submitted. A month the entry
    measured is never replaced, nor one banked after the form was shown, nor
    one the store no longer keeps."""
    peak = _dsmr_peak(hass)
    entry = _flemish(peak)
    entry.add_to_hass(hass)
    with ExitStack() as stack:
        for p in await _setup_with_ev_box(hass, entry):
            stack.enter_context(p)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coord = entry.runtime_data
        running = coord._running_month()
        month = {n: _months_before(running, n).isoformat() for n in range(1, 49)}
        coord._peak_history = {month[1]: 9.0, month[2]: 7.0}
        recorded = {
            month[1]: 12.0,
            month[2]: 3.0,
            month[3]: 5.5,
            month[4]: 6.25,
            month[47]: 4.0,
        }
        with patch(
            "custom_components.be_electricity_prices.coordinator_peak."
            "recorded_monthly_peaks",
            AsyncMock(return_value=recorded),
        ) as read:
            result = await _open(hass, entry)
            # The menu choice sent a second time shows the form again.
            again = await hass.config_entries.options.async_configure(
                result["flow_id"], {"next_step_id": "load_monthly_peaks"}
            )
        assert again["step_id"] == "load_monthly_peaks"
        assert again["description_placeholders"] == result["description_placeholders"]
        assert read.await_args is not None
        first, last = read.await_args.args[2:]
        assert (first.isoformat(), last.isoformat()) == (month[47], month[1])
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["step_id"] == "load_monthly_peaks"
        assert result["description_placeholders"] == {
            "peaks": "\n".join(
                (
                    f"- {month[47][:7]}: 4.00 kW",
                    f"- {month[4][:7]}: 6.25 kW",
                    f"- {month[3][:7]}: 5.50 kW",
                )
            ),
        }
        assert coord._peak_history == {month[1]: 9.0, month[2]: 7.0}

        # Banked by the tick in the meantime: kept as measured.
        coord._peak_history[month[4]] = 8.0
        result = dict(
            await hass.config_entries.options.async_configure(result["flow_id"], {})
        )
        assert result["type"] == data_entry_flow.FlowResultType.ABORT
        assert result["reason"] == "monthly_peaks_loaded"
        assert result["description_placeholders"] == {"months": "2"}
        await hass.async_block_till_done()
        expected = {
            month[47]: 4.0,
            month[4]: 8.0,
            month[3]: 5.5,
            month[2]: 7.0,
            month[1]: 9.0,
        }
        assert coord._peak_history == expected
        assert list(coord._peak_history) == sorted(expected)
        stored = hass_storage[f"{DOMAIN}_cache_{entry.entry_id}"]["data"]["peak"]
        assert stored["history"] == expected

        assert await coord.bank_recorded_peaks({month[48]: 3.0}) == 0
        assert month[48] not in coord._peak_history

        # Every month shown banked since: nothing was added, and it says so.
        with patch(
            "custom_components.be_electricity_prices.coordinator_peak."
            "recorded_monthly_peaks",
            AsyncMock(return_value={month[5]: 2.5}),
        ):
            result = await _open(hass, entry)
        coord._peak_history[month[5]] = 3.0
        result = dict(
            await hass.config_entries.options.async_configure(result["flow_id"], {})
        )
        assert result["reason"] == "no_recorded_peaks"
        assert coord._peak_history[month[5]] == 3.0
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.parametrize("expected_lingering_timers", [True])
@pytest.mark.parametrize(
    ("answer", "reason"),
    [(None, "monthly_peaks_unreadable"), ({}, "no_recorded_peaks")],
)
async def test_nothing_to_show_aborts(
    hass: HomeAssistant, answer: dict[str, float] | None, reason: str
) -> None:
    peak = _dsmr_peak(hass)
    entry = _flemish(peak)
    entry.add_to_hass(hass)
    with ExitStack() as stack:
        for p in await _setup_with_ev_box(hass, entry):
            stack.enter_context(p)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        with patch(
            "custom_components.be_electricity_prices.coordinator_peak."
            "recorded_monthly_peaks",
            AsyncMock(return_value=answer),
        ):
            result = await _open(hass, entry)
        assert result["type"] == data_entry_flow.FlowResultType.ABORT
        assert result["reason"] == reason
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_an_entry_that_is_not_loaded_banks_nothing(
    hass: HomeAssistant,
) -> None:
    entry = _flemish(_dsmr_peak(hass))
    entry.add_to_hass(hass)
    result = await _open(hass, entry)
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "compare_all_entry_reloading"
