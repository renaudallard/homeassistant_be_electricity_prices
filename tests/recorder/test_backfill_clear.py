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
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import StatisticsTask
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import backfill as bf
from custom_components.be_electricity_prices import backfill_window
from custom_components.be_electricity_prices.backfill_window import _clear_all
from custom_components.be_electricity_prices.period_cards import PeriodCard
from tests import make_entry, make_stub_extractor
from tests.harness import async_fire_time_changed
from tests.test_backfill import BRUSSELS, _entry, _make_coordinator, _register_sensors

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
    # Told in the event loop, once the rows are gone and not while they wait.
    busy, told = threading.Event(), []
    recorder_mock.async_clear_statistics([], on_done=lambda: busy.wait(10))
    _clear_all(hass, [WIPED], lambda: told.append(threading.current_thread()))
    write(WIPED, later)
    await asyncio.sleep(0.05)
    assert told == []
    busy.set()
    await written()
    assert told == [threading.current_thread()]
    assert await hass.async_add_executor_job(held) == {
        WIPED: [later.timestamp()],
        KEPT: [first.timestamp()],
    }


JUNE = datetime(2026, 6, 1, tzinfo=BRUSSELS)


async def _recorded(recorder: Any, hass: HomeAssistant, sid: str) -> dict[int, float]:
    """The rows held by hours since 1 June, once the recorder has done all it
    was asked."""
    done = asyncio.Event()
    recorder.async_clear_statistics(
        [], on_done=lambda: hass.loop.call_soon_threadsafe(done.set)
    )
    await done.wait()
    rows = await hass.async_add_executor_job(
        lambda: statistics_during_period(
            hass,
            dt_util.as_utc(JUNE) - timedelta(days=30),
            None,
            {sid},
            "hour",
            None,
            {"mean"},
        )
    )
    return {
        round((row["start"] - JUNE.timestamp()) / 3600): row["mean"] or 0.0
        for row in rows.get(sid, [])
    }


