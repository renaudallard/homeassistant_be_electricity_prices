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
from custom_components.be_electricity_prices.energy_meters import reading_year_ahead
from custom_components.be_electricity_prices.meter_daily import (
    _measured_total,
    _resolve_daily_kwh,
)
from custom_components.be_electricity_prices.meter_outages import noting_restarts
from custom_components.be_electricity_prices.projected_volume import (
    _same_days_last_year,
)
from custom_components.be_electricity_prices.providers._rates import FixedRates
from custom_components.be_electricity_prices.providers.base import DsoOverlay
from custom_components.be_electricity_prices.year_ahead import YearAhead
from custom_components.be_electricity_prices.year_end_cost import (
    _compute_year_end_cost,
)
from tests import make_entry, make_snapshot, make_stub_extractor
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


async def _import(
    hass: HomeAssistant, rows: list[tuple[datetime, float]], reading: float = 0.0
) -> None:
    """``rows`` of (hour, sum) as the meter's statistics, the state the sum
    plus ``reading``: an import given the meter's reading as its sum by
    default, a sensor Home Assistant compiled from a first reading of
    ``reading`` otherwise."""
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
        [
            StatisticData(start=when, state=total + reading, sum=total)
            for when, total in rows
        ],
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


def _readings(days: list[date], per_day: float) -> list[Any]:
    """A reading typed in at midnight on each of ``days``, ``per_day`` kWh a
    day since the first, each imported as the one row of its hour."""
    first = days[0]
    return [(_hour(day), 1000.0 + (day - first).days * per_day) for day in days]


def _twice_a_month(first: date, last: date) -> list[date]:
    out = []
    day = first
    while day <= last:
        if day.day in (1, 16):
            out.append(day)
        day += timedelta(days=1)
    return out


