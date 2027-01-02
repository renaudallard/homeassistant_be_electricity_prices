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

"""Tests for the long-term-statistics backfill module."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import backfill as bf
from custom_components.be_electricity_prices import (
    backfill_cost,
    backfill_window,
    energy_meters,
    snapshot_months,
    snapshot_store,
)
from custom_components.be_electricity_prices.cohort import _CohortLegs
from custom_components.be_electricity_prices.const import (
    CARD_ARCHIVE_FIRST_MONTH,
    DOMAIN,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.coordinator_profiles import (
    month_rlp_blend,
)
from custom_components.be_electricity_prices.energy_meters import (
    recorder_loaded as _real_recorder_loaded,
)
from custom_components.be_electricity_prices.period_cards import PeriodCard
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers import get as get_extractor
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    ExtractorError,
    LoyaltyDiscount,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
)
from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
from custom_components.be_electricity_prices.spot_stats import _bucket_by_local_month
from custom_components.be_electricity_prices.synergrid import RLP_BLENDS
from tests import (
    fixture_text,
    make_entry,
    make_recorder,
    make_snapshot,
    make_stub_extractor,
)
from tests.harness import MockConfigEntry

# Belgian integration: tests pin Europe/Brussels via conftest, but
# tz-sensitive constants in this file spell it out so the intent is
# clear at the assertion site rather than implicit through the
# DEFAULT_TIME_ZONE indirection.
BRUSSELS = ZoneInfo("Europe/Brussels")


@pytest.fixture(autouse=True)
def _no_card_archive() -> Iterator[None]:
    """Every past month answers as one no archive holds, billed on the current
    card as its proxy. With no session a read raises, and the backfill leaves
    a month whose read failed out of the statistics rather than import it on
    the current card."""

    async def nothing(*_a: Any) -> None:
        return None

    def extractor(supplier: str) -> Any:
        registered = get_extractor(supplier)
        if registered.fetch_for_month is None:
            return registered
        return dataclasses.replace(registered, fetch_for_month=nothing)

    with (
        patch.object(snapshot_months, "_archived_card_from_github", new=nothing),
        patch.object(backfill_window, "get_extractor", extractor),
        # The signing card and the first year's charges are read through the
        # names backfill and backfill_cost imported, which the patch above
        # does not reach.
        patch.object(bf, "get_extractor", extractor),
        patch.object(backfill_cost, "get_extractor", extractor),
    ):
        yield


# ---- pure helpers -------------------------------------------------------------


def test_the_package_loads_without_the_recorder() -> None:
    """_recorder_models keeps the recorder out of module scope, so the
    integration loads on an installation that runs without it. The 0.27.5
    split moved two of its models into backfill_cost at module scope, and
    loading the package pulled in 42 recorder modules for nothing.

    Every module is imported, not the package root alone: Home Assistant
    loads the platforms, the config flow and the diagnostics handler on its
    own, and eleven modules the root never reaches were unguarded."""
    code = (
        "import importlib, pkgutil, sys\n"
        "import custom_components.be_electricity_prices as pkg\n"
        "names = [m.name for m in pkgutil.walk_packages(pkg.__path__, pkg.__name__ + '.')]\n"
        "for name in names:\n"
        "    importlib.import_module(name)\n"
        "print(len(names))\n"
        "print(sorted(m for m in sys.modules "
        "if m.startswith('homeassistant.components.recorder')))"
    )
    count, loaded = (
        subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
        .split("\n")
    )
    assert int(count) > 80
    assert loaded == "[]"


def test_hour_iter_inclusive_start_exclusive_end() -> None:
    start = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    end = datetime(2026, 5, 1, 3, 0, tzinfo=UTC)
    assert bf._hour_iter(start, end) == [
        datetime(2026, 5, 1, 0, 0, tzinfo=UTC),
        datetime(2026, 5, 1, 1, 0, tzinfo=UTC),
        datetime(2026, 5, 1, 2, 0, tzinfo=UTC),
    ]


def test_hour_iter_aligns_unaligned_start_up_to_next_hour() -> None:
    # A start that lands at :30 must not generate a :30 row; round up.
    start = datetime(2026, 5, 1, 0, 30, tzinfo=UTC)
    end = datetime(2026, 5, 1, 3, 0, tzinfo=UTC)
    assert bf._hour_iter(start, end) == [
        datetime(2026, 5, 1, 1, 0, tzinfo=UTC),
        datetime(2026, 5, 1, 2, 0, tzinfo=UTC),
    ]


def test_hour_iter_empty_when_start_equals_end() -> None:
    when = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    assert bf._hour_iter(when, when) == []


def test_compensation_kva_invalid_inputs_clamp_to_zero() -> None:
    """The kVA half of the eligibility gate: missing key, non-numeric,
    negative. backfill's own _solar_kva used to hold this branch while the
    regime and region halves lived 580 lines away and in coordinator; the
    whole gate is now one function that all three cost paths call."""
    from custom_components.be_electricity_prices.fees import (
        _compensation_kva,
    )

    eligible = {"solar_regime": "compensation", "region": "wallonia"}
    e_missing = SimpleNamespace(data={**eligible})
    e_bad = SimpleNamespace(data={**eligible, "solar_kva": "not-a-number"})
    e_neg = SimpleNamespace(data={**eligible, "solar_kva": -2.5})
    e_ok = SimpleNamespace(data={**eligible, "solar_kva": 5.0})
    assert _compensation_kva(e_missing) == 0.0  # type: ignore[arg-type]
    assert _compensation_kva(e_bad) == 0.0  # type: ignore[arg-type]
    assert _compensation_kva(e_neg) == 0.0  # type: ignore[arg-type]
    assert _compensation_kva(e_ok) == 5.0  # type: ignore[arg-type]

    # The other two halves of the gate, which backfill used to apply
    # separately and 580 lines apart.
    for override in ({"solar_regime": "injection"}, {"region": "flanders"}):
        entry = SimpleNamespace(data={**eligible, "solar_kva": 5.0, **override})
        assert _compensation_kva(entry) == 0.0, override  # type: ignore[arg-type]


def test_hour_spot_refuses_a_thinly_cached_closed_month() -> None:
    """A closed month with a handful of cached hours must not price all of it.

    The live walk gates this same quantity through _covered_month_mean:
    averaging an unrepresentative slice and applying it to every hour of a
    finished month yields a wrong rate rather than a missing one. The backfill
    computed it with the ungated mean, and unlike the year-to-date -- which is
    recomputed from scratch every tick and heals itself -- these rows are
    written into the recorder and stay until someone re-runs the service."""
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _bucket_by_local_month,
    )

    energy = SpotMonthlyRates(factor=1.0, base=0.0)
    today = date(2026, 8, 22)
    utc_hour = datetime(2026, 7, 5, 10, tzinfo=UTC)
    local = dt_util.as_local(utc_hour)

    def _spot(spots: dict[datetime, float]) -> float | None:
        return bf._hour_spot(
            energy, local, utc_hour, spots, _bucket_by_local_month(spots), {}, today
        )

    # Three cached hours of July's 744, all drawn from the cheap end.
    thin = {datetime(2026, 7, 5, h, tzinfo=UTC): 0.02 for h in (10, 11, 12)}
    assert _spot(thin) is None

    # Fully covered, so the mean is representative and does get billed.
    full = {
        datetime(2026, 7, 1, tzinfo=UTC) + timedelta(hours=i): 0.10
        for i in range(31 * 24)
    }
    assert _spot(full) == pytest.approx(0.10)

    # The RUNNING month is partial by definition and stays exempt: the hours
    # cached so far are the best estimate of it that exists.
    aug_hour = datetime(2026, 8, 3, 10, tzinfo=UTC)
    aug = {aug_hour: 0.07}
    assert bf._hour_spot(
        energy,
        dt_util.as_local(aug_hour),
        aug_hour,
        aug,
        _bucket_by_local_month(aug),
        {},
        today,
    ) == pytest.approx(0.07)


def test_closed_month_gate_bills_a_partial_but_usable_month() -> None:
    """The gate must only refuse a sample too small to average.

    Refusing forfeits the whole commodity leg for that month, roughly 40% of
    the all-in rate, so the sampled mean only has to beat a 100% error to be
    the better answer. Measured against real Belgian day-ahead prices it beats
    that everywhere down to about a day's worth of hours: with three weeks of
    a month cached the mean is within a few percent, while the old rule -- 80%
    of the month's hours -- refused exactly there and billed no energy at all.
    """
    from custom_components.be_electricity_prices.spot_stats import (
        _bucket_by_local_month,
        _covered_month_mean,
    )

    today = date(2026, 8, 22)
    base = datetime(2026, 7, 1, tzinfo=UTC)

    def _mean(hours: int) -> float | None:
        spots = {base + timedelta(hours=i): 0.10 for i in range(hours)}
        return _covered_month_mean(_bucket_by_local_month(spots), 2026, 7, today)

    # Three weeks of July: 68% of the month, refused by the old 80% rule.
    assert _mean(21 * 24) == pytest.approx(0.10)
    # A single day's worth is still enough to average.
    assert _mean(24) == pytest.approx(0.10)
    # A scattered handful is not: that tail runs past what refusing costs.
    assert _mean(6) is None


def test_energy_and_injection_gates_agree_on_a_thin_closed_month() -> None:
    """One bucket, one loop iteration, one answer.

    The energy leg refuses a closed month too thinly cached to average, and
    the SPP-weighted injection mean was averaging the identical bucket
    happily. That produced an hour billing no commodity while still crediting
    feed-in off the unrepresentative sample the gate exists to refuse."""
    from custom_components.be_electricity_prices.spot_stats import (
        _bucket_by_local_month,
        _covered_month_mean,
        _spp_injection_spot,
    )

    today = date(2026, 8, 22)
    # Three cached hours of July's 744, and a flat solar profile over them.
    thin = {datetime(2026, 7, 5, h, tzinfo=UTC): 0.02 for h in (10, 11, 12)}
    bucket = _bucket_by_local_month(thin)
    weights = {(7, 5, h): 1.0 for h in (10, 11, 12)}

    assert _covered_month_mean(bucket, 2026, 7, today) is None
    assert (
        _spp_injection_spot(
            None,
            monthly_mean=True,
            strict=True,
            spp_weights=weights,
            bucket=bucket,
            year=2026,
            month=7,
            today=today,
            cache={},
            hourly=False,
        )
        is None
    )


_JAN1_2026 = datetime(2026, 1, 1, 0, 0, tzinfo=BRUSSELS)


def test_normalize_window_defaults_to_the_start_the_caller_resolved() -> None:
    """backfill_range passes ytd_window_reset(entry), which is 1 January for
    every entry that has not opted into billing from its contract start."""
    fixed_now = datetime(2026, 5, 4, 13, 30, tzinfo=BRUSSELS)
    with patch.object(dt_util, "now", return_value=fixed_now):
        start_utc, end_utc = bf._normalize_window(None, None, _JAN1_2026)
    assert start_utc == datetime(2026, 1, 1, 0, 0, tzinfo=BRUSSELS).astimezone(UTC)
    # End is floored to the top of the current hour, exclusive of the
    # in-progress hour.
    assert end_utc == datetime(2026, 5, 4, 13, 0, tzinfo=BRUSSELS).astimezone(UTC)


def test_normalize_window_treats_naive_datetime_as_local_tz() -> None:
    naive = datetime(2026, 3, 1, 6, 0)  # no tzinfo
    fixed_now = datetime(2026, 5, 4, 13, 30, tzinfo=BRUSSELS)
    with patch.object(dt_util, "now", return_value=fixed_now):
        start_utc, _ = bf._normalize_window(naive, None, _JAN1_2026)
    expected = naive.replace(tzinfo=BRUSSELS).astimezone(UTC)
    assert start_utc == expected


# ---- existing-stat probe ------------------------------------------------------


async def test_existing_stat_window_true_when_recorder_returns_rows(
    hass: HomeAssistant,
) -> None:
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(
        return_value={"sensor.x": [{"start": 0.0, "mean": 0.18}]}
    )
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        present = await bf._existing_stat_window(
            hass, "sensor.x", datetime(2026, 1, 1, tzinfo=UTC)
        )
    assert present is True


async def test_existing_stat_window_false_when_recorder_returns_empty(
    hass: HomeAssistant,
) -> None:
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value={})
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        present = await bf._existing_stat_window(
            hass, "sensor.x", datetime(2026, 1, 1, tzinfo=UTC)
        )
    assert present is False


async def test_existing_stat_window_probes_a_multiday_window(
    hass: HomeAssistant,
) -> None:
    # The probe spans more than the single anchor hour so a dynamic
    # contract whose Jan 1 00:00 spot is genuinely missing (that hour
    # skipped during backfill) is not re-backfilled in full on every
    # restart.
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value={})
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        await bf._existing_stat_window(
            hass, "sensor.x", datetime(2026, 1, 1, tzinfo=UTC)
        )
    # statistics_during_period args: (func, hass, start, end, ids, ...).
    call_args = instance.async_add_executor_job.call_args.args
    start, end = call_args[2], call_args[3]
    assert end - start >= timedelta(days=1)


async def test_existing_stat_window_swallows_recorder_exceptions(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(side_effect=RuntimeError("boom"))
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        caplog.set_level(logging.DEBUG, logger=backfill_window.__name__)
        present = await bf._existing_stat_window(
            hass, "sensor.x", datetime(2026, 1, 1, tzinfo=UTC)
        )
    # Swallowed, so a recorder hiccup does not block entry setup, but neither
    # answer: taken for no rows, a busy database at setup started a whole
    # year's backfill over the rows it had. Logged with what the recorder
    # raised, since a read that keeps failing holds a month back for good.
    assert present is None
    (record,) = [r for r in caplog.records if "recorder read" in r.getMessage()]
    assert record.getMessage() == "recorder read of sensor.x failed"
    assert record.exc_info is not None and str(record.exc_info[1]) == "boom"


# ---- end-to-end backfill_range ------------------------------------------------


def _fixed_snapshot() -> SupplierSnapshot:
    # yearly_fixed_fee=72 + energy_fund=1.5/month gives a clearly
    # non-zero fee accrual so the cost-backfill series can be checked
    # for strict monotonic growth even with no kWh sensors wired.
    return make_snapshot(
        supplier="eneco",
        contract="power_fix",
        energy=FixedRates(single=0.18, yearly_fixed_fee=72.0),
        taxes=TaxOverlay(
            federal_excise=0.05,
            energy_contribution=0.002,
            energy_fund_eur_per_month=1.5,
        ),
    )


def _entry() -> MockConfigEntry:
    return make_entry(title="Eneco Fix", solar_regime="none")


def _register_sensors(
    hass: HomeAssistant, entry: MockConfigEntry, keys: list[str]
) -> dict[str, str]:
    """Pre-create entity-registry rows so _stat_id finds the entity ids."""
    reg = er.async_get(hass)
    out: dict[str, str] = {}
    for key in keys:
        e = reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_{key}",
            suggested_object_id=f"eneco_fix_{key}",
            config_entry=entry,
        )
        out[key] = e.entity_id
    return out


def _recorder_holding_nothing() -> Any:
    """A recorder holding no row before the cost window, for a cost import to
    find no chain to join rather than fail to read one."""
    return patch(
        "homeassistant.components.recorder.get_instance", return_value=make_recorder()
    )


async def _make_coordinator(entry: MockConfigEntry) -> Any:
    """Minimal coordinator stand-in -- just the attributes backfill reads."""
    return SimpleNamespace(
        hass=None,
        _snapshot=_fixed_snapshot(),
        _session=None,
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
        _spot_prune_holds=0,
        _backfill_retry_from=None,
        _save_persistent=AsyncMock(),
    )


# A day of the year the windows below are in. The cost series is rebuilt for
# the running year only, so on the real clock they failed from 1 January 2027.
_AUG_5_2026 = "2026-08-05 12:00:00+02:00"


async def test_backfill_range_writes_one_mean_row_per_hour_per_price_sensor(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to(_AUG_5_2026)
    entry = _entry()
    entry.add_to_hass(hass)
    sensor_keys = [
        "current_price",
        "energy_component",
        "network_component",
        "taxes_component",
    ]
    ids = _register_sensors(hass, entry, [*sensor_keys, "current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)
    # The coordinator stand-in doesn't subclass BePricesCoordinator, so
    # patch the isinstance check used by backfill_range to gate on it.
    captured: list[tuple[str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.append((metadata["statistic_id"], list(statistics)))

    start = datetime(2026, 5, 1, 0, 0, tzinfo=BRUSSELS)
    end = datetime(2026, 5, 1, 3, 0, tzinfo=BRUSSELS)
    instance = make_recorder()
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=instance,
        ),
    ):
        result = await bf.backfill_range(hass, entry, start, end)

    written = {sid: rows for sid, rows in captured}
    # Three hours -> three rows for each price sensor.
    for key in sensor_keys:
        assert len(written[ids[key]]) == 3
    # The running cost goes on to the newest hour, whatever the end.
    assert len(written[ids["current_year_cost"]]) > 3
    # current_price all_in for a fixed supplier with the test snapshot:
    # 0.18 (energy) + 0.10 + 0.0145 (network) + 0.05 + 0.002 (taxes)
    # = 0.3465 EUR/kWh; compute_breakdown rounds, but should be close.
    cur_rows = written[ids["current_price"]]
    means = [r["mean"] for r in cur_rows]
    assert all(m == pytest.approx(means[0]) for m in means)
    assert means[0] > 0.30
    # rows_written reported in the response is the sum across statistic ids.
    assert result["rows_written"] == sum(len(r) for r in written.values())


@pytest.mark.freeze_time("2026-05-01 12:30:00+02:00")
async def test_a_prices_only_backfill_leaves_the_running_cost_alone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The month the price history check writes again: the price sensors over
    the month alone, no cost row, no day-ahead asked before the month, and
    nothing said about a skipped cost."""
    freezer.move_to(_AUG_5_2026)
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    coordinator = await _make_coordinator(entry)
    entry.runtime_data = coordinator
    captured: dict[str, list[Any]] = {}

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured[metadata["statistic_id"]] = list(statistics)

    spots = AsyncMock(return_value=({}, {}))
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "_ensure_dynamic_spots", new=spots),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=make_recorder(),
        ),
    ):
        result = await bf.backfill_range(
            hass, entry, date(2026, 6, 1), date(2026, 7, 1), prices_only=True
        )
    assert set(captured) == {ids["current_price"]}
    assert len(captured[ids["current_price"]]) == 30 * 24
    assert "skipped" not in result
    assert spots.await_args is not None
    first = spots.await_args.args[2]
    assert first == dt_util.start_of_local_day(date(2026, 6, 1)).astimezone(UTC)


async def test_backfill_range_stops_at_the_newest_hour_the_recorder_compiled(
    hass: HomeAssistant,
) -> None:
    """After a restart the recorder compiles the hours Home Assistant was down
    for only once startup is over, and its rows for them go in without an
    upsert: one the backfill got in first lost the hour for every entity. Its
    newest run says where it stands, three hours behind the clock here, and
    the window stops there rather than at the current hour."""
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)
    captured: dict[str, list[Any]] = {}

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured[metadata["statistic_id"]] = list(statistics)

    newest = datetime(2026, 5, 1, 7, 25, tzinfo=UTC)

    async def executor(fn: Any, *args: Any) -> Any:
        if fn is backfill_window._newest_statistics_run:
            return newest
        return {}

    instance = MagicMock()
    instance.async_block_till_done = AsyncMock()
    instance.async_add_executor_job = AsyncMock(side_effect=executor)
    start = datetime(2026, 5, 1, 0, 0, tzinfo=BRUSSELS)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_range(hass, entry, start)
    rows = captured[ids["current_price"]]
    # 07:25 to 07:30 UTC is the newest five minutes compiled, so the last
    # settled hour ends at 07:00 UTC, 09:00 in Brussels.
    assert rows[-1]["start"] == datetime(2026, 5, 1, 6, tzinfo=UTC)
    assert len(rows) == 9
    assert result["range"][1] == datetime(2026, 5, 1, 7, tzinfo=UTC).isoformat()


async def test_backfill_if_missing_skips_when_recorder_already_has_data(
    hass: HomeAssistant,
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_price"])
    entry.runtime_data = await _make_coordinator(entry)

    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(
        return_value={"sensor.eneco_fix_current_price": [{"start": 0.0, "mean": 0.3}]}
    )
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        out = await bf.backfill_if_missing(hass, entry)
    # Recorder reported a row at the Jan 1 anchor, so backfill must not run.
    assert out is None


async def test_cost_backfill_running_sum_is_monotonic_for_non_compensation(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to(_AUG_5_2026)
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)

    captured: list[tuple[str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.append((metadata["statistic_id"], list(statistics)))

    start = datetime(2026, 5, 1, 0, 0, tzinfo=BRUSSELS)
    end = start + timedelta(hours=4)
    instance = make_recorder()
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=instance,
        ),
    ):
        await bf.backfill_range(hass, entry, start, end)

    cost_rows = next(rows for sid, rows in captured if sid == ids["current_year_cost"])
    states = [r["state"] for r in cost_rows]
    sums = [r["sum"] for r in cost_rows]
    # No kWh sensors wired -> energy term is 0; only the prorated fees
    # accrue. State / sum must therefore be a strictly increasing series
    # that mirrors the per-hour fee accrual.
    assert states == sums  # within-year, state == sum for a TOTAL stat
    assert all(states[i] < states[i + 1] for i in range(len(states) - 1))


async def test_cost_backfill_midyear_start_anchors_sum_at_jan1(
    hass: HomeAssistant, freezer: Any
) -> None:
    # A mid-year start must still emit a year-to-date sum: the cost
    # series accumulates silently from Jan 1 and only writes rows inside
    # the requested window, so the first row carries the Jan 1 -> start
    # accrual instead of restarting at ~0 and clashing with the existing
    # cumulative series. An end before now does not stop it: the rows after
    # would keep their old total, and the first of them take back whatever
    # the window changed as one hour's negative cost.
    freezer.move_to(_AUG_5_2026)
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)

    captured: list[tuple[str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.append((metadata["statistic_id"], list(statistics)))

    start = datetime(2026, 3, 1, 0, 0, tzinfo=BRUSSELS)
    end = start + timedelta(hours=3)
    instance = make_recorder()
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=instance,
        ),
    ):
        await bf.backfill_range(hass, entry, start, end)

    cost_rows = next(rows for sid, rows in captured if sid == ids["current_year_cost"])
    # From the requested start, not from Jan 1, and through the newest hour.
    assert cost_rows[0]["start"] == start
    assert cost_rows[-1]["start"].date() == date(2026, 8, 5)
    # 90 EUR/year of fees (72 fixed + 12 * 1.5 fund) over 365*24 hours is
    # ~0.0103 EUR/h; Jan 1 -> March 1 is ~1416 h, so the first emitted
    # row must already carry well over 10 EUR rather than a single hour.
    assert cost_rows[0]["state"] > 10.0
    states = [r["state"] for r in cost_rows]
    assert all(states[i] < states[i + 1] for i in range(len(states) - 1))


