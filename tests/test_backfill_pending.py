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

"""An automatic backfill cut short between its two legs (``backfill.py``).

A run imports the price series first and the running cost last, in one piece
from the anchor, after a walk of the year that takes minutes on a small host.
A reload or a restart during that walk cancels the task, and an error ends
it. The next setup's probe found the price rows at 1 January and skipped, so
the year's cost history was never written. The probe asks the running cost
too, unless a retry is pending, which writes it whole anyway.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import backfill as bf
from custom_components.be_electricity_prices import snapshot_months
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers._rates import FixedRates
from custom_components.be_electricity_prices.providers.base import ExtractorError
from tests import make_entry, make_recorder, make_snapshot
from tests.test_backfill import _register_sensors

NOW = "2026-11-20 12:00:00+01:00"
# 1 January 2026, Brussels, where the running cost starts.
ANCHOR = datetime(2025, 12, 31, 23, tzinfo=UTC)

_Store = dict[str, dict[datetime, Any]]


def _coordinator(hass: HomeAssistant, entry: Any) -> Any:
    """The coordinator a setup builds, as far as the backfill reads it."""
    return SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=make_snapshot(energy=FixedRates(single=0.25, yearly_fixed_fee=73.0)),
        _session=None,
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
        _spot_prune_holds=0,
        _backfill_retry_from=None,
        _save_persistent=AsyncMock(),
    )


@contextmanager
def _recorder(
    store: _Store, imports: list[tuple[str, datetime]] | None = None
) -> Iterator[MagicMock]:
    """A recorder that keeps what is imported by statistic id and hour, as it
    upserts, and answers every read from it. ``imports`` receives each
    import's statistic id and first hour."""

    def imported(_hass: Any, metadata: Any, rows: Any) -> None:
        rows = list(rows)
        store.setdefault(metadata["statistic_id"], {}).update(
            {row["start"]: row for row in rows}
        )
        if imports is not None:
            imports.append((metadata["statistic_id"], rows[0]["start"]))

    async def read(fn: Any, *args: Any) -> Any:
        if fn is not statistics_during_period:
            # The newest compiled run, which leaves the window ending an hour
            # before the clock's.
            return None
        _hass, start, end, ids = args[:4]
        return {
            sid: [
                row
                for hour, row in store.get(sid, {}).items()
                if start <= hour and (end is None or hour < end)
            ]
            for sid in ids
        }

    instance = make_recorder(read)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=imported,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        yield instance


def _probes(instance: MagicMock) -> list[str]:
    """The series the probe asked for, in order."""
    return [
        next(iter(call.args[4]))
        for call in instance.async_add_executor_job.await_args_list
        if call.args[0] is statistics_during_period and call.args[7] == {"mean"}
    ]


def _entry(hass: HomeAssistant) -> tuple[Any, dict[str, str]]:
    entry = make_entry(supplier="dots", contract="dots_pixel", solar_regime="none")
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    entry.runtime_data = _coordinator(hass, entry)
    return entry, ids


def _assert_written(store: _Store, ids: dict[str, str]) -> None:
    """The running cost from 1 January to the end of the window, one row for
    each hour the price series has, rising by the standing charge."""
    price = store[ids["current_price"]]
    cost = store[ids["current_year_cost"]]
    assert min(price) == min(cost) == ANCHOR
    assert sorted(cost) == sorted(price)
    sums = [cost[hour]["sum"] for hour in sorted(cost)]
    assert all(later > earlier for earlier, later in pairwise(sums))


async def _walking(started: asyncio.Event, *_a: Any, **_k: Any) -> dict[str, int]:
    """The cost walk, which Home Assistant stops before it ends."""
    started.set()
    await asyncio.Event().wait()
    return {}