async def test_what_the_read_ahead_drops_before_the_window_is_not_logged(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Readings on the 1st and 16th from November, 10 kWh a day. A window
    from 1 January is read from 1 December, whose bucket carries the second
    half of November and was logged as energy before the window: it is
    before it, and the window is measured whole without it, each gap shared
    out over its days."""
    await _brussels(hass)
    await _import(
        hass, _readings(_twice_a_month(date(2025, 11, 1), date(2026, 3, 1)), 10.0)
    )
    freezer.move_to(_hour(date(2026, 3, 10), 12))
    caplog.set_level(logging.WARNING)
    measured = await _measured_total(hass, METER, date(2026, 1, 1), date(2026, 2, 16))
    assert measured.kwh == pytest.approx(470.0)
    assert measured.days_with_data == 47
    assert _warnings(caplog) == []


async def test_a_reading_gap_reaching_into_the_window_is_logged(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Readings on 1 November and 20 January only: the read ahead of a window
    from 1 January finds the 20th first, carrying days of the window, so it
    is still logged, and named by the window's first day."""
    await _brussels(hass)
    await _import(
        hass, _readings([date(2025, 11, 1), date(2026, 1, 20), date(2026, 2, 1)], 10.0)
    )
    freezer.move_to(_hour(date(2026, 3, 10), 12))
    caplog.set_level(logging.WARNING)
    await _measured_total(hass, METER, date(2026, 1, 1), date(2026, 2, 28))
    lines = _warnings(caplog)
    assert len(lines) == 1
    assert "no statistics immediately before 2026-01-01" in lines[0]


async def test_a_restart_is_logged_only_inside_the_window(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Sums that start over on 10 December and again on 10 January. A
    window from 1 January is read from 1 December: the restart before the
    window is outside it and dropped quietly, the one inside it is logged,
    between the window's own days."""
    await _brussels(hass)
    await _import(
        hass,
        [
            (_hour(date(2025, 12, 5)), 1000.0),
            (_hour(date(2025, 12, 10)), 100.0),
            (_hour(date(2025, 12, 20)), 200.0),
            (_hour(date(2026, 1, 1)), 300.0),
            (_hour(date(2026, 1, 10)), 50.0),
            (_hour(date(2026, 1, 20)), 150.0),
        ],
    )
    freezer.move_to(_hour(date(2026, 3, 10), 12))
    caplog.set_level(logging.WARNING)
    await _measured_total(hass, METER, date(2026, 1, 1), date(2026, 1, 31))
    lines = _warnings(caplog)
    assert len(lines) == 1
    assert "reported -250.0 kWh of negative change between 2026-01-01 and" in lines[0]
    assert "2026-01-31" in lines[0]


async def test_readings_a_month_apart_are_shared_from_the_first_read(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """Readings on the 20th of each month, 10 kWh a day. A window from 16
    February is read from 16 January, whose first reading, the 20th, is
    dropped for what it carried from before the read: the next one, on 20
    February, kept the month on its own day, 310 kWh, and the window read
    900 kWh over 60 days. Shared out from the dropped reading's day, the
    window holds its 640 kWh over 64 days, to the last reading."""
    await _brussels(hass)
    days = [date(2025, 12, 20), date(2026, 1, 20), date(2026, 2, 20)]
    days += [date(2026, 3, 20), date(2026, 4, 20), date(2026, 5, 20)]
    await _import(hass, _readings(days, 10.0))
    freezer.move_to(_hour(date(2026, 6, 10), 12))
    measured = await _measured_total(hass, METER, date(2026, 2, 16), date(2026, 4, 30))
    assert measured.kwh == pytest.approx(640.0)
    assert measured.days_with_data == 64


async def test_a_restart_read_past_the_window_is_not_logged(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The same readings with the sum starting over on 10 January 2026.
    Measuring last year's 16 to 31 December reads on into January for the
    reading that closes the gap, and the restart there is outside the
    window: the year to date names it, this read does not."""
    await _brussels(hass)
    restart = _hour(date(2026, 1, 10))
    # What the register read on 10 January, less the 50 it starts over at.
    offset = 1000.0 + (date(2026, 1, 10) - date(2025, 11, 1)).days * 10.0 - 50.0
    readings = _readings(_twice_a_month(date(2025, 11, 1), date(2026, 12, 1)), 10.0)
    rows = [
        (when, total - offset if when > restart else total) for when, total in readings
    ]
    rows.append((restart, 50.0))
    await _import(hass, sorted(rows))
    freezer.move_to(_hour(date(2026, 12, 16), 12))
    caplog.set_level(logging.WARNING)
    entry = make_entry(consumption_kwh=METER, solar_regime="none")
    last = await _same_days_last_year(
        hass, entry, date(2026, 12, 16), side="consumption"
    )
    assert last is not None
    assert last.kwh == pytest.approx(160.0)
    assert _warnings(caplog) == []


async def test_last_years_days_are_measured_through_a_gap_closing_in_january(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """Readings on the 1st and 16th, 10 kWh a day. On 16 December 2026 the
    year-end cost needs last year's 16 to 31 December, which sit in the gap
    the reading of 1 January 2026 closes: read to 31 December only, they had
    no row, and the year-end cost and the projected volumes stayed unknown.
    Shared out from that reading, they are 160 kWh over 16 days."""
    await _brussels(hass)
    await _import(
        hass, _readings(_twice_a_month(date(2025, 11, 1), date(2026, 12, 1)), 10.0)
    )
    freezer.move_to(_hour(date(2026, 12, 16), 12))
    entry = make_entry(consumption_kwh=METER, solar_regime="none")
    last = await _same_days_last_year(
        hass, entry, date(2026, 12, 16), side="consumption"
    )
    assert last is not None
    assert last.kwh == pytest.approx(160.0)
    assert last.days_with_data == 16
    strict = await _same_days_last_year(
        hass, entry, date(2026, 12, 16), side="consumption", as_recorded=True
    )
    assert strict is None


async def test_the_year_end_walk_shares_last_years_gaps_out(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """The same readings: the walk to 31 December reads the rest of the year
    off last year's days, which it took as recorded and billed at nothing
    from the 17th. Shared out like the volume, each holds its 10 kWh."""
    await _brussels(hass)
    await _import(
        hass, _readings(_twice_a_month(date(2025, 11, 1), date(2026, 12, 1)), 10.0)
    )
    today = date(2026, 12, 16)
    freezer.move_to(_hour(today, 12))
    entry = make_entry(consumption_kwh=METER, solar_regime="none")
    with reading_year_ahead(YearAhead(today, make_snapshot())):
        days = await _resolve_daily_kwh(
            hass, entry, date(2026, 12, 31), start=date(2026, 12, 1)
        )
    assert days is not None
    ahead = {day: row[0] for day, row in days.items() if day >= today}
    assert ahead == pytest.approx({today + timedelta(days=n): 10.0 for n in range(16)})


async def test_a_reading_after_the_window_carrying_its_days_is_logged(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Readings on 1 November 2025 and 10 January 2026. Measuring last
    year's 16 to 31 December reads on into January, whose reading is the
    first the read finds: it carries the window's days with the rest, so
    it is dropped and named by the window's first day, though it lies
    after the window."""
    await _brussels(hass)
    days = [date(2025, 11, 1), date(2026, 1, 10), date(2026, 2, 1)]
    await _import(hass, _readings(days, 10.0))
    freezer.move_to(_hour(date(2026, 12, 16), 12))
    caplog.set_level(logging.WARNING)
    entry = make_entry(consumption_kwh=METER, solar_regime="none")
    last = await _same_days_last_year(
        hass, entry, date(2026, 12, 16), side="consumption"
    )
    assert last is None
    lines = _warnings(caplog)
    assert len(lines) == 1
    assert "no statistics immediately before 2025-12-16" in lines[0]


async def test_an_hourly_walk_is_not_projected_through_a_gap_it_begins_in(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """Last year read on 16 November and 1, 16 and 31 December, 10 kWh a
    day, and on 10 December 2026 the rest of the year is last year's 10 to
    31 December. Measured, the gap the 16th closes is shared out from the
    1st, and those days count as covered; the hourly walk reads them as
    recorded, drops the reading of the 16th as carrying what came before,
    and billed 150 kWh where 220 were used. So it is not projected, while
    the per-day walk, which shares the gap out too, is."""
    await _brussels(hass)
    days = [
        date(2025, 11, 16),
        date(2025, 12, 1),
        date(2025, 12, 16),
        date(2025, 12, 31),
        *_twice_a_month(date(2026, 1, 16), date(2026, 12, 1)),
    ]
    await _import(hass, _readings(days, 10.0))
    freezer.move_to(_hour(date(2026, 12, 10), 12))
    hourly = make_entry(
        meter="dynamic",
        title="impact",
        solar_regime="none",
        dso_tariff_mode="impact",
        consumption_kwh=METER,
    )
    hourly.add_to_hass(hass)
    impact = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=60.0),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                distribution_pic=0.20,
                distribution_medium=0.10,
                distribution_eco=0.04,
            )
        },
    )
    got, diag = await _year_end(hass, hourly, impact)
    assert got is None
    assert diag["volume_basis"] == (
        "not projected: the consumption meter's history does not cover "
        "2025-12-10 to 2025-12-31"
    )
    daily = make_entry(consumption_kwh=METER, solar_regime="none")
    daily.add_to_hass(hass)
    got, diag = await _year_end(hass, daily, make_snapshot())
    assert got is not None, diag


async def _year_end(
    hass: HomeAssistant, entry: Any, snap: Any
) -> tuple[float | None, dict[str, Any]]:
    diag: dict[str, Any] = {}
    got = await _compute_year_end_cost(
        hass,
        None,  # type: ignore[arg-type]
        make_stub_extractor(),
        snap,
        entry,
        snap,
        dt_util.now().date(),
        energy_index=None,
        previous_eur=0.0,
        breakdown=diag,
        cached_only=True,
    )
    return got, diag


def _daily(first: date, days: int, start_sum: float) -> list[Any]:
    """A row each midnight from ``first``, 10 kWh a day, the first sum
    ``start_sum``."""
    return [
        (_hour(first + timedelta(days=n)), start_sum + n * 10.0) for n in range(days)
    ]


async def test_a_register_imported_as_the_sum_is_not_billed(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Daily readings from 5 January imported with the meter's reading,
    5000 kWh, as the sum: the first row's change is the whole register, and
    January was measured at 5260 kWh where 260 were used after it. Its
    state is its sum, as no compiled first row's is, and it is dropped
    quietly, as a delta import's first row is."""
    await _brussels(hass)
    await _import(hass, _daily(date(2026, 1, 5), 40, 5000.0))
    freezer.move_to(_hour(date(2026, 3, 10), 12))
    caplog.set_level(logging.WARNING)
    measured = await _measured_total(hass, METER, date(2026, 1, 1), date(2026, 1, 31))
    assert measured.kwh == pytest.approx(260.0)
    assert measured.days_with_data == 26
    assert _warnings(caplog) == []


async def test_a_register_imported_as_the_sum_is_not_billed_by_the_hour(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """The same import an hour at a time, 1 kWh an hour from a register of
    5000: an hourly read holds the hours after the first."""
    await _brussels(hass)
    start = _hour(date(2026, 1, 5))
    await _import(hass, [(start + timedelta(hours=n), 5000.0 + n) for n in range(48)])
    freezer.move_to(_hour(date(2026, 3, 10), 12))
    deltas = await energy_meters._read_deltas(
        hass, METER, date(2026, 1, 1), date(2026, 1, 31), "hour"
    )
    assert len(deltas) == 47
    assert sum(kwh for _when, kwh in deltas) == pytest.approx(47.0)


async def test_a_meter_compiled_from_its_reading_keeps_its_first_day(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """A P1 meter at 12345 kWh whose statistics Home Assistant starts on 5
    January: the first row's sum is the day's use since the first reading,
    10 kWh, its state the reading. It is the meter's use and stays
    measured."""
    await _brussels(hass)
    await _import(hass, _daily(date(2026, 1, 5), 40, 10.0), reading=12345.0)
    freezer.move_to(_hour(date(2026, 3, 10), 12))
    measured = await _measured_total(hass, METER, date(2026, 1, 1), date(2026, 1, 31))
    assert measured.kwh == pytest.approx(270.0)
    assert measured.days_with_data == 27


async def test_a_sensor_counting_from_zero_loses_its_first_day(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """A sensor that counts from zero, an integration or a utility meter
    started on 5 January, has its state equal to its sum as an imported
    register has: its first day of 10 kWh is not measured, the rest is."""
    await _brussels(hass)
    await _import(hass, _daily(date(2026, 1, 5), 40, 10.0))
    freezer.move_to(_hour(date(2026, 3, 10), 12))
    measured = await _measured_total(hass, METER, date(2026, 1, 1), date(2026, 1, 31))
    assert measured.kwh == pytest.approx(260.0)
    assert measured.days_with_data == 26


async def test_a_register_imported_with_readings_weeks_apart_is_not_billed(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """Readings on the 1st and 16th from 1 November, the first a register
    of 1000 kWh imported as its sum, 10 kWh a day after it. The first row
    holds the register and is dropped, and the window holds what was used
    after it."""
    await _brussels(hass)
    await _import(
        hass, _readings(_twice_a_month(date(2025, 11, 1), date(2026, 3, 1)), 10.0)
    )
    freezer.move_to(_hour(date(2026, 3, 10), 12))
    measured = await _measured_total(hass, METER, date(2025, 11, 1), date(2026, 2, 28))
    assert measured.kwh == pytest.approx(1070.0)
    assert measured.days_with_data == 107


@pytest.mark.parametrize("before", [1000.0, -5000.0, -150.0, -1e-9])
@pytest.mark.parametrize("period", ["day", "hour"])
async def test_a_gap_before_the_window_is_dropped_whichever_side_of_zero(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
    period: str,
    before: float,
) -> None:
    """Readings on 10 December and 5, 6 and 7 January, 10 kWh a day. The
    reading of 5 January carries 26 days, 22 of them last year's, and is
    dropped and logged. A history imported as deltas has its sums below zero:
    there the change is larger than the sum, and the 260 kWh were billed to
    January without a line."""
    await _brussels(hass)
    days = [date(2025, 12, 10), *(date(2026, 1, n) for n in (5, 6, 7))]
    await _import(
        hass,
        [(_hour(day), before + (day - days[0]).days * 10.0) for day in days],
        reading=12345.0,
    )
    freezer.move_to(_hour(date(2026, 1, 20), 12))
    caplog.set_level(logging.WARNING)
    with noting_restarts() as restarts:
        deltas = await energy_meters._read_deltas(
            hass, METER, date(2026, 1, 1), date(2026, 1, 20), period
        )
    assert [kwh for _when, kwh in deltas] == pytest.approx([10.0, 10.0])
    assert restarts == ({days[1]} if period == "day" else set())
    lines = _warnings(caplog)
    assert len(lines) == 1
    assert "carries 260.0 kWh accumulated before the window" in lines[0]


async def test_a_sum_started_over_from_below_zero_is_not_billed(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """The recorder started its sum over in a gap of a delta import: from
    -5000 to 3 is no 5003 kWh of use."""
    await _brussels(hass)
    await _import(
        hass,
        [
            (_hour(date(2025, 12, 10)), -5000.0),
            (_hour(date(2026, 1, 5)), 3.0),
            (_hour(date(2026, 1, 6)), 13.0),
        ],
        reading=12345.0,
    )
    freezer.move_to(_hour(date(2026, 1, 20), 12))
    days = await energy_meters._recorder_daily_kwh(
        hass, METER, date(2026, 1, 1), date(2026, 1, 19)
    )
    assert days == {date(2026, 1, 6): 10.0}