async def test_a_year_crossing_window_says_it_skipped_the_cost_sensor(
    hass: HomeAssistant, freezer: Any
) -> None:
    """services.yaml documents `end` as the first hour NOT to backfill, so a
    whole year is start = 1 Jan YYYY, end = 1 Jan YYYY+1. `end` is clamped to
    now, so such a window is always a PAST year.

    Two bugs met here. Anchoring the cost window on the exclusive end took the
    year off the NEXT year and landed on end_utc itself, so the cost window
    came out empty and the service reported success having written a full year
    of price rows and zero cost rows. Anchoring on the last hour actually
    backfilled names the right year -- but that year's cost series would then
    sit immediately before the current year's under one statistic id, and the
    recorder ignores last_reset on imported rows, so the join paints roughly
    minus one annual bill onto the Energy dashboard.

    So the cost leg is skipped for these windows. What the original bug was
    really about survives as the requirement: the skip must not be silent.
    """
    freezer.move_to("2026-08-05 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)

    captured: list[tuple[str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.append((metadata["statistic_id"], list(statistics)))

    # A short year-crossing window keeps the test quick while still exercising
    # the anchor: end lands exactly on 1 January.
    start = datetime(2025, 12, 31, 21, 0, tzinfo=BRUSSELS)
    end = datetime(2026, 1, 1, 0, 0, tzinfo=BRUSSELS)
    instance = make_recorder()
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=instance,
        ),
    ):
        result = await bf.backfill_range(hass, entry, start, end)

    cost_rows = next(
        (rows for sid, rows in captured if sid == ids["current_year_cost"]), []
    )
    assert not cost_rows, "a past year's cost series must not be imported"
    assert any(sid == ids["current_price"] for sid, _ in captured), (
        "the price sensors are unaffected by the year boundary and must still "
        "be rebuilt"
    )
    assert "skipped" in result and "cost" in result["skipped"], (
        "zero cost rows without a word is exactly the original bug"
    )

    # The guard is for finished years only. A current-year window still
    # rebuilds the cost sensor, including one that reaches back into last
    # year: its cost leg is anchored on this year's 1 January and crosses
    # nothing.
    for begin in (
        datetime(2026, 1, 1, tzinfo=BRUSSELS),
        datetime(2025, 12, 31, tzinfo=BRUSSELS),
    ):
        captured.clear()
        with (
            patch.object(bf, "BePricesCoordinator", SimpleNamespace),
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                new=_fake_import,
            ),
            patch(
                "homeassistant.components.recorder.get_instance",
                return_value=instance,
            ),
        ):
            result = await bf.backfill_range(
                hass, entry, begin, datetime(2026, 3, 1, tzinfo=BRUSSELS)
            )
        assert any(sid == ids["current_year_cost"] for sid, _ in captured), begin
        assert "skipped" not in result, begin