async def _priced_at_nine(
    recorder: Any, hass: HomeAssistant, entry: Any, hours: range
) -> str:
    """The entry's price sensor with 9 EUR on each of ``hours`` since 1 June."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    entry.add_to_hass(hass)
    sid = _register_sensors(hass, entry, ["current_price"])["current_price"]
    entry.runtime_data = await _make_coordinator(entry)
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=sid,
            unit_class=None,
            unit_of_measurement="EUR/kWh",
        ),
        [
            StatisticData(start=dt_util.as_utc(JUNE) + timedelta(hours=hour), mean=9.0)
            for hour in hours
        ],
    )
    assert (await _recorded(recorder, hass, sid)).keys() == set(hours)
    return sid


def _run_at(hour: int) -> datetime:
    """The marker of the period that settles the hour before ``hour``."""
    return dt_util.as_utc(datetime(2026, 6, 2, hour - 1, 55, tzinfo=BRUSSELS))


@pytest.mark.freeze_time("2026-06-02 12:30:00+02:00")
@pytest.mark.parametrize(
    ("clear", "end", "compiled", "entry_is", "held", "at_last", "warned"),
    [
        # Compiled up to eleven when the run asks, up to noon when it clears,
        # and up to one when the hour the clear fell in is over.
        (True, None, (11, 12, 13), "loaded", 36, 37, 0),
        (False, None, (11, 12, 13), "loaded", 36, 36, 0),
        (True, None, (11, 12, 13), "reloading", 36, 37, 0),
        # Nothing compiled meanwhile: the hour to noon is no row to write.
        (True, None, (11, 11, 13), "loaded", 35, 37, 0),
        # Hours behind after a restart, and a marker that cannot be read again:
        # the hours up to eleven may still be to compile.
        (True, None, (9, None, 13), "loaded", 33, 37, 1),
        (True, None, (11, 12, None), "loaded", 36, 36, 1),
        (True, None, (11, 12, 12), "loaded", 36, 36, 1),
        # Read once more by the run that writes the hour, and gone by then.
        (True, None, (11, 12, 13), "without its marker", 36, 36, 1),
        # The hour turns while the marker is read: all is written at once.
        (True, None, (11, 13, 13), "loaded", 37, 37, 0),
        # No entry left to price it, or one set up again on a card it cannot
        # read, or whose card of the month did not answer.
        (True, None, (11, 12, 13), "unloaded", 35, 35, 2),
        (True, None, (11, 12, 13), "without a card", 35, 35, 2),
        (True, None, (11, 12, 13), "without its month", 35, 35, 2),
        # Nobody to tell once it is removed or disabled, and nothing to write
        # for a sensor renamed or disabled meanwhile.
        (True, None, (11, 12, 13), "removed", 35, 35, 0),
        (True, None, (11, 12, 13), "disabled", 35, 35, 0),
        (True, None, (11, 12, 13), "without its sensor", 35, 35, 0),
        # A window that ends earlier gives up what is after it.
        (
            True,
            datetime(2026, 6, 2, 9, tzinfo=BRUSSELS),
            (11, 12, 13),
            "loaded",
            33,
            33,
            0,
        ),
    ],
)
async def test_an_hour_compiled_during_a_clear_is_written_back(
    recorder_mock: Any,
    hass: HomeAssistant,
    clear: bool,
    end: datetime | None,
    compiled: tuple[int, int | None, int | None],
    entry_is: str,
    held: int,
    at_last: int,
    warned: int,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """How far the recorder is was read once, at the start of a run that takes
    minutes over a year: the hour it compiled before the delete was gone."""
    entry = _entry()
    sid = await _priced_at_nine(recorder_mock, hass, entry, range(36))
    first, later, over = compiled
    asked_late: list[int | None] = []

    def marker(_hass: HomeAssistant) -> datetime | None:
        if newest.call_count == 2 and later == 13:
            freezer.move_to("2026-06-02 13:00:15+02:00")
        hour = first if newest.call_count == 1 else later
        if dt_util.now().hour == 13:
            hour = over
        if entry_is == "without its marker" and dt_util.now().hour == 13:
            asked_late.append(hour)
            hour = hour if len(asked_late) == 1 else None
        return None if hour is None else _run_at(hour)

    real, coordinator = bf._write_back_since, entry.runtime_data
    cost, unread = AsyncMock(return_value={}), AsyncMock(return_value=[])

    async def reload() -> None:
        async with entry.setup_lock:
            # Until the marker is read, and well past it.
            while newest.call_count < 2:
                await asyncio.sleep(0)
            for _ in range(200):
                await asyncio.sleep(0)
            entry.runtime_data = coordinator

    async def since(*args: Any) -> None:
        if entry_is in ("reloading", "unloaded", "removed", "disabled"):
            entry.runtime_data = None
        if entry_is == "removed":
            await hass.config_entries.async_remove(entry.entry_id)
        if entry_is == "disabled":
            object.__setattr__(entry, "disabled_by", ConfigEntryDisabler.USER)
        if entry_is == "without its sensor":
            er.async_get(hass).async_remove(sid)
        if entry_is == "without a card":
            coordinator._snapshot = None
        if entry_is == "without its month":
            unread.side_effect = lambda *a, **_k: [(a[4], a[5], "HTTP 503", True)]
        if entry_is == "reloading":
            hass.async_create_task(reload())
        await real(*args)

    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "ytd_window_reset", lambda *_args: JUNE),
        patch.object(bf, "_write_back_since", since),
        patch.object(bf, "_backfill_cost_sensor", cost),
        patch.object(backfill_window, "_months_not_read", unread),
        patch.object(
            backfill_window, "_newest_statistics_run", side_effect=marker
        ) as newest,
    ):
        result = await bf.backfill_range(hass, entry, JUNE, end, clear=clear)
        await _recorded(recorder_mock, hass, sid)
        await hass.async_block_till_done(wait_background_tasks=True)
        rows = await _recorded(recorder_mock, hass, sid)
        assert rows.keys() == set(range(held))
        at_once = caplog.text.count("may be missing")
        assert at_once == min(warned, 1 if held < 36 else 0)
        freezer.move_to("2026-06-02 13:05:00+02:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        rows = await _recorded(recorder_mock, hass, sid)
    assert "not_cleared" not in result
    assert rows.keys() == set(range(at_last))
    assert caplog.text.count("may be missing") == warned
    if warned == 1 and held == 36:
        # The hour to noon is back already.
        assert "hours since 2026-06-02T10:00:00+00:00 may be" in caplog.text
    # The running cost is never deleted, and walks the whole year.
    cost.assert_awaited_once()
    if clear:
        assert 9.0 not in rows.values()


@pytest.mark.freeze_time("2026-06-02 11:59:00+02:00")
@pytest.mark.parametrize("answers", [True, False])
async def test_the_hour_a_clear_falls_in_keeps_its_mean(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
    answers: bool,
) -> None:
    """The recorder deletes the quarters it holds of the running hour too, and
    compiled that hour from the ones after: 0.40 for a mean of 0.25."""
    assert await async_setup_component(hass, "sensor", {})
    entry = _entry()
    sid = await _priced_at_nine(recorder_mock, hass, entry, range(36))

    def at(hour: int, minute: int) -> datetime:
        return dt_util.as_utc(datetime(2026, 6, 2, hour, minute, tzinfo=BRUSSELS))

    def compiled(hour: int, minute: int) -> None:
        recorder_mock.queue_task(StatisticsTask(at(hour, minute), False))

    unit = {"state_class": "measurement", "unit_of_measurement": "EUR/kWh"}
    unread = AsyncMock(return_value=[])
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "ytd_window_reset", lambda *_args: JUNE),
        patch.object(bf, "_backfill_cost_sensor", AsyncMock(return_value={})),
        patch.object(backfill_window, "_months_not_read", unread),
    ):
        compiled(11, 55)
        for quarter, price in enumerate(("0.1", "0.2", "0.3", "0.4")):
            freezer.move_to(at(12, 15 * quarter))
            hass.states.async_set(sid, price, unit)
            await _recorded(recorder_mock, hass, sid)
            for minute in range(15 * quarter, 15 * quarter + 15, 5):
                if quarter < 3:
                    compiled(12, minute)
        freezer.move_to(at(12, 50))
        await bf.backfill_range(hass, entry, JUNE, clear=True)
        await _recorded(recorder_mock, hass, sid)
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.move_to(at(13, 0) + timedelta(seconds=10))
        for minute in (45, 50, 55):
            compiled(12, minute)
        rows = await _recorded(recorder_mock, hass, sid)
        assert rows.keys() == set(range(37))
        assert rows[36] == pytest.approx(0.4)
        if not answers:
            unread.side_effect = lambda *a, **_k: [(a[4], a[5], "HTTP 503", True)]
        freezer.move_to(at(13, 5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        rows = await _recorded(recorder_mock, hass, sid)
    assert rows.keys() == set(range(37))
    # The hour as the backfill prices it, on a card that is flat over it.
    assert rows[36] == pytest.approx(rows[35] if answers else 0.4)
    assert ("may be missing" in caplog.text) is not answers


@pytest.mark.freeze_time("2026-06-02 11:59:55+02:00")
async def test_an_hour_turning_as_the_run_begins_is_not_cut_off(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """The window was cut on the clock and the marker read after: with the
    hour turning in between, the run took itself for one asked to end early
    and gave up the hour it deleted."""
    entry = _entry()
    sid = await _priced_at_nine(recorder_mock, hass, entry, range(36))

    def newest(_hass: HomeAssistant) -> datetime:
        freezer.move_to("2026-06-02 12:00:15+02:00")
        return _run_at(12)

    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "ytd_window_reset", lambda *_args: JUNE),
        patch.object(backfill_window, "_newest_statistics_run", newest),
    ):
        await bf.backfill_range(hass, entry, clear=True)
        await _recorded(recorder_mock, hass, sid)
        await hass.async_block_till_done(wait_background_tasks=True)
        rows = await _recorded(recorder_mock, hass, sid)
    assert rows.keys() == set(range(36))


@pytest.mark.freeze_time("2026-06-02 12:30:00+02:00")
@pytest.mark.parametrize("readable", [True, False])
async def test_a_clear_keeps_the_hours_of_the_contract_before(
    recorder_mock: Any, hass: HomeAssistant, readable: bool
) -> None:
    """Asked from before a recorded switch, the earlier contract's hours are
    priced on its own card, or nothing is deleted where that cannot be read."""
    data = {**_entry().data, "contract": "power_flex"}
    entry = make_entry(
        title="Eneco Fix",
        solar_regime="none",
        previous_contracts=[{"until": "2026-06-01", "data": data}],
    )
    sid = await _priced_at_nine(recorder_mock, hass, entry, range(-48, 36))
    card = entry.runtime_data._snapshot
    entry.runtime_data._ensure_previous_spots = AsyncMock()

    async def earlier(*args: Any) -> Any:
        proxy: Any = SimpleNamespace(data=dict(args[3].data))
        return PeriodCard(
            proxy,
            make_stub_extractor(),
            card,
            stand_in=not readable,
            read_failed=not readable,
        )

    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "ytd_window_reset", lambda *_args: JUNE - timedelta(days=2)),
        patch.object(backfill_window, "period_card", earlier),
        patch.object(backfill_window, "ensure_period_analog_rates", AsyncMock()),
        patch.object(backfill_window, "_months_not_read", AsyncMock(return_value=[])),
    ):
        result = await bf.backfill_range(
            hass, entry, JUNE - timedelta(days=2), clear=True
        )
        await _recorded(recorder_mock, hass, sid)
        await hass.async_block_till_done(wait_background_tasks=True)
        rows = await _recorded(recorder_mock, hass, sid)
    assert rows.keys() == set(range(-48, 36))
    assert ("not_cleared" in result) is not readable
    assert (9.0 in rows.values()) is not readable