@pytest.mark.parametrize("ends", ["reload", "error"])
async def test_a_run_cut_short_in_its_cost_walk_writes_the_cost_at_the_next_setup(
    hass: HomeAssistant, freezer: Any, ends: str
) -> None:
    """A reload in the cost walk (an unload cancels the entry's background
    tasks, as stopping Home Assistant does), or an error in it, left 7.763
    price rows and no cost, and every later setup skipped. The next setup runs
    the year again, and the one after it has nothing to do."""
    freezer.move_to(NOW)
    entry, ids = _entry(hass)
    store: _Store = {}
    started = asyncio.Event()

    async def failing(*_a: Any, **_k: Any) -> dict[str, int]:
        started.set()
        raise RuntimeError("database disk image is malformed")

    walk = failing if ends == "error" else lambda *a, **k: _walking(started, *a, **k)
    with _recorder(store):
        with patch.object(bf, "_backfill_cost_sensor", walk):
            task = asyncio.create_task(bf.backfill_if_missing(hass, entry))
            await started.wait()
            if ends == "reload":
                task.cancel()
            with pytest.raises(
                asyncio.CancelledError if ends == "reload" else RuntimeError
            ):
                await task
        assert len(store[ids["current_price"]]) == 7763
        assert ids["current_year_cost"] not in store
        # The next setup's coordinator, restored from a store the run never
        # wrote to.
        entry.runtime_data = _coordinator(hass, entry)
        result = await bf.backfill_if_missing(hass, entry)
        assert result is not None
        assert "skipped" not in result
        _assert_written(store, ids)
        assert entry.runtime_data._backfill_retry_from is None
        assert await bf.backfill_if_missing(hass, entry) is None


@pytest.mark.parametrize("stored", [True, False])
async def test_a_restart_in_the_cost_walk_writes_the_cost_and_the_days_left_out(
    hass: HomeAssistant, freezer: Any, stored: bool
) -> None:
    """Home Assistant stops during the cost walk of a run that left October
    out for a card read that failed. A tick may have stored that day before
    the stop, and the next setup then runs the retry from it, which writes the
    running cost whole; or not, and the probe on the running cost runs the
    year again. Either way October and the whole cost are written."""
    freezer.move_to(NOW)
    entry, ids = _entry(hass)
    store: _Store = {}
    imports: list[tuple[str, datetime]] = []
    started = asyncio.Event()
    down = True

    async def archive(*args: Any) -> None:
        if down and args[4] == date(2026, 10, 1):
            raise ExtractorError("HTTP 503 from raw.githubusercontent.com")

    def october(series: dict[datetime, Any]) -> int:
        return sum(dt_util.as_local(hour).month == 10 for hour in series)

    with (
        _recorder(store, imports),
        patch.object(snapshot_months, "_archived_card_from_github", new=archive),
    ):
        with patch.object(
            bf, "_backfill_cost_sensor", lambda *a, **k: _walking(started, *a, **k)
        ):
            task = asyncio.create_task(bf.backfill_if_missing(hass, entry))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert entry.runtime_data._backfill_retry_from == date(2026, 10, 1)
        assert october(store[ids["current_price"]]) == 0
        assert ids["current_year_cost"] not in store
        restored = _coordinator(hass, entry)
        if stored:
            restored._backfill_retry_from = date(2026, 10, 1)
        entry.runtime_data = restored
        # The archive answers again once the failed read has been waited out.
        down = False
        freezer.tick(timedelta(minutes=31))
        imports.clear()
        result = await bf.backfill_if_missing(hass, entry)
        assert result is not None
        assert "retry" not in result
        # The stored retry starts from its own day, the cost whole regardless.
        assert dict(imports) == {
            ids["current_price"]: (
                dt_util.start_of_local_day(date(2026, 10, 1)).astimezone(UTC)
                if stored
                else ANCHOR
            ),
            ids["current_year_cost"]: ANCHOR,
        }
        assert october(store[ids["current_price"]]) == 31 * 24 + 1
        _assert_written(store, ids)
        assert restored._backfill_retry_from is None
        assert await bf.backfill_if_missing(hass, entry) is None