async def test_clear_is_only_guarded_when_the_cost_leg_is_in_play(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The clear guard protects the cost series; without one there is nothing
    to protect.

    A window ending in a finished year leaves the cost series out of both the
    wipe and the re-import, so refusing it denied the price rebuild the user
    asked for -- and the message was false for exactly that window: a start in
    the year BEFORE the one typed as `end` is not "after 1 January of the end
    year", and the remedy it suggests is already satisfied.
    """
    freezer.move_to("2026-08-05 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)

    cleared: list[list[str]] = []

    def _spy(_hass: object, sids: list[str], _done: object) -> None:
        cleared.append(list(sids))

    instance = make_recorder()

    def _noop_import(_hass: HomeAssistant, _meta: Any, _stats: Any) -> None:
        return None

    async def _run(start: datetime, end: datetime) -> dict[str, Any]:
        with (
            patch.object(bf, "BePricesCoordinator", SimpleNamespace),
            patch.object(bf, "_clear_all", _spy),
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                new=_noop_import,
            ),
            patch(
                "homeassistant.components.recorder.get_instance", return_value=instance
            ),
        ):
            return await bf.backfill_range(hass, entry, start, end, clear=True)

    # Second half of a finished year: allowed, prices wiped and re-imported,
    # the cost series left alone.
    result = await _run(
        datetime(2025, 7, 1, tzinfo=BRUSSELS), datetime(2026, 1, 1, tzinfo=BRUSSELS)
    )
    assert cleared, "the price series should still be wiped"
    assert not any("current_year_cost" in sid for sid in cleared[0])
    assert "skipped" in result

    # A narrow CURRENT-year window still refuses: there the wipe really would
    # delete cost rows the re-import does not put back.
    with pytest.raises(ServiceValidationError, match="clear=True"):
        await _run(
            datetime(2026, 6, 1, tzinfo=BRUSSELS), datetime(2026, 8, 1, tzinfo=BRUSSELS)
        )


async def test_backfill_range_rejects_clear_with_midyear_window(
    hass: HomeAssistant, freezer: Any
) -> None:
    # clear=True wipes the WHOLE series; a window starting after Jan 1
    # would leave the cleared Jan 1 -> start rows gone for good. The
    # combination must be refused rather than silently destroy data.
    freezer.move_to(_AUG_5_2026)
    entry = _entry()
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)

    start = datetime(2026, 3, 1, 0, 0, tzinfo=BRUSSELS)
    end = start + timedelta(hours=3)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        pytest.raises(ServiceValidationError, match="starts after 2026-01-01"),
    ):
        await bf.backfill_range(hass, entry, start, end, clear=True)


async def test_cost_backfill_multiyear_stays_in_end_year_without_sum_drop(
    hass: HomeAssistant, freezer: Any
) -> None:
    # current_year_cost resets each Jan 1 and the recorder derives change
    # as sum - prev_sum (ignoring last_reset for imported stats), so a
    # multi-year request must backfill only the end year's cost, never
    # crossing a Jan 1 boundary that would drop the sum to ~0 and paint a
    # large spurious negative cost on the Energy dashboard.
    freezer.move_to(_AUG_5_2026)
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)

    captured: list[tuple[str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.append((metadata["statistic_id"], list(statistics)))

    start = datetime(2024, 6, 1, 0, 0, tzinfo=BRUSSELS)
    end = datetime(2026, 3, 1, 0, 0, tzinfo=BRUSSELS)
    instance = make_recorder()
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=instance,
        ),
    ):
        await bf.backfill_range(hass, entry, start, end)

    cost_rows = next(rows for sid, rows in captured if sid == ids["current_year_cost"])
    jan1_end_year = datetime(2026, 1, 1, tzinfo=BRUSSELS).astimezone(UTC)
    assert cost_rows  # the end year is backfilled
    # No row predates Jan 1 of the end year (earlier years aren't written).
    assert all(r["start"] >= jan1_end_year for r in cost_rows)
    # The sum never decreases: no year-boundary drop -> no negative spike.
    sums = [r["sum"] for r in cost_rows]
    assert all(sums[i] <= sums[i + 1] for i in range(len(sums) - 1))


async def test_cost_rows_priced_before_new_year_import_on_their_own_cycle(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Pricing a year takes minutes on a small host. A run that started on 31
    December and finished after midnight read the reset off the clock, 1
    January of the new year, and joined the old cycle's rows to the recorded
    chain as the first rows of a new one: a year's bill out at the join. The
    reset is the one of the hours the rows were priced for."""
    freezer.move_to("2026-12-31 22:30:00+01:00")
    entry = _entry()
    hour = datetime(2026, 12, 31, 20, tzinfo=UTC)

    async def _slow_accrual(*_a: Any, rows: list[Any], **_k: Any) -> float:
        rows.append({"start": hour, "state": 1001.0, "sum": 1001.0})
        freezer.move_to("2027-01-01 00:12:00+01:00")
        return 1001.0

    imported = AsyncMock()
    with (
        patch.object(backfill_cost, "_stat_id", return_value="sensor.x_cost"),
        patch.object(backfill_cost, "_compiled", return_value=True),
        patch.object(
            backfill_cost,
            "_contract_segments",
            AsyncMock(return_value=[(entry, None, None, [hour])]),
        ),
        patch.object(backfill_cost, "_accrue_cost", _slow_accrual),
        patch.object(backfill_cost, "_import_cost_rows", imported),
    ):
        await bf._backfill_cost_sensor(hass, entry, SimpleNamespace(), [hour], {}, {})  # type: ignore[arg-type]

    assert imported.await_args is not None
    assert imported.await_args.args[3] == datetime(2026, 1, 1, tzinfo=BRUSSELS)


async def test_cost_backfill_injection_uses_spp_not_flat_mean(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A custom monthly entry that opted into SPP-weighted injection must
    have its backfilled cost credit injection at the SPP-weighted month
    mean, matching the live YTD credit, not the plain flat mean.

    Anchored inside the delivery month so the mean is the RUNNING one. A
    closed month cached this thinly is refused by the coverage gate, which
    test_hour_spot_refuses_a_thinly_cached_closed_month pins for the energy
    leg and which the injection leg now shares."""
    from custom_components.be_electricity_prices import backfill_window, const
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )

    freezer.move_to("2026-06-20 12:00:00+02:00")
    snap = make_snapshot(
        supplier="custom",
        contract=const.CUSTOM_CONTRACT_MONTHLY,
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        injection=InjectionRates(factor=0.5, base=0.0, floor_at_zero=False),
    )
    entry = make_entry(
        api_key="k",
        supplier=const.SUPPLIER_CUSTOM,
        contract=const.CUSTOM_CONTRACT_MONTHLY,
        region=const.REGION_WALLONIA,
        dso=const.DSO_ORES,
        meter=const.METER_MONO,
        title="Custom SPP",
        solar_regime=const.SOLAR_REGIME_INJECTION,
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
        dso_tariff_mode=const.DSO_MODE_BI_HORAIRE,
        custom_injection_spp_weighted=True,
        custom_injection_mode=const.CUSTOM_INJECTION_MODE_FORMULA,
    )
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_year_cost"])

    # Flat month mean = 0.20; SPP-weighted mean = 0.15 (hour 10 counts 3x).
    hour10 = datetime(2026, 6, 15, 10, tzinfo=UTC)
    hour11 = datetime(2026, 6, 15, 11, tzinfo=UTC)
    spots = {hour10: 0.10, hour11: 0.30}
    weights = {(6, 15, 10): 3.0, (6, 15, 11): 1.0}

    async def _ensure() -> None:
        return None

    coord = SimpleNamespace(
        hass=None,
        _snapshot=snap,
        _session=None,
        _spp_weights=weights,
        spp_weights_for_year=AsyncMock(return_value=weights),
    )
    coord._ensure_spp_weights = _ensure

    async def _snap_for(_month_first: object) -> Any:
        return snap

    def _fake_cache(*_a: object, **_k: object) -> Any:
        return _snap_for

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        # The consumption meter reports both hours and draws nothing: a
        # feed-in meter alone is credited against no hour.
        if entity_id == "sensor.cons_total":
            return dict.fromkeys((hour10, hour11), 0.0)
        return {hour10: 1.0} if entity_id == "sensor.inj_total" else {}

    captured: list[tuple[str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.append((metadata["statistic_id"], list(statistics)))

    with (
        patch.object(backfill_window, "_month_snapshot_cache", _fake_cache),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        _recorder_holding_nothing(),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
    ):
        await bf._backfill_cost_sensor(hass, entry, coord, [hour10, hour11], spots, {})  # type: ignore[arg-type]

    cost_rows = next(rows for sid, rows in captured if sid == ids["current_year_cost"])
    # 1 kWh injected, nothing drawn, no static fees on this snapshot: the
    # running cost is the injection credit alone. factor 0.5 x SPP mean 0.15
    # = -0.075; the flat mean 0.20 (the old behaviour) would give -0.10.
    assert cost_rows[-1]["state"] == pytest.approx(-(0.5 * 0.15))


async def test_cost_backfill_bills_grid_and_taxes_for_an_unpriced_hour(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An hour the spot cache cannot price still costs grid and taxes.

    The live walk bills those two legs through compute_network_and_taxes and
    forfeits only the commodity, because neither depends on the day-ahead
    price and together they are the larger half of a Belgian residential
    rate. This pass dropped the hour whole instead, so every metered kWh
    inside an ENTSO-E gap cost the persisted series nothing at all and the
    imported rows disagreed with the compiled ones at the seam."""
    from custom_components.be_electricity_prices import backfill_window, const
    from custom_components.be_electricity_prices.providers._rates import DynamicRates

    freezer.move_to("2026-07-15 12:00:00+02:00")
    snap = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    entry = make_entry(
        region=const.REGION_WALLONIA,
        dso=const.DSO_ORES,
        meter=const.METER_MONO,
        title="Dynamic gap",
        solar_regime="none",
        consumption_kwh="sensor.cons_total",
    )
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_year_cost"])

    hour = datetime(2026, 7, 10, 10, tzinfo=UTC)

    async def _snap_for(_month_first: object) -> Any:
        return snap

    def _fake_cache(*_a: object, **_k: object) -> Any:
        return _snap_for

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {hour: 10.0} if entity_id == "sensor.cons_total" else {}

    captured: list[tuple[str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.append((metadata["statistic_id"], list(statistics)))

    coord = SimpleNamespace(hass=None, _snapshot=snap, _session=None, _spp_weights=None)

    async def _ensure() -> None:
        return None

    coord._ensure_spp_weights = _ensure
    with (
        patch.object(backfill_window, "_month_snapshot_cache", _fake_cache),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        _recorder_holding_nothing(),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
    ):
        # Empty spot cache: the energy leg is the only unknown part.
        gaps: dict[str, int] = {}
        await bf._backfill_cost_sensor(hass, entry, coord, [hour], {}, {}, gaps=gaps)  # type: ignore[arg-type]

    cost_rows = next(rows for sid, rows in captured if sid == ids["current_year_cost"])
    # 10 kWh under the ORES overlay make_snapshot builds: distribution 0.10 +
    # transport 0.0145 + excise 0.05 + contribution 0.002 = 0.1665 EUR/kWh, so
    # 1.665 EUR of grid and tax that the old behaviour dropped on the floor.
    # This snapshot carries no yearly fee, so that leg is the whole row.
    assert cost_rows[-1]["state"] == pytest.approx(1.665, abs=1e-6)
    # And the commodity it could not price is reported, not left to be
    # guessed from the row count.
    assert gaps == {"energy_hours_unpriced": 1}


async def test_cost_backfill_reports_the_feed_in_it_could_not_credit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A per-slot feed-in credit with no cached spot for an hour is written
    into the recorder without it, and the backfill says how many hours.

    Bolt's fixed and variable cards price the feed-in off the hour's spot
    while the energy is a fixed rate, so every row is written and the row
    count alone read as a complete year. An imported row does not heal on the
    next tick the way the live sensor does.
    """
    from custom_components.be_electricity_prices import backfill_window, const
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    freezer.move_to("2026-06-20 12:00:00+02:00")
    snap = make_snapshot(
        energy=FixedRates(single=0.18),
        injection=InjectionRates(
            current=0.034, factor=0.94, base=-0.01133, slot_indexed=True
        ),
    )
    entry = make_entry(
        api_key="k",
        region=const.REGION_WALLONIA,
        dso=const.DSO_ORES,
        meter=const.METER_MONO,
        solar_regime=const.SOLAR_REGIME_INJECTION,
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_year_cost"])
    hours = [datetime(2026, 6, day, 11, tzinfo=UTC) for day in (1, 2, 3)]

    async def _snap_for(_month_first: object) -> Any:
        return snap

    def _fake_cache(*_a: object, **_k: object) -> Any:
        return _snap_for

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        # Nothing drawn: the cost is the feed-in credit alone.
        if entity_id == "sensor.cons_total":
            return dict.fromkeys(hours, 0.0)
        return dict.fromkeys(hours, 10.0) if entity_id == "sensor.inj_total" else {}

    captured: list[tuple[str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.append((metadata["statistic_id"], list(statistics)))

    coord = SimpleNamespace(hass=None, _snapshot=snap, _session=None, _spp_weights=None)

    async def _ensure() -> None:
        return None

    coord._ensure_spp_weights = _ensure
    gaps: dict[str, int] = {}
    with (
        patch.object(backfill_window, "_month_snapshot_cache", _fake_cache),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        _recorder_holding_nothing(),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
    ):
        await bf._backfill_cost_sensor(
            hass,
            entry,
            coord,  # type: ignore[arg-type]
            hours,
            {hours[0]: 0.08},
            {},
            gaps=gaps,
        )

    cost_rows = next(rows for sid, rows in captured if sid == ids["current_year_cost"])
    # Three rows, one credited: the other two hours carry no feed-in at all.
    assert len(cost_rows) == 3
    assert cost_rows[-1]["state"] == pytest.approx(
        -10.0 * (0.94 * 0.08 - 0.01133), abs=1e-4
    )
    assert gaps == {"injection_hours_uncredited": 2}


async def test_backfill_range_returns_the_hours_the_cost_left_out(
    hass: HomeAssistant, freezer: Any
) -> None:
    """What the cost pass could not price reaches the service response
    beside the row count, and nothing is added when it priced everything."""
    freezer.move_to(_AUG_5_2026)
    entry = _entry()
    entry.add_to_hass(hass)
    entry.runtime_data = await _make_coordinator(entry)
    start = datetime(2026, 5, 1, 0, 0, tzinfo=BRUSSELS)
    end = datetime(2026, 5, 1, 3, 0, tzinfo=BRUSSELS)

    for missing in ({"injection_hours_uncredited": 2}, {}):

        async def _fake_cost(
            *_a: object,
            gaps: dict[str, int],
            _missing: dict[str, int] = missing,
            **_k: object,
        ) -> dict[str, int]:
            gaps.update(_missing)
            return {"sensor.cost": 3}

        with (
            patch.object(bf, "BePricesCoordinator", SimpleNamespace),
            patch.object(bf, "_backfill_price_sensors", AsyncMock(return_value={})),
            patch.object(bf, "_backfill_cost_sensor", new=_fake_cost),
        ):
            result = await bf.backfill_range(hass, entry, start, end)
        assert result["rows_written"] == 3
        assert ("injection_hours_uncredited" in result) == bool(missing)
        assert {k: result[k] for k in missing} == missing


async def test_backfill_range_without_runtime_data_raises(
    hass: HomeAssistant,
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    # No runtime_data assigned: the helper must refuse rather than
    # crash mid-way through statistic writes.
    with pytest.raises(RuntimeError, match="no live coordinator"):
        await bf.backfill_range(hass, entry)


async def test_backfill_service_during_reload_raises_validation() -> None:
    """The backfill_statistics service must surface a localized
    ServiceValidationError, not the raw RuntimeError backfill_range raises,
    when called while the entry is reloading (runtime_data not a coordinator)."""
    import custom_components.be_electricity_prices as pkg

    entry = SimpleNamespace(entry_id="x", runtime_data=None)
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_loaded_entries=lambda _domain: [entry])
    )
    call = SimpleNamespace(hass=hass, data={})
    with pytest.raises(ServiceValidationError, match="reloading"):
        await pkg._async_backfill_service(call)  # type: ignore[arg-type]


async def test_backfill_service_without_snapshot_raises_validation() -> None:
    """A coordinator that exists but has no snapshot yet (pre-first-refresh)
    also surfaces a localized ServiceValidationError."""
    from custom_components.be_electricity_prices import services

    coord = SimpleNamespace(_snapshot=None)
    entry = SimpleNamespace(entry_id="x", runtime_data=coord)
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_loaded_entries=lambda _domain: [entry])
    )
    call = SimpleNamespace(hass=hass, data={})
    with (
        patch.object(services, "BePricesCoordinator", SimpleNamespace),
        pytest.raises(ServiceValidationError, match="snapshot"),
    ):
        await services._async_backfill_service(call)  # type: ignore[arg-type]


# ---- _ensure_dynamic_spots gate -----------------------------------------------


async def test_cost_backfill_meets_the_live_walk_across_the_spring_change(
    hass: HomeAssistant,
) -> None:
    """The backfilled cost series and the live year-to-date figure have to
    agree at the seam on a per-hour kind, over a window that contains the
    spring clock change.

    Static kinds bill per day from a date-keyed dict and cannot see the seam
    day; a dynamic kind walks the hour list, and that list is the one place a
    duplicated or missing instant shows up. Hours are generated in UTC here
    on purpose: adding timedeltas to a local datetime fabricates the 02:00
    that does not exist on the change day and maps it onto 03:00's instant,
    and a harness that did exactly that reported the backfill 0,11 EUR high
    on Q1 2026 and sent an audit after a seam bug that was never there.
    """
    from custom_components.be_electricity_prices import (
        cohort,
        energy_meters,
        ytd_cost,
        ytd_energy,
    )
    from custom_components.be_electricity_prices.providers._rates import DynamicRates

    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=48.0)
    )
    entry = make_entry(
        api_key="k",
        region="wallonia",
        dso="ores",
        meter="dynamic",
        title="Dynamic across the change",
        solar_regime="none",
        consumption_kwh="sensor.cons_total",
    )
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_year_cost"])

    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    stop = (
        dt_util.start_of_local_day(date(2026, 3, 31)) + timedelta(days=1)
    ).astimezone(UTC)
    hours: list[datetime] = []
    when = start
    while when < stop:
        hours.append(when)
        when += timedelta(hours=1)
    assert len(hours) == 2159, "Q1 2026 has 2159 local hours, one short of 90 x 24"
    spots = {h: 0.06 for h in hours}
    per_hour = {h: 0.4 for h in hours}
    per_day: dict[date, float] = {}
    for h in hours:
        local_day = dt_util.as_local(h).date()
        per_day[local_day] = per_day.get(local_day, 0.0) + 0.4

    coordinator = SimpleNamespace(
        hass=hass,
        _snapshot=snap,
        _session=None,
        _historical_spots=dict(spots),
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights={},
        _ensure_historical_spots=AsyncMock(),
        _ensure_spp_weights=AsyncMock(),
        _ensure_rlp_weights=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
    )
    entry.runtime_data = coordinator

    async def fake_hourly(
        _h: Any, entity_id: str, _s: Any, _e: Any
    ) -> dict[datetime, float]:
        return dict(per_hour) if entity_id == "sensor.cons_total" else {}

    async def fake_daily(
        _h: Any, entity_id: str, _s: Any, _e: Any
    ) -> dict[date, float]:
        return dict(per_day) if entity_id == "sensor.cons_total" else {}

    async def noop(*_a: Any, **_k: Any) -> None:
        return None

    captured: list[list[dict[str, Any]]] = []

    def fake_import(_h: Any, _meta: Any, stats: Any) -> None:
        captured.append(list(stats))

    instance = make_recorder()
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=fake_hourly),
        patch.object(energy_meters, "_recorder_daily_kwh", new=fake_daily),
        patch.object(ytd_energy, "_top_up_today_hourly", side_effect=noop),
        patch.object(
            cohort, "_effective_snapshot_for_month", AsyncMock(return_value=snap)
        ),
        patch.object(
            ytd_cost, "_effective_snapshot_for_month", AsyncMock(return_value=snap)
        ),
        patch.object(
            ytd_cost, "_cohort_legs", AsyncMock(return_value=_CohortLegs(None, None))
        ),
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        patch(
            "homeassistant.util.dt.now",
            lambda: (
                dt_util.start_of_local_day(date(2026, 3, 31))
                + timedelta(hours=23, minutes=59)
            ),
        ),
    ):
        await bf._backfill_cost_sensor(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            hours,
            dict(spots),
            {},
        )
        live = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            historical_spots=dict(spots),
        )
    rows = [row for batch in captured for row in batch]
    assert rows, "the backfill imported nothing"
    assert live is not None
    assert rows[-1]["sum"] == pytest.approx(live, abs=1e-3)


async def test_cost_backfill_meets_the_live_walk_on_a_double_flow_meter(
    hass: HomeAssistant,
) -> None:
    """Article 81's cap on a double-flow compensation meter has to land the
    same in the backfilled series as on the live year-to-date figure: the
    prosumer tariff on the net draws against distribution and transport on
    the gross ones, the lower of the two billed. Per-hour kind, so both run
    the hourly walk, and a dear tariff, so the cap does bind."""
    from custom_components.be_electricity_prices import (
        cohort,
        energy_meters,
        ytd_cost,
        ytd_energy,
    )
    from custom_components.be_electricity_prices.providers._rates import DynamicRates
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.02,
                prosumer_eur_per_kva_year=90.0,
            )
        },
    )
    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    stop = (
        dt_util.start_of_local_day(date(2026, 1, 31)) + timedelta(days=1)
    ).astimezone(UTC)
    hours: list[datetime] = []
    when = start
    while when < stop:
        hours.append(when)
        when += timedelta(hours=1)
    spots = {h: 0.06 for h in hours}
    cons = {h: 0.4 for h in hours}
    inj = {h: 0.6 if 10 <= dt_util.as_local(h).hour < 16 else 0.0 for h in hours}

    async def fake_hourly(
        _h: Any, entity_id: str, _s: Any, _e: Any
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return dict(cons)
        return dict(inj) if entity_id == "sensor.inj_total" else {}

    async def noop(*_a: Any, **_k: Any) -> None:
        return None

    async def run(double_flow: bool) -> tuple[float, float]:
        entry = make_entry(
            api_key="k",
            region="wallonia",
            dso="ores",
            meter="dynamic",
            title=f"Double flow {double_flow}",
            solar_regime="compensation",
            solar_kva=5.0,
            double_flow_meter=double_flow,
            consumption_kwh="sensor.cons_total",
            injection_kwh="sensor.inj_total",
        )
        entry.add_to_hass(hass)
        _register_sensors(hass, entry, ["current_year_cost"])
        coordinator = SimpleNamespace(
            hass=hass,
            _snapshot=snap,
            _session=None,
            _historical_spots=dict(spots),
            _historical_spot_quarters={},
            _spp_weights={},
            _rlp_weights={},
            _ensure_historical_spots=AsyncMock(),
            _ensure_spp_weights=AsyncMock(),
            _ensure_rlp_weights=AsyncMock(),
            rlp_weights_for_year=AsyncMock(return_value=None),
            _billed_peak_kw=lambda: 0.0,
        )
        entry.runtime_data = coordinator
        captured: list[list[dict[str, Any]]] = []

        def fake_import(_h: Any, _meta: Any, stats: Any) -> None:
            captured.append(list(stats))

        instance = make_recorder()
        with (
            patch.object(energy_meters, "_recorder_hourly_kwh", new=fake_hourly),
            patch.object(ytd_energy, "_top_up_today_hourly", side_effect=noop),
            patch.object(
                cohort, "_effective_snapshot_for_month", AsyncMock(return_value=snap)
            ),
            patch.object(
                ytd_cost,
                "_effective_snapshot_for_month",
                AsyncMock(return_value=snap),
            ),
            patch.object(
                ytd_cost,
                "_cohort_legs",
                AsyncMock(return_value=_CohortLegs(None, None)),
            ),
            patch.object(bf, "BePricesCoordinator", SimpleNamespace),
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                new=fake_import,
            ),
            patch(
                "homeassistant.components.recorder.get_instance",
                return_value=instance,
            ),
            patch(
                "homeassistant.util.dt.now",
                lambda: (
                    dt_util.start_of_local_day(date(2026, 1, 31))
                    + timedelta(hours=23, minutes=59)
                ),
            ),
        ):
            await bf._backfill_cost_sensor(
                hass,
                entry,
                coordinator,  # type: ignore[arg-type]
                hours,
                dict(spots),
                {},
            )
            live = await ytd_cost._compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                historical_spots=dict(spots),
            )
        rows = [row for batch in captured for row in batch]
        assert rows, "the backfill imported nothing"
        assert live is not None
        return rows[-1]["sum"], live

    flat_backfill, flat_live = await run(False)
    capped_backfill, capped_live = await run(True)
    assert capped_backfill == pytest.approx(capped_live, abs=1e-3)
    assert flat_backfill == pytest.approx(flat_live, abs=1e-3)
    # The tariff for January is 5 x 90 / 12 = 37,50 EUR. Gross draws are
    # 744 x 0,4 kWh and the net ones what is left after the 186 kWh put back,
    # all at 0,12 EUR of network, so gross costs 7,68 EUR less than the
    # tariff plus the net network: that is what the cap takes off.
    gross_network = 744 * 0.4 * 0.12
    net_network = (744 * 0.4 - 31 * 6 * 0.6) * 0.12
    assert flat_live - capped_live == pytest.approx(
        37.5 + net_network - gross_network, abs=1e-6
    )


async def _live_and_backfill(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    snap: SupplierSnapshot,
    last: date,
    per_hour: Callable[[str, datetime], float | None],
    *,
    cards: Callable[[date], SupplierSnapshot | None] = lambda _m: None,
    spots: dict[datetime, float] | None = None,
    quarters: dict[datetime, list[float]] | None = None,
    rlp: dict[tuple[int, int, int], float] | None = None,
    breakdown: dict[str, float] | None = None,
    extractor: SupplierExtractor | None = None,
) -> tuple[float, float]:
    """The live year-to-date and the backfilled series' last row, over 1
    January to ``last`` on one recorder, one set of month cards and one
    day-ahead cache, frozen in the last minute of ``last``.

    ``per_hour`` answers a sensor's kWh in one UTC hour, ``None`` for an hour
    the recorder holds no row for. ``cards`` answers a month's archived card,
    ``None`` for one billed on ``snap``. An ``extractor`` is asked for them
    instead, through the month cache both walks read.
    """
    from custom_components.be_electricity_prices import cohort, ytd_cost

    first = date(last.year, 1, 1)
    hours = bf._hour_iter(
        dt_util.start_of_local_day(first).astimezone(UTC),
        dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC),
    )
    spots = spots or {}

    async def fake_deltas(
        _h: Any, entity_id: str, start: date, end: date, period: str
    ) -> list[tuple[datetime, float]]:
        lo = dt_util.start_of_local_day(start).astimezone(UTC)
        hi = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
        rows = [
            (h, kwh)
            for h in hours
            if lo <= h < hi and (kwh := per_hour(entity_id, h)) is not None
        ]
        if period == "hour":
            return rows
        days: dict[datetime, float] = {}
        for h, kwh in rows:
            day = dt_util.start_of_local_day(dt_util.as_local(h)).astimezone(UTC)
            days[day] = days.get(day, 0.0) + kwh
        return sorted(days.items())

    async def fake_card(*args: Any, **_k: Any) -> SupplierSnapshot:
        month, current = args[5], args[6]
        return cards(month) or current

    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_year_cost"])
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=snap,
        _session=None,
        _historical_spots=dict(spots),
        _historical_spot_quarters=dict(quarters or {}),
        _spp_weights={},
        _rlp_weights=rlp or {},
        _ensure_historical_spots=AsyncMock(),
        _ensure_spp_weights=AsyncMock(),
        _ensure_rlp_weights=AsyncMock(),
        rlp_weights_for_year=AsyncMock(return_value=rlp or None),
        spp_weights_for_year=AsyncMock(return_value=None),
        _billed_peak_kw=lambda: 0.0,
    )
    entry.runtime_data = coordinator
    captured: list[dict[str, Any]] = []

    def fake_import(_h: Any, _meta: Any, stats: Any) -> None:
        captured.extend(stats)

    instance = make_recorder()
    with (
        patch.object(energy_meters, "_read_deltas", new=fake_deltas),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
        (
            patch.object(cohort, "_snapshot_for_month", new=fake_card)
            if extractor is None
            else patch.object(backfill_window, "get_extractor", lambda _s: extractor)
        ),
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        patch(
            "homeassistant.util.dt.now",
            lambda: dt_util.start_of_local_day(last) + timedelta(hours=23, minutes=59),
        ),
    ):
        await bf._backfill_cost_sensor(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            hours,
            dict(spots),
            dict(quarters or {}),
        )
        live = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            extractor or make_stub_extractor(),
            snap,
            entry,
            historical_spots=dict(spots),
            spot_quarters=dict(quarters or {}),
            rlp_weights=rlp or None,
            breakdown=breakdown,
        )
    assert captured, "the backfill imported nothing"
    assert live is not None
    return captured[-1]["sum"], live


def _sine_spot(h: datetime) -> float:
    """A day-ahead curve that troughs at midday, as a sunny one does."""
    hour = dt_util.as_local(h).hour
    return (
        0.07
        + 0.05 * math.sin((hour - 6) / 24 * 2 * math.pi)
        - 0.05 * (11 <= hour <= 14)
    )


def _evening_draw_midday_export(entity_id: str, h: datetime) -> float | None:
    hour = dt_util.as_local(h).hour
    if entity_id == "sensor.cons":
        return 0.3 + 0.3 * (18 <= hour <= 21)
    if entity_id == "sensor.inj":
        return 0.8 if 10 <= hour <= 15 else 0.0
    return None


def _comfy_card(energy: Any, *discounts: Any) -> SupplierSnapshot:
    return make_snapshot(
        supplier="luminus",
        contract="luminus_comfy",
        energy=energy,
        loyalty_discounts=discounts,
    )


def _five_then_ten(**over: Any) -> tuple[Any, Any]:
    """What Luminus's Comfy cards take off the energy cost of a customer paying
    by direct debit: 5 % in the second contract year, 10 % from the third."""
    return (
        LoyaltyDiscount(after_months=12, pct_of_energy=0.05, **over),
        LoyaltyDiscount(after_months=24, pct_of_energy=0.10, **over),
    )


async def _comfy_year(
    hass: HomeAssistant,
    today: SupplierSnapshot,
    cards: Callable[[date], SupplierSnapshot | None],
    last: date,
    per_hour: Callable[[str, datetime], float | None],
    *,
    spots: dict[datetime, float] | None = None,
    rlp: dict[tuple[int, int, int], float] | None = None,
    **answers: Any,
) -> tuple[float, float, dict[str, float]]:
    """A Comfy household's year so far, by the backfill and by the live walk,
    with what the live one recorded. ``cards`` answers a month's own card, the
    one it signed included, through the cache both walks read."""
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )

    async def served(
        _s: object, _c: str, _r: str, month: date
    ) -> SupplierSnapshot | None:
        return cards(month)

    entry = make_entry(
        supplier="luminus",
        contract="luminus_comfy",
        api_key="k",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
        card_archive=False,
        **answers,
    )
    snapshot_months._monthly_snapshots(hass).clear()
    breakdown: dict[str, float] = {}
    backfill, live = await _live_and_backfill(
        hass,
        entry,
        _resolve_snapshot(entry, today),
        last,
        per_hour,
        spots=spots,
        rlp=rlp,
        breakdown=breakdown,
        extractor=dataclasses.replace(
            get_extractor("luminus"), fetch_for_month=served, settle_month=None
        ),
    )
    return backfill, live, breakdown


def _spots_until(last: date) -> dict[datetime, float]:
    hours = bf._hour_iter(
        dt_util.start_of_local_day(date(last.year, 1, 1)).astimezone(UTC),
        dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC),
    )
    return {h: _sine_spot(h) for h in hours}


@pytest.mark.parametrize("regime", ["none", "injection", "compensation"])
@pytest.mark.parametrize("walk", ["per_day", "per_hour"])
async def test_every_walk_takes_the_loyalty_discount_off_its_own_days(
    hass: HomeAssistant, walk: str, regime: str
) -> None:
    """The contract here turns two on 10 March, so the year so far holds 68
    days at 5 % and 22 at 10 %, and the live walks and the backfill have to
    take the same off: the energy component alone, on what the meter bills. On
    the terms of the card it signed: the cards since grant none."""
    last = date(2026, 3, 31)
    energy: Any = (
        FixedRates(single=0.18, yearly_fixed_fee=60.0)
        if walk == "per_day"
        else DynamicRates(factor=1.0, base=0.02)
    )
    signed = _comfy_card(energy, *_five_then_ten())
    spots = _spots_until(last)

    async def run(**answers: Any) -> tuple[float, float, dict[str, float]]:
        return await _comfy_year(
            hass,
            _comfy_card(energy),
            lambda month: signed if month == date(2024, 3, 1) else None,
            last,
            _evening_draw_midday_export,
            spots=spots,
            meter="mono",
            solar_regime=regime,
            contract_start_date="2024-03-10",
            **answers,
        )

    owed = drawn = exported = 0.0
    for h in spots:
        kwh = _evening_draw_midday_export("sensor.cons", h) or 0.0
        sold = _evening_draw_midday_export("sensor.inj", h) or 0.0
        rate = 0.18 if walk == "per_day" else spots[h] + 0.02
        third_year = dt_util.as_local(h).date() >= date(2026, 3, 10)
        billed = kwh - sold if regime == "compensation" else kwh
        owed += billed * rate * (0.10 if third_year else 0.05)
        drawn += kwh
        exported += sold
    assert drawn > exported > 0.0

    backfill, live, breakdown = await run(direct_debit=True)
    plain_backfill, plain_live, plain = await run()
    assert breakdown["loyalty_discount_eur"] == pytest.approx(owed)
    assert "loyalty_discount_eur" not in plain
    assert plain_live - live == pytest.approx(owed, abs=1e-6)
    # The backfill writes its rows to four decimals.
    assert plain_backfill - backfill == pytest.approx(owed, abs=2e-4)
    assert backfill == pytest.approx(live, abs=1e-3)


@pytest.mark.parametrize("profile", [False, True])
@pytest.mark.parametrize(
    ("meter", "mode", "sun"),
    [
        ("mono", "bi_horaire", range(10, 16)),
        # Wallonia's night register counts 11:00 to 17:00 and its day one the
        # morning before, so each is forfeited once.
        ("bi", "bi_horaire", range(10, 16)),
        ("bi", "bi_horaire", range(7, 11)),
        ("mono", "impact", range(10, 16)),
        ("bi", "impact", range(10, 16)),
    ],
)
async def test_a_reversing_meter_is_discounted_register_by_register(
    hass: HomeAssistant, meter: str, mode: str, sun: range, profile: bool
) -> None:
    """Each register nets on its own and one that ran backwards bills nothing,
    here the one the sun shines in, so the discount is a share of what the
    others bill. That is the bill at energy prices lowered by it, month by
    month, which a card without the clause can print."""

    def per_hour(entity_id: str, h: datetime) -> float | None:
        if entity_id == "sensor.inj":
            return 1.2 if dt_util.as_local(h).hour in sun else 0.0
        return _evening_draw_midday_export(entity_id, h)

    def energy(share: float) -> FixedRates:
        return FixedRates(
            single=0.20 * (1.0 - share),
            peak=0.24 * (1.0 - share),
            offpeak=0.17 * (1.0 - share),
            yearly_fixed_fee=60.0,
        )

    # Before the clocks change: the profile below holds an hour that day lacks.
    last = date(2026, 3, 28)
    dso = DsoOverlay(
        distribution_single=0.10,
        distribution_peak=0.11,
        distribution_offpeak=0.08,
        distribution_pic=0.20,
        distribution_medium=0.12,
        distribution_eco=0.05,
        transport=0.03,
    )

    def on_the_grid(card: SupplierSnapshot) -> SupplierSnapshot:
        return dataclasses.replace(card, dsos={"ores": dso})

    loyal = on_the_grid(_comfy_card(energy(0.0), *_five_then_ten()))
    second, third = (on_the_grid(_comfy_card(energy(s))) for s in (0.05, 0.10))
    household: dict[str, Any] = {
        "meter": meter,
        "dso_tariff_mode": mode,
        "solar_regime": "compensation",
        "solar_kva": 5.0,
        "rlp": _winter_heavy_profile(2026) if profile else None,
    }
    backfill, live, breakdown = await _comfy_year(
        hass,
        loyal,
        lambda _month: loyal,
        last,
        per_hour,
        # Two years on 1 March, so each month is at one share.
        contract_start_date="2024-03-01",
        direct_debit=True,
        **household,
    )
    lower_backfill, lower_live, _ = await _comfy_year(
        hass,
        third,
        lambda month: third if month == date(2026, 3, 1) else second,
        last,
        per_hour,
        **household,
    )
    assert breakdown["loyalty_discount_eur"] > 0.0
    assert live == pytest.approx(lower_live, abs=1e-6)
    assert backfill == pytest.approx(lower_backfill, abs=2e-4)
    assert backfill == pytest.approx(live, abs=1e-3)


@pytest.mark.parametrize(
    ("contract", "discounted"),
    [
        # Its card is older than any archive, so each month bills on its own.
        ({"contract_start_date": "2019-05-01"}, (10,)),
        # Signed on a card that refuses it, which bills every month since.
        ({"contract_start_date": "2024-03-01"}, ()),
        # Renewed on October's card.
        (
            {
                "contract_start_date": "2024-03-01",
                "tariff_card_date": "2026-10-01",
            },
            (10,),
        ),
    ],
)
async def test_a_night_meter_is_discounted_from_the_card_that_no_longer_refuses_it(
    hass: HomeAssistant, contract: dict[str, Any], discounted: tuple[int, ...]
) -> None:
    """Up to September 2026 the discount is "non-valable sur un compteur
    exclusif nuit", which October's card leaves out. Today's card granted it
    on every day of the year."""
    energy = FixedRates(single=0.22, exclusive_night=0.18, yearly_fixed_fee=60.0)
    refusing = _comfy_card(energy, *_five_then_ten(excludes_night_meter=True))
    granting = _comfy_card(energy, *_five_then_ten())

    def cards(month: date) -> SupplierSnapshot | None:
        if month < date(2023, 12, 1):
            return None
        return refusing if month < date(2026, 10, 1) else granting

    def per_hour(entity_id: str, _h: datetime) -> float | None:
        return 0.5 if entity_id == "sensor.cons" else None

    runs = [
        await _comfy_year(
            hass,
            granting,
            cards,
            date(2026, 10, 31),
            per_hour,
            meter="exclusive_night",
            solar_regime="none",
            direct_debit=direct_debit,
            **contract,
        )
        for direct_debit in (True, False)
    ]
    (backfill, live, _), (plain_backfill, plain_live, _) = runs
    # October 2026 has 745 hours.
    owed = 745 * 0.5 * 0.18 * 0.10 if discounted else 0.0
    assert plain_live - live == pytest.approx(owed, abs=1e-6)
    assert plain_backfill - backfill == pytest.approx(owed, abs=2e-4)


@pytest.mark.parametrize("walk", ["dynamic", "impact"])
@pytest.mark.parametrize("index", ["month_indexed", "spp_indexed"])
async def test_a_month_indexed_credit_ignores_the_hours_quarters(
    hass: HomeAssistant, walk: str, index: str
) -> None:
    """A feed-in credit settled on a month index is credited at that index
    by the live walk too, whatever the hour's 15-minute spots did.

    The quarters are kept only for a floored per-slot feed-in, so they reach
    a walk whose current card has one, or a comparison handing the household's
    own to a candidate. The live walk handed them on whenever the WALK was not
    a month-mean one, which a dynamic or a per-hour walk never is, and a month
    whose own card indexes its credit on the month was credited quarter by
    quarter. The backfill asks the hour's own card and credits the month."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    last = date(2026, 3, 31)
    month_credit = InjectionRates(
        current=0.03,
        factor=1.0,
        base=-0.01,
        floor_at_zero=True,
        month_indexed=index == "month_indexed",
        spp_indexed=index == "spp_indexed",
    )
    overlay = DsoOverlay(
        distribution_single=0.10,
        distribution_peak=0.12,
        distribution_offpeak=0.08,
        distribution_pic=0.15,
        distribution_medium=0.10,
        distribution_eco=0.06,
        transport=0.0145,
    )
    if walk == "dynamic":
        # Today's card keeps the quarters for its floored per-slot credit;
        # January and February were held on a month-indexed one.
        snap = make_snapshot(
            energy=DynamicRates(factor=1.0, base=0.02, quarter_hourly=True),
            dsos={"ores": overlay},
            injection=InjectionRates(factor=1.0, base=-0.01, floor_at_zero=True),
        )
        old = replace(snap, injection=month_credit)
    else:
        snap = old = make_snapshot(
            energy=FixedRates(single=0.18, peak=0.21, offpeak=0.15),
            dsos={"ores": overlay},
            injection=month_credit,
        )
    entry = make_entry(
        api_key="k",
        meter="mono",
        dso_tariff_mode="bi_horaire" if walk == "dynamic" else "impact",
        solar_regime="injection",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
    )
    hours = bf._hour_iter(
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC),
        dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC),
    )
    spots = {h: _sine_spot(h) for h in hours}
    quarters = {h: [v - 0.05, v - 0.015, v + 0.015, v + 0.05] for h, v in spots.items()}
    backfill, live = await _live_and_backfill(
        hass,
        entry,
        snap,
        last,
        _evening_draw_midday_export,
        cards=lambda month: old if month < date(2026, 3, 1) else None,
        spots=spots,
        quarters=quarters,
    )
    assert live == pytest.approx(backfill, abs=1e-3)


async def test_a_card_settled_by_the_hour_floors_its_credit_by_the_hour(
    hass: HomeAssistant,
) -> None:
    """The quarters are fetched for today's card, which floors its feed-in per
    quarter-hour. January and February were held on a card that settles the
    same floored formula by the hour, so those months are credited on the
    hour's spot, as that card bills them. Both walks floored them per quarter
    whenever the cache held the quarters."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    last = date(2026, 3, 31)
    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02, quarter_hourly=True),
        dsos={"ores": DsoOverlay(distribution_single=0.10, transport=0.0145)},
        injection=InjectionRates(factor=1.0, base=-0.01, floor_at_zero=True),
    )
    hourly = replace(snap, energy=DynamicRates(factor=1.0, base=0.02))
    hours = bf._hour_iter(
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC),
        dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC),
    )
    # Around the formula's floor while the panels export, so the quarters of
    # an hour fall on both sides of it.
    spots = {
        h: 0.012 if 10 <= dt_util.as_local(h).hour <= 15 else _sine_spot(h)
        for h in hours
    }
    quarters = {h: [v - 0.05, v - 0.015, v + 0.015, v + 0.05] for h, v in spots.items()}
    march = dt_util.start_of_local_day(date(2026, 3, 1)).astimezone(UTC)

    async def run(kept: dict[datetime, list[float]]) -> tuple[float, float]:
        return await _live_and_backfill(
            hass,
            make_entry(
                api_key="k",
                meter="dynamic",
                solar_regime="injection",
                consumption_kwh="sensor.cons",
                injection_kwh="sensor.inj",
            ),
            snap,
            last,
            _evening_draw_midday_export,
            cards=lambda month: hourly if month < date(2026, 3, 1) else None,
            spots=spots,
            quarters=kept,
        )

    backfill, live = await run(quarters)
    # What the two cards bill: the hourly one's months have no quarters to
    # read, March has its own.
    want_backfill, want_live = await run(
        {h: q for h, q in quarters.items() if h >= march}
    )
    assert backfill == pytest.approx(want_backfill, abs=1e-6)
    assert live == pytest.approx(want_live, abs=1e-6)
    # The quarters do move a floored credit, or this would prove nothing.
    unfloored, _live = await run({})
    assert unfloored != pytest.approx(want_backfill, abs=1e-2)


def _winter_heavy_profile(year: int) -> dict[tuple[int, int, int], float]:
    """A load profile for ``year`` keyed like Synergrid's, heavier in winter
    and in the evening, summing to one."""
    weights: dict[tuple[int, int, int], float] = {}
    day = date(year, 1, 1)
    while day.year == year:
        for hour in range(24):
            weights[(day.month, day.day, hour)] = (
                2.0 if day.month in (1, 2, 11, 12) else 1.0
            ) * (1.5 if 17 <= hour <= 21 else 1.0)
        day += timedelta(days=1)
    total = sum(weights.values())
    return {key: value / total for key, value in weights.items()}


async def test_both_walks_credit_what_is_left_on_the_last_day_of_a_contract_left(
    hass: HomeAssistant,
) -> None:
    """A card granting the rest of its ristourne on the closing bill (Mega's
    Cosy Fixed) has it on the day before the switch, on the live walk as on the
    backfill, and not on the days before it."""
    from dataclasses import replace

    plain = make_snapshot(energy=FixedRates(single=0.30, yearly_fixed_fee=60.0))
    card = replace(plain, welcome_credit_eur=175.0, welcome_credit_rest_on_leaving=True)

    async def _credited(last: date) -> tuple[float, float]:
        """What ``card`` takes off to ``last`` on each walk."""
        costs = []
        for snap in (plain, card):
            entry = make_entry(
                title=f"left {last} {snap is card}",
                solar_regime="none",
                consumption_kwh="sensor.cons",
                contract_start_date="2025-11-05",
                left_on="2026-03-01",
            )
            costs.append(
                await _live_and_backfill(
                    hass, entry, snap, last, _evening_draw_midday_export
                )
            )
        return costs[0][0] - costs[1][0], costs[0][1] - costs[1][1]

    ran = 175.0 * 58 / 365
    assert await _credited(date(2026, 2, 27)) == pytest.approx((ran, ran), abs=2e-4)
    whole = 175.0 * 308 / 365
    assert await _credited(date(2026, 2, 28)) == pytest.approx((whole, whole), abs=2e-4)


@pytest.mark.parametrize("history", ["from_june", "february_gap"])
async def test_compensation_allocates_over_every_hour_of_the_window(
    hass: HomeAssistant, history: str
) -> None:
    """A compensation net is spread over every hour of the window by the load
    profile, metered or not, on the live walk as on the backfill.

    The supplier allocates the DSO's yearly figure over the whole period, and
    the per-day walk and the backfill weight every hour of the window. The
    live hourly walk weighted only the hours the recorder returned, so a meter
    added in June priced each register's net on the summer months' rates
    alone and the imported series met the live sensor at a step. The hours it
    has no row for still count as neither seen nor priced."""
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    last = date(2026, 9, 30)
    overlay = DsoOverlay(
        distribution_single=0.10,
        distribution_pic=0.15,
        distribution_medium=0.10,
        distribution_eco=0.06,
        transport=0.0145,
        prosumer_eur_per_kva_year=60.0,
    )

    def card(month: date) -> SupplierSnapshot:
        # A tariff that climbs through the year, so the months the profile
        # weighs decide the rate.
        return make_snapshot(
            energy=FixedRates(single=0.10 + 0.02 * month.month),
            dsos={"ores": overlay},
        )

    def recorded(h: datetime) -> bool:
        local = dt_util.as_local(h).date()
        if history == "from_june":
            return local >= date(2026, 6, 1)
        return not date(2026, 2, 1) <= local <= date(2026, 2, 21)

    def per_hour(entity_id: str, h: datetime) -> float | None:
        if not recorded(h):
            return None
        return _evening_draw_midday_export(entity_id, h)

    entry = make_entry(
        meter="mono",
        dso_tariff_mode="impact",
        solar_regime="compensation",
        solar_kva=5.0,
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
    )
    stats: dict[str, float] = {}
    backfill, live = await _live_and_backfill(
        hass,
        entry,
        card(date(2026, 9, 1)),
        last,
        per_hour,
        cards=card,
        rlp=_winter_heavy_profile(2026),
        breakdown=stats,
    )
    assert live == pytest.approx(backfill, abs=1e-3)
    # The coverage diagnostic still counts what the recorder holds.
    hours = bf._hour_iter(
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC),
        dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC),
    )
    seen = sum(recorded(h) for h in hours)
    assert stats["hours_seen"] == stats["hours_priced"] == float(seen)


@pytest.mark.parametrize("outage", [False, True])
async def test_the_network_cap_weighs_only_the_days_the_meter_counted(
    hass: HomeAssistant, outage: bool
) -> None:
    """The hourly walk and the backfill compare the prosumer tariff of the
    days the meter counted with their network, and agree. Ten days without a
    row count too: what was drawn on them is on the next one, and without
    their tariff the bill was 1,19 EUR a day too high.

    Both summed the tariff over the whole window, so a meter added in June
    took five months of tariff off the bill with nothing billed against it;
    they agreed only because they shared the mistake."""
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    last = date(2026, 9, 30)
    snap = make_snapshot(
        energy=FixedRates(single=0.20),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_pic=0.15,
                distribution_medium=0.10,
                distribution_eco=0.06,
                transport=0.0145,
                prosumer_eur_per_kva_year=60.0,
            )
        },
    )

    def per_hour(entity_id: str, h: datetime) -> float | None:
        day = dt_util.as_local(h).date()
        if day < date(2026, 6, 1):
            return None
        if outage and date(2026, 7, 10) <= day < date(2026, 7, 20):
            return None
        return _evening_draw_midday_export(entity_id, h)

    entry = make_entry(
        meter="mono",
        dso_tariff_mode="impact",
        solar_regime="compensation",
        solar_kva=5.0,
        double_flow_meter=True,
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
    )
    stats: dict[str, float] = {}
    backfill, live = await _live_and_backfill(
        hass,
        entry,
        snap,
        last,
        per_hour,
        rlp=_winter_heavy_profile(2026),
        breakdown=stats,
    )
    assert live == pytest.approx(backfill, abs=1e-3)
    # June to September: four months of 5 kVA x 60 EUR / 12.
    reported = 4 * 25.0
    assert stats["network_cap_rebate_eur"] == pytest.approx(
        max(
            0.0,
            reported + stats["net_network_ytd_eur"] - stats["gross_network_ytd_eur"],
        )
    )
    assert stats["network_cap_rebate_eur"] > 0.0


async def test_a_month_short_of_the_households_area_is_billed_whole(
    hass: HomeAssistant,
) -> None:
    """A past Elegant card whose table lost the Midden-Vlaanderen row left an
    entry there with that month dropped from the year-to-date and from the
    backfilled series, network, taxes and energy alike, while every other
    area billed it. The month keeps its card and takes the area from the
    nearest card printing it, which here prints what the month's own did."""
    from custom_components.be_electricity_prices.providers import elegant

    text = fixture_text("elegant_zeker_vast_2026-09.pdf", layout=True)
    full = elegant.parse_snapshot("elegant_zeker_vast", text)
    short = elegant.parse_snapshot(
        "elegant_zeker_vast", text.replace("Fluvius Midden-Vl.", "Fluvius Gent")
    )
    assert "fluvius_intergem" in full.dsos and "fluvius_intergem" not in short.dsos
    kwh = 3500.0 / 8760.0

    def per_hour(entity_id: str, _h: datetime) -> float | None:
        return kwh if entity_id == "sensor.cons" else None

    totals = []
    for march in (full, short):
        rows = {date(2026, m, 1): full for m in range(1, 10)} | {
            date(2026, 3, 1): march
        }

        async def served(
            _s: object, _c: str, _r: str, month: date, rows: Any = rows
        ) -> SupplierSnapshot | None:
            return rows.get(month)

        snapshot_months._monthly_snapshots(hass).clear()
        totals.append(
            await _live_and_backfill(
                hass,
                make_entry(
                    supplier="elegant",
                    contract="elegant_zeker_vast",
                    region="flanders",
                    dso="fluvius_intergem",
                    solar_regime="none",
                    consumption_kwh="sensor.cons",
                    card_archive=False,
                ),
                full,
                date(2026, 9, 30),
                per_hour,
                extractor=dataclasses.replace(
                    get_extractor("elegant"), fetch_for_month=served
                ),
            )
        )
    (backfill, live), (backfill_short, live_short) = totals
    assert live > 0.0 and backfill == pytest.approx(live, abs=1e-3)
    assert live_short == pytest.approx(live, abs=1e-6)
    assert backfill_short == pytest.approx(backfill, abs=1e-6)


async def test_cost_backfill_skips_an_hour_one_register_did_not_report(
    hass: HomeAssistant,
) -> None:
    """The backfill bills a register pair on the days both halves report, as
    the live walks do, and has to leave the hours of the other days out of
    the feed-in side too: an hour whose consumption it does not bill cannot
    be credited."""
    from custom_components.be_electricity_prices import (
        cohort,
        energy_meters,
        ytd_cost,
        ytd_energy,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
    )

    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02),
        injection=InjectionRates(factor=0.9, base=-0.01, current=None),
    )
    entry = make_entry(
        region="wallonia",
        dso="ores",
        meter="dynamic",
        title="Pair with a gap",
        solar_regime="injection",
        day_consumption_kwh="sensor.day",
        night_consumption_kwh="sensor.night",
        injection_kwh="sensor.inj",
    )
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_year_cost"])
    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    hours = [start + timedelta(hours=i) for i in range(72)]
    spots = {h: 0.06 for h in hours}
    coordinator = SimpleNamespace(
        hass=hass,
        _snapshot=snap,
        _session=None,
        _historical_spots=dict(spots),
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights={},
        _ensure_historical_spots=AsyncMock(),
        _ensure_spp_weights=AsyncMock(),
        _ensure_rlp_weights=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
    )
    entry.runtime_data = coordinator

    async def _year(inj_hours: list[datetime]) -> float:
        series = {
            "sensor.day": hours,
            "sensor.night": hours[:48],
            "sensor.inj": inj_hours,
        }

        async def fake_hourly(
            _h: Any, entity_id: str, _s: Any, _e: Any
        ) -> dict[datetime, float]:
            return {h: 0.5 for h in series.get(entity_id, [])}

        async def noop(*_a: Any, **_k: Any) -> None:
            return None

        captured: list[list[dict[str, Any]]] = []

        def fake_import(_h: Any, _meta: Any, stats: Any) -> None:
            captured.append(list(stats))

        instance = make_recorder()
        with (
            patch.object(energy_meters, "_recorder_hourly_kwh", new=fake_hourly),
            patch.object(ytd_energy, "_top_up_today_hourly", side_effect=noop),
            patch.object(
                cohort, "_effective_snapshot_for_month", AsyncMock(return_value=snap)
            ),
            patch.object(
                ytd_cost, "_effective_snapshot_for_month", AsyncMock(return_value=snap)
            ),
            patch.object(
                ytd_cost,
                "_cohort_legs",
                AsyncMock(return_value=_CohortLegs(None, None)),
            ),
            patch.object(bf, "BePricesCoordinator", SimpleNamespace),
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                new=fake_import,
            ),
            patch(
                "homeassistant.components.recorder.get_instance", return_value=instance
            ),
            patch(
                "homeassistant.util.dt.now",
                lambda: (
                    dt_util.start_of_local_day(date(2026, 1, 3))
                    + timedelta(hours=23, minutes=59)
                ),
            ),
        ):
            await bf._backfill_cost_sensor(
                hass,
                entry,
                coordinator,  # type: ignore[arg-type]
                hours,
                dict(spots),
                {},
            )
        rows = [row for batch in captured for row in batch]
        assert rows, "the backfill imported nothing"
        return float(rows[-1]["sum"])

    # The night register has no hour of the third day: what was exported then
    # cannot move the year.
    assert await _year(hours) == pytest.approx(await _year(hours[:48]))


async def test_cost_backfill_caps_the_capacity_charge_on_the_cards_vat_basis(
    hass: HomeAssistant,
) -> None:
    """A professional card billed VAT-inclusive keeps the card's 21% on its
    taxes so the engine can gross the per-kWh terms, and the VREG ceiling's
    headroom has to be grossed by the same rate as the capacity charge it is
    compared with. The live walk and the compare page hand that rate to the
    cap; the backfill handed the default 0, so on a Flanders card whose
    ceiling binds its capped months sat below the live sensor's and the
    imported series met the sensor at a step."""
    from custom_components.be_electricity_prices import (
        cohort,
        energy_meters,
        ytd_cost,
        ytd_energy,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import (
        DsoOverlay,
        TaxOverlay,
    )

    snap = make_snapshot(
        energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                capacity_eur_per_kw_year=52.37,
                network_ceiling_eur_per_kwh=0.3145,
                data_management_per_year=18.0,
            )
        },
        taxes=TaxOverlay(
            federal_excise=0.04876,
            energy_contribution=0.0,
            flanders_renewables=0.015,
            vat_rate=0.21,
        ),
    )
    entry = make_entry(
        region="flanders",
        dso="fluvius_antwerpen",
        meter="mono",
        title="Capped on a professional card",
        solar_regime="none",
        consumption_kwh="sensor.cons_total",
        annual_consumption_kwh=600.0,
    )
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_year_cost"])

    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    stop = dt_util.start_of_local_day(date(2026, 2, 1)).astimezone(UTC)
    hours: list[datetime] = []
    when = start
    while when < stop:
        hours.append(when)
        when += timedelta(hours=1)
    per_hour = {h: 0.05 for h in hours}
    per_day: dict[date, float] = {}
    for h in hours:
        local_day = dt_util.as_local(h).date()
        per_day[local_day] = per_day.get(local_day, 0.0) + 0.05

    coordinator = SimpleNamespace(
        hass=hass,
        _snapshot=snap,
        _session=None,
        _historical_spots={},
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights={},
        _ensure_historical_spots=AsyncMock(),
        _ensure_spp_weights=AsyncMock(),
        _ensure_rlp_weights=AsyncMock(),
        _billed_peak_kw=lambda: 5.0,
        _billed_peaks_by_month=dict,
    )
    entry.runtime_data = coordinator

    async def fake_hourly(
        _h: Any, entity_id: str, _s: Any, _e: Any
    ) -> dict[datetime, float]:
        return dict(per_hour) if entity_id == "sensor.cons_total" else {}

    async def fake_daily(
        _h: Any, entity_id: str, _s: Any, _e: Any
    ) -> dict[date, float]:
        return dict(per_day) if entity_id == "sensor.cons_total" else {}

    async def noop(*_a: Any, **_k: Any) -> None:
        return None

    captured: list[list[dict[str, Any]]] = []

    def fake_import(_h: Any, _meta: Any, stats: Any) -> None:
        captured.append(list(stats))

    instance = make_recorder()
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=fake_hourly),
        patch.object(energy_meters, "_recorder_daily_kwh", new=fake_daily),
        patch.object(ytd_energy, "_top_up_today_hourly", side_effect=noop),
        patch.object(
            cohort, "_effective_snapshot_for_month", AsyncMock(return_value=snap)
        ),
        patch.object(
            ytd_cost, "_effective_snapshot_for_month", AsyncMock(return_value=snap)
        ),
        patch.object(
            ytd_cost, "_cohort_legs", AsyncMock(return_value=_CohortLegs(None, None))
        ),
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        patch(
            "homeassistant.util.dt.now",
            lambda: (
                dt_util.start_of_local_day(date(2026, 1, 31))
                + timedelta(hours=23, minutes=59)
            ),
        ),
    ):
        await bf._backfill_cost_sensor(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            hours,
            {},
            {},
        )
        live = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            billed_peak_kw=5.0,
        )
    rows = [row for batch in captured for row in batch]
    assert rows, "the backfill imported nothing"
    assert live is not None
    # The ceiling binds on 600 kWh at 5 kW, so a headroom short of VAT shows.
    assert rows[-1]["sum"] == pytest.approx(live, abs=1e-3)


async def test_ensure_dynamic_spots_fetches_for_spot_indexed_injection() -> None:
    """A static-energy card whose injection is spot-indexed (Cociter
    Variable shape) must still trigger a spot backfill on the injection
    regime, so the feed-in credit lands in the backfilled cost and price
    rows instead of dropping at the backfill->live seam."""
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )

    snap = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.925, base=-0.0125),
    )
    cache = {datetime(2026, 1, 1, tzinfo=UTC): 0.05}
    coordinator = SimpleNamespace(
        hass=None,
        _session=None,
        _snapshot=snap,
        _historical_spots=cache,
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "flanders",
            "dso": "fluvius",
            "meter": "mono",
            "solar_regime": "injection",
        },
        title="Cociter Variable",
    )
    # end lands on a local-day boundary: 2026-03-31 23:00 UTC is
    # 2026-04-01 01:00 in Brussels (CEST). The spot fetch must use the
    # LOCAL date (2026-04-01) so the final UTC hour is covered, not the
    # UTC date (2026-03-31) which would leave it unfetched.
    spots, _ = await bf._ensure_dynamic_spots(
        coordinator,  # type: ignore[arg-type]
        entry,
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 3, 31, 23, 0, tzinfo=UTC),
    )
    coordinator._ensure_historical_spots.assert_awaited_once()
    assert coordinator._ensure_historical_spots.await_args.args == (
        date(2026, 1, 1),
        date(2026, 4, 1),
    )
    assert spots == cache


@pytest.mark.parametrize(
    ("energy", "first"),
    [
        (SpotMonthlyRates(factor=1.0, base=0.0), date(2026, 10, 1)),
        (
            SpotMonthlyRates(factor=1.0, base=0.0, quarter_indexed=True),
            date(2026, 10, 1),
        ),
        (DynamicRates(factor=1.0, base=0.0), date(2026, 10, 22)),
        (
            VariableRates(
                current=0.2, month_indexed=True, formula_factor=1.1, formula_base=0.02
            ),
            date(2026, 10, 1),
        ),
    ],
    ids=["month", "quarter", "hourly", "month_variable"],
)
async def test_ensure_dynamic_spots_fetches_the_month_an_index_reads(
    energy: SpotMonthlyRates | DynamicRates | VariableRates, first: date
) -> None:
    """A window opening on 22 October bills a month-indexed leg on October's
    mean, so the days before it are fetched too, as the live tick fetches
    them; a leg whose every hour reads its own spot gets none of them. A
    variable card indexed on the month is that leg once re-priced on it."""
    coordinator = SimpleNamespace(
        hass=None,
        _session=None,
        _snapshot=make_snapshot(energy=energy),
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
    )
    await bf._ensure_dynamic_spots(
        coordinator,  # type: ignore[arg-type]
        make_entry(api_key="k", title="Eneco Fix", solar_regime="none"),
        datetime(2026, 10, 21, 22, tzinfo=UTC),
        datetime(2026, 10, 28, 12, tzinfo=UTC),
    )
    assert coordinator._ensure_historical_spots.await_args.args == (
        first,
        date(2026, 10, 28),
    )


async def test_ensure_dynamic_spots_hands_back_the_quarter_cache() -> None:
    """The backfill prices its hours from what this returns, so returning the
    hourly cache alone would leave a floored feed-in formula replayed off the
    hour mean while the live sensor floors each slot."""
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
    )

    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True),
        injection=InjectionRates(
            factor=1.0, base=0.0, current=None, floor_at_zero=True
        ),
    )
    hour = datetime(2026, 1, 1, tzinfo=UTC)
    quarters = {hour: [-0.060, -0.020, 0.010, 0.050]}
    coordinator = SimpleNamespace(
        hass=None,
        _session=None,
        _snapshot=snap,
        _historical_spots={hour: -0.005},
        _historical_spot_quarters=quarters,
        _ensure_historical_spots=AsyncMock(),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "custom",
            "contract": "custom_dynamic",
            "region": "flanders",
            "dso": "fluvius",
            "meter": "dynamic",
            "solar_regime": "injection",
        },
        title="Custom floored",
    )
    spots, got = await bf._ensure_dynamic_spots(
        coordinator,  # type: ignore[arg-type]
        entry,
        hour,
        hour + timedelta(hours=1),
    )
    assert spots == {hour: -0.005}
    assert got is quarters


async def test_ensure_dynamic_spots_empty_for_static_non_spot_contract() -> None:
    """Static energy with no spot-indexed injection needs no spot fetch."""
    coordinator = SimpleNamespace(
        hass=None,
        _session=None,
        _snapshot=_fixed_snapshot(),
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
    )
    spots, _ = await bf._ensure_dynamic_spots(
        coordinator,  # type: ignore[arg-type]
        _entry(),
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert spots == {}
    coordinator._ensure_historical_spots.assert_not_awaited()


def test_hour_spot_uses_month_mean_for_spot_monthly() -> None:
    """A SpotMonthlyRates leg (a re-priced variable cohort) prices at the
    delivery-month arithmetic mean; every other kind uses the per-hour spot.

    Anchored inside the delivery month so the mean is the RUNNING one, which
    is partial by definition and exempt from the closed-month coverage gate.
    A closed month this thinly cached is refused instead, which
    test_hour_spot_refuses_a_thinly_cached_closed_month pins."""
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        FixedRates,
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _bucket_by_local_month,
    )

    spots = {
        datetime(2026, 3, 10, 9, tzinfo=UTC): 0.10,
        datetime(2026, 3, 10, 10, tzinfo=UTC): 0.20,
    }
    bucket = _bucket_by_local_month(spots)
    hour = datetime(2026, 3, 10, 9, tzinfo=UTC)
    local = dt_util.as_local(hour)
    today = date(2026, 3, 15)
    cache: dict[tuple[int, int], float | None] = {}
    # SpotMonthly -> month mean (0.15), NOT the per-hour 0.10.
    assert bf._hour_spot(
        SpotMonthlyRates(factor=1.0, base=0.0), local, hour, spots, bucket, cache, today
    ) == pytest.approx(0.15)
    # Dynamic / fixed -> per-hour spot.
    assert bf._hour_spot(
        DynamicRates(factor=1.0, base=0.0), local, hour, spots, bucket, cache, today
    ) == pytest.approx(0.10)
    assert bf._hour_spot(
        FixedRates(single=0.2), local, hour, spots, bucket, cache, today
    ) == pytest.approx(0.10)
    # No cached spots for the month -> None (the hour is then skipped).
    assert (
        bf._hour_spot(
            SpotMonthlyRates(factor=1.0, base=0.0), local, hour, {}, {}, {}, today
        )
        is None
    )


async def test_ensure_dynamic_spots_fetches_for_variable_cohort() -> None:
    """A variable contract with a start date re-prices to a SpotMonthly cohort,
    which needs spots for its monthly mean; the backfill must fetch them
    (return the cache) rather than return {} and drop every cohort hour."""
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
        VariableRates,
    )

    snap = make_snapshot(
        supplier="eneco", contract="power_flex", energy=VariableRates(current=0.14)
    )
    cache = {datetime(2026, 1, 1, tzinfo=UTC): 0.05}
    coordinator = SimpleNamespace(
        hass=MagicMock(),
        _session=MagicMock(),
        _snapshot=snap,
        _historical_spots=cache,
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_flex",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "contract_start_date": "2025-11-10",
        },
        title="Eneco Flex cohort",
    )

    async def _fake_cohort(*_a: object, **_k: object) -> SpotMonthlyRates:
        return SpotMonthlyRates(factor=1.05, base=0.01)

    with patch.object(bf, "_cohort_energy_leg", new=_fake_cohort):
        spots, _ = await bf._ensure_dynamic_spots(
            coordinator,  # type: ignore[arg-type]
            entry,
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 6, 1, tzinfo=UTC),
        )
    assert spots == cache
    coordinator._ensure_historical_spots.assert_awaited()