async def test_a_signing_day_that_never_reads_holds_the_history_half_a_day(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The signing card prices every month, so its day failing for good, as
    on a product the supplier dropped, left a new entry without price history
    for good too, and wrote its running cost whole at every retry. A service
    call may write over rows priced on the day's own card, so it leaves the
    window alone however long the day has failed."""
    freezer.move_to("2026-02-10 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_fix",
        solar_regime="none",
        contract_start_date="2026-01-05",
    )
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    coord = entry.runtime_data = _coordinator(hass, entry)
    january = replace(coord._snapshot, supplier="bolt", contract="bolt_fix")
    bolt = replace(
        EXTRACTORS["bolt"],
        fetch_for_month=AsyncMock(return_value=january),
        fetch_on_day=AsyncMock(side_effect=ExtractorError("Bolt: no such card")),
    )
    store: _Store = {}
    waited: list[timedelta] = []

    async def later(_entry: Any, wait: timedelta) -> Any:
        assert ids["current_price"] not in store
        waited.append(wait)
        freezer.tick(wait)
        return coord if len(waited) < 9 else None

    with (
        _recorder(store),
        patch.dict(EXTRACTORS, {"bolt": bolt}),
        patch.object(
            snapshot_months, "_archived_card_from_github", AsyncMock(return_value=None)
        ),
        patch.object(bf, "_still_loaded_after", later),
    ):
        await bf.backfill_if_missing(hass, entry)
        called = await bf.backfill_range(hass, entry, ANCHOR, dt_util.now())

    assert coord._backfill_retry_from is None
    assert timedelta(hours=12) <= sum(waited, timedelta()) < timedelta(days=1)
    _assert_written(store, ids)
    assert "2026-01" in called["retry"][0]


@pytest.mark.parametrize("cut", [False, True])
async def test_the_automatic_run_beside_a_service_call_leaves_nothing_to_do(
    hass: HomeAssistant, freezer: Any, cut: bool
) -> None:
    """The service call and the automatic run write the same rows, the cost
    joins one after the other. Whichever wrote the running cost, the next
    setup finds it: with both done, and with the automatic run stopped in its
    cost walk while the service call wrote it."""
    freezer.move_to(NOW)
    entry, ids = _entry(hass)
    coordinator = entry.runtime_data
    store: _Store = {}
    started = asyncio.Event()
    real_walk = bf._backfill_cost_sensor
    auto: asyncio.Task[Any] | None = None

    async def walk(*args: Any, **kwargs: Any) -> dict[str, int]:
        if cut and asyncio.current_task() is auto:
            return await _walking(started)
        return await real_walk(*args, **kwargs)

    with _recorder(store), patch.object(bf, "_backfill_cost_sensor", walk):
        auto = asyncio.create_task(bf.backfill_if_missing(hass, entry))
        called = await bf.backfill_range(hass, entry)
        assert "skipped" not in called
        if cut:
            await started.wait()
            auto.cancel()
            with pytest.raises(asyncio.CancelledError):
                await auto
            entry.runtime_data = _coordinator(hass, entry)
        else:
            result = await auto
            assert result is not None
            assert "skipped" not in result
        _assert_written(store, ids)
        assert coordinator._spot_prune_holds == 0
        assert entry.runtime_data._backfill_retry_from is None
        assert await bf.backfill_if_missing(hass, entry) is None


@pytest.mark.parametrize("cost", ["recorded", "disabled", "alone"])
async def test_a_run_that_completed_leaves_the_next_setup_nothing_to_do(
    hass: HomeAssistant, freezer: Any, cost: str
) -> None:
    """Once a run has written both series the next setup reads the two days
    from the anchor of each and runs nothing. A cost sensor the recorder does
    not compile gets no rows and is not asked about, or every start would
    walk the year again, and one with no price sensor beside it is the one
    series asked about."""
    freezer.move_to(NOW)
    entry = make_entry(supplier="dots", contract="dots_pixel", solar_regime="none")
    entry.add_to_hass(hass)
    keys = ["current_year_cost"]
    if cost != "alone":
        keys.insert(0, "current_price")
    ids = _register_sensors(hass, entry, keys)
    if cost == "disabled":
        er.async_get(hass).async_update_entity(
            ids["current_year_cost"], disabled_by=er.RegistryEntryDisabler.USER
        )
    entry.runtime_data = _coordinator(hass, entry)
    store: _Store = {}
    with _recorder(store) as instance:
        assert await bf.backfill_if_missing(hass, entry) is not None
        assert (ids["current_year_cost"] in store) is (cost != "disabled")
        instance.async_add_executor_job.reset_mock()
        runs = AsyncMock()
        with patch.object(bf, "backfill_range", runs):
            assert await bf.backfill_if_missing(hass, entry) is None
    runs.assert_not_awaited()
    asked = [ids[key] for key in keys]
    if cost == "disabled":
        asked.remove(ids["current_year_cost"])
    assert _probes(instance) == asked


async def test_a_running_cost_recorded_after_the_first_run_is_written_next_setup(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Kept out of the recorder while the first run went, the running cost got
    no rows. Once it is recorded again, which takes a restart, the next setup
    writes its year, as it does for one enabled again."""
    freezer.move_to(NOW)
    entry, ids = _entry(hass)
    store: _Store = {}
    with _recorder(store) as instance:
        instance.entity_filter = lambda sid: sid != ids["current_year_cost"]
        assert await bf.backfill_if_missing(hass, entry) is not None
        assert ids["current_year_cost"] not in store
        instance.entity_filter = None
        entry.runtime_data = _coordinator(hass, entry)
        assert await bf.backfill_if_missing(hass, entry) is not None
        _assert_written(store, ids)
        assert await bf.backfill_if_missing(hass, entry) is None