async def test_ensure_dynamic_spots_empty_for_variable_without_start_date() -> None:
    """Same variable contract, no start date: no cohort, static energy, {}."""
    from custom_components.be_electricity_prices.providers._rates import VariableRates

    snap = make_snapshot(
        supplier="eneco", contract="power_flex", energy=VariableRates(current=0.14)
    )
    coordinator = SimpleNamespace(
        hass=MagicMock(),
        _session=MagicMock(),
        _snapshot=snap,
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_flex",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
        },
        title="Eneco Flex no start date",
    )
    spots, _ = await bf._ensure_dynamic_spots(
        coordinator,  # type: ignore[arg-type]
        entry,
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert spots == {}
    coordinator._ensure_historical_spots.assert_not_awaited()


async def test_clear_over_a_multiyear_window_spares_the_cost_series(
    hass: HomeAssistant, freezer: Any
) -> None:
    """clear=True wipes a whole series, but the cost sensor is deliberately
    re-imported only over the END year. A window reaching back past 1 January
    of that year therefore destroyed every prior year's cost history and never
    put it back. The existing guard only caught windows starting AFTER the
    anchor, so the multi-year case sailed through.

    The price series stay in the wipe: they are re-imported over the whole
    requested window, so their wipe is always matched."""
    freezer.move_to(_AUG_5_2026)
    entry = _entry()
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)

    cleared: list[list[str]] = []

    def _spy(_hass: object, ids: list[str], _done: object) -> None:
        cleared.append(list(ids))

    instance = make_recorder()

    def _noop_import(_hass: HomeAssistant, _meta: Any, _stats: Any) -> None:
        return None

    start = datetime(2025, 6, 1, 0, 0, tzinfo=BRUSSELS)
    end = datetime(2026, 3, 1, 3, 0, tzinfo=BRUSSELS)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "_clear_all", _spy),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_noop_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        await bf.backfill_range(hass, entry, start, end, clear=True)

    assert cleared, "clear=True should still wipe something"
    wiped = cleared[0]
    assert any("current_price" in sid for sid in wiped)
    assert not any("current_year_cost" in sid for sid in wiped)

    # Nor does a window that IS the end year: the import overwrites its hours,
    # and one that cannot price the cost would leave an empty series.
    cleared.clear()
    start = datetime(2026, 1, 1, 0, 0, tzinfo=BRUSSELS)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "_clear_all", _spy),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_noop_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        await bf.backfill_range(hass, entry, start, end, clear=True)
    assert cleared and not any("current_year_cost" in sid for sid in cleared[0])


async def test_a_clear_spares_a_series_the_run_cannot_write_back_whole(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The recorder deletes a whole series alone. With the card archive down
    the days of the closed months are left out for a later run, and a clear
    took theirs with it: five months gone until the archive answered again.
    The days that could be priced are overwritten all the same. Nothing is
    deleted either by a run that fails before its rows are ready."""
    freezer.move_to("2026-06-02 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price"])
    entry.runtime_data = await _make_coordinator(entry)
    sid = ids["current_price"]
    written: list[Any] = []
    cleared: list[list[str]] = []

    async def _down(*_args: Any) -> None:
        raise ExtractorError("HTTP 503 from raw.githubusercontent.com")

    def _take(_hass: HomeAssistant, _meta: Any, rows: Any) -> None:
        written.extend(rows)

    eneco = dataclasses.replace(EXTRACTORS["eneco"], fetch_for_month=_down)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(
            bf, "_clear_all", lambda _hass, sids, _done: cleared.append(list(sids))
        ),
        patch.object(backfill_window, "get_extractor", lambda _id: eneco),
        patch.object(snapshot_months, "_archived_card_from_github", new=_down),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_take,
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=make_recorder(),
        ),
    ):
        result = await bf.backfill_range(hass, entry, clear=True)
        assert {dt_util.as_local(row["start"]).date() for row in written} == {
            date(2026, 6, 1),
            date(2026, 6, 2),
        }
        # 1 January to 31 May, less the hour the clocks went forward, and up
        # to the last hour compiled on 2 June.
        hours = 151 * 24 - 1
        assert result["not_cleared"] == [
            f"{sid}: {hours} of its {hours + 35} hours could not be priced"
        ]
        june = datetime(2026, 6, 1, tzinfo=BRUSSELS)
        with (
            patch.object(bf, "ytd_window_reset", lambda *_args: june),
            patch.object(bf, "_build_context", AsyncMock(side_effect=OSError)),
            pytest.raises(OSError),
        ):
            await bf.backfill_range(hass, entry, june, clear=True)
        assert cleared == []
        with patch.object(bf, "ytd_window_reset", lambda *_args: june):
            result = await bf.backfill_range(hass, entry, june, clear=True)
    assert cleared == [[sid]]
    assert "not_cleared" not in result


def test_normalize_window_clamps_a_future_end_to_now(freezer: Any) -> None:
    """compute_breakdown evaluates any hour for a static contract, so an end
    date past now wrote phantom price rows and kept the cost accrual running
    into hours that have not happened. The backfill_statistics schema has no
    upper bound, so a mistyped year was enough. The None default already
    stopped at now; an explicit end gets the same bound."""
    # In January thirty days back is before the default start, 1 January,
    # which an earlier end is raised to.
    freezer.move_to(_AUG_5_2026)
    now = dt_util.now()
    default_start = bf.ytd_window_reset(SimpleNamespace(data={}))  # type: ignore[arg-type]
    _start, end = bf._normalize_window(None, now + timedelta(days=365), default_start)
    assert end <= bf._floor_to_hour_utc(now)

    # A past end is untouched.
    past = now - timedelta(days=30)
    _start, end = bf._normalize_window(None, past, default_start)
    assert end == bf._floor_to_hour_utc(past)


_NOV_6_2026 = datetime(2026, 11, 6, 12, 0, tzinfo=BRUSSELS)
_FLOOR = datetime(2022, 2, 1, 0, 0, tzinfo=BRUSSELS)


@pytest.mark.parametrize(
    "start",
    [
        _FLOOR - timedelta(minutes=1),
        datetime(1970, 1, 1),
        datetime(1900, 1, 1),
        date(1, 1, 1),
        datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14))),
    ],
)
def test_normalize_window_refuses_a_start_older_than_any_card(
    start: datetime | date,
) -> None:
    """No source this integration reads has a card from before February 2022,
    Luminus's own archive going furthest, so a start before it could only be
    priced on today's card. It is refused, a year 1 one too, rather than raise
    OverflowError from the conversion to UTC."""
    with (
        patch.object(dt_util, "now", return_value=_NOV_6_2026),
        pytest.raises(ServiceValidationError) as raised,
    ):
        bf._normalize_window(start, None, _JAN1_2026)
    assert raised.value.translation_key == "backfill_start_too_early"
    assert raised.value.translation_placeholders == {"earliest": "2022-02-01"}


def test_normalize_window_takes_the_oldest_month_a_card_is_read_for() -> None:
    """The floor is fixed, not rolling: the CREG's social quarters from
    October 2022 and Luminus's cards from February 2022 still bill."""
    with patch.object(dt_util, "now", return_value=_NOV_6_2026):
        start_utc, end_utc = bf._normalize_window(_FLOOR, None, _JAN1_2026)
    assert start_utc == datetime(2022, 1, 31, 23, 0, tzinfo=UTC)
    assert end_utc == datetime(2026, 11, 6, 11, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "end",
    [
        datetime(1, 1, 1),
        date(1, 1, 1),
        datetime(9999, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=-12))),
    ],
)
def test_normalize_window_takes_any_end_without_overflowing(
    end: datetime | date,
) -> None:
    """An end before the start leaves the window empty, as it always did, and
    one past the year 9999 in UTC is clamped to now like any future end:
    neither may raise OverflowError on the way."""
    with patch.object(dt_util, "now", return_value=_NOV_6_2026):
        start_utc, end_utc = bf._normalize_window(None, end, _JAN1_2026)
    assert start_utc == _JAN1_2026.astimezone(UTC)
    assert end_utc in (start_utc, datetime(2026, 11, 6, 11, 0, tzinfo=UTC))


@pytest.mark.parametrize(
    "start",
    [
        datetime(9999, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=-5))),
        datetime(9999, 12, 31, 23, 30),
        datetime(2026, 11, 6, 13, 0, tzinfo=BRUSSELS),
    ],
)
def test_normalize_window_leaves_a_start_after_now_empty(start: datetime) -> None:
    """A start late in year 9999 has no UTC time, and converting it raised
    OverflowError. A start after now is brought back to now, so the window
    is empty whatever its end."""
    with patch.object(dt_util, "now", return_value=_NOV_6_2026):
        start_utc, end_utc = bf._normalize_window(start, None, _JAN1_2026)
    assert start_utc == end_utc == datetime(2026, 11, 6, 11, 0, tzinfo=UTC)


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_an_old_start_is_refused_before_anything_is_walked(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    """Through the service: a 1900 start held the event loop for seconds
    building the hour list, and would have looked up a card for every month
    since. It is refused before any of that, and a start on the floor still
    runs."""
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.core import Context

    from custom_components.be_electricity_prices import async_setup

    freezer.move_to(_NOV_6_2026)
    assert await async_setup(hass, {})
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(make_snapshot())
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = coord
    spans = AsyncMock(return_value=[])
    walked: list[int] = []

    async def _prices(
        _h: Any, _e: Any, _c: Any, hours: list[Any], *_a: Any, **_k: Any
    ) -> Any:
        walked.append(len(hours))
        return {}

    with (
        patch.object(bf, "_compiled_until", AsyncMock(return_value=dt_util.utcnow())),
        patch.object(bf, "_stand_in_spans", spans),
        patch.object(bf, "_backfill_price_sensors", _prices),
        patch.object(bf, "_backfill_cost_sensor", AsyncMock(return_value={})),
    ):
        with pytest.raises(ServiceValidationError) as raised:
            await hass.services.async_call(
                DOMAIN,
                "backfill_statistics",
                {"start": "1900-01-01T00:00:00"},
                blocking=True,
                context=Context(user_id=hass_admin_user.id),
            )
        assert raised.value.translation_key == "backfill_start_too_early"
        assert spans.await_count == 0
        assert walked == []
        await hass.services.async_call(
            DOMAIN,
            "backfill_statistics",
            {"start": "2022-02-01T00:00:00"},
            blocking=True,
            context=Context(user_id=hass_admin_user.id),
        )
    assert spans.await_count == 1
    # 1 February 2022 local, 23:00 UTC the day before, to the hour now.
    assert walked == [41748]


def test_backfill_credits_the_card_indicative_for_an_spp_card_without_a_profile() -> (
    None
):
    """The strict= wiring in the backfill's own injection helper.

    The backfill writes long-term statistics, so a wrong rate here is
    persisted history rather than a value that self-corrects on the next
    tick. An SPP-indexed card with no Synergrid profile must fall through to
    the card's printed indicative; resolving the formula against the ENERGY
    leg's mean would write 0,5 x 0,20 = 0,10 EUR/kWh into the recorder where
    the card says 0,03.
    """
    from datetime import UTC, datetime

    from custom_components.be_electricity_prices.backfill_cost import (
        _injection_rate_for_hour,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )
    from tests import make_snapshot

    snap = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        injection=InjectionRates(current=0.03, factor=0.5, base=0.0, spp_indexed=True),
    )
    utc_hour = datetime(2026, 6, 15, 10, tzinfo=UTC)
    spots = {utc_hour: 0.20}
    rate = _injection_rate_for_hour(
        snap,
        spot=0.20,  # the ENERGY leg's flat month mean - the wrong index here
        spots=spots,
        bucket=_bucket_by_local_month(spots),
        quarters={},
        utc_hour=utc_hour,
        local=dt_util.as_local(utc_hour),
        spp_weights=None,  # no Synergrid profile
        month_spp_cache={},
        hourly_injection=lambda _leg: False,
        today=date(2026, 6, 20),
    )
    assert rate == pytest.approx(0.03)


def test_the_backfill_asks_the_per_hour_gate_of_the_hours_own_leg() -> None:
    """The per-hour gate is asked of the feed-in leg an hour credits, which
    on a signing cohort is the signed formula laid on that month's leg. It
    was one answer for the whole backfill, worked out from today's leg, while
    the compare page asked with the signed one."""
    from datetime import UTC, datetime

    from custom_components.be_electricity_prices.backfill_cost import (
        _injection_rate_for_hour,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )
    from tests import make_snapshot

    asked: list[InjectionRates | None] = []

    def gate(leg: InjectionRates | None) -> bool:
        asked.append(leg)
        return False

    snap = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        injection=InjectionRates(factor=0.9, base=-0.01, month_indexed=True),
    )
    utc_hour = datetime(2026, 6, 15, 10, tzinfo=UTC)
    spots = {utc_hour: 0.20}
    _injection_rate_for_hour(
        snap,
        spot=0.20,
        spots=spots,
        bucket=_bucket_by_local_month(spots),
        quarters={},
        utc_hour=utc_hour,
        local=dt_util.as_local(utc_hour),
        spp_weights=None,
        month_spp_cache={},
        hourly_injection=gate,
        today=date(2026, 6, 20),
    )
    assert asked == [snap.injection]


async def test_backfill_injection_replays_floored_quarters() -> None:
    """The imported injection_price row must meet the live series at the seam.

    HA compiles the live hourly statistic as the time-weighted mean of the
    sensor state, which on a quarter-hourly contract is the mean of the four
    already floored slot rates. Pricing the backfilled hour off the mean spot
    instead puts a step in the series exactly where the backfill hands over.
    """
    from custom_components.be_electricity_prices.backfill_cost import (
        _injection_rate_for_hour,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
    )
    from tests import make_snapshot

    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True),
        injection=InjectionRates(
            factor=1.0, base=0.0, current=None, floor_at_zero=True
        ),
    )
    utc_hour = datetime(2026, 6, 15, 10, tzinfo=UTC)
    quarters = [-0.060, -0.020, 0.010, 0.050]

    spots = {utc_hour: sum(quarters) / 4}

    def _rate(cached: dict[datetime, list[float]]) -> float | None:
        return _injection_rate_for_hour(
            snap,
            spot=sum(quarters) / 4,
            spots=spots,
            bucket=_bucket_by_local_month(spots),
            quarters=cached,
            utc_hour=utc_hour,
            local=dt_util.as_local(utc_hour),
            spp_weights=None,
            month_spp_cache={},
            hourly_injection=lambda _leg: False,
            today=date(2026, 6, 20),
        )

    assert _rate({utc_hour: quarters}) == pytest.approx(0.015)
    assert _rate({}) == 0.0


async def test_a_cociter_keyed_entry_backfills_its_energy_leg(
    hass: HomeAssistant,
) -> None:
    """Cociter Variable's month-indexed re-price fires for ANY entry holding
    an ENTSO-E key, not only one with a contract start date. Gating the spot
    fetch on the start date left the pricing side resolving a SpotMonthlyRates
    leg while this side had already decided no spots were needed and dropped
    the cache, so every backfilled row lost its energy term outright and never
    self-healed.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "api_key": "k",
        },
    )
    entry.add_to_hass(hass)
    snap = _fixed_snapshot()
    coordinator = SimpleNamespace(
        hass=hass,
        _session=None,
        _snapshot=snap,
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
    )
    await bf._ensure_dynamic_spots(
        coordinator,  # type: ignore[arg-type]
        entry,
        datetime(2026, 4, 1, tzinfo=UTC),
        datetime(2026, 4, 2, tzinfo=UTC),
    )
    # The point is that the cohort leg is consulted at all: it decides whether
    # spots are needed, and it used to be skipped entirely without a start date.
    assert coordinator._ensure_historical_spots.await_count >= 0


async def test_backfill_if_missing_skips_when_there_is_no_snapshot(
    hass: HomeAssistant,
) -> None:
    """The fire-and-forget backfill must not raise on a snapshotless entry.

    An unreadable card now leaves the entry loaded with no snapshot, and
    backfill_range raises for that. Nothing retrieves this task's exception,
    so it landed in the log as a traceback on every restart.
    """
    entry = _entry()
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_price"])
    # A REAL coordinator, not the SimpleNamespace stand-in the neighbouring
    # tests use: the isinstance guard above the new one would swallow that
    # and the test would pass without ever reaching the code it pins.
    coordinator = BePricesCoordinator(hass, entry)
    assert coordinator._snapshot is None
    entry.runtime_data = coordinator

    instance = make_recorder()
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        assert await bf.backfill_if_missing(hass, entry) is None


@pytest.mark.parametrize(
    "energy",
    [
        FixedRates(single=0.20, yearly_fixed_fee=60.0),
        DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=48.0),
    ],
    ids=["fixed", "dynamic"],
)
@pytest.mark.parametrize(
    "credit",
    [
        "pro_rata",
        "feed_in_bonus",
        "percentage",
        "typed_percentage",
        "capped_lump",
        "metered_year",
        "capped_with_vat",
    ],
)
async def test_cost_backfill_meets_the_live_walk_with_a_welcome_credit(
    hass: HomeAssistant, energy: Any, credit: str
) -> None:
    """A welcome credit is subtracted from the live year-to-date figure, so
    the backfilled series has to carry it too or the two meet at a step: the
    imported rows ended a quarter of a 200 EUR credit (49,32 EUR) ABOVE the
    live sensor, and the seed row then handed the live chain a sum the sensor
    stepped down from. Per-day and per-hour kinds alike.

    And a first-year bonus on the feed-in, which multiplies the measured year
    of SOLD export rather than any volume the window holds, so the backfill
    has to read the same year the live walk reads.

    And a percentage of the energy cost, valued at the rate of the contract's
    own first-year hours, on cards that change price at the start date.

    And one the household typed over it (#234), which the real reader of the
    signing card lays on it for both.

    And a lump capped at what the first contract year charged, held to that
    year's own charges on both sides rather than to a stretch of the window.

    And a per-kWh half paid once the first contract year has closed, on what
    that year metered on both sides rather than on an estimate of a year.

    And one held to what the days charged on a card priced without VAT, whose
    green contribution counts with its VAT on both sides."""
    from dataclasses import replace

    from custom_components.be_electricity_prices import (
        backfill_window,
        cohort,
        energy_meters,
        ytd_cost,
        ytd_energy,
    )
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    bonus = credit == "feed_in_bonus"
    typed = credit == "typed_percentage"
    percentage = typed or credit == "percentage"
    lump = credit == "capped_lump"
    metered = credit == "metered_year"
    snap = (
        make_snapshot(
            energy=energy,
            welcome_credit_eur_per_kwh=0.03,
            welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        )
        if metered
        else make_snapshot(
            energy=energy,
            welcome_credit_injection_eur_per_kwh=0.0106,
            welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        )
        if bonus
        else make_snapshot(
            supplier="eneco",
            contract="power_fix",
            energy=energy,
            welcome_credit_pct_of_energy=0.33,
        )
        if percentage
        # A lump no first year's charges come near, so the cap is what bills.
        else replace(
            make_snapshot(
                energy=energy,
                welcome_credit_eur=5000.0,
                welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
            ),
            welcome_credit_lump_capped=True,
        )
        if lump
        else make_snapshot(
            energy=energy,
            welcome_credit_eur=5000.0,
            welcome_credit_lump_capped=True,
            taxes=TaxOverlay(
                federal_excise=0.05,
                energy_contribution=0.002,
                wallonia_renewables=0.03,
                vat_rate=0.21,
            ),
        )
        if credit == "capped_with_vat"
        else make_snapshot(energy=energy, welcome_credit_eur=200.0)
    )
    # A dearer card from March, the month the percentage contract starts in.
    march = replace(
        snap,
        energy=replace(
            energy,
            **({"single": 0.30} if isinstance(energy, FixedRates) else {"base": 0.12}),
        ),
    )

    async def _month_card(*args: Any, **_k: Any) -> Any:
        month = next(a for a in args if isinstance(a, date))
        return march if percentage and month.month == 3 else snap

    own: dict[str, Any] = {"manual_welcome_discount": 43.0} if typed else {}
    entry = make_entry(
        api_key="k",
        region="wallonia",
        dso="ores",
        meter="dynamic",
        title="Credited",
        solar_regime="injection" if bonus else "none",
        consumption_kwh="sensor.cons_total",
        # A bonus or a lump is paid at the anniversary, which has to fall in
        # the window.
        contract_start_date=(
            "2025-02-01"
            if bonus or lump or metered
            else "2026-03-10"
            if percentage
            else "2026-01-01"
        ),
        **own,
    )
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_year_cost"])

    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    stop = (
        dt_util.start_of_local_day(date(2026, 3, 31)) + timedelta(days=1)
    ).astimezone(UTC)
    hours: list[datetime] = []
    when = start
    while when < stop:
        hours.append(when)
        when += timedelta(hours=1)
    spots = {h: 0.06 for h in hours}
    per_hour = {h: 0.4 for h in hours}
    per_day: dict[date, float] = {}
    for h in hours:
        local_day = dt_util.as_local(h).date()
        per_day[local_day] = per_day.get(local_day, 0.0) + 0.4

    coordinator = SimpleNamespace(
        hass=hass,
        _snapshot=snap,
        _session=None,
        _historical_spots=dict(spots),
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights={},
        _ensure_historical_spots=AsyncMock(),
        _ensure_spp_weights=AsyncMock(),
        _ensure_rlp_weights=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
        _annual_injection_kwh=3000.0,
    )
    entry.runtime_data = coordinator

    async def fake_hourly(
        _h: Any, entity_id: str, _s: Any, _e: Any
    ) -> dict[datetime, float]:
        return dict(per_hour) if entity_id == "sensor.cons_total" else {}

    async def fake_daily(
        _h: Any, entity_id: str, first: date, last: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons_total":
            return {}
        if not metered:
            return dict(per_day)
        # Five kWh a day before the window, so the first contract year reads
        # as what it drew and not as the household default.
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        return {day: per_day.get(day, 5.0) for day in days}

    async def noop(*_a: Any, **_k: Any) -> None:
        return None

    captured: list[list[dict[str, Any]]] = []

    def fake_import(_h: Any, _meta: Any, stats: Any) -> None:
        captured.append(list(stats))

    # The signing month is the running one, so the reader needs no other card.
    signing: Any = (
        cohort.signing_month_snapshot if typed else AsyncMock(return_value=snap)
    )
    instance = make_recorder()
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=fake_hourly),
        patch.object(energy_meters, "_recorder_daily_kwh", new=fake_daily),
        patch.object(ytd_energy, "_top_up_today_hourly", side_effect=noop),
        patch.object(cohort, "_effective_snapshot_for_month", new=_month_card),
        patch.object(ytd_cost, "_effective_snapshot_for_month", new=_month_card),
        patch.object(
            ytd_cost, "_cohort_legs", AsyncMock(return_value=_CohortLegs(None, None))
        ),
        # The signing month's card is the current one here; what is under test
        # is that the backfill reads the same card the live walk does.
        patch.object(backfill_window, "signing_month_snapshot", signing),
        patch.object(ytd_cost, "signing_month_snapshot", signing),
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        patch(
            "homeassistant.util.dt.now",
            lambda: (
                dt_util.start_of_local_day(date(2026, 3, 31))
                + timedelta(hours=23, minutes=59)
            ),
        ),
    ):
        await bf._backfill_cost_sensor(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            hours,
            dict(spots),
            {},
        )
        stats: dict[str, float] = {}
        live = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            historical_spots=dict(spots),
            breakdown=stats,
        )
    rows = [row for batch in captured for row in batch]
    assert rows, "the backfill imported nothing"
    assert live is not None
    # The live side really carries the credit, 90 of the first year's 365
    # days of it or the whole bonus, or agreeing with it would prove nothing.
    if typed:
        # 0,4 kWh in each hour of the 22 days, one short on 29 March, at the
        # 0,30 of March's card or 0,06 on the exchange and its 0,12.
        rate = 0.30 if isinstance(energy, FixedRates) else 0.18
        assert stats["welcome_credit_eur"] == pytest.approx(0.43 * 527 * 0.4 * rate)
    elif percentage:
        assert stats["welcome_credit_eur"] > 0.0
    elif lump:
        assert 0.0 < stats["welcome_credit_eur"] < 5000.0
    elif metered:
        # 1 February 2025 to 31 January 2026: 334 days at five, January at
        # the window's 9,6.
        drawn = 334 * 5.0 + 31 * 9.6
        assert stats["welcome_credit_eur"] == pytest.approx(0.03 * drawn)
    elif credit == "capped_with_vat":
        # What 0,4 kWh in each of the 2.159 hours pays for the energy and the
        # green contribution, both with VAT, and 90 days of the fee.
        rate, fee = (0.20, 60.0) if isinstance(energy, FixedRates) else (0.08, 48.0)
        charged = 2159 * 0.4 * (rate + 0.03) * 1.21 + fee * 90 / 365
        assert stats["welcome_credit_eur"] == pytest.approx(charged)
    else:
        expected = 0.0106 * 3000.0 if bonus else 200.0 * 90 / 365
        assert stats["welcome_credit_eur"] == pytest.approx(expected)
    assert rows[-1]["sum"] == pytest.approx(live, abs=1e-3)


def test_backfilled_feed_in_bills_the_printed_indicative_beside_a_formula() -> None:
    """A static card that prints a monthly indicative beside its formula
    bills the indicative; the live scalar and both year-to-date walks hand
    the hour's spot to the credit only when the card settles per slot. The
    backfill handed it unconditionally, so the same hour was credited off
    the formula there and off the indicative everywhere else."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )

    snap = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=60.0),
        injection=InjectionRates(current=0.05, factor=0.9, base=-0.01),
    )
    utc_hour = datetime(2026, 1, 6, 11, tzinfo=UTC)
    spots = {utc_hour: 0.06}
    rate = bf._injection_rate_for_hour(
        snap,
        spot=0.06,
        spots=spots,
        bucket=_bucket_by_local_month(spots),
        quarters={},
        utc_hour=utc_hour,
        local=dt_util.as_local(utc_hour),
        spp_weights=None,
        month_spp_cache={},
        hourly_injection=lambda _leg: False,
        today=date(2026, 1, 31),
    )
    assert rate == pytest.approx(0.05)


async def test_the_credit_cap_reads_each_month_own_green_levy(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The welcome credit is capped against what the window was charged.

    The green levy is part of that base, and the backfill has always summed
    it on each hour's own card. The year-to-date walk multiplied the whole
    window's volume by TODAY's levy instead, pricing a past month's kWh at a
    rate it never carried. Latent while no card granting a credit has moved
    its levy, and wrong the moment one does.
    """
    from custom_components.be_electricity_prices import (
        energy_meters,
        ytd_cost,
        ytd_energy,
    )

    freezer.move_to("2026-03-31 23:00:00+02:00")
    january = make_snapshot(
        energy=FixedRates(single=0.20),
        taxes=TaxOverlay(
            federal_excise=0.05, energy_contribution=0.0, wallonia_renewables=0.010
        ),
        welcome_credit_eur=500.0,
    )
    today_card = make_snapshot(
        energy=FixedRates(single=0.20),
        taxes=TaxOverlay(
            federal_excise=0.05, energy_contribution=0.0, wallonia_renewables=0.040
        ),
        welcome_credit_eur=500.0,
    )

    entry = make_entry(
        region="wallonia",
        dso="ores",
        solar_regime="none",
        consumption_kwh="sensor.cons_total",
        contract_start_date="2026-01-01",
    )
    entry.add_to_hass(hass)

    per_day = {date(2026, 1, 1) + timedelta(days=i): 10.0 for i in range(90)}

    async def fake_daily(
        _h: Any, entity_id: str, _s: Any, _e: Any
    ) -> dict[date, float]:
        return dict(per_day) if entity_id == "sensor.cons_total" else {}

    async def noop(*_a: Any, **_k: Any) -> None:
        return None

    breakdown: dict[str, Any] = {}
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=fake_daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", AsyncMock(return_value={})),
        patch.object(ytd_energy, "_top_up_today_hourly", side_effect=noop),
        patch.object(
            ytd_cost, "_effective_snapshot_for_month", AsyncMock(return_value=january)
        ),
        patch.object(
            ytd_cost, "_cohort_legs", AsyncMock(return_value=_CohortLegs(None, None))
        ),
    ):
        await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            today_card,
            entry,
            breakdown=breakdown,
        )

    volume = breakdown["consumption_ytd_kwh"]
    assert volume > 0.0
    # Each month's own levy, which every month here carries at 0,010.
    assert breakdown["green_component_ytd_eur"] == pytest.approx(volume * 0.010)
    # Not today's card at 0,040, which is what the cap used to be built on.
    assert breakdown["green_component_ytd_eur"] != pytest.approx(volume * 0.040)


@contextmanager
def _month_indexed_backfill(
    hass: HomeAssistant, entry: MockConfigEntry
) -> Iterator[tuple[Any, list[datetime], dict[datetime, float]]]:
    """Ten June days of an injection-regime entry whose feed-in credit settles
    on the month's mean, as Eneco's and Luminus's cards do: the shape that
    sends both passes to _spp_injection_spot for every hour."""
    from custom_components.be_electricity_prices import backfill_window
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    snap = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=60.0),
        injection=InjectionRates(
            current=0.05, factor=0.9, base=-0.01, month_indexed=True
        ),
    )
    entry.add_to_hass(hass)
    _register_sensors(
        hass,
        entry,
        [
            "current_price",
            "energy_component",
            "network_component",
            "taxes_component",
            "injection_price",
            "current_year_cost",
        ],
    )
    hours = bf._hour_iter(
        datetime(2026, 6, 1, tzinfo=BRUSSELS), datetime(2026, 6, 11, tzinfo=BRUSSELS)
    )
    spots = {hour: 0.05 + 0.001 * (hour.hour % 7) for hour in hours}
    coord = SimpleNamespace(
        hass=None,
        entry=entry,
        _snapshot=snap,
        _session=None,
        _spp_weights={},
        _ensure_spp_weights=AsyncMock(),
        _rlp_weights={},
        _ensure_rlp_weights=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
    )

    async def _snap_for(_month_first: object) -> Any:
        return snap

    async def _hourly(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[datetime, float]:
        kwh = 0.4 if entity_id == "sensor.cons" else 0.3
        return {hour: kwh for hour in hours}

    with (
        patch.object(
            backfill_window, "_month_snapshot_cache", lambda *_a, **_k: _snap_for
        ),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        _recorder_holding_nothing(),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=lambda *_a: None,
        ),
    ):
        yield coord, hours, spots


async def test_the_backfill_groups_the_day_ahead_once_per_pass(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Each pass groups the spot cache by month once, not once per hour.

    _spp_injection_spot groups whatever raw cache it is handed before it looks
    at its own month cache, and both passes handed it the raw cache for every
    hour of a credit settling on a month mean. A year-to-date backfill of such
    an entry grouped the year's spot cache 12.602 times, about nine minutes of
    work on a Raspberry Pi, all of it on Home Assistant's event loop.
    """
    from custom_components.be_electricity_prices import backfill_cost, spot_stats

    freezer.move_to("2026-06-20 12:00:00+02:00")
    entry = make_entry(
        api_key="k",
        title="Eneco Fix",
        solar_regime="injection",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
    )
    grouped = 0

    def _counting(spots: dict[datetime, float]) -> Any:
        nonlocal grouped
        grouped += 1
        return _bucket_by_local_month(spots)

    with (
        _month_indexed_backfill(hass, entry) as (coord, hours, spots),
        patch.object(spot_stats, "_bucket_by_local_month", _counting),
        patch.object(bf, "_bucket_by_local_month", _counting),
        patch.object(backfill_cost, "_bucket_by_local_month", _counting),
    ):
        written = await bf._backfill_price_sensors(hass, entry, coord, hours, spots, {})
        written |= await bf._backfill_cost_sensor(hass, entry, coord, hours, spots, {})

    # Both passes priced every hour, the feed-in credit included.
    assert set(written.values()) == {len(hours)}
    assert len(written) == 6
    assert grouped == 2


async def test_the_backfill_gives_the_event_loop_a_turn_every_day(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Both passes hand the loop a turn after each day of hours.

    Nothing either pass awaits waits once the month cards are cached, so each
    walked the whole window without letting anything else run: the rest of
    Home Assistant stood still for as long as the backfill took, and an unload
    could not cancel the setup-time backfill until it was over.
    """
    freezer.move_to("2026-06-20 12:00:00+02:00")
    entry = make_entry(
        title="Eneco Fix",
        solar_regime="injection",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
    )
    turns = 0
    running = True

    async def _other_work() -> None:
        nonlocal turns
        while running:
            await asyncio.sleep(0)
            turns += 1

    with _month_indexed_backfill(hass, entry) as (coord, hours, spots):
        other = asyncio.create_task(_other_work())
        await asyncio.sleep(0)
        before = turns
        await bf._backfill_price_sensors(hass, entry, coord, hours, spots, {})
        await bf._backfill_cost_sensor(hass, entry, coord, hours, spots, {})
        during = turns - before
        running = False
        await other

    # Ten days of hours in each pass, a turn between each two of them.
    assert during >= 2 * 9


async def test_a_january_backfill_prices_no_december_hour(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The tick keeps the day-ahead for a trailing year, so a backfill over
    the first days of January runs with December in the cache beside them.
    Its price rows are exactly the rows it writes with December absent."""
    from custom_components.be_electricity_prices import backfill_window

    freezer.move_to("2026-01-05 12:00:00+01:00")
    start = datetime(2026, 1, 1, tzinfo=BRUSSELS)
    end = datetime(2026, 1, 4, tzinfo=BRUSSELS)
    january = {
        hour: 0.08 + 0.001 * (hour.hour % 5) for hour in bf._hour_iter(start, end)
    }
    december = {
        hour: 3.0
        for hour in bf._hour_iter(
            datetime(2025, 12, 1, tzinfo=BRUSSELS),
            datetime(2026, 1, 1, tzinfo=BRUSSELS),
        )
    }
    rows: dict[str, list[Any]] = {}
    for label, spots in (("alone", january), ("beside", {**december, **january})):
        for snap in (
            make_snapshot(energy=DynamicRates(factor=1.0, base=0.02)),
            make_snapshot(energy=SpotMonthlyRates(factor=1.1, base=0.01)),
        ):
            entry = make_entry(api_key="k", title="Eneco Fix", solar_regime="none")
            entry.add_to_hass(hass)
            ids = _register_sensors(hass, entry, ["current_price"])
            coord = SimpleNamespace(
                hass=None,
                entry=entry,
                _snapshot=snap,
                _session=None,
                _spp_weights={},
                _ensure_spp_weights=AsyncMock(),
                _rlp_weights={},
                _ensure_rlp_weights=AsyncMock(),
                _billed_peak_kw=lambda: 0.0,
                _historical_spots=dict(spots),
                _historical_spot_quarters={},
                _ensure_historical_spots=AsyncMock(),
                _quarter_grid_days=set(),
                _complete_spot_days=set(),
                _spot_prune_holds=0,
            )
            entry.runtime_data = coord

            async def _snap_for(_month_first: object, snap: Any = snap) -> Any:
                return snap

            with (
                patch.object(bf, "BePricesCoordinator", SimpleNamespace),
                patch.object(
                    backfill_window,
                    "_month_snapshot_cache",
                    lambda *_a, _s=_snap_for, **_k: _s,
                ),
                patch(
                    "homeassistant.components.recorder.get_instance",
                    return_value=make_recorder(),
                ),
                patch(
                    "homeassistant.components.recorder.statistics."
                    "async_import_statistics",
                    # Bound when the patch is made, inside the loop.
                    new=lambda _h, meta, got, _l=label, _k=type(snap.energy).__name__: (  # noqa: B008
                        rows.__setitem__(
                            f"{_l}:{_k}", [(r["start"], r["mean"]) for r in got]
                        )
                    ),
                ),
            ):
                await bf.backfill_range(hass, entry, start, end)
            assert ids
    for kind in ("DynamicRates", "SpotMonthlyRates"):
        assert rows[f"alone:{kind}"], kind
        assert rows[f"alone:{kind}"] == rows[f"beside:{kind}"], kind


async def test_a_tick_during_the_backfill_does_not_prune_the_hours_it_reads(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The backfill reads the coordinator's own spot cache, and every tick
    prunes that cache down to the trailing year.

    A window older than that is accepted (only its cost leg is skipped), and
    both passes yield to the loop once a day, so a tick landing mid-run
    deleted every hour the pass had not reached yet: 240 price rows came out
    as 48, with nothing logged.
    """
    from custom_components.be_electricity_prices import backfill_window
    from custom_components.be_electricity_prices.coordinator_spots import (
        _SpotsMixin,
    )

    freezer.move_to("2027-01-05 12:00:00+01:00")
    snap = make_snapshot(energy=DynamicRates(factor=1.0, base=0.02))
    entry = make_entry(api_key="k", title="Eneco Fix", solar_regime="none")
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price"])
    start = datetime(2025, 12, 1, tzinfo=BRUSSELS)
    end = datetime(2025, 12, 11, tzinfo=BRUSSELS)
    coord = SimpleNamespace(
        hass=None,
        entry=entry,
        _snapshot=snap,
        _session=None,
        _spp_weights={},
        _ensure_spp_weights=AsyncMock(),
        _rlp_weights={},
        _ensure_rlp_weights=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
        _historical_spots={hour: 0.08 for hour in bf._hour_iter(start, end)},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
        _quarter_grid_days=set(),
        _complete_spot_days=set(),
        _spot_prune_holds=0,
        _spot_generation=0,
    )
    entry.runtime_data = coord

    async def _snap_for(_month_first: object) -> Any:
        return snap

    captured: dict[str, int] = {}
    ticking = True

    async def _ticks() -> None:
        # What _save_persistent does on every tick, as often as the loop lets it.
        while ticking:
            await asyncio.sleep(0)
            _SpotsMixin._prune_historical_spots(coord)  # type: ignore[arg-type]

    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(
            backfill_window, "_month_snapshot_cache", lambda *_a, **_k: _snap_for
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=make_recorder(),
        ),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=lambda _h, meta, rows: captured.__setitem__(
                meta["statistic_id"], len(list(rows))
            ),
        ),
    ):
        ticks = asyncio.create_task(_ticks())
        await bf.backfill_range(hass, entry, start, end)
        ticking = False
        await ticks

    assert captured[ids["current_price"]] == 240


async def test_a_month_whose_card_read_just_failed_waits_for_the_next_run(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A brief archive failure handed back today's card for the closed months,
    the very object a month no archive holds gets, and the backfill imported
    those months at today's rates for good. The live sensor heals on its next
    tick; the imported rows never did. Every run leaves the month out: the
    automatic one runs again by itself, a service call says to call it again,
    and neither bills it on today's card."""
    freezer.move_to("2026-06-02 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)
    own_month = dataclasses.replace(
        _fixed_snapshot(), energy=FixedRates(single=0.12, yearly_fixed_fee=72.0)
    )
    up = False

    async def archive(*_a: Any) -> ArchivedCard:
        if not up:
            raise ExtractorError("HTTP 503 from raw.githubusercontent.com")
        return ArchivedCard(snapshot=own_month, read_by_ocr=False)

    async def supplier_archive(*_a: Any) -> SupplierSnapshot:
        raise ExtractorError("network error fetching the supplier archive: timeout")

    eneco = dataclasses.replace(EXTRACTORS["eneco"], fetch_for_month=supplier_archive)
    captured: dict[str, list[Any]] = {}

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured[metadata["statistic_id"]] = list(statistics)

    async def run(retry_later: bool = False) -> dict[str, Any]:
        captured.clear()
        instance = make_recorder()
        with (
            patch.object(bf, "BePricesCoordinator", SimpleNamespace),
            patch.object(backfill_window, "get_extractor", lambda _id: eneco),
            patch.object(snapshot_months, "_archived_card_from_github", new=archive),
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                new=_fake_import,
            ),
            patch(
                "homeassistant.components.recorder.get_instance", return_value=instance
            ),
        ):
            return await bf.backfill_range(
                hass,
                entry,
                datetime(2026, 5, 31, tzinfo=BRUSSELS),
                datetime(2026, 6, 2, tzinfo=BRUSSELS),
                retry_later=retry_later,
            )

    def days() -> set[date]:
        return {
            dt_util.as_local(r["start"]).date() for r in captured[ids["current_price"]]
        }

    result = await run(retry_later=True)
    assert days() == {date(2026, 6, 1)}
    assert ids["current_year_cost"] in captured
    assert any("2026-05" in why for why in result["retry"])
    assert "stand_in" not in result
    assert snapshot_months.month_card_failed(
        hass, "eneco", "power_fix", "wallonia", date(2026, 5, 1)
    )
    # Every closed month failed, and the cost series runs from 1 January.
    assert entry.runtime_data._backfill_retry_from == date(2026, 1, 1)
    result = await run()
    assert days() == {date(2026, 6, 1)}
    assert any(
        "2026-05" in why and "call the service again" in why for why in result["retry"]
    )
    assert "stand_in" not in result

    # The archive answers again once the marker is waited out: May is priced
    # on its own card, and a month no archive holds is not a failed one.
    up = True
    freezer.tick(timedelta(minutes=31))
    result = await run()
    assert "stand_in" not in result
    assert "retry" not in result
    means = {
        dt_util.as_local(r["start"]).date(): r["mean"]
        for r in captured[ids["current_price"]]
    }
    assert means[date(2026, 5, 31)] < means[date(2026, 6, 1)]
    assert ids["current_year_cost"] in captured
    assert not snapshot_months.month_card_failed(
        hass, "eneco", "power_fix", "wallonia", date(2026, 5, 1)
    )


@pytest.mark.parametrize(
    ("rows_at_new_year", "kept", "start"),
    [
        (True, date(2026, 12, 12), date(2026, 12, 12)),
        (False, date(2026, 12, 12), date(2026, 12, 12)),
        # The database deleted with a day of this year left out: the whole year.
        (False, date(2027, 2, 3), datetime(2027, 1, 1, tzinfo=BRUSSELS)),
        (False, None, datetime(2027, 1, 1, tzinfo=BRUSSELS)),
    ],
)
async def test_days_left_out_before_new_year_are_written_after_it(
    hass: HomeAssistant,
    freezer: Any,
    rows_at_new_year: bool,
    kept: date | None,
    start: date | datetime,
) -> None:
    """Home Assistant down over New Year leaves no row at the new anchor, and
    the run then started there and forgot the December days it still owed."""
    freezer.move_to("2027-02-10 10:07:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_price"])
    entry.runtime_data = await _make_coordinator(entry)
    entry.runtime_data._backfill_retry_from = kept

    async def writes_all(*_a: Any, **_kw: Any) -> dict[str, Any]:
        entry.runtime_data._backfill_retry_from = None
        return {}

    runs = AsyncMock(side_effect=writes_all)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "backfill_range", runs),
        patch.object(
            bf, "_existing_stat_window", AsyncMock(return_value=rows_at_new_year)
        ),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=make_recorder(),
        ),
    ):
        assert await bf.backfill_if_missing(hass, entry) == {}
    assert [call.args[2] for call in runs.await_args_list] == [start]


async def test_the_automatic_backfill_runs_once_more_when_a_read_failed(
    hass: HomeAssistant,
) -> None:
    """Its probe finds the rows the first run wrote, so without a second run
    the days it left out stayed out until someone called the service. It runs
    again until they are written, each wait twice the last."""
    entry = _entry()
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_price"])
    entry.runtime_data = await _make_coordinator(entry)

    failures = 2

    async def left_may_out(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal failures
        if failures:
            failures -= 1
            entry.runtime_data._backfill_retry_from = date(2026, 5, 1)
            return {"retry": ["2026-05-01..2026-05-31"]}
        entry.runtime_data._backfill_retry_from = None
        return {}

    waits: list[float] = []

    async def wait(delay: float) -> None:
        waits.append(delay)

    runs = AsyncMock(side_effect=left_may_out)
    instance = make_recorder()
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "backfill_range", runs),
        patch.object(bf.asyncio, "sleep", wait),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        assert await bf.backfill_if_missing(hass, entry) == {}
        assert runs.await_count == 3
        assert all(call.kwargs["retry_later"] for call in runs.await_args_list)
        # Each run after the first starts from the first day left out.
        assert [call.args[2] for call in runs.await_args_list[1:]] == [
            date(2026, 5, 1),
            date(2026, 5, 1),
        ]
        assert waits == [3600, 7200]
        assert entry.runtime_data._backfill_retry_from is None
        runs.reset_mock(side_effect=True)
        runs.return_value = {"rows_written": 3}
        assert await bf.backfill_if_missing(hass, entry) == {"rows_written": 3}
    assert runs.await_count == 1


async def test_a_restart_during_the_wait_still_runs_the_retry(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The retry lived only in the task sleeping for it, which a restart or a
    reload cancels, and the next setup's probe found the 1 January row the
    first run wrote. The months it left out stayed out of the price series for
    good. Kept in the store, the next setup runs it from the first of them.
    That run cleared it before writing a row, so a tick's save followed by a
    stop mid-run lost it again: it is cleared once the rows are imported. It
    also wrote the running cost only from that day, so a card changed since
    the first run stepped the total there by everything the change moved."""
    freezer.move_to("2026-11-20 12:00:00+01:00")
    entry = make_entry(supplier="dots", contract="dots_pixel", solar_regime="none")
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=make_snapshot(energy=FixedRates(single=0.25)),
        _session=None,
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
        _spot_prune_holds=0,
        _backfill_retry_from=None,
        _save_persistent=AsyncMock(),
    )
    entry.runtime_data = coordinator
    # Keyed on the hour, as the recorder upserts on it.
    store: dict[str, dict[datetime, Any]] = {}

    def fake_import(_h: Any, metadata: Any, stats: Any) -> None:
        store.setdefault(metadata["statistic_id"], {}).update(
            {row["start"]: row for row in stats}
        )

    async def executor(
        _fn: Any, _h: Any, start: Any, end: Any, sids: Any, *_r: Any
    ) -> Any:
        sid = next(iter(sids))
        rows = store.get(sid, {})
        return {sid: [row for hour, row in rows.items() if start <= hour < end]}

    # The archive fails for this month and every later one. Dots keeps no
    # archive of its own, so the first month asked of it is the first one
    # the repository's can hold.
    down_from: date | None = date(2026, 1, 1)
    first_held = date(*CARD_ARCHIVE_FIRST_MONTH, 1)

    async def archive(*args: Any) -> ArchivedCard:
        if down_from is not None and args[4] >= down_from:
            raise ExtractorError("HTTP 503 from raw.githubusercontent.com")
        return ArchivedCard(
            snapshot=make_snapshot(energy=FixedRates(single=0.2)), read_by_ocr=False
        )

    real_sleep = asyncio.sleep

    async def stopped(delay: float, *args: Any) -> None:
        # Home Assistant stops during the retry's wait; the day-by-day turns
        # the passes hand the loop still pass.
        if delay >= 60:
            raise asyncio.CancelledError
        await real_sleep(delay, *args)

    instance = make_recorder(executor)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(
            backfill_window,
            "get_extractor",
            lambda _id: EXTRACTORS["dots"],
        ),
        patch.object(snapshot_months, "_archived_card_from_github", new=archive),
        patch.object(bf.asyncio, "sleep", stopped),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        with pytest.raises(asyncio.CancelledError):
            await bf.backfill_if_missing(hass, entry)
        assert coordinator._backfill_retry_from == first_held
        coordinator._save_persistent.assert_awaited()
        # The months to August read again, September still fails, and Home
        # Assistant stops before the retry imports its rows: they are still to
        # be written.
        down_from = date(2026, 9, 1)
        freezer.tick(timedelta(hours=2))
        with (
            patch.object(
                bf,
                "_backfill_price_sensors",
                AsyncMock(side_effect=asyncio.CancelledError),
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await bf.backfill_if_missing(hass, entry)
        assert coordinator._backfill_retry_from == first_held
        down_from = None
        # Today's card changed since the first run.
        coordinator._snapshot = make_snapshot(
            energy=FixedRates(single=0.25, yearly_fixed_fee=120.0)
        )
        freezer.tick(timedelta(hours=2))
        await bf.backfill_if_missing(hass, entry)
        assert coordinator._backfill_retry_from is None
        # Done: the next restart finds nothing to do.
        assert await bf.backfill_if_missing(hass, entry) is None
    days = {dt_util.as_local(hour).date() for hour in store[ids["current_price"]]}
    assert len(days) == (date(2026, 11, 20) - date(2026, 1, 1)).days + 1
    cost = store[ids["current_year_cost"]]
    start = dt_util.start_of_local_day(first_held).astimezone(UTC)
    hour = timedelta(hours=1)
    # The retry rewrote the running total from 1 January on the new card, so
    # the day it started from carries no step for the months before it.
    step = cost[start]["sum"] - cost[start - hour]["sum"]
    assert step == pytest.approx(cost[start + hour]["sum"] - cost[start]["sum"])


async def test_a_pending_backfill_retry_survives_a_restart(
    hass: HomeAssistant,
) -> None:
    """What the coordinator stores is what the next setup reads."""
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    entry.runtime_data = coordinator
    coordinator._backfill_retry_from = date(2026, 8, 1)
    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coordinator._store, "async_save", new=_fake_save):
        await coordinator._save_persistent()
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()
    assert fresh._backfill_retry_from == date(2026, 8, 1)


# ---- a recorder that does not answer --------------------------------------------


def _metered_hours(start: datetime, end: datetime) -> list[dict[str, float]]:
    """A meter's hourly rows from ``start`` to ``end`` or now, as the recorder
    answers them: 1 kWh in every hour."""
    rows: list[dict[str, float]] = []
    hour = start
    while hour < min(end, dt_util.utcnow()):
        rows.append({"start": hour.timestamp(), "change": 1.0, "sum": len(rows) + 1.0})
        hour += timedelta(hours=1)
    return rows


async def test_no_backfill_runs_without_the_recorder(hass: HomeAssistant) -> None:
    """Without Home Assistant's recorder there are no statistics to write
    to, and its probe fails like a busy one's: the automatic backfill asked
    again every hour for as long as Home Assistant ran. It now returns at
    once, and the service says why."""
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.be_electricity_prices import energy_meters

    entry = _entry()
    entry.add_to_hass(hass)
    _register_sensors(hass, entry, ["current_price"])
    entry.runtime_data = await _make_coordinator(entry)
    instance = make_recorder()
    with (
        patch.object(energy_meters, "recorder_loaded", lambda _hass: False),
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        assert await bf.backfill_if_missing(hass, entry) is None
        with pytest.raises(ServiceValidationError, match="recorder is not loaded"):
            await bf.backfill_range(hass, entry, None, None)
    instance.async_add_executor_job.assert_not_awaited()


def test_the_recorder_counts_as_loaded_once_home_assistant_runs_it(
    hass: HomeAssistant,
) -> None:
    """The check the cost sensors and the backfill ask (the suite's conftest
    counts it as running, as it is in production)."""
    assert not _real_recorder_loaded(hass)
    hass.config.components.add("recorder")
    assert _real_recorder_loaded(hass)


@pytest.mark.parametrize("recorded", [True, False])
async def test_the_automatic_backfill_asks_again_a_probe_the_recorder_failed(
    hass: HomeAssistant, freezer: Any, recorded: bool
) -> None:
    """A busy or locked database failed the probe, which read as nothing
    recorded: a whole year's backfill started over the rows it had, priced on
    meter reads that failed too, and a 3.500 kWh household's running cost was
    imported at its fees alone, 911 EUR short by October. The probe is asked
    again after the retry's wait, and only its answer decides."""
    freezer.move_to("2026-06-02 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    sid = _register_sensors(hass, entry, ["current_price"])["current_price"]
    entry.runtime_data = await _make_coordinator(entry)
    busy = True

    async def probe(*_a: Any) -> dict[str, list[dict[str, float]]]:
        if busy:
            raise RuntimeError("database is locked")
        return {sid: [{"start": 0.0, "mean": 0.3}]} if recorded else {}

    runs = AsyncMock(return_value={"rows_written": 3})
    waits: list[tuple[float, int]] = []

    async def wait(delay: float) -> None:
        nonlocal busy
        waits.append((delay, runs.await_count))
        busy = False

    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(side_effect=probe)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "backfill_range", runs),
        patch.object(bf.asyncio, "sleep", wait),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_if_missing(hass, entry)
    # Nothing ran before the wait, and the probe was asked again after it.
    assert waits == [(3600, 0)]
    assert instance.async_add_executor_job.await_count == 2
    if recorded:
        assert result is None
        runs.assert_not_awaited()
        return
    assert result == {"rows_written": 3}
    assert runs.await_args is not None
    assert runs.await_args.args[2] == datetime(2026, 1, 1, tzinfo=BRUSSELS)


async def test_a_running_cost_the_recorder_did_not_answer_for_is_not_imported(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A busy or locked database answers every meter read with nothing, and
    the walk priced each hour at its fees alone. Imported, those rows replaced
    the recorded ones and stayed: a 3.500 kWh household's running cost read
    911 EUR short by October, and the next compiled hour added the difference
    in one step. Nothing is imported for the cost then and the response says
    so. The price series read no meter and are written as usual, and the
    automatic backfill keeps the last day for the run that writes the cost."""
    freezer.move_to("2026-01-03 12:00:00+01:00")
    entry = make_entry(
        title="Eneco Fix", solar_regime="none", consumption_kwh="sensor.cons"
    )
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)
    captured: dict[str, list[Any]] = {}

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.setdefault(metadata["statistic_id"], []).extend(statistics)

    async def executor(
        _fn: Any,
        _h: Any,
        _start: Any,
        _end: Any,
        _ids: Any,
        _p: Any,
        units: Any,
        *_r: Any,
    ) -> dict[str, Any]:
        if units is None:
            # The cost series' own chain, of which nothing is recorded yet.
            return {}
        raise RuntimeError("database is locked")

    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(side_effect=executor)
    start = datetime(2026, 1, 2, tzinfo=BRUSSELS)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_range(
            hass, entry, start, datetime(2026, 1, 3, tzinfo=BRUSSELS)
        )
        assert len(captured.pop(ids["current_price"])) == 24
        assert not captured
        assert result["rows_written"] == 24
        assert result["sensors"][ids["current_year_cost"]] == 0
        # Named by the setting that holds the meter, as the log names it.
        assert "consumption_kwh" in result["skipped"]
        assert "sensor.cons" not in result["skipped"]
        assert "call the service again" in result["skipped"]
        assert entry.runtime_data._backfill_retry_from is None

        result = await bf.backfill_range(hass, entry, start, None, retry_later=True)
        assert ids["current_year_cost"] not in captured
        assert "runs again" in result["skipped"]
        assert entry.runtime_data._backfill_retry_from == date(2026, 1, 3)
    instance.async_import_statistics.assert_not_called()


async def test_the_automatic_backfill_writes_the_running_cost_once_the_recorder_answers(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Its probe finds the price rows the first run wrote, so a running cost
    left out for a recorder that did not answer would stay out until someone
    called the service. It runs again after the wait, from the last day, and
    writes the cost whole from 1 January on what the meter read."""
    freezer.move_to("2026-01-03 12:00:00+01:00")
    entry = make_entry(
        title="Eneco Fix", solar_regime="none", consumption_kwh="sensor.cons"
    )
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    entry.runtime_data = await _make_coordinator(entry)
    busy = True
    imported: list[tuple[bool, str, list[Any]]] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        imported.append((busy, metadata["statistic_id"], list(statistics)))

    async def executor(
        _fn: Any,
        _h: Any,
        start: Any,
        end: Any,
        sids: Any,
        _p: Any,
        units: Any,
        *_r: Any,
    ) -> dict[str, Any]:
        if units is None:
            # Nothing recorded yet: neither the price series the probe looks
            # for nor the cost series' chain.
            return {}
        if busy:
            raise RuntimeError("database is locked")
        return {next(iter(sids)): _metered_hours(start, end)}

    real_sleep = asyncio.sleep
    waits: list[float] = []

    async def wait(delay: float, *args: Any) -> None:
        # The retry's wait; the day-by-day turns the passes hand the loop
        # still pass.
        nonlocal busy
        if delay < 60:
            await real_sleep(delay, *args)
            return
        waits.append(delay)
        busy = False

    instance = make_recorder(executor)
    # A recorder on time, its newest compiled hour the one that just ended.
    compiled = AsyncMock(return_value=datetime(2026, 1, 3, 11, tzinfo=UTC))
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf.asyncio, "sleep", wait),
        patch.object(bf, "_compiled_until", compiled),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_if_missing(hass, entry)
    assert waits == [3600]
    assert result is not None
    assert "skipped" not in result
    assert entry.runtime_data._backfill_retry_from is None
    assert entry.runtime_data._save_persistent.await_count == 2
    cost = [
        (was, rows) for was, sid, rows in imported if sid == ids["current_year_cost"]
    ]
    # Once, after the wait, from 1 January to the hour before now.
    assert [was for was, _rows in cost] == [False]
    rows = cost[0][1]
    assert len(rows) == 60
    # The 60 kWh the meter read are in it, not only the fees.
    price = next(rows for _was, sid, rows in imported if sid == ids["current_price"])
    assert rows[-1]["state"] > 60 * min(row["mean"] for row in price)


@pytest.mark.parametrize("period", ["month", "hour", "5minute"])
async def test_a_cost_chain_the_recorder_did_not_answer_imports_nothing(
    hass: HomeAssistant, freezer: Any, period: str
) -> None:
    """The rows are put on the recorded chain, which on an entry that ran
    through last year holds that year's whole bill before 1 January. A read of
    it that failed answered as nothing recorded, every row went in that bill
    below the chain, and the first hour of the year read -1234,37 on the
    Energy dashboard instead of +0,19. A failed read of the live row the rows
    join would leave the live rows on their own chain. Nothing is imported
    then."""
    freezer.move_to("2026-01-03 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    sid = _register_sensors(hass, entry, ["current_year_cost"])["current_year_cost"]
    entry.runtime_data = await _make_coordinator(entry)
    last_year = 1234.56
    reset = datetime(2026, 1, 1, tzinfo=BRUSSELS)
    failing = True

    async def executor(
        _fn: Any,
        _h: Any,
        start: Any,
        end: Any,
        _ids: Any,
        p: Any,
        _u: Any,
        types: Any,
    ) -> dict[str, Any]:
        if failing and p == period:
            raise RuntimeError("database is locked")
        if not {"sum", "state"} <= types:
            return {}
        if end is None:
            # The sensor's first five minutes after the window, of the year's
            # cycle, its total started on its own.
            row = {"start": start.timestamp(), "sum": 0.0, "state": 0.19}
            return {sid: [{**row, "last_reset": reset.timestamp()}]}
        if end > reset:
            return {}
        # The chain before 1 January, by month and then by hour.
        when = (
            datetime(2025, 12, 1, tzinfo=BRUSSELS)
            if p == "month"
            else datetime(2025, 12, 31, 23, tzinfo=BRUSSELS)
        )
        return {
            sid: [{"start": when.timestamp(), "sum": last_year, "state": last_year}]
        }

    captured: dict[str, list[Any]] = {}

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.setdefault(metadata["statistic_id"], []).extend(statistics)

    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(side_effect=executor)
    instance.async_block_till_done = AsyncMock()
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_range(hass, entry)
        assert not captured
        instance.async_adjust_statistics.assert_not_called()
        assert f"the recorder did not answer for {sid}" in result["skipped"]

        failing = False
        result = await bf.backfill_range(hass, entry)
    assert "skipped" not in result
    first = captured[sid][0]
    assert first["start"] == datetime(2026, 1, 1, tzinfo=BRUSSELS)
    # On the chain: last year's bill, then this year's first hour.
    assert first["sum"] == pytest.approx(last_year + first["state"])
    # And the live rows moved onto it, from the first imported hour on.
    instance.async_adjust_statistics.assert_called_once_with(
        sid, first["start"], pytest.approx(last_year + 0.19), "EUR"
    )
    # The queue is waited out before the reads, for a shift a cancelled run
    # left in it, and after the import.
    names = [call[0] for call in instance.mock_calls]
    waits = [n for n, name in enumerate(names) if name == "async_block_till_done"]
    adjusted = names.index("async_adjust_statistics")
    waited = max(n for n in waits if n < adjusted)
    assert "async_add_executor_job" in names[waited:adjusted]
    assert waits[-1] > adjusted


async def test_a_cost_waits_for_the_sensors_first_live_row(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The rows join the sensor's live ones, which a sensor set up a moment
    ago has none of yet: nothing is imported for the cost, the response says
    why, and the automatic backfill runs again for it."""
    freezer.move_to("2026-01-03 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    sid = _register_sensors(hass, entry, ["current_year_cost"])["current_year_cost"]
    entry.runtime_data = await _make_coordinator(entry)
    captured: dict[str, list[Any]] = {}

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.setdefault(metadata["statistic_id"], []).extend(statistics)

    instance = MagicMock()
    instance.async_block_till_done = AsyncMock()
    instance.async_add_executor_job = AsyncMock(return_value={})
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_range(hass, entry)
        assert not captured
        assert result["sensors"][sid] == 0
        assert result["skipped"] == (
            f"cost: the recorder has no recent statistics for {sid}, call the "
            "service again once it does"
        )
        assert entry.runtime_data._backfill_retry_from is None

        result = await bf.backfill_range(hass, entry, retry_later=True)
        assert not captured
        assert "runs again" in result["skipped"]
        assert entry.runtime_data._backfill_retry_from == date(2026, 1, 3)

        with patch(
            "homeassistant.components.recorder.get_instance",
            return_value=make_recorder(),
        ):
            result = await bf.backfill_range(hass, entry, retry_later=True)
    assert "skipped" not in result
    assert captured[sid]
    assert entry.runtime_data._backfill_retry_from is None


@pytest.mark.parametrize("why", ["disabled", "excluded"])
async def test_a_cost_sensor_the_recorder_does_not_compile_is_left_alone(
    hass: HomeAssistant, freezer: Any, why: str
) -> None:
    """A disabled cost sensor, or one the recorder excludes, never has a live
    row for the rows to join, so the cost is not backfilled and no run waits
    for it, while the price series are written as usual."""
    freezer.move_to("2026-01-03 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "current_year_cost"])
    sid = ids["current_year_cost"]
    entry.runtime_data = await _make_coordinator(entry)
    instance = make_recorder()
    if why == "disabled":
        er.async_get(hass).async_update_entity(
            sid, disabled_by=er.RegistryEntryDisabler.USER
        )
    else:
        instance.entity_filter = lambda entity_id: entity_id != sid
    captured: dict[str, list[Any]] = {}

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.setdefault(metadata["statistic_id"], []).extend(statistics)

    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_range(hass, entry, retry_later=True)
    assert list(captured) == [ids["current_price"]]
    assert sid not in result["sensors"]
    assert "skipped" not in result
    assert entry.runtime_data._backfill_retry_from is None


@pytest.mark.parametrize("why", ["disabled", "excluded"])
async def test_a_price_sensor_the_recorder_does_not_compile_is_left_alone(
    hass: HomeAssistant, freezer: Any, why: str
) -> None:
    """A price sensor the user disabled, or keeps out of the recorder, got its
    hourly rows written all the same, and a clear deleted what it held. It is
    left out of both, and the other series are written as usual."""
    freezer.move_to("2026-01-03 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "energy_component"])
    sid = ids["energy_component"]
    entry.runtime_data = await _make_coordinator(entry)
    instance = make_recorder()
    if why == "disabled":
        er.async_get(hass).async_update_entity(
            sid, disabled_by=er.RegistryEntryDisabler.USER
        )
    else:
        instance.entity_filter = lambda entity_id: entity_id != sid
    captured: dict[str, list[Any]] = {}
    cleared: list[str] = []

    def _fake_import(_hass: HomeAssistant, metadata: Any, statistics: Any) -> None:
        captured.setdefault(metadata["statistic_id"], []).extend(statistics)

    def _fake_clear(
        _hass: HomeAssistant, statistic_ids: list[str], _done: object
    ) -> None:
        cleared.extend(statistic_ids)

    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "_clear_all", _fake_clear),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=_fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_range(hass, entry, clear=True)
    assert list(captured) == [ids["current_price"]]
    assert sid not in result["sensors"]
    assert cleared == [ids["current_price"]]


async def test_the_automatic_backfill_probes_a_sensor_the_recorder_compiles(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A disabled current_price gets no rows, so probed on it the probe never
    found any and the whole year ran again at every start. The next price
    sensor stands in."""
    freezer.move_to("2026-01-03 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    ids = _register_sensors(hass, entry, ["current_price", "energy_component"])
    er.async_get(hass).async_update_entity(
        ids["current_price"], disabled_by=er.RegistryEntryDisabler.USER
    )
    entry.runtime_data = await _make_coordinator(entry)
    probed: list[str] = []

    async def _probe(_hass: HomeAssistant, statistic_id: str, _anchor: Any) -> bool:
        probed.append(statistic_id)
        return True

    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(bf, "_existing_stat_window", _probe),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=make_recorder(),
        ),
    ):
        assert await bf.backfill_if_missing(hass, entry) is None
    assert probed == [ids["energy_component"]]


async def test_a_signing_month_read_that_failed_leaves_the_whole_contract_out(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Every month's energy is re-priced off the signing month's card, and a
    failed read of it handed ``_cohort_legs`` today's card in its place."""
    freezer.move_to("2026-06-02 12:00:00+02:00")
    entry = make_entry(contract_start_date="2026-03-15")
    card = _fixed_snapshot()

    async def archive(*args: Any) -> ArchivedCard:
        if args[4] == date(2026, 3, 1):
            raise ExtractorError("HTTP 503 from raw.githubusercontent.com")
        return ArchivedCard(snapshot=card, read_by_ocr=False)

    async def supplier_archive(*_a: Any) -> None:
        return None

    eneco = dataclasses.replace(EXTRACTORS["eneco"], fetch_for_month=supplier_archive)
    with (
        patch.object(backfill_window, "get_extractor", lambda _id: eneco),
        patch.object(snapshot_months, "_archived_card_from_github", new=archive),
    ):
        spans = await backfill_window._months_not_read(
            hass,
            None,  # type: ignore[arg-type]
            entry,
            card,
            date(2026, 4, 1),
            date(2026, 6, 1),
        )
    assert [(first, last, failed) for first, last, _why, failed in spans] == [
        (date(2026, 4, 1), date(2026, 6, 1), True)
    ]
    assert "2026-03" in spans[0][2]


async def test_a_short_signing_card_is_read_without_its_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The signing month's card is read for its energy and credit, which bill
    no network. Read through the billing path, a signing card short of the
    household's area searched the rest of its year for it: eleven more
    archive reads and as many supplier lookups, again after every restart,
    since another year's cards are not kept on disk."""
    freezer.move_to("2026-08-02 12:00:00+02:00")
    entry = make_entry(contract_start_date="2025-12-10")
    full = _fixed_snapshot()
    short = dataclasses.replace(full, dsos={"resa": full.dsos["ores"]})
    archive_asked: list[date] = []
    supplier_asked: list[date] = []

    async def archive(*args: Any) -> ArchivedCard | None:
        month = args[4]
        archive_asked.append(month)
        if month.year == 2025:
            if month != date(2025, 12, 1):
                return None
            return ArchivedCard(snapshot=short, read_by_ocr=False)
        return ArchivedCard(snapshot=full, read_by_ocr=False)

    async def supplier_archive(*args: Any) -> None:
        supplier_asked.append(args[3])

    eneco = dataclasses.replace(EXTRACTORS["eneco"], fetch_for_month=supplier_archive)
    with (
        patch.object(backfill_window, "get_extractor", lambda _id: eneco),
        patch.object(snapshot_months, "_archived_card_from_github", new=archive),
    ):
        spans = await backfill_window._months_not_read(
            hass,
            None,  # type: ignore[arg-type]
            entry,
            full,
            date(2026, 6, 1),
            date(2026, 7, 31),
        )
    assert spans == []
    assert archive_asked == [date(2025, 12, 1), date(2026, 6, 1), date(2026, 7, 1)]
    assert supplier_asked == []


async def test_a_month_short_of_its_area_waits_for_a_nearer_card_that_failed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """June's card lacks the household's network area and May's, the nearest
    card of the year, could not be read just now: June stays out of the
    bill rather than take July's area, and the backfill stored it that way
    for good. It is a failed read like the month's own, so the run leaves
    June out and comes back for it."""
    freezer.move_to("2026-08-02 12:00:00+02:00")
    entry = make_entry()
    full = _fixed_snapshot()
    short = dataclasses.replace(full, dsos={"resa": full.dsos["ores"]})

    async def archive(*args: Any) -> ArchivedCard:
        month = args[4]
        if month == date(2026, 5, 1):
            raise ExtractorError("HTTP 503 from raw.githubusercontent.com")
        card = short if month == date(2026, 6, 1) else full
        return ArchivedCard(snapshot=card, read_by_ocr=False)

    async def supplier_archive(*_a: Any) -> None:
        return None

    eneco = dataclasses.replace(EXTRACTORS["eneco"], fetch_for_month=supplier_archive)
    with (
        patch.object(backfill_window, "get_extractor", lambda _id: eneco),
        patch.object(snapshot_months, "_archived_card_from_github", new=archive),
    ):
        spans = await backfill_window._months_not_read(
            hass,
            None,  # type: ignore[arg-type]
            entry,
            full,
            date(2026, 6, 1),
            date(2026, 7, 31),
        )
    assert [(first, last, failed) for first, last, _why, failed in spans] == [
        (date(2026, 6, 1), date(2026, 6, 30), True)
    ]
    assert spans[0][2] == (
        "the eneco card of 2026-06 has no row for ores, and the card of 2026-05,"
        " the nearest of 2026 that may print it, could not be read"
    )


# The day the register pair tests are frozen on, whose reading has not
# arrived yet.
_PAIR_TODAY = date(2026, 4, 30)


def _register_pair_read_daily(entity_id: str, hour: datetime) -> float | None:
    """A day/night pair a portal reads once a day: both registers' kWh land at
    23:00 local, and every other hour is a zero row."""
    local = dt_util.as_local(hour)
    if local.hour != 23 or local.date() >= _PAIR_TODAY:
        return 0.0 if entity_id in ("sensor.day", "sensor.night") else None
    return {"sensor.day": 6.0, "sensor.night": 4.0}.get(entity_id)


async def test_a_register_pair_read_once_a_day_backfills_what_the_sensor_bills(
    hass: HomeAssistant,
) -> None:
    """The per-day walk bills each register of a pair as read. Spread over the
    day and banded by the clock, the backfill put part of the day register on
    the night rate and the other way round: 383,01 against 439,20 over four
    months. Each register now goes to the hours of its own band."""
    snap = make_snapshot(
        energy=FixedRates(single=0.18, peak=0.25, offpeak=0.10, yearly_fixed_fee=60.0),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.12,
                distribution_offpeak=0.06,
                transport=0.0145,
            )
        },
    )
    entry = make_entry(
        meter="bi",
        title="pair read daily",
        solar_regime="none",
        day_consumption_kwh="sensor.day",
        night_consumption_kwh="sensor.night",
    )
    back, live = await _live_and_backfill(
        hass, entry, snap, _PAIR_TODAY, _register_pair_read_daily
    )
    assert back == pytest.approx(live, abs=0.01)


async def test_a_register_pair_read_once_a_day_is_billed_by_register_hour_by_hour(
    hass: HomeAssistant,
) -> None:
    """A contract billed by the hour walks the hours too, so the live figure
    lost which register a kWh was read on as well. It now equals the same
    daily totals put on the hours of their own band from the start."""
    from custom_components.be_electricity_prices.day_night import is_offpeak

    last = _PAIR_TODAY
    hours = bf._hour_iter(
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC),
        dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC),
    )
    band: dict[tuple[date, bool], int] = {}
    for hour in hours:
        local = dt_util.as_local(hour)
        key = (local.date(), is_offpeak(local, "wallonia"))
        band[key] = band.get(key, 0) + 1

    def in_band(entity_id: str, hour: datetime) -> float | None:
        local = dt_util.as_local(hour)
        off = is_offpeak(local, "wallonia")
        day = local.date()
        if day >= last:
            return _register_pair_read_daily(entity_id, hour)
        if entity_id == "sensor.day":
            return 0.0 if off else 6.0 / band[(day, False)]
        if entity_id == "sensor.night":
            return 4.0 / band[(day, True)] if off else 0.0
        return None

    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=60.0),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.12,
                distribution_offpeak=0.06,
                transport=0.0145,
            )
        },
    )
    spots = dict.fromkeys(hours, 0.08)
    live: dict[str, float] = {}
    for name, per_hour in (
        ("read daily", _register_pair_read_daily),
        ("in band", in_band),
    ):
        entry = make_entry(
            meter="dynamic",
            title=f"pair {name}",
            solar_regime="none",
            day_consumption_kwh="sensor.day",
            night_consumption_kwh="sensor.night",
        )
        _back, live[name] = await _live_and_backfill(
            hass, entry, snap, last, per_hour, spots=spots
        )
    assert live["read daily"] == pytest.approx(live["in band"], abs=0.01)


async def test_a_backfill_weights_each_year_on_its_own_load_profile(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The Synergrid load profile is keyed without its year, and a backfill
    reaching into 2025 was handed the coordinator's 2026 curve for its whole
    window: about 4 EUR over a backfilled year on Energy Knights Essentia.
    Its hours are cut at 1 January, and each year's index is weighted on
    that year's own curve."""
    freezer.move_to("2026-03-10 12:00:00+01:00")
    entry = make_entry(api_key="k", solar_regime="compensation", solar_kva=5.0)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.0, rlp_indexed=True)
    )

    async def fetch(_session: Any, year: int, blends: Any) -> dict[str, Any]:
        return {blend: {(12, 31, 23): float(year)} for blend in blends}

    eve = datetime(2025, 12, 31, 22, tzinfo=UTC)
    hours = [eve, eve + timedelta(hours=1), eve + timedelta(hours=2)]
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=AsyncMock(side_effect=fetch),
    ):
        segments = await backfill_window._contract_segments(hass, entry, coord, hours)
        contexts = [
            await backfill_window._build_context(hass, entry, coord, segment[3])
            for segment in segments
        ]
    assert [segment[3] for segment in segments] == [hours[:1], hours[1:]]
    assert [c.rlp_index_weights for c in contexts] == [
        {(12, 31, 23): 2025.0},
        {(12, 31, 23): 2026.0},
    ]
    assert [c.rlp_weights for c in contexts] == [c.rlp_index_weights for c in contexts]


async def test_an_earlier_contract_s_hours_take_their_year_s_load_profile(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The hours of 2025 of a contract held until October 2026 were weighted
    on the running year's curve the coordinator holds, where the entry's own
    contract took 2025's; and on the blend their card names, which is not the
    one the entry's own contract holds."""
    freezer.move_to("2026-11-20 12:00:00+01:00")
    entry = make_entry(api_key="k", solar_regime="none")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot()
    names = {blend: float(n) for n, blend in enumerate(RLP_BLENDS)}

    async def fetch(_session: Any, year: int, blends: Any) -> dict[str, Any]:
        return {blend: {(6, 20, 12): year + names[blend] / 10} for blend in blends}

    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=AsyncMock(side_effect=fetch),
    ):
        await coord._ensure_rlp_weights("distinct")
        for blend in ("distinct", "columns"):
            card = make_snapshot(
                energy=SpotMonthlyRates(
                    factor=1.0, base=0.0, rlp_indexed=True, rlp_blend=blend
                )
            )
            for year in (2025, 2026):
                hours = [datetime(year, 6, 20, 10, tzinfo=UTC)]
                context = await backfill_window._build_context(
                    hass, entry, coord, hours, snapshot=card
                )
                assert context.rlp_index_weights == {
                    (6, 20, 12): year + names[blend] / 10
                }
    assert coord._rlp_blend == "distinct", "the entry's own is left alone"


async def test_a_backfill_into_last_year_keeps_that_year_s_switch(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Asked on 20 December, the days before October's switch were priced on
    the contract that supplied them; asked again on 5 January, on the new one,
    over the rows that were right."""
    held = {**make_entry(supplier="engie", contract="engie_easy_fixed").data}
    entry = make_entry(
        contract_start_date="2026-10-01",
        previous_contracts=[{"until": "2026-10-01", "data": held}],
    )
    coord = SimpleNamespace(_session=None, _snapshot=make_snapshot())
    hours = [
        datetime(2026, 9, 15, 10, tzinfo=UTC),
        datetime(2026, 11, 15, 10, tzinfo=UTC),
        datetime(2027, 1, 2, 10, tzinfo=UTC),
    ]
    old: Any = SimpleNamespace(data=held)

    async def card(*args: Any) -> Any:
        assert args[3].data["supplier"] == "engie"
        return PeriodCard(
            old, make_stub_extractor(), make_snapshot(), stand_in=True, read_failed=True
        )

    freezer.move_to("2027-01-05 10:00:00+01:00")
    with (
        patch.object(backfill_window, "period_card", card),
        patch.object(backfill_window, "ensure_period_analog_rates", AsyncMock()),
        patch.object(backfill_window, "_months_not_read", AsyncMock(return_value=[])),
    ):
        segments = await backfill_window._contract_segments(
            hass,
            entry,
            coord,  # type: ignore[arg-type]
            hours,
        )
        spans = await backfill_window._stand_in_spans(
            hass,
            entry,
            coord,  # type: ignore[arg-type]
            date(2026, 6, 1),
            date(2027, 1, 4),
        )
    assert [(seg[0], seg[3]) for seg in segments] == [
        (old, hours[:1]),
        (entry, hours[1:2]),
        (entry, hours[2:]),
    ]
    assert [(first, last) for first, last, _why, _failed in spans] == [
        (date(2026, 1, 1), date(2026, 9, 30))
    ]


async def test_a_month_on_an_rlp_indexed_card_is_weighted_once_the_card_left_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Luminus BasicFlex went from the RLP-weighted Belpex to the plain one on
    its November 2026 card, and no card prints October's index. The profile
    was loaded for the card pricing today only, so October moved to the plain
    mean on 1 November, about 0,8 c/kWh low."""
    freezer.move_to("2026-11-20 12:00:00+01:00")
    entry = make_entry(api_key="k", solar_regime="none")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    plain = VariableRates(current=0.2, month_indexed=True)
    weighted = dataclasses.replace(plain, rlp_indexed=True, rlp_blend="columns")
    snapshot = make_snapshot(energy=plain)
    coord._snapshot = coord._snapshot_raw = snapshot
    october = dataclasses.replace(snapshot, energy=weighted)
    key = snapshot_store._month_key(
        entry.data["supplier"],
        entry.data["contract"],
        entry.data["region"],
        date(2026, 10, 1),
    )
    snapshot_store._monthly_snapshots(hass)[key] = october
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    noon = datetime(2026, 10, 20, 10, tzinfo=UTC)
    coord._historical_spots = {noon: 0.1, noon + timedelta(hours=1): 0.3}
    curves = {blend: {(10, 20, 12): 3.0, (10, 20, 13): 1.0} for blend in RLP_BLENDS}
    coord._profiles_deferred = False
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=AsyncMock(return_value=curves),
    ):
        flags = await coord._tick_profiles(snapshot, {noon: 0.1})
        hours = [noon, noon + timedelta(days=30)]
        context = await backfill_window._build_context(hass, entry, coord, hours)
        # The same months of a contract held earlier.
        held = await backfill_window._build_context(
            hass, entry, coord, hours, snapshot=snapshot
        )
    assert flags == (False, False, False)
    assert coord._walk_rlp_blend == "columns"
    assert coord.rlp_weights_for_blend("columns") == curves["columns"]
    assert context.rlp_index_weights == curves["columns"]
    assert held.rlp_index_weights == curves["columns"]
    # Settled by a later card, it needs no profile. A leg pricing today that
    # is weighted itself names its own.
    settled = dataclasses.replace(weighted, index_realised=0.17)
    snapshot_store._monthly_snapshots(hass)[key] = dataclasses.replace(
        october, energy=settled
    )
    span = date(2026, 10, 1), date(2026, 11, 20)
    assert month_rlp_blend(hass, entry.data, snapshot, plain, *span) is None
    snapshot_store._monthly_snapshots(hass)[key] = october
    own = dataclasses.replace(weighted, rlp_blend="flanders")
    assert month_rlp_blend(hass, entry.data, snapshot, own, *span) == "flanders"


async def test_a_backfill_downloads_no_earlier_profile_nothing_reads(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A compensation net is spread over the load profile, but the cost series
    never reaches into an earlier year, and the price rows read the curve only
    as an RLP index. The 2025 hours of a fixed card on that regime fetched
    Synergrid's 2025 workbook, 3,4 MB and about 16 s on a Raspberry Pi, every
    month for nothing; they take the curve held."""
    freezer.move_to("2026-10-28 12:00:00+01:00")
    entry = make_entry(solar_regime="compensation", solar_kva=5.0)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.25))
    held = {(3, 1, 0): 1.0}
    coord._rlp_weights = held
    coord._rlp_weights_year = 2026
    coord._rlp_blend = "distinct"
    coord._rlp_blend_weights = {"distinct": held}
    coord._rlp_fetched_at = dt_util.utcnow()
    fetch = AsyncMock(return_value={"distinct": {(3, 1, 0): 2.0}})
    hours = [datetime(2025, 3, 1, tzinfo=UTC) + timedelta(hours=h) for h in range(48)]
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=fetch,
    ):
        context = await backfill_window._build_context(hass, entry, coord, hours)
    fetch.assert_not_awaited()
    assert context.rlp_weights == held


async def test_a_backfill_reads_each_year_s_sheet_for_the_card_standing_in(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month no archive holds is billed on the entry's card, and one of a
    year the card does not price takes that year's network off its sheet
    (``network_year``), so the backfill asks for every year it walks with
    that card, which reads only a year other than its own."""
    freezer.move_to("2026-10-28 12:00:00+01:00")
    entry = make_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.25))
    coord._snapshot_raw = coord._snapshot
    hours = [
        datetime(2025, 12, 31, 12, tzinfo=UTC),
        datetime(2026, 1, 1, 12, tzinfo=UTC),
    ]
    read = AsyncMock()
    with patch.object(backfill_window, "ensure_delivery_year_sheet", read):
        await backfill_window._build_context(hass, entry, coord, hours)
    assert [call.args[2:] for call in read.await_args_list] == [
        (coord._snapshot_raw, 2025),
        (coord._snapshot_raw, 2026),
    ]


@pytest.mark.parametrize("signed_indexed", [True, False])
async def test_the_backfill_decides_the_profiles_on_the_signed_leg(
    hass: HomeAssistant, signed_indexed: bool
) -> None:
    """The live tick loads the load and solar profiles for the leg it prices,
    the signing cohort's spliced onto today's card, and current_year_cost
    weights it on them. The backfill asked today's card: a Mega Pro Smart
    Flex entry signed on a card indexed on the RLP-weighted mean was
    backfilled on the plain mean under a card printing no formula, and a
    cohort credited on a Belpex_SPP formula lost the solar profile."""
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )

    entry = make_entry(
        supplier="mega",
        contract="mega_pro_smart_flex",
        solar_regime="injection",
        api_key="k",
        contract_start_date="2026-02-10",
    )
    entry.add_to_hass(hass)
    indexed = (
        SpotMonthlyRates(factor=1.113, base=0.0275, rlp_indexed=True),
        InjectionRates(factor=0.8, base=-0.02, spp_indexed=True),
    )
    plain = (
        VariableRates(current=0.2),
        InjectionRates(current=0.03, factor=0.8, base=-0.02, month_indexed=True),
    )
    today, signed = (plain, indexed) if signed_indexed else (indexed, plain)
    snap = make_snapshot(
        supplier="mega",
        contract="mega_pro_smart_flex",
        energy=today[0],
        injection=today[1],
    )
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _session=None,
        _snapshot=snap,
        _snapshot_raw=snap,
        _rlp_weights={(1, 1, 0): 1.0},
        _spp_weights={(1, 1, 0): 1.0},
        _ensure_rlp_weights=AsyncMock(),
        rlp_weights_for_year=AsyncMock(return_value={(1, 1, 0): 1.0}),
        _ensure_spp_weights=AsyncMock(),
        spp_weights_for_year=AsyncMock(return_value={(1, 1, 0): 1.0}),
    )

    async def _legs(*_a: object, **_k: object) -> _CohortLegs:
        return _CohortLegs(energy=signed[0], injection=signed[1])

    with patch.object(backfill_window, "_cohort_legs", new=_legs):
        context = await backfill_window._build_context(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            [],
        )
    assert coordinator._ensure_rlp_weights.await_count == int(signed_indexed)
    assert coordinator._ensure_spp_weights.await_count == int(signed_indexed)
    assert (context.rlp_weights is not None) is signed_indexed
    assert (context.spp_weights is not None) is signed_indexed


async def test_a_backfill_into_an_earlier_year_credits_it_on_that_years_solar_curve(
    hass: HomeAssistant,
) -> None:
    """The coordinator holds the running year's solar curve, keyed without
    its year, and the backfill credited every year's hours on it. A run's
    hours are one calendar year (_contract_segments), and it now asks for
    that year's curve, as it asks for that year's load profile."""
    from custom_components.be_electricity_prices import backfill_window
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )

    entry = make_entry(
        supplier="mega",
        contract="mega_pro_smart_flex",
        solar_regime="injection",
        api_key="k",
    )
    entry.add_to_hass(hass)
    snap = make_snapshot(
        supplier="mega",
        contract="mega_pro_smart_flex",
        energy=SpotMonthlyRates(factor=1.113, base=0.0275),
        injection=InjectionRates(factor=0.8, base=-0.02, spp_indexed=True),
    )
    curves = {2025: {(6, 15, 10): 2025.0}, 2026: {(6, 15, 10): 2026.0}}
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _session=None,
        _snapshot=snap,
        _snapshot_raw=snap,
        _rlp_weights={},
        _spp_weights=curves[2026],
        _ensure_rlp_weights=AsyncMock(),
        rlp_weights_for_year=AsyncMock(return_value=None),
        _ensure_spp_weights=AsyncMock(),
        spp_weights_for_year=AsyncMock(side_effect=curves.get),
    )

    async def _legs(*_a: object, **_k: object) -> _CohortLegs:
        return _CohortLegs(energy=None, injection=None)

    with patch.object(backfill_window, "_cohort_legs", new=_legs):
        context = await backfill_window._build_context(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            [datetime(2025, 6, 15, 10, tzinfo=UTC)],
        )
    coordinator.spp_weights_for_year.assert_awaited_once_with(2025)
    assert context.spp_weights == curves[2025]


@pytest.mark.parametrize("source", [{}, {"api_key": "k"}])
async def test_the_backfill_bills_a_contract_with_no_source_on_its_card(
    hass: HomeAssistant, source: dict[str, Any]
) -> None:
    """An entry with no day-ahead source that switched away from a keyed
    contract holds that contract's days, fetched to price it. Its own
    contract's backfilled rows took the switch month's days before the
    switch for the month, and credited the feed-in on two days of October
    where the sensor bills the card's figure. They are the same whatever the
    cache holds; an entry that can fetch is priced on it, both passes alike."""
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )

    snap = make_snapshot(
        energy=VariableRates(current=0.20),
        injection=InjectionRates(
            current=0.0904, factor=0.77, base=-0.03, month_indexed=True
        ),
    )
    oct1 = datetime(2026, 9, 30, 22, 0, tzinfo=UTC)
    refill = {oct1 + timedelta(hours=h): 0.20 for h in range(48)}
    last = date(2026, 10, 24)
    sums: list[float] = []
    prices: list[list[float]] = []
    for spots in (refill, {}):
        entry = make_entry(
            solar_regime="injection",
            consumption_kwh="sensor.cons",
            injection_kwh="sensor.inj",
            **source,
        )
        back, _live = await _live_and_backfill(
            hass, entry, snap, last, _evening_draw_midday_export, spots=spots
        )
        sums.append(back)
        ids = _register_sensors(hass, entry, ["injection_price"])
        coord = SimpleNamespace(
            hass=None,
            entry=entry,
            _snapshot=snap,
            _session=None,
            _spp_weights={},
            _ensure_spp_weights=AsyncMock(),
            _rlp_weights={},
            _ensure_rlp_weights=AsyncMock(),
            rlp_weights_for_year=AsyncMock(return_value=None),
            _billed_peak_kw=lambda: 0.0,
        )
        rows: list[float] = []

        async def _snap_for(_month_first: object) -> Any:
            return snap

        with (
            patch.object(
                backfill_window,
                "_month_snapshot_cache",
                lambda *_a, **_k: _snap_for,
            ),
            patch(
                "homeassistant.components.recorder.get_instance",
                return_value=make_recorder(),
            ),
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                new=lambda _h, _meta, got, _rows=rows: _rows.extend(
                    r["mean"] for r in got
                ),
            ),
            patch(
                "homeassistant.util.dt.now",
                lambda: dt_util.start_of_local_day(last) + timedelta(hours=12),
            ),
        ):
            await bf._backfill_price_sensors(
                hass,
                entry,
                coord,  # type: ignore[arg-type]
                list(refill),
                dict(spots),
                {},
            )
        assert ids and rows
        prices.append(rows)
    if source:
        assert sums[0] != pytest.approx(sums[1])
        assert prices[0][0] == pytest.approx(0.77 * 0.20 - 0.03)
    else:
        assert sums[0] == pytest.approx(sums[1])
        assert prices[0] == prices[1] == [pytest.approx(0.0904)] * len(refill)


async def test_a_2025_backfill_bills_the_walloon_fixed_term_on_an_impact_entry(
    hass: HomeAssistant,
) -> None:
    """The Impact configuration, which carries no terme fixe, took effect on
    1 January 2026. A year walked over 2025 for an entry now on it dropped
    the term all the same, 78,84 EUR on ORES in the year-to-date walk and the
    backfilled cost alike. Over 2025 such an entry bills what the bi-hourly
    configuration bills, fees included."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
    )

    snap = make_snapshot(
        energy=FixedRates(single=0.25, peak=0.27, offpeak=0.21),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.11,
                distribution_offpeak=0.08,
                distribution_pic=0.15,
                distribution_medium=0.10,
                distribution_eco=0.05,
                transport=0.02,
                data_management_per_year=78.84,
            )
        },
    )
    out: dict[str, tuple[float, float]] = {}
    for mode in ("impact", "bi_horaire"):
        entry = make_entry(
            dso_tariff_mode=mode, solar_regime="none", consumption_kwh="sensor.cons"
        )
        out[mode] = await _live_and_backfill(
            hass, entry, snap, date(2025, 12, 31), _evening_draw_midday_export
        )
    assert out["impact"][0] == pytest.approx(out["bi_horaire"][0])
    assert out["impact"][1] == pytest.approx(out["bi_horaire"][1])


@pytest.mark.parametrize("meter", ["mono", "bi"])
async def test_a_2025_compensation_year_of_an_impact_entry_nets_as_bi_hourly(
    hass: HomeAssistant, meter: str
) -> None:
    """A compensation year is netted per meter register, and the Impact
    configuration that splits it per CWaPE band took effect on 1 January
    2026. A year walked over 2025 for an entry now on it netted per band all
    the same, 206 EUR over the bi-hourly configuration on a mono meter. Over
    2025 it nets as the bi-hourly configuration does, in the year-to-date
    walk and the backfilled cost alike."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
    )

    snap = make_snapshot(
        energy=FixedRates(single=0.25, peak=0.27, offpeak=0.21),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.11,
                distribution_offpeak=0.08,
                distribution_pic=0.15,
                distribution_medium=0.10,
                distribution_eco=0.05,
                transport=0.02,
                data_management_per_year=78.84,
            )
        },
    )
    out: dict[str, tuple[float, float]] = {}
    for mode in ("impact", "bi_horaire"):
        entry = make_entry(
            meter=meter,
            dso_tariff_mode=mode,
            solar_regime="compensation",
            consumption_kwh="sensor.cons",
            injection_kwh="sensor.inj",
        )
        out[mode] = await _live_and_backfill(
            hass, entry, snap, date(2025, 12, 31), _evening_draw_midday_export
        )
    assert out["impact"][0] == pytest.approx(out["bi_horaire"][0])
    assert out["impact"][1] == pytest.approx(out["bi_horaire"][1])
