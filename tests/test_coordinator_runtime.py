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

"""Tests for force-refresh and the stale-snapshot repair issue."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import ANY, AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

from custom_components.be_electricity_prices import snapshot_resolve
from custom_components.be_electricity_prices.api import (
    EntsoeAuthError,
    EntsoeError,
)
from custom_components.be_electricity_prices.const import (
    DOMAIN,
    WELCOME_CREDIT_ANNIVERSARY,
)
from custom_components.be_electricity_prices.coordinator import (
    BePricesCoordinator,
)
from custom_components.be_electricity_prices.coordinator_issues import (
    _successor_for,
)
from custom_components.be_electricity_prices.markdown_text import escape_markdown
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    InjectionRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    CardNotReadableError,
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.snapshot_codec import (
    _SNAPSHOT_SCHEMA_VERSION,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.snapshot_months import (
    _archived_card_from_github,
)
from custom_components.be_electricity_prices.snapshot_resolve import _resolve_snapshot
from custom_components.be_electricity_prices.snapshot_store import (
    FailedFetch,
    _monthly_fetched_at,
    _monthly_snapshots,
    _shared_failed_fetches,
    _shared_lock,
    _shared_snapshots,
    evict_shared_caches,
)
from tests import (
    FIXTURES,
    dats24_leaving,
    let_the_fetch_interval_pass,
    make_entry,
    make_snapshot,
    make_stub_extractor,
)
from tests.harness import MockConfigEntry

_SPOTS = "custom_components.be_electricity_prices.coordinator_spots"
_API = "custom_components.be_electricity_prices.api"


async def _smard_is_down(
    _self: Any,
    _start: datetime,
    _end: datetime,
    *,
    quarter_hourly: bool = False,
) -> dict[datetime, float]:
    """Keeps SMARD off the network in a test that stubs energy-charts alone."""
    raise EntsoeError("SMARD disabled for this test")


_COORD = "custom_components.be_electricity_prices.coordinator"


def _entry() -> MockConfigEntry:
    return make_entry()


@contextmanager
def _patch_spot_fetch(fake_fetch: Any) -> Iterator[None]:
    """Answer BOTH day-ahead paths with one ``fetch_day_ahead``-shaped fake.

    The live tick calls ``fetch_day_ahead_or_fallback``; the historical walk
    drives ``EntsoeClient`` directly and hands whatever it could not answer to
    the keyless fallback in a single request afterwards. The fake stands in for
    the ENTSO-E leg of both, so a test controls exactly what it did before.

    The keyless leg is stubbed to fail rather than left alone: it keeps the
    real endpoint off the network when the fake raises, and it keeps a raising
    fake meaning what it has always meant here -- no prices for that window.
    """

    async def _wrapper(
        _api_key: str,
        _session: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> tuple[dict[datetime, float], str]:
        return await fake_fetch(start, end, quarter_hourly=quarter_hourly), "entsoe"

    async def _method(
        _self: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        return await fake_fetch(start, end, quarter_hourly=quarter_hourly)

    async def _no_fallback(
        _self: Any,
        _start: datetime,
        _end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        raise EntsoeError("keyless fallback disabled for this test")

    with (
        patch(_SPOTS + ".fetch_day_ahead_or_fallback", _wrapper),
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _method),
        patch(_API + ".EnergyChartsClient.fetch_day_ahead", _no_fallback),
        patch(_API + ".SmardClient.fetch_day_ahead", _no_fallback),
    ):
        yield


async def test_ensure_historical_spots_anchors_on_local_day(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The dynamic YTD spot backfill must anchor day boundaries on local
    midnight (in UTC), matching the recorder window. In winter Brussels
    is UTC+1, so local Jan 1 00:00 == Dec 31 23:00 UTC; a UTC-midnight
    anchor would skip that hour and never credit the first hour of the
    local year. Verify the first fetch window starts at the local Jan 1
    boundary."""
    freezer.move_to("2026-01-10 12:00:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    captured: list[tuple[datetime, datetime]] = []

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        captured.append((start, end))
        return {}

    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 3))

    assert captured
    # Local Jan 1 00:00 CET = 2025-12-31 23:00 UTC, not 2026-01-01 00:00 UTC.
    assert captured[0][0] == datetime(2025, 12, 31, 23, 0, tzinfo=UTC)


async def test_month_mean_does_not_overweight_a_quarter_hourly_today(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The two halves of a month mean need not be on the same grid.

    The persisted cache is hourly by construction; today's freshly fetched
    curve is whatever the contract settles on, which for a quarter-hourly one
    is four keys an hour. Averaging the union unweighted counted today four
    times over against every other day of the month, so the flat monthly rate
    was dragged toward whichever day the dialog happened to be opened on."""

    freezer.move_to("2026-08-15 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    # Fourteen earlier days of the month cached hourly at 0.10.
    for day in range(1, 15):
        base = datetime(2026, 8, day, 0, 0, tzinfo=UTC)
        for h in range(24):
            coord._historical_spots[base + timedelta(hours=h)] = 0.10

    # Today, quarter-hourly, at a very different level.
    today_q: dict[datetime, float] = {}
    base = datetime(2026, 8, 15, 0, 0, tzinfo=UTC)
    for slot in range(24 * 4):
        today_q[base + timedelta(minutes=15 * slot)] = 0.30

    # The same day handed over as 24 hourly keys is the control: which grid
    # the curve arrives on must not change what the month averaged to.
    today_h = {base + timedelta(hours=h): 0.30 for h in range(24)}

    as_quarters = coord._monthly_spot_mean(2026, 8, today_q)
    as_hours = coord._monthly_spot_mean(2026, 8, today_h)
    assert as_quarters is not None and as_hours is not None
    assert as_quarters == pytest.approx(as_hours)
    # And the answer is the hourly one, not today counted four times over:
    # 336 h at 0.10 plus today's 22 in-month hours at 0.30 is 0.1123, while
    # weighting today's 88 in-month slots against them gives 0.1415.
    assert as_quarters == pytest.approx(0.1123, abs=1e-4)


async def test_ensure_historical_spots_requests_the_contract_grid(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The replay must be priced off the series the contract settles on.

    ENTSO-E publishes Belgium as two products, a PT60M and a PT15M series for
    the same delivery period, and parse_day_ahead_xml refuses to blend them:
    hourly mode takes the hourly product, quarter mode the 15-minute one. This
    fetch omitted the flag, so a quarter-hourly contract replayed its whole
    year off a different auction than the one its live price came from, while
    the live fetch asked for the right grid all along."""

    freezer.move_to("2026-01-10 12:00:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)

    async def _ask(quarter: bool) -> list[bool]:
        coord = BePricesCoordinator(hass, entry)
        coord._snapshot = make_snapshot(
            energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=quarter)
        )
        seen: list[bool] = []

        async def _fake_fetch(
            start: datetime, end: datetime, *, quarter_hourly: bool = False
        ) -> dict[datetime, float]:
            seen.append(quarter_hourly)
            return {}

        with _patch_spot_fetch(_fake_fetch):
            await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 3))
        return seen

    assert await _ask(True) == [True]
    # And an hourly-billed dynamic contract still gets the hourly product.
    assert await _ask(False) == [False]


async def test_ensure_historical_spots_stores_quarters_by_hour(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A 15-minute response is cached as one price per clock hour, on the mean.

    The recorder only keeps hourly consumption, so an hour is the finest thing
    a replay can price, and every reader of this cache (the year-to-date walk,
    the backfill, the 20-of-24 completeness test, the persisted form) assumes
    one key per hour. The mean is exact for every formula that is linear in
    the spot, so pricing the hour's mean equals replaying each quarter against
    a quarter of that hour's kWh. A floored feed-in formula is the one that is
    not, and it keeps a sibling cache; this contract has no floor, so it must
    grow nothing."""

    freezer.move_to("2026-01-10 12:00:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True)
    )
    hour = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    ramp = {
        hour: 0.05,
        hour + timedelta(minutes=15): 0.15,
        hour + timedelta(minutes=30): 0.25,
        hour + timedelta(minutes=45): 0.35,
    }

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        return dict(ramp)

    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))

    assert [k for k in coord._historical_spots if k.minute or k.second] == []
    assert coord._historical_spots[hour] == pytest.approx(0.20)
    assert coord._historical_spot_quarters == {}


def _floored_quarter_entry() -> MockConfigEntry:
    """An expert custom entry that bills per quarter-hour and floors its
    feed-in formula, the one shape whose hour is not priced by its mean."""
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "custom",
            "contract": "custom_dynamic",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "dynamic",
            "solar_regime": "injection",
            "api_key": "test-token",
        },
    )


def _floored_quarter_snapshot() -> Any:
    return make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True),
        injection=InjectionRates(
            factor=1.0, base=0.0, current=None, floor_at_zero=True
        ),
    )


async def test_ensure_historical_spots_caches_quarters_for_a_floored_entry(
    hass: HomeAssistant, freezer: Any
) -> None:
    """max() is convex, so the hour mean does not price a floored feed-in
    formula: the hour is worth the mean of its quarters' floored rates, which
    only the quarters themselves can answer.

    Kept beside the hourly mean rather than instead of it, so every other
    reader of the cache is untouched."""
    freezer.move_to("2026-01-10 12:00:00+01:00")
    entry = _floored_quarter_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = _floored_quarter_snapshot()
    hour = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    ramp = {
        hour: 0.05,
        hour + timedelta(minutes=15): 0.15,
        hour + timedelta(minutes=30): 0.25,
        hour + timedelta(minutes=45): 0.35,
    }

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        return dict(ramp)

    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))

    assert coord._historical_spot_quarters[hour] == [0.05, 0.15, 0.25, 0.35]
    # The hourly mean is still there and still the mean of those slots.
    assert coord._historical_spots[hour] == pytest.approx(0.20)


async def test_the_tick_hands_the_quarter_cache_to_the_year_cost(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The one line that carries the whole fix to the number the user reads.

    Everything under it can be right and current_year_cost still credit the
    hour mean, because the year-to-date walk only sees the slots if the tick
    passes them."""
    freezer.move_to("2026-07-01 10:30:00+00:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "custom",
            "contract": "custom_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "injection",
            "api_key": "TESTKEY",
        },
        title="Custom floored quarter-hourly",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = _floored_quarter_snapshot()
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
        return_value={datetime(2026, 7, 1, h, tzinfo=UTC): 0.30 for h in range(24)}
    )
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._historical_spot_quarters = {
        datetime(2026, 1, 6, 13, tzinfo=UTC): [-0.060, -0.020, 0.010, 0.050]
    }
    spy = AsyncMock(return_value=0.0)
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            spy,
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        await coord._update_body()

    assert spy.await_args is not None
    assert spy.await_args.kwargs["spot_quarters"] is coord._historical_spot_quarters


async def test_quarters_are_dropped_when_the_entry_stops_needing_them(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Unticking the quarter-hourly box or the floor leaves the supplier,
    contract and region alone, which is all the reload gate looks at.

    So a cached year would be restored and re-persisted for the life of the
    entry, and the replay would go on crediting those hours per slot while the
    injection_price sensor beside it credits the hour: the very divergence the
    cache was added to remove, pointing the other way."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = _floored_quarter_entry()
    entry.add_to_hass(hass)
    hour = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)

    async def _after(snapshot: Any, api_key: str | None) -> dict[datetime, list[float]]:
        coord = BePricesCoordinator(hass, entry)
        coord._snapshot = snapshot
        coord._historical_spot_quarters = {hour: [0.05, 0.15, 0.25, 0.35]}
        coord._historical_spots = {hour: 0.20}
        coord._complete_spot_days = {date(2026, 1, 1)}
        with _patch_spot_fetch(AsyncMock(return_value={})):
            await coord._ensure_historical_spots(
                date(2026, 1, 1), date(2026, 1, 1), api_key
            )
        return coord._historical_spot_quarters

    hourly_billed = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0),
        injection=InjectionRates(
            factor=1.0, base=0.0, current=None, floor_at_zero=True
        ),
    )
    assert await _after(hourly_billed, "test-token") == {}
    # An entry with no key still replays what is cached, so the drop cannot
    # sit below the key check.
    assert await _after(hourly_billed, None) == {}
    # And an entry that still needs them keeps them.
    assert await _after(_floored_quarter_snapshot(), "test-token") != {}


async def test_a_complete_hourly_day_is_refetched_when_its_quarters_are_missing(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The upgrade path. An affected entry already holds 24 hourly spots a
    day, and a day holding 20 of 24 is never re-fetched, so without measuring
    coverage against the cache the entry actually replays from, the quarters
    would stay empty for the rest of the year."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = _floored_quarter_entry()
    entry.add_to_hass(hass)
    day_start = datetime(2025, 12, 31, 23, 0, tzinfo=UTC)
    seeded = {day_start + timedelta(hours=h): 0.05 for h in range(24)}

    async def _fetches(snapshot: Any) -> int:
        coord = BePricesCoordinator(hass, entry)
        coord._snapshot = snapshot
        coord._historical_spots = dict(seeded)
        calls = 0

        async def _fake_fetch(
            start: datetime, end: datetime, *, quarter_hourly: bool = False
        ) -> dict[datetime, float]:
            nonlocal calls
            calls += 1
            return {
                start + timedelta(hours=h, minutes=15 * q): 0.05
                for h in range(24)
                for q in range(4)
            }

        with _patch_spot_fetch(_fake_fetch):
            await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
            after_fill = calls
            # Now that the quarters are cached the day is covered again.
            await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
            assert calls == after_fill
        return calls

    assert await _fetches(_floored_quarter_snapshot()) == 1
    # An entry that replays off the hourly mean sees the seeded day as
    # complete and fetches nothing, exactly as it always did.
    assert (
        await _fetches(
            make_snapshot(
                energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True)
            )
        )
        == 0
    )


async def test_a_day_found_complete_on_the_hourly_cache_is_re_measured_once_quarters_are_wanted(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The complete-day shortcut remembered a verdict taken against the hourly
    cache. When the card gained a floor mid-year the entry started wanting the
    quarter cache, but the shortcut kept answering 24 for the day, so the
    quarters were never fetched and the floored credit replayed off the
    hourly mean until the next restart."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = _floored_quarter_entry()
    entry.add_to_hass(hass)
    day_start = datetime(2025, 12, 31, 23, 0, tzinfo=UTC)
    coord = BePricesCoordinator(hass, entry)
    coord._historical_spots = {day_start + timedelta(hours=h): 0.05 for h in range(24)}
    calls = 0

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        nonlocal calls
        calls += 1
        return {
            start + timedelta(hours=h, minutes=15 * q): 0.05
            for h in range(24)
            for q in range(4)
        }

    # An unfloored formula walks off the hourly cache and finds the day whole.
    coord._snapshot = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True)
    )
    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
    assert calls == 0 and date(2026, 1, 1) in coord._complete_spot_days

    # The card gains a floor: the same coordinator now wants the quarters.
    coord._snapshot = _floored_quarter_snapshot()
    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
    assert calls == 1
    assert len(coord._historical_spot_quarters) == 24


async def test_ensure_historical_spots_skips_permanently_short_day(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A stable past day that ENTSO-E only ever returns < 20 hours for
    must not be re-fetched on every tick: after one short fetch it is
    marked and skipped until the TTL expires."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    calls: list[tuple[datetime, datetime]] = []

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        calls.append((start, end))
        # Only five hours come back -> the day stays short (< 20).
        return {start + timedelta(hours=h): 0.05 for h in range(5)}

    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
        first = len(calls)
        assert date(2026, 1, 1) in coord._spot_day_retry_at
        # Second call within the TTL must not re-fetch the short day.
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
        assert len(calls) == first
        # A permanently short day is never recorded as complete.
        assert date(2026, 1, 1) not in coord._complete_spot_days


async def test_ensure_historical_spots_backs_off_after_a_rejected_key(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A refused key must not re-pull the whole year on every tick.

    A failed fetch leaves each day exactly as short as it was, and the
    short-day marker was only written after a SUCCESSFUL fetch, so a revoked
    token or an exhausted daily quota re-requested every week-chunk of the
    year on every hourly tick and logged a warning for each.

    The two classes still part company at the fallback. A rejected credential
    has to keep raising its Repairs card, so the keyless source is never asked
    for it; a timeout or a 5xx is exactly what that source is there for, and
    the days come back filled with nothing left to retry. A window NEITHER
    source could serve is held by the shorter outage TTL instead --
    test_a_window_neither_source_could_serve_is_not_re_walked_hourly."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)

    async def _keyless_answered(
        _self: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        hours = int((end - start).total_seconds() // 3600)
        return {start + timedelta(hours=h): 0.05 for h in range(hours)}

    async def _refuse(exc: Exception) -> tuple[int, bool]:
        """Re-fetches on the next tick, and whether the keyless leg filled it."""
        coord = BePricesCoordinator(hass, entry)
        calls = 0

        async def _entsoe_refuses(
            _self: Any,
            start: datetime,
            end: datetime,
            *,
            quarter_hourly: bool = False,
        ) -> dict[datetime, float]:
            nonlocal calls
            calls += 1
            raise exc

        with (
            patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _entsoe_refuses),
            patch(_API + ".EnergyChartsClient.fetch_day_ahead", _keyless_answered),
            patch(_API + ".SmardClient.fetch_day_ahead", _smard_is_down),
        ):
            await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 3))
            first = calls
            assert first > 0
            await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 3))
        return calls - first, bool(coord._historical_spots)

    refetched, filled = await _refuse(EntsoeAuthError("rejected"))
    assert refetched == 0, "a revoked token must not re-pull the year every tick"
    assert not filled, "and must not be papered over by the keyless source"

    # A window ENTSO-E holds nothing for is answered by the keyless source as
    # an outage is: the live price of that day already came from it.
    for error in ("timeout", "no data (999 No matching data found)"):
        refetched, filled = await _refuse(EntsoeError(error))
        assert filled, "a 5xx is what the keyless source is there for"
        assert refetched == 0, "a filled day is not short: nothing to retry"


@pytest.mark.parametrize(
    "exc",
    [
        EntsoeError("no data (999 " + "x" * 100_000 + ")"),
        EntsoeError("malformed timeInterval timestamp '" + "x" * 100_000 + "'"),
    ],
    ids=["acknowledgement reason", "document that did not read"],
)
async def test_a_historical_spot_failure_is_logged_cut(
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    """ENTSO-E's reason and the document it could not read are quoted in its
    error, as long as the answer makes them. last_error is cut where it is
    kept; the warnings of the historical walk logged them whole."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _entsoe_fails(
        _self: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        raise exc

    with (
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _entsoe_fails),
        patch(_API + ".EnergyChartsClient.fetch_day_ahead", _smard_is_down),
        patch(_API + ".SmardClient.fetch_day_ahead", _smard_is_down),
        caplog.at_level(logging.WARNING, logger=_SPOTS),
    ):
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 3))
    logged = [r for r in caplog.records if r.name == _SPOTS]
    assert logged
    assert all(len(r.getMessage()) < 1200 for r in logged)


async def test_a_day_entsoe_answers_short_is_completed_from_the_fallback(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A stable past day ENTSO-E answers with a gap was only ever asked of
    ENTSO-E again, so a gap at the source left those hours unpriced for the
    year although energy-charts holds the same auction. The fallback fills
    only the missing hours: ENTSO-E stays the source of record."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    day_start = dt_util.start_of_local_day(date(2026, 8, 20)).astimezone(UTC)
    missing = {day_start + timedelta(hours=h) for h in range(10, 24)}
    calls: list[tuple[datetime, datetime]] = []

    async def _entsoe_short(
        _self: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        hours = int((end - start).total_seconds() // 3600)
        slots = (start + timedelta(hours=h) for h in range(hours))
        return {slot: 0.10 for slot in slots if slot not in missing}

    async def _keyless(
        _self: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        calls.append((start, end))
        hours = int((end - start).total_seconds() // 3600)
        return {start + timedelta(hours=h): 0.20 for h in range(hours)}

    with (
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _entsoe_short),
        patch(_API + ".EnergyChartsClient.fetch_day_ahead", _keyless),
        patch(_API + ".SmardClient.fetch_day_ahead", _smard_is_down),
    ):
        await coord._ensure_historical_spots(date(2026, 8, 20), date(2026, 8, 21))

    assert len(calls) == 1, "one keyless request for the gap"
    day = [day_start + timedelta(hours=h) for h in range(24)]
    assert all(hour in coord._historical_spots for hour in day)
    assert coord._historical_spots[day_start] == 0.10, "ENTSO-E's hours are kept"
    assert coord._historical_spots[day_start + timedelta(hours=12)] == 0.20
    assert date(2026, 8, 20) not in coord._spot_day_retry_at


async def test_the_backfill_falls_through_to_smard(
    hass: HomeAssistant, freezer: Any
) -> None:
    """ENTSO-E down and energy-charts refusing: the days still come from
    SMARD, one request each for the index and the weeks, rather than being
    held back for the outage TTL."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    day_start = dt_util.start_of_local_day(date(2026, 8, 20)).astimezone(UTC)

    async def _entsoe_is_down(
        _self: Any,
        _start: datetime,
        _end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        raise EntsoeError("ENTSO-E HTTP 503")

    async def _rate_limited(
        _self: Any,
        _start: datetime,
        _end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        raise EntsoeError("energy-charts HTTP 429: rate limited")

    async def _smard(
        _self: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        hours = int((end - start).total_seconds() // 3600)
        return {start + timedelta(hours=h): 0.30 for h in range(hours)}

    with (
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _entsoe_is_down),
        patch(_API + ".EnergyChartsClient.fetch_day_ahead", _rate_limited),
        patch(_API + ".SmardClient.fetch_day_ahead", _smard),
    ):
        await coord._ensure_historical_spots(date(2026, 8, 20), date(2026, 8, 21))

    day = [day_start + timedelta(hours=h) for h in range(24)]
    assert [coord._historical_spots.get(hour) for hour in day] == [0.30] * 24
    assert date(2026, 8, 20) not in coord._spot_day_retry_at


async def test_ensure_historical_spots_records_and_skips_complete_days(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A local day holding >= 20 cached spot hours is recorded complete and
    is neither re-fetched nor re-scanned on later ticks."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    calls: list[tuple[datetime, datetime]] = []

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        calls.append((start, end))
        # A full local day: 24 hours from the local-midnight anchor.
        return {start + timedelta(hours=h): 0.05 for h in range(24)}

    with _patch_spot_fetch(_fake_fetch):
        # First pass fetches to fill the empty day.
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
        assert len(calls) == 1
        # The next pass sees the full day, records it complete, no re-fetch.
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
        assert date(2026, 1, 1) in coord._complete_spot_days
        assert len(calls) == 1
        # Once complete the day is skipped: dropping its cached hours does not
        # trigger a rescan-driven re-fetch.
        for h in range(24):
            coord._historical_spots.pop(
                datetime(2025, 12, 31, 23, tzinfo=UTC) + timedelta(hours=h), None
            )
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 1, 1))
        assert len(calls) == 1


@pytest.mark.parametrize(
    "energy",
    [FixedRates(single=0.18), DynamicRates(factor=1.0, base=0.01)],
    ids=["fixed", "dynamic"],
)
async def test_build_hourly_prices_tomorrow_on_its_own_month_s_levies(
    hass: HomeAssistant, freezer: Any, energy: FixedRates | DynamicRates
) -> None:
    """On 31 December the table holds 1 January's slots, and the law steps
    the excise down on 1 January 2027 (46 to 43 EUR/MWh). They were priced on
    the card resolved for December, so the window services, which read the
    table, and an undated card's tomorrow figures carried December's excise
    on every hour of the new year."""
    from custom_components.be_electricity_prices.day_night import day_start_for
    from custom_components.be_electricity_prices.pricing import compute_breakdown

    freezer.move_to("2026-12-31 15:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    raw = make_snapshot(energy=energy)
    coord._set_snapshot(raw)
    assert coord._snapshot is not None
    start = dt_util.start_of_local_day().astimezone(UTC)
    spots = {start + timedelta(hours=h): 0.1 for h in range(48)}
    hourly = coord._build_hourly(coord._snapshot, spots)
    december = _resolve_snapshot(entry, raw, delivery_month=date(2026, 12, 1))
    january = _resolve_snapshot(entry, raw, delivery_month=date(2027, 1, 1))
    assert january.taxes.federal_excise < december.taxes.federal_excise
    assert len(hourly) == 48
    for utc, breakdown in hourly.items():
        local = dt_util.as_local(utc)
        assert breakdown == compute_breakdown(
            january if local.year == 2027 else december,
            "ores",
            "wallonia",
            local,
            spots[utc] if isinstance(energy, DynamicRates) else None,
            day_start=day_start_for(entry.data),
        )


async def test_build_hourly_covers_both_days_across_dst_seams(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The static price table must cover today + tomorrow in full on both
    DST seams. Fall-back Sunday has 25 local hours today, so a fixed
    48-slot walk left only 23 UTC slots for tomorrow and dropped its
    23:00; spring-forward has 23 local hours today. Assert the local-hour
    distribution directly (invariant I11)."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot()

    # Fall-back: today (Oct 25) has 25 local hours, tomorrow (Oct 26) 24.
    freezer.move_to("2026-10-25 12:00:00+01:00")
    hourly = coord._build_hourly(coord._snapshot, {})
    today = sorted(
        dt_util.as_local(k)
        for k in hourly
        if dt_util.as_local(k).date() == date(2026, 10, 25)
    )
    tomorrow = sorted(
        dt_util.as_local(k).hour
        for k in hourly
        if dt_util.as_local(k).date() == date(2026, 10, 26)
    )
    assert len(today) == 25
    assert tomorrow == list(range(24))  # all 24 incl the previously-dropped 23:00

    # Spring-forward: today (Mar 29) has 23 local hours, tomorrow 24.
    freezer.move_to("2026-03-29 12:00:00+02:00")
    hourly = coord._build_hourly(coord._snapshot, {})
    today = sorted(
        dt_util.as_local(k)
        for k in hourly
        if dt_util.as_local(k).date() == date(2026, 3, 29)
    )
    tomorrow = sorted(
        dt_util.as_local(k).hour
        for k in hourly
        if dt_util.as_local(k).date() == date(2026, 3, 30)
    )
    assert len(today) == 23
    assert tomorrow == list(range(24))


async def test_fetch_spot_prices_window_covers_local_day_on_dst_fallback(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Brussels fall-back Sunday (Oct 25 2026) has 25 local hours but
    a naive ``end = start + timedelta(days=N)`` only walks 24 UTC hours,
    leaving the last local hour (23:00 CET = Oct 25 22:00 UTC) outside
    the fetched window. Pin a morning hour so want_tomorrow=False and
    confirm the request reaches the actual local Oct 26 midnight."""
    freezer.move_to("2026-10-25 09:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    captured: dict[str, datetime] = {}

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        captured["start"] = start
        captured["end"] = end
        return {}

    with _patch_spot_fetch(_fake_fetch):
        await coord._fetch_spot_prices()

    # Local Oct 25 00:00 CEST = Oct 24 22:00 UTC; local Oct 26 00:00 CET
    # = Oct 25 23:00 UTC (25-hour day spans 25 UTC hours).
    assert captured["start"] == datetime(2026, 10, 24, 22, 0, tzinfo=UTC)
    assert captured["end"] == datetime(2026, 10, 25, 23, 0, tzinfo=UTC)


async def test_fetch_spot_prices_tomorrow_flag_follows_response_content(
    hass: HomeAssistant, freezer: Any
) -> None:
    """ENTSO-E publishes the day-ahead curve around 12-13 CET. An 11:00
    tick that asks for tomorrow can come back with today only; the
    cache flag must reflect what we GOT so the next hourly tick re-
    fetches once publication lands -- otherwise tomorrow's prices stay
    missing until local midnight and only an entry reload pulls them
    in (GitHub issue #29)."""
    freezer.move_to("2026-05-28 11:30:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    # 2026-05-28 00:00 CEST == 2026-05-27 22:00 UTC.
    base = datetime(2026, 5, 27, 22, 0, tzinfo=UTC)
    today_only = {base + timedelta(hours=h): 0.10 for h in range(24)}
    today_plus_tomorrow = {base + timedelta(hours=h): 0.10 for h in range(48)}

    async def _fake_pre(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        return today_only

    async def _fake_post(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        return today_plus_tomorrow

    # Pre-publication tick: response carries today only -> flag stays
    # False so the next tick will retry.
    with _patch_spot_fetch(_fake_pre):
        await coord._fetch_spot_prices()
    assert coord._spot_cache_includes_tomorrow is False

    # The False flag forces the cache check to miss on the next call,
    # mirroring the next hourly coordinator tick.
    with _patch_spot_fetch(_fake_post):
        await coord._fetch_spot_prices()
    assert coord._spot_cache_includes_tomorrow is True

    # Once True, the cache short-circuits and ENTSO-E is not re-hit.
    fetch_calls = 0

    async def _fake_should_not_run(*_a: object, **_kw: object) -> dict[datetime, float]:
        nonlocal fetch_calls
        fetch_calls += 1
        return {}

    with _patch_spot_fetch(_fake_should_not_run):
        result = await coord._fetch_spot_prices()
    assert fetch_calls == 0
    assert result == today_plus_tomorrow


async def test_a_partial_day_ahead_answer_does_not_empty_the_cache(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Yesterday's fetch left all of today in the cache as tomorrow. With
    ENTSO-E down just after midnight the keyless fallback answered for six
    hours only, and replacing the cache with that left the rest of the day
    unpriced until the 11:00 refetch. The answer now wins for the hours it
    covers and the cache keeps the rest of the window, but not yesterday."""
    freezer.move_to("2026-09-26 00:30:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    # 2026-09-26 00:00 CEST == 2026-09-25 22:00 UTC.
    today = datetime(2026, 9, 25, 22, 0, tzinfo=UTC)
    coord._spot_cache = {today + timedelta(hours=h): 0.10 for h in range(-24, 24)}
    coord._spot_cache_day = date(2026, 9, 25)
    coord._spot_cache_includes_tomorrow = True
    partial = {today + timedelta(hours=h): 0.20 for h in range(6)}

    async def _fake(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        return partial

    with _patch_spot_fetch(_fake):
        result = await coord._fetch_spot_prices()

    assert list(result) == [today + timedelta(hours=h) for h in range(24)]
    assert result == {
        **partial,
        **{today + timedelta(hours=h): 0.10 for h in range(6, 24)},
    }
    assert coord._spot_cache == result


async def test_a_day_ahead_answer_merges_no_slot_of_the_other_grid(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A cache kept from before a settlement-grid change, the curve restored
    from the store after a restart for one, is hourly, and a quarter-hour
    answer for six hours was merged over it: one day then carried quarter-hour
    slots for six hours and hourly means for the rest, two products priced as
    one curve. Only a cache on the answer's grid fills the hours it leaves."""
    freezer.move_to("2026-09-26 07:30:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    today = datetime(2026, 9, 25, 22, 0, tzinfo=UTC)
    # As _load_persistent leaves it: today's curve restored, no cache day.
    coord._spot_cache = {today + timedelta(hours=h): 0.50 for h in range(24)}
    quarters = {today + timedelta(minutes=15 * q): 0.10 for q in range(24)}

    async def _fake(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        return quarters

    with _patch_spot_fetch(_fake):
        assert await coord._fetch_spot_prices() == quarters

    # On the same grid the restored curve fills the hours the answer leaves.
    coord._spot_cache = {today + timedelta(hours=h): 0.50 for h in range(24)}
    coord._spot_cache_day = None
    hours = {today + timedelta(hours=h): 0.10 for h in range(6)}

    async def _hourly(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        return hours

    with _patch_spot_fetch(_hourly):
        result = await coord._fetch_spot_prices()
    assert result == {
        **hours,
        **{today + timedelta(hours=h): 0.50 for h in range(6, 24)},
    }


async def test_fetch_spot_prices_uses_quarter_hourly_for_quarter_contract(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A dynamic snapshot flagged ``quarter_hourly`` routes the live
    ENTSO-E fetch to the native 15-minute grid (Engie); a plain hourly
    dynamic snapshot keeps the hourly aggregate."""
    freezer.move_to("2026-05-28 09:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "engie",
            "contract": "engie_dynamic",
            "region": "flanders",
            "dso": "fluvius",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    captured: dict[str, bool] = {}

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        captured["quarter_hourly"] = quarter_hourly
        return {}

    coord._snapshot = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True)
    )
    with _patch_spot_fetch(_fake_fetch):
        await coord._fetch_spot_prices()
    assert captured["quarter_hourly"] is True

    # An hourly dynamic snapshot (the common case) keeps the aggregate.
    coord._spot_cache = {}
    coord._spot_cache_day = None
    coord._snapshot = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=False)
    )
    with _patch_spot_fetch(_fake_fetch):
        await coord._fetch_spot_prices()
    assert captured["quarter_hourly"] is False


@pytest.mark.parametrize("index", ["month_indexed", "spp_indexed"])
@pytest.mark.parametrize("source", [{}, {"api_key": "k"}])
async def test_a_contract_with_no_source_reads_no_earlier_contracts_day_ahead(
    hass: HomeAssistant, freezer: Any, index: str, source: dict[str, Any]
) -> None:
    """An entry with no day-ahead source restores none, but pricing a
    contract it switched away from fetches that contract's days with its key
    into the same cache. The two days of October before a switch on the 3rd
    then read as this contract's month: an Eneco Power Flex feed-in credited
    0,12392 EUR/kWh where its card prints 0,0904, and the year-to-date, month
    and year-end walks and the projection all on the same days. The entry's
    own contract reads none of them; one that can fetch reads its cache."""
    freezer.move_to("2026-10-24 12:00:00+02:00")
    held = {
        "supplier": "engie",
        "contract": "engie_dynamic",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "solar_regime": "injection",
        "api_key": "old-key",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_flex",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "previous_contracts": [{"until": "2026-10-03", "data": held}],
            **source,
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="eneco",
        contract="power_flex",
        energy=VariableRates(current=0.20),
        injection=InjectionRates(
            current=0.0904,
            factor=0.77,
            base=-0.03,
            month_indexed=index == "month_indexed",
            spp_indexed=index == "spp_indexed",
        ),
    )
    # What pricing the earlier contract leaves: its days, up to the switch.
    oct1 = datetime(2026, 9, 30, 22, 0, tzinfo=UTC)
    refill = {oct1 + timedelta(hours=h): 0.20 for h in range(48)}
    coord._historical_spots = dict(refill)
    coord._spp_weights = {(h.month, h.day, h.hour): 1.0 for h in refill}
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]
    coord._price_previous = AsyncMock()  # type: ignore[method-assign]
    walk = AsyncMock(return_value=0.0)
    projection = AsyncMock(return_value=None)

    async def _down(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        return dict(refill)

    with (
        _patch_spot_fetch(_down),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            walk,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_projected_year_cost",
            projection,
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    if source:
        # The cache is the entry's own: the month's two days are its mean.
        assert data.injection_price_eur_per_kwh == pytest.approx(0.77 * 0.20 - 0.03)
        assert all(c.kwargs["historical_spots"] == refill for c in walk.call_args_list)
    else:
        assert data.injection_price_eur_per_kwh == pytest.approx(0.0904)
        assert walk.call_args_list
        assert all(c.kwargs["historical_spots"] == {} for c in walk.call_args_list)
        assert projection.call_args.kwargs["spots"] == {}


async def test_a_feed_in_credited_per_quarter_hour_is_shown_per_quarter_hour(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Bolt's fixed cards credit the feed-in per quarter-hour ("l'injection
    par quart d'heure est multipliee par la valeur Belpex pour ce quart
    d'heure") on an energy leg priced on no spot at all. The live curve was
    fetched on the energy leg's grid, hourly, so injection_price and its
    arrays showed each hour's mean of the four quarters the card credits.
    The price table stays hourly; the feed-in follows its own quarters."""
    from custom_components.be_electricity_prices.const import (
        RESOLUTION_HOURLY,
        RESOLUTION_QUARTER,
    )
    from custom_components.be_electricity_prices.sensor_values import (
        _current_injection,
    )

    freezer.move_to("2026-10-23 10:30:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "bolt",
            "contract": "bolt_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="bolt",
        contract="bolt_fix",
        injection=InjectionRates(
            current=0.0531, factor=0.94, base=-0.01133, slot_indexed=True
        ),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    captured: dict[str, bool] = {}

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        captured["quarter_hourly"] = quarter_hourly
        step = timedelta(minutes=15 if quarter_hourly else 60)
        prices: dict[datetime, float] = {}
        when = start
        while when < end:
            # Every quarter its own price, so an hour's mean is none of them.
            prices[when] = 0.05 + (when - start) / timedelta(minutes=15) / 1000
            when += step
        return prices

    with (
        _patch_spot_fetch(_fake_fetch),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    assert captured["quarter_hourly"] is True
    assert data.resolution == RESOLUTION_HOURLY
    assert data.injection_resolution == RESOLUTION_QUARTER
    now = datetime(2026, 10, 23, 8, 30, tzinfo=UTC)
    spot = coord._spot_cache[now]
    assert _current_injection(data) == pytest.approx(0.94 * spot - 0.01133)
    assert data.injection_price_eur_per_kwh == pytest.approx(0.94 * spot - 0.01133)
    assert len([s for s in data.injection_hourly if s.date() == now.date()]) > 24


@pytest.mark.parametrize(
    ("energy", "follows"),
    [(DynamicRates(factor=1.02, base=0.0049), True), (FixedRates(single=0.18), False)],
    ids=["dynamic", "fixed"],
)
async def test_a_dynamic_card_keeps_tomorrow_on_its_last_day(
    hass: HomeAssistant, freezer: Any, energy: Any, follows: bool
) -> None:
    """Issue #146: on 31 October 2026 energie.be had not published its
    November card, and with the day-ahead curve for 1 November out its
    Dynamisch entries still showed no tomorrow, prices or feed-in, though
    from midnight the October card prices the day anyway. The tick says
    which legs follow the spot, and those keep their tomorrow; a fixed
    card's forward-filled rates for a month not published stay hidden."""
    from custom_components.be_electricity_prices.binary_sensor import _has_tomorrow
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from custom_components.be_electricity_prices.sensor_values import (
        _split_injection_today_tomorrow,
        _split_today_tomorrow,
    )

    freezer.move_to("2026-10-31 14:30:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "energiebe",
            "contract": "energiebe_dynamic",
            "region": "flanders",
            "dso": "fluvius_limburg",
            "meter": "dynamic",
            "solar_regime": "injection",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="energiebe",
        contract="energiebe_dynamic",
        energy=energy,
        dsos={"fluvius_limburg": DsoOverlay(distribution_single=0.05, transport=0.0)},
        injection=InjectionRates(current=0.0795, factor=1.01, base=-0.0098),
        publication_label="oktober 2026",
        valid_until=date(2026, 10, 31),
    )
    coord._snapshot_fetched_at = dt_util.utcnow()
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        step = timedelta(minutes=15 if quarter_hourly else 60)
        prices: dict[datetime, float] = {}
        when = start
        while when < end:
            prices[when] = 0.08
            when += step
        return prices

    with (
        _patch_spot_fetch(_fake_fetch),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    assert data.snapshot_valid_until == date(2026, 10, 31)
    assert data.snapshot_stale is False
    assert data.energy_follows_spot is follows
    assert data.injection_follows_spot is follows
    # The table holds 1 November either way: the curve, or the fixed card's
    # rates carried forward.
    assert any(dt_util.as_local(s).date() == date(2026, 11, 1) for s in data.hourly)
    assert _has_tomorrow(data) is follows
    assert len(_split_today_tomorrow(data)[1]) == (24 if follows else 0)
    assert len(_split_injection_today_tomorrow(data)[1]) == (24 if follows else 0)


async def test_the_spot_grid_follows_the_leg_the_tick_prices_on(
    hass: HomeAssistant, freezer: Any
) -> None:
    """LifePowr was a quarter-hourly dynamic product until May 2026 and a
    monthly Belpex_RLP one from June. An entry on the May cohort prices its
    energy on that month's leg, quarter-hourly, while the current card is
    monthly, and the live fetch read its grid off the card: 24 hourly slots
    under a table published as PT15M, so current_price was unknown one
    quarter of every hour and showed the next hour's price another. The grid
    has to follow the leg the tick prices on."""
    from custom_components.be_electricity_prices.cohort import _CohortLegs
    from custom_components.be_electricity_prices.const import RESOLUTION_QUARTER
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "trevion",
            "contract": "lifepowr",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "dynamic",
            "api_key": "test-token",
            "contract_start_date": "2026-05-10",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="trevion",
        contract="lifepowr",
        energy=SpotMonthlyRates(factor=1.0, base=0.01),
        dsos={"fluvius_antwerpen": DsoOverlay(distribution_single=0.05, transport=0.0)},
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    freezer.move_to("2026-09-16 10:30:00+02:00")
    captured: dict[str, bool] = {}

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        captured["quarter_hourly"] = quarter_hourly
        step = timedelta(minutes=15 if quarter_hourly else 60)
        prices: dict[datetime, float] = {}
        when = start
        while when < end:
            prices[when] = 0.10
            when += step
        return prices

    async def _cohort(*_a: object, **_k: object) -> _CohortLegs:
        return _CohortLegs(
            energy=DynamicRates(factor=1.06, base=0.01378, quarter_hourly=True),
            injection=None,
        )

    with (
        _patch_spot_fetch(_fake_fetch),
        patch(
            "custom_components.be_electricity_prices.coordinator_tick._cohort_legs",
            new=_cohort,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    assert captured["quarter_hourly"] is True
    assert data.resolution == RESOLUTION_QUARTER
    assert len(data.hourly) == 96


async def test_a_cached_curve_on_the_other_grid_is_fetched_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The day's curve is cached after the first fetch, but the grid it was
    fetched on can stop matching the leg: a monthly card that turns
    quarter-hourly after midnight. Serving the hourly curve kept the quarter
    leg on hourly keys for the rest of the day."""
    freezer.move_to("2026-10-13 15:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    day0 = dt_util.start_of_local_day().astimezone(UTC)
    coord._spot_cache = {day0 + timedelta(hours=h): 0.10 for h in range(48)}
    coord._spot_cache_day = dt_util.now().date()
    coord._spot_cache_includes_tomorrow = True
    coord._snapshot = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True)
    )
    captured: dict[str, bool] = {}

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        captured["quarter_hourly"] = quarter_hourly
        return {start + timedelta(minutes=15 * n): 0.20 for n in range(4 * 48)}

    with _patch_spot_fetch(_fake_fetch):
        got = await coord._fetch_spot_prices()

    assert captured.get("quarter_hourly") is True, "the hourly curve was served"
    assert {slot.minute for slot in got} == {0, 15, 30, 45}


async def test_a_quarter_leg_on_an_hourly_stand_in_publishes_an_hourly_table(
    hass: HomeAssistant, freezer: Any
) -> None:
    """During an outage with no curve of its own cached, a quarter-hourly
    entry prices off the persisted hourly cache. Publishing that table as
    PT15M put the 15-minute slot lookup over hourly keys: current_price was
    unknown at half past and showed the next hour's price at a quarter to."""
    from custom_components.be_electricity_prices.const import RESOLUTION_HOURLY
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from custom_components.be_electricity_prices.sensor_values import (
        _current_field,
    )

    freezer.move_to("2026-10-13 10:30:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True),
        dsos={"ores": DsoOverlay(distribution_single=0.05, transport=0.0)},
    )
    day0 = dt_util.start_of_local_day().astimezone(UTC)
    coord._historical_spots = {
        day0 + timedelta(hours=h): 0.10 + h / 1000 for h in range(24)
    }
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]

    async def _down(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        raise EntsoeError("ENTSO-E HTTP 503")

    with (
        _patch_spot_fetch(_down),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    assert data.resolution == RESOLUTION_HOURLY
    ten = data.hourly[day0 + timedelta(hours=10)].all_in
    assert _current_field("all_in")(data) == ten


async def test_force_refresh_drops_caches_and_requests_update(
    hass: HomeAssistant,
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    sentinel = object()
    coord._snapshot_fetched_at = sentinel  # type: ignore[assignment]
    coord._spot_cache = {object(): 0.10}  # type: ignore[dict-item]
    coord._spot_cache_day = date(2026, 4, 29)
    coord._spot_cache_includes_tomorrow = True
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    await coord.async_force_refresh()

    # fetched_at is intentionally preserved so _save_persistent can
    # still write the cached snapshot if the forced refresh fails.
    assert coord._snapshot_fetched_at is sentinel
    assert coord._force_refresh is True
    assert coord._spot_cache == {}
    assert coord._spot_cache_day is None
    assert coord._spot_cache_includes_tomorrow is False
    coord.async_request_refresh.assert_awaited_once()


def _failed_fetch(at: datetime, message: str, count: int = 1) -> FailedFetch:
    return FailedFetch(at, message, count, ExtractorError(message))


def _fake_snapshot(supplier: str = "eneco") -> SupplierSnapshot:
    return make_snapshot(supplier=supplier, contract="power_fix")


async def test_two_coordinators_share_snapshot_and_only_fetch_once(
    hass: HomeAssistant,
) -> None:
    """Two entries pointing at the same (supplier, contract, region) must
    share the snapshot — extractor.fetch may run for the first one only."""
    entry_a = _entry()
    entry_b = _entry()
    entry_a.add_to_hass(hass)
    entry_b.add_to_hass(hass)
    coord_a = BePricesCoordinator(hass, entry_a)
    coord_b = BePricesCoordinator(hass, entry_b)

    fetched = _fake_snapshot()
    fetch_calls = 0

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return fetched

    extractor = make_stub_extractor(fetch=_fake_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord_a._maybe_refresh_snapshot()
        await coord_b._maybe_refresh_snapshot()

    assert fetch_calls == 1
    # The card as parsed is the very object both serve; _snapshot is the
    # priced view of it, which resolving may rebuild (a levy the delivery
    # month no longer owes, a VAT preference, an excise band).
    assert coord_a._snapshot_raw is fetched
    assert coord_b._snapshot_raw is fetched


async def test_force_refresh_keeps_snapshot_when_refetch_fails(
    hass: HomeAssistant,
) -> None:
    """A forced refetch that fails on the network must not blank the cached
    snapshot or its fetched_at marker, so _save_persistent can still write
    the blob to disk and survive an HA restart before the next attempt."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    initial_call = True

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        if initial_call:
            return _fake_snapshot()
        raise ExtractorError("network error fetching https://x.pdf: TimeoutError")

    extractor = make_stub_extractor(fetch=_fake_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()
    assert coord._snapshot is not None
    initial_fetched_at = coord._snapshot_fetched_at
    initial_snapshot = coord._snapshot

    await coord.async_force_refresh()
    assert coord._force_refresh is True

    initial_call = False
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()

    # Force flag remains set so the next tick retries; cached snapshot
    # is intact so _save_persistent can still write it.
    assert coord._force_refresh is True
    assert coord._snapshot is initial_snapshot
    assert coord._snapshot_fetched_at is initial_fetched_at


async def test_a_forced_fetch_of_an_unreadable_card_is_not_repeated(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A forced refresh is one attempt. The flag bypasses the backoff on a
    card that could not be read, so left set after the card failed to parse
    it downloaded and parsed the same card on every later tick, until a
    restart."""
    state: dict[str, Any] = {"ok": True, "fetches": 0, "key": "etag-1"}

    async def _fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        state["fetches"] += 1
        if state["ok"]:
            return _fake_snapshot()
        raise ExtractorError("could not find the energy row on the card")

    async def _probe(*_args: object, **_kwargs: object) -> str:
        return str(state["key"])

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    extractor = replace(make_stub_extractor(fetch=_fetch), probe=_probe)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()
        # A new card the parser cannot read goes up.
        state["ok"] = False
        state["key"] = "etag-2"
        freezer.tick(timedelta(hours=1))
        await coord._maybe_refresh_snapshot()
        freezer.tick(timedelta(minutes=5))
        await coord.async_force_refresh()
        before = state["fetches"]
        await coord._maybe_refresh_snapshot()
        assert state["fetches"] == before + 1
        per_tick = []
        for _ in range(5):
            freezer.tick(timedelta(hours=1))
            before = state["fetches"]
            await coord._maybe_refresh_snapshot()
            per_tick.append(state["fetches"] - before)
    assert per_tick == [0, 0, 0, 0, 0]
    assert coord._force_refresh is False


async def test_force_refresh_evicts_shared_cache_for_other_coordinator(
    hass: HomeAssistant,
) -> None:
    """async_force_refresh on entry A must evict the shared (supplier,
    contract, region) entry, so entry B's next refresh re-fetches."""
    entry_a = _entry()
    entry_b = _entry()
    entry_a.add_to_hass(hass)
    entry_b.add_to_hass(hass)
    coord_a = BePricesCoordinator(hass, entry_a)
    coord_b = BePricesCoordinator(hass, entry_b)
    coord_a.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    fetch_calls = 0

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return _fake_snapshot()

    extractor = make_stub_extractor(fetch=_fake_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord_a._maybe_refresh_snapshot()  # populates the shared cache
        assert fetch_calls == 1
        await coord_a.async_force_refresh()  # evicts; calls async_request_refresh
        await coord_b._maybe_refresh_snapshot()  # must re-fetch
        assert fetch_calls == 2


async def test_pruning_spots_keeps_the_same_dict_object(
    hass: HomeAssistant, freezer: Any
) -> None:
    """_ensure_historical_spots merges each fetched chunk into
    self._historical_spots and re-resolves the attribute after every await.

    A prune landing between two chunks (the tick calls it from
    _save_persistent while a backfill is mid-fetch) used to REBIND the
    attribute, so everything the earlier chunks had merged into the old dict
    was silently discarded. Pruning in place keeps every holder on one dict.
    """
    freezer.move_to("2026-01-02 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    before = coord._historical_spots
    before[datetime(2024, 12, 1, 10, tzinfo=UTC)] = 0.05  # over a year old
    before[datetime(2026, 1, 1, 10, tzinfo=UTC)] = 0.06  # kept
    before_quarters = coord._historical_spot_quarters
    before_quarters[datetime(2024, 12, 1, 10, tzinfo=UTC)] = [0.05] * 4
    before_quarters[datetime(2026, 1, 1, 10, tzinfo=UTC)] = [0.06] * 4

    coord._prune_historical_spots()

    assert coord._historical_spots is before, "prune rebound the dict"
    assert datetime(2024, 12, 1, 10, tzinfo=UTC) not in before
    assert before[datetime(2026, 1, 1, 10, tzinfo=UTC)] == 0.06
    # The sibling cache is pruned the same way, and in place for the same
    # reason: a fetch mid-flight holds a reference to it too.
    assert coord._historical_spot_quarters is before_quarters
    assert datetime(2024, 12, 1, 10, tzinfo=UTC) not in before_quarters
    assert before_quarters[datetime(2026, 1, 1, 10, tzinfo=UTC)] == [0.06] * 4


def _year_of_hours(first: date, last: date, price: float) -> dict[datetime, float]:
    """One price for every local hour from ``first`` to ``last``, UTC keyed."""
    out: dict[datetime, float] = {}
    day = first
    while day <= last:
        start = dt_util.start_of_local_day(day).astimezone(UTC)
        stop = dt_util.start_of_local_day(day + timedelta(days=1)).astimezone(UTC)
        hour = start
        while hour < stop:
            out[hour] = price
            hour += timedelta(hours=1)
        day += timedelta(days=1)
    return out


async def test_the_prune_keeps_a_trailing_year_across_new_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The day-ahead is kept for the trailing year, not cut at 1 January.

    A static card's per-slot feed-in is credited on the past year's closed
    days in projected_year_cost and on the compare page. Cut at 1 January,
    that window emptied every new year and the credit dropped out of the
    projection for a month, about 364 EUR on a Bolt Fix prosumer in
    Wallonia, then came back. The quarters, the complete-day set and the
    quarter-grid days follow the same rule, and nothing older than the
    trailing year survives."""
    from custom_components.be_electricity_prices.compare_inputs import _credit_year

    freezer.move_to("2026-01-02 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    today = dt_util.now().date()
    coord._historical_spots.update(_year_of_hours(date(2024, 11, 1), today, 0.10))
    coord._historical_spot_quarters.update(
        {h: [0.10] * 4 for h in coord._historical_spots}
    )
    coord._complete_spot_days.update({date(2024, 11, 5), date(2025, 6, 1), today})
    coord._quarter_grid_days.update({date(2024, 11, 5), date(2025, 12, 31)})

    coord._prune_historical_spots()

    first_kept = today - timedelta(days=365)
    held = {dt_util.as_local(h).date() for h in coord._historical_spots}
    assert min(held) == first_kept
    assert date(2025, 12, 31) in held
    assert set(coord._historical_spot_quarters) == set(coord._historical_spots)
    assert coord._complete_spot_days == {date(2025, 6, 1), today}
    assert coord._quarter_grid_days == {date(2025, 12, 31)}
    # The credit window is whole on 2 January.
    export = dict.fromkeys(coord._historical_spots, 0.5)
    window = _credit_year(coord._historical_spots, export, today)
    assert window is not None
    assert len({dt_util.as_local(h).date() for h in window.spots}) == 365


async def test_a_year_of_spots_keeps_the_store_bounded(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Kept for a trailing year, the persisted day-ahead holds every day of
    the year what it used to reach on 31 December: 365 closed days plus today
    and tomorrow, of hours and of quarters, and nothing older survives the
    write. Measured on 15-minute prices of the shape ENTSO-E publishes, the
    payload is within 1% of a full calendar year's (about 0,37 MB of hours
    and 1,06 MB with the quarters a floored feed-in keeps)."""
    import json
    import random
    from statistics import fmean

    rng = random.Random(1)

    def _payload(hours: list[datetime]) -> int:
        quarters = {
            h: [round(rng.uniform(-20, 300), 2) / 1000.0 for _ in range(4)]
            for h in hours
        }
        return len(
            json.dumps(
                {
                    "historical_spots": {
                        h.isoformat(): fmean(q) for h, q in quarters.items()
                    },
                    "historical_spot_quarters": {
                        h.isoformat(): q for h, q in quarters.items()
                    },
                }
            )
        )

    freezer.move_to("2026-06-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    today = dt_util.now().date()
    coord._historical_spots.update(
        _year_of_hours(date(2024, 6, 1), today + timedelta(days=1), 0.1)
    )
    coord._historical_spot_quarters.update(
        {h: [0.1] * 4 for h in coord._historical_spots}
    )
    coord._prune_historical_spots()
    kept = sorted(coord._historical_spots)
    days = {dt_util.as_local(h).date() for h in kept}
    assert len(days) == 367
    assert min(days) == today - timedelta(days=365)
    assert set(coord._historical_spot_quarters) == set(kept)
    december_ceiling = sorted(_year_of_hours(date(2025, 1, 1), date(2025, 12, 31), 0.1))
    assert _payload(kept) <= 1.01 * _payload(december_ceiling)


async def test_probe_match_through_the_shared_cache_refreshes_fetched_at(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A probe match must restamp the age clock even when the snapshot came
    back through the shared-cache shortcut.

    That shortcut is tried BEFORE the self-fresh branch, and in steady state
    the shared row is this coordinator's own row, so it is the path that
    actually runs every tick. Leaving the stamp alone pinned it at the
    cold-fetch instant for as long as the supplier published the same card:
    cards are monthly, so after seven days every probe-based supplier raised a
    false "snapshot stale" repair while the card had been verified minutes
    earlier.
    """
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _probe(*_a: object, **_k: object) -> str:
        return "same-card"

    from dataclasses import replace as _replace

    extractor = _replace(
        make_stub_extractor(fetch=AsyncMock(return_value=_fake_snapshot())),
        probe=_probe,
    )
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        freezer.move_to("2026-08-01 09:00:00+00:00")
        await coord._maybe_refresh_snapshot()  # cold fetch, seeds the shared row
        first = coord._snapshot_fetched_at

        freezer.move_to("2026-08-10 09:00:00+00:00")
        await coord._maybe_refresh_snapshot()  # probe matches, adopts shared

    assert coord._snapshot_fetched_at is not None
    assert first is not None
    assert coord._snapshot_fetched_at > first, "age clock never moved"
    assert coord._snapshot_age_hours() < 1.0
    # The shared row is restamped too, so a sibling sees the same age.
    from custom_components.be_electricity_prices.snapshot_store import _shared_snapshots

    assert _shared_snapshots(hass)[coord._shared_key()].fetched_at == (
        coord._snapshot_fetched_at
    )


async def test_force_refresh_asks_for_the_per_month_archive_rows_again(
    hass: HomeAssistant,
) -> None:
    """The refresh service must have the per-month archive rows read again too.

    The year-to-date walk runs Jan 1 through today INCLUSIVE, so the CURRENT
    delivery month is cached there with no TTL. A supplier that re-issues
    this month's card under the same month (Eneco publishes corrected
    volumes) would otherwise keep being billed from the first card fetched
    for the life of the HA process, and this service, whose whole purpose is
    to pick up a corrected card, could not clear it.

    The row bills its month until the new card is in: dropped at once, a
    refresh pressed with the network down billed the year on today's card.
    """
    from custom_components.be_electricity_prices.snapshot_months import month_row
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_failed_fetches,
        _monthly_fetched_at,
        _monthly_snapshots,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    key = coord._shared_key()
    mine = (key[0], key[1], key[2], "2026-08")
    other = ("someone_else", key[1], key[2], "2026-08")
    failed = (key[0], key[1], key[2], "2026-07")
    stale = _fake_snapshot()
    _monthly_snapshots(hass)[mine] = stale
    _monthly_snapshots(hass)[other] = _fake_snapshot()
    asked_at = datetime(2026, 9, 2, tzinfo=UTC)
    _monthly_fetched_at(hass).update({mine: asked_at, other: asked_at})
    _monthly_failed_fetches(hass)[mine] = datetime(2026, 8, 1, tzinfo=UTC)
    # A month whose read failed has no row, and is asked again all the same.
    _monthly_failed_fetches(hass)[failed] = dt_util.utcnow()
    answers: list[Any] = [RuntimeError("down"), replace(stale, publication_label="new")]

    async def fetch(*_a: Any) -> Any:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    extractor = replace(make_stub_extractor(), id=key[0], fetch_for_month=fetch)
    args = (hass, AsyncMock(), extractor, key[1], key[2], date(2026, 8, 1))
    assert await month_row(*args) is stale
    assert len(answers) == 2

    await coord.async_force_refresh()

    assert not _monthly_failed_fetches(hass)
    # The read fails: the month keeps its card, and asks again later.
    assert await month_row(*args) is stale
    assert len(answers) == 1
    _monthly_failed_fetches(hass).clear()
    renewed = await month_row(*args)
    assert renewed is not None and renewed.publication_label == "new"
    # And that answer is for good.
    assert await month_row(*args) is renewed
    # Another supplier's rows are none of this entry's business.
    assert _monthly_fetched_at(hass)[other] == asked_at


async def test_force_refresh_not_defeated_by_sibling_cache(
    hass: HomeAssistant,
) -> None:
    """Regression for c073448: A's async_force_refresh pops the shared
    cache row and sets _force_refresh, then sibling B re-seeds the
    shared cache from its own already-warm snapshot before A's next
    tick. _shared_is_fresh must return False under _force_refresh so
    A still calls extractor.fetch instead of silently adopting B's
    snapshot. Without the guard, the user-facing be_electricity_prices.
    refresh service is a no-op on multi-entry installs."""
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_snapshots,
        _SharedSnapshot,
    )

    entry_a = _entry()
    entry_a.add_to_hass(hass)
    coord_a = BePricesCoordinator(hass, entry_a)
    coord_a.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    fetch_calls = 0

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return _fake_snapshot()

    extractor = make_stub_extractor(fetch=_fake_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        # A starts the user-initiated refresh: own snapshot blanked,
        # shared row popped, _force_refresh raised.
        await coord_a.async_force_refresh()
        # Simulate sibling B re-seeding the shared cache between A's
        # pop and A's next tick (the actual race the regression covers).
        cache = _shared_snapshots(hass)
        cache[coord_a._shared_key()] = _SharedSnapshot(
            snapshot=_fake_snapshot(),
            fetched_at=dt_util.utcnow(),
            probe_key=None,
        )
        # A's next refresh tick must NOT adopt B's seed; it must fetch.
        await coord_a._maybe_refresh_snapshot()

    assert fetch_calls == 1, (
        f"force_refresh should still fetch even when sibling re-seeded; "
        f"saw {fetch_calls} fetches"
    )


async def test_force_refresh_not_defeated_by_sibling_failure_marker(
    hass: HomeAssistant,
) -> None:
    """Symmetric to test_force_refresh_not_defeated_by_sibling_cache:
    a sibling that fails between A's async_force_refresh clear and A's
    next tick re-populates _shared_failed_fetches[key]. The negative-
    cache short-circuit must NOT fire for A's force-refresh tick or the
    user-facing be_electricity_prices.refresh service silently no-ops
    for up to _SHARED_FAILURE_TTL (5 min)."""
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_failed_fetches,
    )

    entry_a = _entry()
    entry_a.add_to_hass(hass)
    coord_a = BePricesCoordinator(hass, entry_a)
    coord_a.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    fetch_calls = 0

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return _fake_snapshot()

    extractor = make_stub_extractor(fetch=_fake_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        # Step 1: user-initiated refresh sets _force_refresh and
        # clears the (own view of the) failure marker.
        await coord_a.async_force_refresh()
        # Step 2: sibling fails; re-populates the shared failure
        # marker with a recent timestamp.
        _shared_failed_fetches(hass)[coord_a._shared_key()] = _failed_fetch(
            dt_util.utcnow(), "transient sibling failure"
        )
        # Step 3: A's next refresh tick must NOT short-circuit on the
        # sibling marker; it must call extractor.fetch.
        await coord_a._maybe_refresh_snapshot()

    assert fetch_calls == 1, (
        f"force_refresh should bypass the negative cache; saw {fetch_calls} fetches"
    )


async def test_shared_cache_expires_after_ttl(hass: HomeAssistant) -> None:
    """Snapshots older than SNAPSHOT_REFRESH_HOURS (24h) must be re-fetched."""
    entry_a = _entry()
    entry_a.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry_a)

    fetch_calls = 0

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return _fake_snapshot()

    extractor = make_stub_extractor(fetch=_fake_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()
        # Hand-age the shared entry past the TTL.
        cache = _shared_snapshots(hass)
        key = coord._shared_key()
        cache[key].fetched_at = dt_util.utcnow().replace(year=2020)
        coord._snapshot_fetched_at = cache[key].fetched_at
        await coord._maybe_refresh_snapshot()
        assert fetch_calls == 2


async def test_a_card_past_its_validity_is_asked_for_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A probe-less card that expired at midnight is fetched again on the
    next tick rather than held for the rest of the TTL, and while the
    supplier still serves the old card it is asked again hourly."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    fetch_calls = 0
    september = replace(_fake_snapshot(), valid_until=date(2026, 9, 30))

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return september

    extractor = make_stub_extractor(fetch=_fake_fetch)
    freezer.move_to("2026-09-30 14:00:00+02:00")
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()
        freezer.move_to("2026-09-30 23:30:00+02:00")
        await coord._maybe_refresh_snapshot()
        assert fetch_calls == 1
        freezer.move_to("2026-10-01 00:00:30+02:00")
        await coord._maybe_refresh_snapshot()
        assert fetch_calls == 2
        # Still September's card: held for an hour, not for a day.
        freezer.move_to("2026-10-01 00:50:00+02:00")
        await coord._maybe_refresh_snapshot()
        assert fetch_calls == 2
        freezer.move_to("2026-10-01 01:01:00+02:00")
        await coord._maybe_refresh_snapshot()
        assert fetch_calls == 3


async def test_a_card_naming_only_its_month_is_asked_for_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Most Luminus cards, Engie Empty House and every energie.be card print
    their month ("octobre 2026") and no validity date, and these suppliers
    have no probe. Held on age alone, current_price stayed on September's
    card for up to a day into October while the month's cost already read
    October's card. The month the label names counts as the card's validity."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    fetch_calls = 0
    september = replace(
        _fake_snapshot(), valid_until=None, publication_label="septembre 2026"
    )

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return september

    extractor = make_stub_extractor(fetch=_fake_fetch)
    freezer.move_to("2026-09-30 14:00:00+02:00")
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()
        freezer.move_to("2026-09-30 23:30:00+02:00")
        await coord._maybe_refresh_snapshot()
        assert fetch_calls == 1
        freezer.move_to("2026-10-01 00:00:30+02:00")
        await coord._maybe_refresh_snapshot()
        assert fetch_calls == 2


async def test_a_card_replayed_after_a_failed_fetch_is_asked_for_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """After an upgrade across a schema bump whose first fetch fails, the
    refused blob is served so the entry keeps its prices. Offered back as the
    entry's own row, a supplier with no probe kept it for the rest of the TTL
    from its original fetch although the supplier answered again, and it was
    written back under the running schema. The next tick past the backoff
    asks the supplier, and a sibling never adopts the old parse."""
    freezer.move_to("2026-10-04 10:00:00+00:00")
    entry = make_entry(supplier="engie", contract="x", region="wallonia")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    old = make_snapshot(supplier="engie", contract="x")
    new = make_snapshot(
        supplier="engie", contract="x", publication_label="Octobre 2026"
    )
    blob = {
        "entry_supplier": "engie",
        "entry_contract": "x",
        "entry_region": "wallonia",
        "snapshot": _snapshot_to_dict(
            old,
            dt_util.utcnow() - timedelta(hours=2),
            None,
            schema_version=_SNAPSHOT_SCHEMA_VERSION - 1,
        ),
    }
    coord._store.async_load = AsyncMock(return_value=blob)  # type: ignore[method-assign]
    await coord.async_load_persistent()
    assert coord._snapshot is None and coord._stale_snapshot is not None

    fail = True
    calls = 0

    async def _fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal calls
        calls += 1
        if fail:
            raise ExtractorError("network error fetching https://x.pdf: TimeoutError")
        return new

    extractor = replace(
        make_stub_extractor(extractor_id="engie", fetch=_fetch), probe=None
    )
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_raw == old
        assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION - 1
        assert coord._shared_key() not in _shared_snapshots(hass)
        fail = False
        freezer.move_to("2026-10-04 11:00:00+00:00")
        await coord._maybe_refresh_snapshot()
    assert calls == 2
    assert coord._snapshot_raw is new
    assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION


async def test_a_probe_match_keeps_a_replayed_card_old(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card published as page images is replayed from the refused blob with
    its probe key, so it is not downloaded again while the supplier keeps the
    same file. A probe match then restamped it, which set snapshot_age to zero
    and cleared the seven-day stale card, and seeded the shared cache with it,
    so the next tick adopted it as a card the running parser had read and
    wrote it back under the running schema."""
    freezer.move_to("2026-10-04 10:00:00+00:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    old = _fake_snapshot()
    cached_at = dt_util.utcnow() - timedelta(days=20)
    blob = {
        "entry_supplier": entry.data["supplier"],
        "entry_contract": entry.data["contract"],
        "entry_region": entry.data["region"],
        "snapshot": _snapshot_to_dict(
            old, cached_at, "K", schema_version=_SNAPSHOT_SCHEMA_VERSION - 1
        ),
    }
    coord._store.async_load = AsyncMock(return_value=blob)  # type: ignore[method-assign]
    await coord.async_load_persistent()

    async def _probe(*_a: object, **_k: object) -> str:
        return "K"

    async def _fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        raise CardNotReadableError("no text layer")

    extractor = replace(make_stub_extractor(fetch=_fetch), probe=_probe)
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=extractor,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.card_for_unreadable_month",
            AsyncMock(return_value=None),
        ),
    ):
        for hour in range(3):
            freezer.move_to(f"2026-10-04 {10 + hour}:00:00+00:00")
            await coord._maybe_refresh_snapshot()
    assert coord._snapshot_fetched_at == cached_at
    assert coord._snapshot_overdue()
    assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION - 1
    assert coord._shared_key() not in _shared_snapshots(hass)


async def test_probe_match_skips_fetch(hass: HomeAssistant) -> None:
    """When extractor.probe returns the same key on a subsequent refresh,
    the coordinator must NOT call extractor.fetch again."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    fetch_calls = 0
    probe_calls = 0

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return _fake_snapshot()

    async def _fake_probe(*_args: object, **_kwargs: object) -> str | None:
        nonlocal probe_calls
        probe_calls += 1
        return "key-stable"

    extractor = type(
        "E",
        (),
        {"fetch": staticmethod(_fake_fetch), "probe": staticmethod(_fake_probe)},
    )
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()  # first call - fetch
        await coord._maybe_refresh_snapshot()  # probe says unchanged - no fetch
        await coord._maybe_refresh_snapshot()  # idem
    assert fetch_calls == 1
    assert probe_calls == 3
    assert coord._snapshot_probe_key == "key-stable"


async def test_probe_confirmed_recovery_clears_stale_failure(
    hass: HomeAssistant,
) -> None:
    """A probe-confirmed-fresh tick must clear a stale _last_error and the
    negative-cache marker left by an earlier transient fetch failure. The
    probe path never re-fetches, so on a single-entry install (no sibling
    to trigger _adopt_shared) the extractor Repairs card would otherwise
    linger until the supplier published a new card."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        return _fake_snapshot()

    async def _fake_probe(*_args: object, **_kwargs: object) -> str | None:
        return "key-stable"

    extractor = type(
        "E",
        (),
        {"fetch": staticmethod(_fake_fetch), "probe": staticmethod(_fake_probe)},
    )
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()  # fetch, stores probe_key
        # Drop the shared snapshot so the next tick can't take the
        # _adopt_shared shortcut (which already clears state); this forces
        # the _self_is_fresh path, the one that used to leave the failure
        # stuck. Mirrors a single-entry install after a reload eviction.
        key = coord._shared_key()
        _shared_snapshots(hass).pop(key, None)
        # Simulate a transient failure that left the card + marker up.
        coord._last_error = "TimeoutError"
        _shared_failed_fetches(hass)[key] = _failed_fetch(
            dt_util.utcnow(), "TimeoutError", 3
        )
        await coord._maybe_refresh_snapshot()  # probe unchanged -> recovers

    assert coord._last_error == ""
    assert key not in _shared_failed_fetches(hass)


_EXTRACTOR_CARDS = (
    "extractor_failed",
    "extractor_unreachable",
    "extractor_card_missing",
)


async def _probe_ticks(
    hass: HomeAssistant, freezer: Any, failure: Exception
) -> tuple[Any, Any]:
    """Set an entry up on a supplier with a probe, its card read as ``k1``.

    Returns the coordinator and ``tick(key, fail)``: an hour later, the probe
    answers ``key`` (None: it times out), a fetch fails with ``failure`` if
    ``fail``, and the tick runs whole. It returns the extractor cards raised.
    """
    state: dict[str, Any] = {"key": "k1", "fail": False}

    async def _probe(*_a: Any, **_k: Any) -> str:
        if state["key"] is None:
            raise TimeoutError
        return str(state["key"])

    async def _fetch(*_a: Any, **_k: Any) -> SupplierSnapshot:
        if state["fail"]:
            raise failure
        return make_snapshot()

    stub = replace(make_stub_extractor(fetch=_fetch), probe=_probe)
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=stub,
        ),
        patch(
            "custom_components.be_electricity_prices.backfill_if_missing",
            AsyncMock(return_value=None),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    coordinator = entry.runtime_data
    registry = ir.async_get(hass)

    async def tick(key: str | None, fail: bool) -> list[str]:
        state["key"], state["fail"] = key, fail
        freezer.tick(timedelta(hours=1))
        let_the_fetch_interval_pass(coordinator)
        with patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=stub,
        ):
            await coordinator.async_refresh()
        return [
            kind
            for kind in _EXTRACTOR_CARDS
            if registry.async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}")
        ]

    return coordinator, tick


@pytest.mark.parametrize(
    "failure",
    [
        ExtractorError("Test: no energy row on the card"),
        TimeoutError("Test: no card within 600 s"),
    ],
    ids=["layout", "timeout"],
)
@pytest.mark.parametrize("expected_lingering_timers", [True])
@pytest.mark.freeze_time("2026-12-08 09:00:00+01:00")
async def test_a_failed_probe_keeps_the_card_a_failed_fetch_raised(
    hass: HomeAssistant, freezer: Any, failure: Exception
) -> None:
    """The entry's own card sits in the shared cache, so each tick adopts it
    through the shared arm, which takes it on the TTL when the probe fails.
    That arm cleared the error whatever vouched for the card, and the tick
    then deleted the Repairs card while the supplier's new card still could
    not be read: until the 6 h retry of a card that does not parse, and for
    an hour of a timeout, with the user's Ignore thrown away each time."""
    coordinator, tick = await _probe_ticks(hass, freezer, failure)
    await tick("k2", True)
    raised = await tick("k2", True)
    assert raised
    message = coordinator._last_error
    assert message
    assert await tick(None, True) == raised
    assert coordinator._last_error == message
    assert await tick("k2", True) == raised


@pytest.mark.parametrize("expected_lingering_timers", [True])
@pytest.mark.freeze_time("2026-12-08 09:00:00+01:00")
async def test_a_probe_match_after_a_failed_fetch_still_clears_its_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The supplier serving the card held again is a recovery the probe
    vouches for, and a probe failing after it brings no error back: the row
    was restamped after the failure."""
    coordinator, tick = await _probe_ticks(
        hass, freezer, ExtractorError("Test: no energy row on the card")
    )
    assert await tick("k2", True) == ["extractor_failed"]
    assert await tick("k1", True) == []
    assert coordinator._last_error == ""
    assert await tick(None, True) == []
    assert coordinator._last_error == ""


@pytest.mark.parametrize("expected_lingering_timers", [True])
@pytest.mark.freeze_time("2026-12-08 09:00:00+01:00")
async def test_a_refused_refresh_is_kept_while_the_entry_s_own_card_stands(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A forced refresh drops the shared row, so the tick after one that
    failed stands on the entry's own card, on its age where no probe answers.
    That says nothing of the supplier, whose failure stays."""
    coordinator, tick = await _probe_ticks(
        hass, freezer, ExtractorError("Test: no energy row on the card")
    )
    coordinator._ask_for_fetch(clear_history=False)
    assert await tick(None, True) == ["extractor_failed"]
    assert not _shared_snapshots(hass)
    assert await tick(None, True) == ["extractor_failed"]
    assert coordinator._last_error == "Test: no energy row on the card"


@pytest.mark.parametrize("expected_lingering_timers", [True])
@pytest.mark.parametrize("early", [False, True], ids=["one card", "next month's out"])
@pytest.mark.freeze_time("2026-12-30 10:30:00+01:00")
async def test_a_ttl_match_still_clears_a_failed_tick_on_a_card_never_refused(
    hass: HomeAssistant, freezer: Any, early: bool
) -> None:
    """The message a failed tick leaves in _last_error, a key ENTSO-E refused
    once here, is the card path's to clear on the next tick when no fetch of
    the card has failed: a supplier with no probe has nothing else to clear
    it with until its card's TTL runs out. On the last day of the month the
    next one's card can be in the shared cache already, and the entry stands
    on its own. Tomorrow's curve is not out until the recovery, so every tick
    asks ENTSO-E."""
    state = {"reject": False, "tomorrow": False}

    async def _day_ahead(
        _key: Any, _session: Any, start: Any, end: Any, *, quarter_hourly: bool = False
    ) -> Any:
        if state["reject"]:
            raise EntsoeAuthError("ENTSO-E rejected the API key")
        midnight = dt_util.start_of_local_day(dt_util.now().date() + timedelta(days=1))
        prices = {}
        hour = start
        while hour < (end if state["tomorrow"] else min(end, midnight)):
            prices[hour] = 0.1
            hour += timedelta(hours=1)
        return prices, "entsoe"

    december = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.01),
        publication_label="12/2026",
        valid_until=date(2026, 12, 31),
    )
    january = replace(
        december, publication_label="01/2027", valid_until=date(2027, 1, 31)
    )
    fetch = AsyncMock(side_effect=[december, january if early else december])
    entry = make_entry(contract="power_fix_one", api_key="k")
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=make_stub_extractor(fetch=fetch),
        ),
        patch(_SPOTS + ".fetch_day_ahead_or_fallback", _day_ahead),
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", AsyncMock(return_value={})),
        patch(_SPOTS + ".fill_missing_days", AsyncMock(return_value=({}, [], []))),
        patch(
            "custom_components.be_electricity_prices.backfill_if_missing",
            AsyncMock(return_value=None),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        # A day later the supplier is asked again, on 31 December.
        freezer.tick(timedelta(days=1))
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        for reject in (True, False):
            state["reject"], state["tomorrow"] = reject, not reject
            freezer.tick(timedelta(hours=1))
            let_the_fetch_interval_pass(coordinator)
            await coordinator.async_refresh()
            assert coordinator.last_update_success is not reject
            assert ("rejected the API key" in coordinator._last_error) is reject
    assert fetch.await_count == 2
    (shared,) = _shared_snapshots(hass).values()
    assert shared.snapshot.publication_label == ("01/2027" if early else "12/2026")
    assert coordinator.data.snapshot_publication == "12/2026"
    assert coordinator.data.last_error == ""


async def test_probe_mismatch_triggers_fetch(hass: HomeAssistant) -> None:
    """When extractor.probe returns a different key, the coordinator
    must refetch even if the snapshot is still within TTL."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    fetch_calls = 0
    keys = iter(["key-A", "key-B"])

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return _fake_snapshot()

    async def _fake_probe(*_args: object, **_kwargs: object) -> str | None:
        return next(keys)

    extractor = type(
        "E",
        (),
        {"fetch": staticmethod(_fake_fetch), "probe": staticmethod(_fake_probe)},
    )
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()  # key-A, fetch
        await coord._maybe_refresh_snapshot()  # key-B, refetch
    assert fetch_calls == 2
    assert coord._snapshot_probe_key == "key-B"


async def test_probe_none_self_fresh_does_not_reset_fetched_at(
    hass: HomeAssistant,
) -> None:
    """The TTL fallback must elapse based on the *real* fetch time.

    A persisted snapshot loaded from disk with the shared cache empty
    (typical state right after an HA restart) hits the self-fresh
    branch in _maybe_refresh_snapshot. That branch used to stamp
    _snapshot_fetched_at = now on every tick that passed the TTL
    check, which reset the TTL clock and the supplier was never
    re-fetched. Probe-less suppliers must keep the original
    fetched_at so the 24h TTL actually triggers.
    """
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _fake_probe(*_args: object, **_kwargs: object) -> str | None:
        return None  # probe-less supplier (or probe failed)

    extractor = type(
        "E",
        (),
        {"fetch": staticmethod(AsyncMock()), "probe": staticmethod(_fake_probe)},
    )

    # Simulate a post-restart state: snapshot loaded from disk, shared
    # cache (in-memory) empty. fetched_at is well within TTL.
    # Both, the way _set_snapshot always writes them: the shared cache is
    # seeded from the RAW card, so the freshness gate reads the raw one too.
    snap = _fake_snapshot()
    coord._snapshot = snap
    coord._snapshot_raw = snap
    original_fetched_at = dt_util.utcnow() - timedelta(hours=12)
    coord._snapshot_fetched_at = original_fetched_at

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()

    # The self-fresh return must not move fetched_at forward; doing so
    # resets the TTL clock and the snapshot would never expire.
    assert coord._snapshot_fetched_at == original_fetched_at


async def test_self_fresh_populates_empty_shared_cache(
    hass: HomeAssistant,
) -> None:
    """Post-restart, the shared cache is empty; the self-fresh return
    must populate it so a sibling coord on the same tuple can adopt
    without re-running its own probe / TTL check on every tick."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _fake_probe(*_args: object, **_kwargs: object) -> str | None:
        return "stable-key"

    extractor = type(
        "E",
        (),
        {"fetch": staticmethod(AsyncMock()), "probe": staticmethod(_fake_probe)},
    )

    coord._set_snapshot(_fake_snapshot())
    coord._snapshot_probe_key = "stable-key"
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(hours=12)
    assert _shared_snapshots(hass).get(coord._shared_key()) is None

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()

    shared = _shared_snapshots(hass).get(coord._shared_key())
    assert shared is not None
    # The shared row carries the card as parsed, which siblings resolve
    # against their own VAT preference; on a VAT-incl card that is the
    # very object this entry prices against.
    assert shared.snapshot is coord._snapshot_raw
    assert coord._snapshot == _resolve_snapshot(coord.entry, shared.snapshot)
    assert shared.probe_key == "stable-key"


async def test_probe_match_self_fresh_refreshes_fetched_at(
    hass: HomeAssistant,
) -> None:
    """Probe-based suppliers can stamp fetched_at on a probe match -- we
    just verified the supplier hasn't published a new card, so the
    snapshot_age sensor should reset to "just checked"."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _fake_probe(*_args: object, **_kwargs: object) -> str | None:
        return "stable-key"

    extractor = type(
        "E",
        (),
        {"fetch": staticmethod(AsyncMock()), "probe": staticmethod(_fake_probe)},
    )

    # Both, the way _set_snapshot always writes them: the shared cache is
    # seeded from the RAW card, so the freshness gate reads the raw one too.
    snap = _fake_snapshot()
    coord._snapshot = snap
    coord._snapshot_raw = snap
    coord._snapshot_probe_key = "stable-key"
    old_fetched_at = dt_util.utcnow() - timedelta(hours=12)
    coord._snapshot_fetched_at = old_fetched_at

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()

    assert coord._snapshot_fetched_at is not None
    assert coord._snapshot_fetched_at > old_fetched_at


async def test_probe_none_falls_back_to_ttl(hass: HomeAssistant) -> None:
    """A None probe (extractor doesn't expose one, or probe failed) keeps
    the existing 24h-TTL behaviour: don't refetch within the window."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    fetch_calls = 0

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return _fake_snapshot()

    async def _fake_probe(*_args: object, **_kwargs: object) -> str | None:
        return None  # no probe available

    extractor = type(
        "E",
        (),
        {"fetch": staticmethod(_fake_fetch), "probe": staticmethod(_fake_probe)},
    )
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()  # fetch, fresh
        await coord._maybe_refresh_snapshot()  # within TTL, no fetch
        # Hand-age past TTL: must refetch even though probe returned None.
        coord._snapshot_fetched_at = dt_util.utcnow().replace(year=2020)
        _shared_snapshots(hass)[
            coord._shared_key()
        ].fetched_at = coord._snapshot_fetched_at
        await coord._maybe_refresh_snapshot()
    assert fetch_calls == 2


async def test_probe_match_on_shared_cache_avoids_fetch(hass: HomeAssistant) -> None:
    """A second coordinator with the same shared key must adopt the
    sibling's snapshot when its probe returns the matching key, even
    if its own snapshot is None."""
    entry_a = _entry()
    entry_b = _entry()
    entry_a.add_to_hass(hass)
    entry_b.add_to_hass(hass)
    coord_a = BePricesCoordinator(hass, entry_a)
    coord_b = BePricesCoordinator(hass, entry_b)

    fetch_calls = 0

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return _fake_snapshot()

    async def _fake_probe(*_args: object, **_kwargs: object) -> str | None:
        return "shared-key"

    extractor = type(
        "E",
        (),
        {"fetch": staticmethod(_fake_fetch), "probe": staticmethod(_fake_probe)},
    )
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord_a._maybe_refresh_snapshot()  # populates cache + probe key
        await coord_b._maybe_refresh_snapshot()  # adopts via probe-key match
    assert fetch_calls == 1
    assert coord_b._snapshot_probe_key == "shared-key"


async def test_sync_stale_issue_creates_and_clears(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"snapshot_stale_{entry.entry_id}"

    coord._sync_stale_issue(True)
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    coord._sync_stale_issue(False)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_sync_withdrawn_contract_issue_creates_and_clears(
    hass: HomeAssistant,
) -> None:
    """An entry on a product its supplier stopped selling keeps pricing on the
    last card, which never moves again, so the Repairs card is the only thing
    that tells it apart from a supplier whose prices simply did not change."""
    entry = make_entry(
        supplier="octaplus", contract="octaplus_flux", region="wallonia", api_key="k"
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"contract_withdrawn_{entry.entry_id}"

    coord._sync_withdrawn_contract_issue()
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "contract_withdrawn"
    assert issue.translation_placeholders == {
        "supplier": "OCTA+",
        "contract": "OCTA+ Flux",
        "since": "2026-10-01",
    }

    assert coord._card_is_final()

    # Moving the entry to a product still on sale clears it.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "contract": "octaplus_boostflex"}
    )
    coord._sync_withdrawn_contract_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert not coord._card_is_final()


@pytest.mark.parametrize(
    ("contract", "extra", "worded"),
    [
        # Energy on the month's mean: every solar regime.
        ("octaplus_flux", {}, "contract_withdrawn_no_spots"),
        ("octaplus_flux", {"api_key": "k"}, "contract_withdrawn"),
        ("octaplus_flux", {"keyless_spots": True}, "contract_withdrawn"),
        # A fixed card whose feed-in is index-linked: the injection regime only.
        ("power_fix", {}, "contract_withdrawn"),
        ("power_fix", {"solar_regime": "injection"}, "contract_withdrawn_no_spots"),
        (
            "power_fix",
            {"solar_regime": "injection", "keyless_spots": True},
            "contract_withdrawn",
        ),
    ],
)
async def test_a_withdrawn_indexed_contract_without_day_ahead_asks_for_a_source(
    hass: HomeAssistant, contract: str, extra: dict[str, Any], worded: str
) -> None:
    """With no day-ahead source a withdrawn product indexed on the market
    bills its last card's printed figure, an earlier month's index, for every
    month after it, so the card must not say that stays right. Same issue id,
    so a key added later rewords the card already raised."""
    supplier = "octaplus" if contract == "octaplus_flux" else "eneco"
    entry = make_entry(supplier=supplier, contract=contract, **extra)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._sync_withdrawn_contract_issue()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"contract_withdrawn_{entry.entry_id}"
    )
    assert issue is not None
    assert issue.translation_key == worded


_FORMULA_ONLY = InjectionRates(factor=1.0, base=-0.01, month_indexed=True)


@pytest.mark.parametrize(
    ("contract", "extra", "injection", "raised"),
    [
        ("power_flex", {"solar_regime": "injection"}, _FORMULA_ONLY, True),
        (
            "power_flex",
            {"solar_regime": "injection", "api_key": "k"},
            _FORMULA_ONLY,
            False,
        ),
        (
            "power_flex",
            {"solar_regime": "injection", "keyless_spots": True},
            _FORMULA_ONLY,
            False,
        ),
        ("power_flex", {"solar_regime": "none"}, _FORMULA_ONLY, False),
        (
            "power_flex",
            {"solar_regime": "injection"},
            replace(_FORMULA_ONLY, current=0.05),
            False,
        ),
        # Bolt's fixed cards, whose figures are an illustration.
        (
            "power_flex",
            {"solar_regime": "injection"},
            InjectionRates(
                factor=0.94, base=-0.011, current=0.062, peak=0.06, slot_indexed=True
            ),
            True,
        ),
        # A withdrawn product says so on its own card.
        ("power_fix", {"solar_regime": "injection"}, _FORMULA_ONLY, False),
    ],
    ids=[
        "no source",
        "key",
        "keyless",
        "no solar",
        "printed figure",
        "illustration",
        "withdrawn",
    ],
)
async def test_a_feed_in_formula_nothing_can_price_raises_a_card(
    hass: HomeAssistant,
    contract: str,
    extra: dict[str, Any],
    injection: InjectionRates,
    raised: bool,
) -> None:
    """A feed-in formula on the day-ahead market with no printed figure
    credits nothing without day-ahead prices, the custom fixed mode's formula
    on an entry that never gave a source being the case: the card says so
    rather than leave the credit out silently."""
    entry = make_entry(contract=contract, **extra)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(injection=injection)
    coord._sync_feed_in_uncredited_issue()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"feed_in_uncredited_{entry.entry_id}"
    )
    assert (issue is not None) is raised
    if raised:
        assert issue is not None
        assert issue.translation_key == "feed_in_uncredited"
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "keyless_spots": True}
        )
        coord._sync_feed_in_uncredited_issue()
        assert (
            ir.async_get(hass).async_get_issue(
                DOMAIN, f"feed_in_uncredited_{entry.entry_id}"
            )
            is None
        )


async def test_a_signed_feed_in_that_printed_no_figure_raises_the_card_too(
    hass: HomeAssistant,
) -> None:
    """Trevion LifePowr printed no feed-in figure until May 2026 and prints one
    since. A contract signed then is credited on its own formula, so without
    day-ahead prices its credit is unknown whatever today's card prints."""
    entry = make_entry(contract="power_flex", solar_regime="injection")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(injection=replace(_FORMULA_ONLY, current=0.05))
    issues, key = ir.async_get(hass), f"feed_in_uncredited_{entry.entry_id}"
    coord._sync_feed_in_uncredited_issue()
    assert issues.async_get_issue(DOMAIN, key) is None
    coord._priced = replace(coord._snapshot, injection=_FORMULA_ONLY)
    coord._sync_feed_in_uncredited_issue()
    assert issues.async_get_issue(DOMAIN, key) is not None


@pytest.mark.parametrize(
    ("supplier", "regime", "raised"),
    [
        ("octaplus", "injection", True),
        ("octaplus", "compensation", False),
        ("octaplus", "none", False),
        ("custom", "injection", False),
        ("social", "injection", False),
        ("dats24", "injection", False),
    ],
)
async def test_a_card_that_prints_no_feed_in_price_is_named(
    hass: HomeAssistant, supplier: str, regime: str, raised: bool
) -> None:
    """A day-ahead source does not help there, and a custom entry without a
    feed-in price left the box empty. The social tariff and DATS 24 in
    Wallonia can pay none. The leg of the card signed clears it."""
    entry = make_entry(supplier=supplier, solar_regime=regime, keyless_spots=True)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issues, key = ir.async_get(hass), f"feed_in_uncredited_{entry.entry_id}"
    coord._sync_feed_in_uncredited_issue()
    assert issues.async_get_issue(DOMAIN, key) is None
    coord._snapshot = make_snapshot(injection=None)
    coord._sync_feed_in_uncredited_issue()
    issue = issues.async_get_issue(DOMAIN, key)
    assert (issue is not None) is raised
    if issue is not None:
        assert issue.translation_key == "feed_in_not_printed"
    coord._priced = make_snapshot(injection=_FORMULA_ONLY)
    coord._sync_feed_in_uncredited_issue()
    assert issues.async_get_issue(DOMAIN, key) is None


@pytest.fixture
def _dats24_leaving() -> Iterator[None]:
    """DATS 24 as it was declared until issue #169, the supplier these tests
    of the supplier-level withdrawal are about (``tests.dats24_leaving``)."""
    with dats24_leaving():
        yield


@pytest.mark.usefixtures("_dats24_leaving")
async def test_sync_deprecated_supplier_issue_creates_and_clears(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry on a supplier that has announced its exit gets a Repairs
    card naming the successor and the date, and an entry on any other
    supplier gets none. WHETHER the card shows is driven by the registry
    flag alone; only its tense reads the clock, so this is frozen before
    DATS 24's end date or it would flip variant on 2026-09-01."""
    freezer.move_to("2026-08-06 12:00:00+02:00")
    entry = make_entry(
        supplier="dats24", contract="dats24_groen_variabel", region="flanders"
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"supplier_deprecated_{entry.entry_id}"

    coord._sync_deprecated_supplier_issue()
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    # Labels, not registry ids: the card tells the user which entry to pick
    # from the config flow's label-based supplier dropdown.
    assert issue.translation_placeholders == {
        "supplier": "DATS 24",
        "successor": "EnergyVision",
        "ends_on": "2026-08-31",
    }
    assert issue.translation_key == "supplier_deprecated"

    # A supplier with no lifecycle flag must not raise the card, and must
    # clear one left behind by a previous supplier on the same entry.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "supplier": "eneco", "contract": "power_fix"}
    )
    coord._sync_deprecated_supplier_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.usefixtures("_dats24_leaving")
async def test_extractor_cards_are_suppressed_once_supply_ended(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Past its end date a withdrawn supplier stops publishing, so the fetch
    failing is expected, not news.

    Reporting it stacks an alarming "could not reach the supplier" card on
    top of the deprecation card that already explains the situation and says
    what to do, leaving the user to work out that the two describe one
    event. DATS 24 stops supplying on 2026-08-31.
    """
    entry = make_entry(
        supplier="dats24", contract="dats24_groen_variabel", region="flanders"
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    registry = ir.async_get(hass)
    failed_id = f"extractor_failed_{entry.entry_id}"
    unreachable_id = f"extractor_unreachable_{entry.entry_id}"

    # Before the date the cards still publish, so a failure IS a regression
    # worth surfacing. Suppressing it early would hide a real break.
    freezer.move_to("2026-08-30 12:00:00+02:00")
    coord._sync_extractor_issue("404 fetching the August card")
    assert registry.async_get_issue(DOMAIN, failed_id) is not None

    # On the last supplied day it is still a real failure.
    freezer.move_to("2026-08-31 23:00:00+02:00")
    coord._sync_extractor_issue("404 fetching the August card")
    assert registry.async_get_issue(DOMAIN, failed_id) is not None

    # The day after, the same 404 is the expected end state and is dropped,
    # along with any card an earlier tick left behind.
    freezer.move_to("2026-09-01 09:00:00+02:00")
    coord._sync_extractor_issue("404 fetching the September card")
    assert registry.async_get_issue(DOMAIN, failed_id) is None
    assert registry.async_get_issue(DOMAIN, unreachable_id) is None
    coord._sync_extractor_issue("TimeoutError", transient=True)
    assert registry.async_get_issue(DOMAIN, unreachable_id) is None


@pytest.mark.usefixtures("_dats24_leaving")
async def test_deprecation_card_switches_tense_after_the_end_date(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Past the end date the card must stop saying the transfer is still
    coming. The pre-date wording promises prices stay correct and that
    nothing is broken yet, both false once the supplier has gone, and it
    names a date now in the past as if it were future."""
    entry = make_entry(
        supplier="dats24", contract="dats24_groen_variabel", region="flanders"
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    registry = ir.async_get(hass)
    issue_id = f"supplier_deprecated_{entry.entry_id}"

    freezer.move_to("2026-08-31 23:00:00+02:00")
    coord._sync_deprecated_supplier_issue()
    before = registry.async_get_issue(DOMAIN, issue_id)
    assert before is not None
    assert before.translation_key == "supplier_deprecated"

    freezer.move_to("2026-09-01 09:00:00+02:00")
    coord._sync_deprecated_supplier_issue()
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "supplier_deprecated_ended"
    # Same id either way, so the panel shows one card that changes wording
    # rather than a second one appearing beside the first.
    assert issue.translation_placeholders == {
        "supplier": "DATS 24",
        "successor": "EnergyVision",
        "ends_on": "2026-08-31",
    }


@pytest.mark.usefixtures("_dats24_leaving")
async def test_supply_ended_uses_the_local_date_not_utc(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The withdrawal is a Belgian calendar event. At 00:30 local on 1 Sep
    it is still 22:30 UTC on 31 Aug, so a UTC comparison would call supply
    live for another 90 minutes and keep raising extractor cards."""
    entry = make_entry(
        supplier="dats24", contract="dats24_groen_variabel", region="flanders"
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    freezer.move_to("2026-09-01 00:30:00+02:00")
    assert coord._supply_ended() is True


@pytest.mark.usefixtures("_dats24_leaving")
async def test_deprecated_supplier_issue_names_the_successor_in_both_regions(
    hass: HomeAssistant, freezer: Any
) -> None:
    """DATS 24 sold in Flanders and Wallonia, and EnergyVision is modelled in
    both, so a Walloon entry gets routed too. Before the Walloon card was
    added this named a supplier the contract step then refused.

    What is under test is the regional successor routing, not the tense, so
    the clock is pinned before DATS 24's end date. Without that this flips to
    the ``_ended`` variant on 2026-09-01, exactly as the sibling coverage of
    the two wordings warns."""
    freezer.move_to("2026-08-06 12:00:00+02:00")
    for region in ("flanders", "wallonia"):
        entry = make_entry(
            supplier="dats24", contract="dats24_groen_variabel", region=region
        )
        entry.add_to_hass(hass)
        BePricesCoordinator(hass, entry)._sync_deprecated_supplier_issue()
        issue = ir.async_get(hass).async_get_issue(
            DOMAIN, f"supplier_deprecated_{entry.entry_id}"
        )
        assert issue is not None
        assert issue.translation_key == "supplier_deprecated"
        assert issue.translation_placeholders == {
            "supplier": "DATS 24",
            "successor": "EnergyVision",
            "ends_on": "2026-08-31",
        }


def test_successor_is_dropped_when_it_does_not_serve_the_region() -> None:
    """A withdrawal names one successor nationally while our coverage is per
    region, so the card must not send a user to a supplier the config flow
    would refuse.

    Derived from the registry rather than pinned to an example. This test
    used to assert that EnergyVision resolves to nothing in Brussels, which
    stopped being true the day its Brussels cards were added: the rule held
    throughout and only the example had rotted, so the example is gone.
    """
    from custom_components.be_electricity_prices.providers import all_extractors

    for extractor in all_extractors():
        for region in ("flanders", "wallonia", "brussels"):
            resolved = _successor_for(extractor.id, region)
            assert (resolved is not None) == (region in extractor.regions()), (
                f"{extractor.id} in {region}: resolved={resolved is not None}, "
                f"serves={region in extractor.regions()}"
            )
    # Unset or unknown successors resolve to None rather than raising.
    assert _successor_for(None, "flanders") is None
    assert _successor_for("no_such_supplier", "flanders") is None


async def test_sync_extractor_failed_issue_creates_and_clears(
    hass: HomeAssistant,
) -> None:
    """A persistent ExtractorError from the supplier path must surface
    as a Repairs entry the user can act on, and clear the moment a
    refresh succeeds."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"extractor_failed_{entry.entry_id}"
    registry = ir.async_get(hass)

    coord._sync_extractor_issue("could not parse Eneco fixed energy block")
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "extractor_failed"
    assert "Eneco fixed" in (issue.translation_placeholders or {}).get("error", "")

    coord._sync_extractor_issue(None)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_unreadable_cards_swap_the_extractor_failed_card(
    hass: HomeAssistant,
) -> None:
    """A card with no text layer must raise its own Repairs card instead of
    ``extractor_failed``.

    Ecofix went to page images in August 2026. The default card tells the
    user the layout changed and asks them to open a GitHub issue, which is
    advice nobody can act on: there is no text layer to re-anchor a parser
    against. The signal is derived from the error the fetch raised, not a
    per-supplier flag, so any supplier that starts doing this is covered and
    the card stops by itself when readable cards return.
    """
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    registry = ir.async_get(hass)
    failed_id = f"extractor_failed_{entry.entry_id}"
    unreachable_id = f"extractor_unreachable_{entry.entry_id}"
    unreadable_id = f"extractor_unreadable_{entry.entry_id}"
    no_prices_id = f"extractor_unreadable_no_prices_{entry.entry_id}"

    # With no snapshot in hand there is nothing to drift, so the card that
    # warns about drift is the wrong one: the entry gets the no-prices twin.
    coord._sync_extractor_issue("card has no text layer", unreadable=True)
    issue = registry.async_get_issue(DOMAIN, no_prices_id)
    assert issue is not None
    assert issue.translation_key == "extractor_unreadable_no_prices"
    assert registry.async_get_issue(DOMAIN, unreadable_id) is None
    assert registry.async_get_issue(DOMAIN, failed_id) is None

    # With a cached card still being served, the drift warning is the right
    # one, and raising it clears the twin.
    coord._set_snapshot(make_snapshot())
    coord._sync_extractor_issue("card has no text layer", unreadable=True)
    issue = registry.async_get_issue(DOMAIN, unreadable_id)
    assert issue is not None
    assert issue.translation_key == "extractor_unreadable"
    assert registry.async_get_issue(DOMAIN, no_prices_id) is None
    assert registry.async_get_issue(DOMAIN, failed_id) is None

    # A timeout is still a timeout, and raising it clears the unreadable
    # card rather than stacking beside it.
    coord._sync_extractor_issue("TimeoutError", transient=True)
    transient_issue = registry.async_get_issue(DOMAIN, unreachable_id)
    assert transient_issue is not None
    assert transient_issue.translation_key == "extractor_unreachable"
    assert registry.async_get_issue(DOMAIN, unreadable_id) is None

    # The next fetch reading a card WITH text must fall back to the ordinary
    # card, with no code change: this is the self-healing property the
    # derived signal exists for.
    coord._sync_extractor_issue("could not parse energy block")
    assert registry.async_get_issue(DOMAIN, failed_id) is not None
    assert registry.async_get_issue(DOMAIN, unreadable_id) is None

    coord._sync_extractor_issue(None)
    for issue_id in (failed_id, unreachable_id, unreadable_id, no_prices_id):
        assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_a_textless_card_fetch_reaches_the_unreadable_repairs_card(
    hass: HomeAssistant,
) -> None:
    """The SEAM: a fetch raising CardNotReadableError must end up showing
    the extractor_unreadable card, not the generic one.

    Detection (providers/_pdf.py) and routing (_sync_extractor_issue) each
    have their own tests, but nothing joined them, and the join is the part
    that rots: the coordinator computes ``unreadable`` from the exception
    type, so any refactor that widens the except clause or drops the
    isinstance check would silently fall back to "open a GitHub issue"
    while both unit tests stayed green.
    """
    from custom_components.be_electricity_prices.providers.base import (
        CardNotReadableError,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError(
            "card has no text layer: 172 characters across 5 page(s)"
        )

    extractor = make_stub_extractor(fetch=_textless_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()

    registry = ir.async_get(hass)
    # This coordinator has never held a snapshot, so the card that lands is
    # the no-prices twin rather than the drift warning.
    issue = registry.async_get_issue(
        DOMAIN, f"extractor_unreadable_no_prices_{entry.entry_id}"
    )
    assert issue is not None
    assert issue.translation_key == "extractor_unreadable_no_prices"
    # and NOT the card that asks the user to report a layout change
    assert (
        registry.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is None
    )


async def test_a_card_address_answering_404_is_not_reported_as_a_layout_change(
    hass: HomeAssistant,
) -> None:
    """Luminus took its Comfy cards down on 1 October 2026 while its own
    product page still linked them: "HTTP 404 fetching .../get-pricelist/
    ?documentSlug=comfy...". The entry raised the card asking the user to
    report a layout change, which there was none of. A 404 or 410 means the
    card is late, the product withdrawn or the cards moved, and has its own
    card; a parse error after it still gets the ordinary one."""
    from custom_components.be_electricity_prices.providers.base import (
        ExtractorError,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _gone(*args: Any, **kwargs: Any) -> None:
        raise ExtractorError(
            "HTTP 404 fetching https://www.luminus.be/api-next/get-pricelist/"
        )

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_gone),
    ):
        await coord._maybe_refresh_snapshot()

    registry = ir.async_get(hass)
    missing_id = f"extractor_card_missing_{entry.entry_id}"
    failed_id = f"extractor_failed_{entry.entry_id}"
    issue = registry.async_get_issue(DOMAIN, missing_id)
    assert issue is not None
    assert issue.translation_key == "extractor_card_missing"
    assert registry.async_get_issue(DOMAIN, failed_id) is None

    coord._sync_extractor_issue("could not parse energy block")
    assert registry.async_get_issue(DOMAIN, failed_id) is not None
    assert registry.async_get_issue(DOMAIN, missing_id) is None
    coord._sync_extractor_issue(None)
    assert registry.async_get_issue(DOMAIN, failed_id) is None


async def _refresh_with_unreadable_card(
    hass: HomeAssistant,
    entry: Any,
    archived: Any,
    coord: BePricesCoordinator | None = None,
) -> None:
    """One tick whose card is page images, with ``archived`` on the branch,
    a row for every month or a function that answers by month."""
    from custom_components.be_electricity_prices import (
        snapshot_months,
    )
    from custom_components.be_electricity_prices.providers.base import (
        CardNotReadableError,
    )

    coord = coord or BePricesCoordinator(hass, entry)

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError("card has no text layer: 172 characters")

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=make_stub_extractor(fetch=_textless_fetch),
        ),
        patch.object(
            snapshot_months,
            "_archived_card_from_github",
            AsyncMock(side_effect=archived)
            if callable(archived)
            else AsyncMock(return_value=archived),
        ),
    ):
        await coord._maybe_refresh_snapshot()
    hass.data["_ocr_coord"] = coord


async def test_an_unreadable_card_is_priced_off_the_archives_reading(
    hass: HomeAssistant,
) -> None:
    """The last resort. Nothing here can read a card published as page
    images, but the repository's daily walk reads one with OCR and files an
    ordinary row; the entry is priced off that instead of going dark, and is
    told plainly that is what happened."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    entry = _entry()
    entry.add_to_hass(hass)
    snap = make_snapshot(supplier="ecofix", contract="ecofix_flexy")
    await _refresh_with_unreadable_card(
        hass, entry, ArchivedCard(snapshot=snap, read_by_ocr=True)
    )
    coord = hass.data["_ocr_coord"]

    assert coord._snapshot is not None
    assert coord.card_read_by_ocr is True
    assert coord._last_error == ""
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, f"card_read_by_ocr_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_key == "card_read_by_ocr"
    # And NOT the card that says this entry has no prices: it has prices.
    assert (
        registry.async_get_issue(
            DOMAIN, f"extractor_unreadable_no_prices_{entry.entry_id}"
        )
        is None
    )


@pytest.mark.parametrize(
    ("moment", "raised"),
    [("2026-12-01 00:05:00+01:00", False), ("2026-12-06 00:05:00+01:00", True)],
)
async def test_an_archive_reading_late_in_the_month_is_not_a_card_gone_dark(
    hass: HomeAssistant, freezer: Any, moment: str, raised: bool
) -> None:
    """The archive files a new month's Ecofix card on the 1st or the 2nd, so
    at midnight every entry was told that the card can no longer be read. The
    entry prices on last month's reading meanwhile. A card that was readable
    until now is told at once, and so is a reading not in by the 6th."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to("2026-11-20 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    snap = make_snapshot(supplier="ecofix", contract="ecofix_flexy")
    await _refresh_with_unreadable_card(
        hass, entry, ArchivedCard(snapshot=snap, read_by_ocr=True)
    )
    coord = hass.data["_ocr_coord"]
    freezer.move_to(moment)
    await _refresh_with_unreadable_card(hass, entry, None, coord)
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"extractor_unreadable_{entry.entry_id}"
    )
    assert (issue is not None) is raised
    assert coord._snapshot is not None


@pytest.mark.parametrize("ocr", [True, False])
async def test_a_second_entry_on_a_failed_card_is_told_what_the_first_is(
    hass: HomeAssistant, freezer: Any, ocr: bool
) -> None:
    """Two entries on one contract tick together, and the one that asks
    second is answered from the first one's failure. It raised no notice, and
    on Ecofix never took the archive's reading of the card."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    freezer.move_to("2026-11-20 12:00:00+01:00")
    first, second = _entry(), _entry()
    snap = make_snapshot(supplier="ecofix", contract="ecofix_flexy")
    archived = ArchivedCard(snapshot=snap, read_by_ocr=True) if ocr else None
    registry = ir.async_get(hass)
    for entry in (first, second):
        entry.add_to_hass(hass)
        coord = BePricesCoordinator(hass, entry)
        if not ocr:
            coord._snapshot = _fake_snapshot()
        await _refresh_with_unreadable_card(hass, entry, archived, coord)
        assert coord.card_read_by_ocr is ocr
        issue = "card_read_by_ocr" if ocr else "extractor_unreadable"
        assert registry.async_get_issue(DOMAIN, f"{issue}_{entry.entry_id}")


async def test_a_row_the_card_itself_was_read_from_raises_no_ocr_notice(
    hass: HomeAssistant,
) -> None:
    """A month the branch holds from back when the card still had a text
    layer is an ordinary card, and says nothing about OCR."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    entry = _entry()
    entry.add_to_hass(hass)
    snap = make_snapshot(supplier="ecofix", contract="ecofix_flexy")
    await _refresh_with_unreadable_card(
        hass, entry, ArchivedCard(snapshot=snap, read_by_ocr=False)
    )
    coord = hass.data["_ocr_coord"]

    assert coord._snapshot is not None
    assert coord.card_read_by_ocr is False
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"card_read_by_ocr_{entry.entry_id}")
        is None
    )


async def test_a_readable_card_clears_the_ocr_notice(hass: HomeAssistant) -> None:
    """The flag and the Repairs card were set when an OCR row was adopted and
    never reset: a later tick that fetched a card with a text layer cleared
    the extractor cards and left this one, so every Ecofix entry kept telling
    the user its figures were read off a picture for the life of the entry,
    on the sensor and in Repairs, once Ecofix published text again."""
    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.providers.base import (
        CardNotReadableError,
    )
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_failed_fetches,
    )

    entry = make_entry()
    entry.add_to_hass(hass)
    snap = make_snapshot(supplier="ecofix", contract="ecofix_flexy")
    coord = BePricesCoordinator(hass, entry)
    registry = ir.async_get(hass)
    issue_id = f"card_read_by_ocr_{entry.entry_id}"

    async def _textless(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError("card has no text layer: 172 characters")

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=make_stub_extractor(fetch=_textless),
        ),
        patch.object(
            snapshot_months,
            "_archived_card_from_github",
            AsyncMock(return_value=ArchivedCard(snapshot=snap, read_by_ocr=True)),
        ),
    ):
        await coord._maybe_refresh_snapshot()
    assert coord.card_read_by_ocr is True
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # The next tick: the supplier is back to publishing a text layer. Its
    # probe answers a key, as Ecofix's HEAD does, so the OCR row, which was
    # deliberately not stamped as a probe hit, is re-fetched rather than kept
    # for the TTL a probe-less supplier would get.
    _shared_failed_fetches(hass).clear()

    async def _readable(*args: Any, **kwargs: Any) -> Any:
        return snap

    readable = replace(
        make_stub_extractor(fetch=_readable), probe=AsyncMock(return_value="sep-text")
    )
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=readable,
    ):
        await coord._maybe_refresh_snapshot()
    assert coord.card_read_by_ocr is False
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_the_archive_is_not_asked_when_the_household_switched_it_off(
    hass: HomeAssistant,
) -> None:
    """The card-archive box exists so a household can keep the integration
    from contacting GitHub. A card nobody can read is not a reason to
    override that: the entry gets the same card it got before."""
    from custom_components.be_electricity_prices.const import CONF_CARD_ARCHIVE
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    entry = make_entry(**{CONF_CARD_ARCHIVE: False})  # type: ignore[arg-type]
    entry.add_to_hass(hass)
    snap = make_snapshot(supplier="ecofix", contract="ecofix_flexy")
    await _refresh_with_unreadable_card(
        hass, entry, ArchivedCard(snapshot=snap, read_by_ocr=True)
    )
    coord = hass.data["_ocr_coord"]

    assert coord._snapshot is None
    assert coord.card_read_by_ocr is False
    registry = ir.async_get(hass)
    assert (
        registry.async_get_issue(DOMAIN, f"card_read_by_ocr_{entry.entry_id}") is None
    )
    assert (
        registry.async_get_issue(
            DOMAIN, f"extractor_unreadable_no_prices_{entry.entry_id}"
        )
        is not None
    )


async def test_an_ordinary_parse_failure_still_reaches_the_failed_card(
    hass: HomeAssistant,
) -> None:
    """The other side of the seam: a normal ExtractorError must NOT be
    routed to the unreadable card, or every layout drift would stop asking
    to be reported."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _bad_parse(*args: Any, **kwargs: Any) -> None:
        raise ExtractorError("could not parse Eneco fixed energy block")

    extractor = make_stub_extractor(fetch=_bad_parse)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()

    registry = ir.async_get(hass)
    assert (
        registry.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}")
        is not None
    )
    assert (
        registry.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}")
        is None
    )


async def test_readable_supplier_keeps_the_extractor_failed_card(
    hass: HomeAssistant,
) -> None:
    """The unreadable-card routing must not leak to normal suppliers: a
    parse failure on Eneco still raises the actionable card that asks for
    a GitHub issue, because there it IS actionable."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    registry = ir.async_get(hass)

    coord._sync_extractor_issue("could not parse Eneco fixed energy block")
    issue = registry.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_key == "extractor_failed"
    assert (
        registry.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}")
        is None
    )


async def test_repairs_cards_name_the_supplier_and_contract_as_picked(
    hass: HomeAssistant,
) -> None:
    """The cards read "frank (frank_dynamic)", registry ids nobody picked by
    that name. They carry the labels the config flow shows, and the id only
    when this build no longer ships the supplier or the contract."""
    entry = make_entry(supplier="frank", contract="frank_dynamic", region="flanders")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    registry = ir.async_get(hass)

    coord._sync_extractor_issue("boom")
    issue = registry.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders == {
        "supplier": "Frank Energie",
        "contract": "Frank Energie Dynamisch",
        "error": "boom",
    }

    coord._sync_entsoe_auth_issue(True, "401")
    issue = registry.async_get_issue(DOMAIN, f"entsoe_auth_failed_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["supplier"] == "Frank Energie"

    gone = make_entry(supplier="frank", contract="frank_gone", region="flanders")
    gone.add_to_hass(hass)
    BePricesCoordinator(hass, gone)._sync_entsoe_auth_issue(True, "401")
    issue = registry.async_get_issue(DOMAIN, f"entsoe_auth_failed_{gone.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["contract"] == "frank_gone"


async def test_sync_entsoe_auth_issue_creates_and_clears(
    hass: HomeAssistant,
) -> None:
    """An ENTSO-E 401 must raise an ERROR-severity Repairs entry that
    points the user at rotating the API key, distinct from transient
    network issues which the coordinator absorbs silently."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"entsoe_auth_failed_{entry.entry_id}"
    registry = ir.async_get(hass)

    coord._sync_entsoe_auth_issue(True, "ENTSO-E rejected the API key")
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_key == "entsoe_auth_failed"

    coord._sync_entsoe_auth_issue(False)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_static_contract_clears_stuck_entsoe_auth_issue(
    hass: HomeAssistant,
) -> None:
    """Regression for f085501: a previously-set ENTSO-E auth issue must
    auto-resolve on the next successful tick when the coordinator is
    holding a static (non-Dynamic) snapshot. Without the clear on a tick
    that fetches no spots, the issue lingers in Repairs forever after the user
    switches a stuck dynamic entry to a static contract via OptionsFlow."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"entsoe_auth_failed_{entry.entry_id}"
    registry = ir.async_get(hass)

    # Pre-set the auth issue (the user's stuck-dynamic state).
    coord._sync_entsoe_auth_issue(True, "ENTSO-E rejected the API key")
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # Drop a static snapshot in place; mock _maybe_refresh_snapshot and
    # _track_monthly_peak so the tick reaches the auth-issue clear without
    # going through a network round-trip.
    coord._snapshot = make_snapshot()  # default is FixedRates (static)
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]

    await coord._async_update_data()

    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_update_data_fetches_spots_for_spot_indexed_injection(
    hass: HomeAssistant,
) -> None:
    """Shape-c (Cociter Variable): a static-energy contract whose injection
    is a per-hour spot formula must trigger the historical-spot fetch from
    the live tick, or the YTD injection credit silently drops to zero."""
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "api_key": "TESTKEY",
        },
        title="Cociter Variable injection",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.97, base=-0.021),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]

    with patch(
        "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
        AsyncMock(return_value=0.0),
    ):
        await coord._async_update_data()

    coord._ensure_historical_spots.assert_awaited()


async def test_a_month_no_archive_holds_owes_its_own_federal_levies(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month no archive holds is billed on the current card, which is
    resolved for today: its energy contribution struck out from August 2026
    and its excise the flat August rate. A January to July month billed on it
    owed neither, so TotalEnergies and Ecofix entries read 4 to 7 EUR low
    over those months. The tick hands the engine the card as parsed, and a
    proxied month takes the levies resolved for itself and nothing else."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices.providers import get

    freezer.move_to("2026-10-14 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "ecofix",
            "contract": "ecofix_flexy",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    # Prints the contribution and July's excise, as Ecofix's picture of its
    # July card does.
    raw = make_snapshot(supplier="ecofix", contract="ecofix_flexy")
    coord._set_snapshot(raw)
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    engine = AsyncMock(return_value=0.0)
    with patch(
        "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
        engine,
    ):
        await coord._async_update_data()
    assert engine.await_args_list
    assert all(c.kwargs.get("snapshot_raw") is raw for c in engine.await_args_list)

    from custom_components.be_electricity_prices.snapshot_months import (
        _snapshot_for_month,
        month_card,
    )

    today = coord._snapshot
    assert today is not None
    assert today.taxes.energy_contribution == 0.0
    march = date(2026, 3, 1)
    owed = _resolve_snapshot(entry, raw, delivery_month=march).taxes
    assert owed.energy_contribution > 0.0
    assert (
        await month_card(
            hass, MagicMock(), get("ecofix"), "ecofix_flexy", "wallonia", march, entry
        )
        is None
    )
    got = await _snapshot_for_month(
        hass,
        MagicMock(),
        get("ecofix"),
        "ecofix_flexy",
        "wallonia",
        march,
        today,
        entry,
        current_raw=raw,
    )
    assert got.taxes.energy_contribution == owed.energy_contribution
    assert got.taxes.federal_excise == owed.federal_excise
    assert got.energy is today.energy and got.dsos is today.dsos
    # A month whose levies are today's gets the current card itself.
    september = await _snapshot_for_month(
        hass,
        MagicMock(),
        get("ecofix"),
        "ecofix_flexy",
        "wallonia",
        date(2026, 9, 1),
        today,
        entry,
        current_raw=raw,
    )
    assert september is today


async def test_an_hourly_billed_month_no_archive_holds_owes_its_own_levies(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The hourly walk bills a month no archive holds on the current card too,
    and must resolve that month's own contribution and excise as the per-day
    walk does. It was not handed the card as parsed, so a time-of-use, Impact
    or exclusive-night entry billed January to July on today's levies and read
    some euros below the same consumption on a single-rate card."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices.meter_hourly import (
        MeteredHours,
        MeteredSides,
    )
    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.providers._rates import (
        TimeOfUseRates,
        VariableRates,
    )
    from custom_components.be_electricity_prices.ytd_cost import (
        _compute_current_year_cost,
    )

    freezer.move_to("2026-10-14 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "ecofix",
            "contract": "ecofix_flexy",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.c",
        },
    )
    entry.add_to_hass(hass)
    march = date(2026, 3, 1)
    hour = dt_util.as_utc(dt_util.start_of_local_day(march))
    end = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 4, 1)))
    hours: dict[datetime, float] = {}
    while hour < end:
        hours[hour] = 1.0
        hour += timedelta(hours=1)
    days: dict[date, tuple[float, float, float, float]] = {}
    for h in hours:
        d = dt_util.as_local(h).date()
        days[d] = (days.get(d, (0.0,))[0] + 1.0, 0.0, 0.0, 0.0)
    sides = MeteredSides(MeteredHours(hours, ("sensor.c",)), MeteredHours({}, ()))

    async def _cost(energy: Any, with_raw: bool) -> float:
        raw = make_snapshot(supplier="ecofix", contract="ecofix_flexy", energy=energy)
        with (
            patch(
                "custom_components.be_electricity_prices.ytd_energy._metered_sides",
                AsyncMock(return_value=sides),
            ),
            patch(
                "custom_components.be_electricity_prices.ytd_cost._resolve_daily_kwh",
                AsyncMock(return_value=days),
            ),
        ):
            cost = await _compute_current_year_cost(
                hass,
                MagicMock(),
                get("ecofix"),
                _resolve_snapshot(entry, raw),
                entry,
                window_start_override=march,
                window_end=date(2026, 3, 31),
                snapshot_raw=raw if with_raw else None,
            )
        assert cost is not None
        return cost

    flat = 0.20
    per_day = await _cost(VariableRates(current=flat), True)
    tou = TimeOfUseRates(peak=flat, transition=flat, offpeak=flat)
    hourly = await _cost(tou, True)
    assert hourly > await _cost(tou, False)
    assert hourly == pytest.approx(per_day, abs=1e-6)


async def test_a_rejected_key_for_a_spot_indexed_credit_raises_the_notice(
    hass: HomeAssistant,
) -> None:
    """A static card whose feed-in follows the spot per hour fetches spots for
    the credit alone. A rejected key used to be logged at debug level and the
    credit dropped with nothing to say so, while the key step's unreachable
    screen promised a Repairs notice. The energy is still priced."""
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "api_key": "BADKEY",
        },
        title="Cociter Variable injection",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.97, base=-0.021),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
        side_effect=EntsoeAuthError("401 Unauthorized")
    )
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]

    with patch(
        "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
        AsyncMock(return_value=0.0),
    ):
        data = await coord._async_update_data()

    issue_id = f"entsoe_auth_failed_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert data.hourly


async def test_an_ignored_key_notice_stays_ignored_while_the_key_is_refused(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The tick cleared the notice before every fetch and raised it again on
    the refusal, which deleted and recreated it each hour: "Ignore" never
    stuck and the issue registry was rewritten every tick."""
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )

    freezer.move_to("2026-10-05 07:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "api_key": "BADKEY",
        },
        title="Cociter Variable injection",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.97, base=-0.021),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
        side_effect=EntsoeAuthError("401 Unauthorized")
    )
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    issue_id = f"entsoe_auth_failed_{entry.entry_id}"
    registry = ir.async_get(hass)

    with patch(
        "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
        AsyncMock(return_value=0.0),
    ):
        await coord._async_update_data()
        first = registry.async_get_issue(DOMAIN, issue_id)
        assert first is not None
        ir.async_ignore_issue(hass, DOMAIN, issue_id, True)
        freezer.move_to("2026-10-05 08:00:00+02:00")
        await coord._async_update_data()

        # Nor does an hour that says nothing about the key: ENTSO-E down with
        # the keyless sources, then answered for by one of them.
        curve = {dt_util.utcnow().replace(minute=0): 0.1}
        for answer, source, kept in (
            (EntsoeError("ENTSO-E: HTTP 503; fallback: down"), "", True),
            (None, "energy-charts", True),
            (None, "entsoe+energy-charts", False),
        ):
            coord._spot_source = source
            coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
                side_effect=answer, return_value=curve
            )
            let_the_fetch_interval_pass(coord)
            await coord._async_update_data()
            issue = registry.async_get_issue(DOMAIN, issue_id)
            assert (issue is not None) is kept, source
            if issue is not None:
                assert issue.dismissed_version is not None
                assert issue.created == first.created


async def test_the_projection_is_handed_the_day_ahead_history(
    hass: HomeAssistant,
) -> None:
    """A static card whose feed-in follows the spot price per slot is
    projected on the year of day-ahead the coordinator holds, not on the day
    or two the live price table reads, which moved the figure by tens of euro
    from one day to the next."""
    from custom_components.be_electricity_prices import coordinator_costs
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "api_key": "TESTKEY",
        },
        title="Cociter Variable injection",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.97, base=-0.021),
    )
    hour = dt_util.start_of_local_day().astimezone(UTC)
    curve = {hour + timedelta(hours=h): 0.10 for h in range(24)}
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value=curve)  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    projection = AsyncMock(return_value=None)

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coordinator_costs, "_compute_projected_year_cost", projection),
    ):
        await coord._async_update_data()

    assert projection.await_args is not None
    assert projection.await_args.kwargs["spots"] is coord._historical_spots


async def test_successful_tick_clears_stuck_extractor_failed_issue(
    hass: HomeAssistant,
) -> None:
    """Regression for cycle-9 #1: a previously-set extractor_failed
    issue must auto-resolve on the next successful tick regardless of
    whether the snapshot came from a fresh fetch or from any of the
    short-circuit paths (sibling adoption, self-fresh probe-match).
    The clear is gated on ``_last_error`` so a failing-fetch-kept-
    cached tick does NOT clear the alert (covered by
    ``test_failing_fetch_keeps_extractor_failed_issue`` below). Same
    shape as the cycle-7 entsoe_auth_failed fix."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"extractor_failed_{entry.entry_id}"
    registry = ir.async_get(hass)

    coord._sync_extractor_issue("regex drift in tax block")
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # Drop a static snapshot in place; mock _maybe_refresh_snapshot so
    # the tick reaches the conditional clear without a network round-
    # trip. _last_error is empty (clean state), mimicking the sibling-
    # cache-adopt or self-fresh probe-match path.
    coord._snapshot = make_snapshot()
    coord._last_error = ""
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]

    await coord._async_update_data()

    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_failing_fetch_keeps_extractor_failed_issue(
    hass: HomeAssistant,
) -> None:
    """Regression for the F1 fix: when _maybe_refresh_snapshot fails
    its fresh fetch but keeps serving the cached snapshot, it sets
    _last_error and raises the extractor_failed issue itself. The
    outer _async_update_data must NOT clear that alert just because a
    cached snapshot is still usable - the user has to see that the
    supplier extractor is currently broken."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"extractor_failed_{entry.entry_id}"
    registry = ir.async_get(hass)

    coord._snapshot = make_snapshot()

    async def _fail_fetch() -> None:
        coord._last_error = "extractor: layout drift"
        coord._sync_extractor_issue(coord._last_error)

    coord._maybe_refresh_snapshot = _fail_fetch  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]

    await coord._async_update_data()

    assert registry.async_get_issue(DOMAIN, issue_id) is not None


async def test_a_parser_crash_keeps_the_cached_card_pricing(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A parser that raises something other than ExtractorError on a new
    card, an IndexError off a table that lost a row, used to escape the tick:
    every entity went unavailable on each refetch although the cached card
    could still price them. The tick now succeeds on the held card, and the
    failure still reaches the Repairs card (past the 5th, before which a
    card in hand holds it back)."""
    freezer.move_to("2026-10-14 10:00:00+00:00")
    entry = make_entry(supplier="engie", contract="x", region="wallonia")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry, defer_meter_reads=True)
    coord._store.async_save = AsyncMock()  # type: ignore[method-assign]
    coord._costs_store.async_save = AsyncMock()  # type: ignore[method-assign]
    good = make_snapshot(supplier="engie", contract="x")
    crash = False

    async def _fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        if crash:
            raise IndexError("list index out of range")
        return good

    extractor = replace(
        make_stub_extractor(extractor_id="engie", fetch=_fetch), probe=None
    )
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=extractor,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_tick.get_extractor",
            return_value=extractor,
        ),
    ):
        await coord.async_refresh()
        assert coord.last_update_success
        crash = True
        # Past the 24 h TTL, so the tick asks the supplier again.
        freezer.move_to("2026-10-15 11:00:00+00:00")
        await coord.async_refresh()

    assert coord.last_update_success
    assert coord._snapshot_raw is good
    assert coord._last_error == "list index out of range"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}")


async def test_transient_failure_defers_extractor_issue_until_threshold(
    hass: HomeAssistant,
) -> None:
    """A lone transient fetch failure (network timeout) must NOT raise any
    repair issue: a single CDN timeout is almost always recovered on the
    next tick, so alarming the user on the first failure is a false
    positive. Once the failure survives _EXTRACTOR_ISSUE_THRESHOLD
    consecutive attempts it raises the softer extractor_unreachable card
    (never the actionable extractor_failed one, which is reserved for parse
    drift), and it clears the moment a fetch succeeds. _force_refresh
    bypasses the 5-min negative cache so the test can drive consecutive
    attempts back to back."""
    from custom_components.be_electricity_prices.coordinator_snapshot import (
        _EXTRACTOR_ISSUE_THRESHOLD,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_failed_fetches,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    unreachable_id = f"extractor_unreachable_{entry.entry_id}"
    failed_id = f"extractor_failed_{entry.entry_id}"
    registry = ir.async_get(hass)
    key = coord._shared_key()

    fail = True

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        if fail:
            raise ExtractorError("network error fetching https://x.pdf: TimeoutError")
        return _fake_snapshot()

    extractor = make_stub_extractor(fetch=_fake_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        # Every attempt up to (threshold - 1) records the error but must
        # not raise the user-facing repair issue yet.
        for _ in range(_EXTRACTOR_ISSUE_THRESHOLD - 1):
            coord._force_refresh = True
            await coord._maybe_refresh_snapshot()
        assert registry.async_get_issue(DOMAIN, unreachable_id) is None
        assert coord._last_error.startswith("network error fetching")
        assert _shared_failed_fetches(hass)[key][2] == _EXTRACTOR_ISSUE_THRESHOLD - 1

        # The threshold-th consecutive failure raises the transient card,
        # never the actionable "layout changed" one.
        coord._force_refresh = True
        await coord._maybe_refresh_snapshot()
        assert _shared_failed_fetches(hass)[key][2] == _EXTRACTOR_ISSUE_THRESHOLD
        assert registry.async_get_issue(DOMAIN, unreachable_id) is not None
        assert registry.async_get_issue(DOMAIN, failed_id) is None

        # A subsequent success clears the issue and resets the counter.
        fail = False
        coord._force_refresh = True
        await coord._maybe_refresh_snapshot()
    assert key not in _shared_failed_fetches(hass)
    assert registry.async_get_issue(DOMAIN, unreachable_id) is None


@pytest.mark.parametrize(
    ("error", "issue"),
    [
        ("could not parse energie.be energy formula", "extractor_failed"),
        ("HTTP 404 fetching https://www.engie.be/x.pdf", "extractor_card_missing"),
    ],
)
@pytest.mark.parametrize(
    ("moment", "card_held", "raised"),
    [
        # In the month's first days, with a card still pricing: held back,
        # from the 1st, local time.
        ("2026-11-01 00:30:00+01:00", True, False),
        ("2026-11-03 14:00:00+01:00", True, False),
        ("2026-11-05 23:30:00+01:00", True, False),
        # From the 6th, local time: raised as before.
        ("2026-11-06 00:30:00+01:00", True, True),
        # No card at all: the sensors are unavailable, so it says why at once.
        ("2026-11-03 14:00:00+01:00", False, True),
    ],
)
async def test_a_month_start_failure_holds_its_card_while_a_card_prices(
    hass: HomeAssistant,
    freezer: Any,
    error: str,
    issue: str,
    moment: str,
    card_held: bool,
    raised: bool,
) -> None:
    """From the 1st to the 5th a card that is missing or does not parse raises
    no Repairs card while the entry still prices on a card. On 3 November 2026
    energie.be's new template reached a user 33 minutes after it went up,
    before the daily live check could see it (#154). A second failure in those
    days raises the network card instead neither."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(moment)
    # A product still on sale: a withdrawn one's 404 is expected and raises
    # nothing while it has a card (_keep_withdrawn_card).
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    if card_held:
        coord._snapshot = _fake_snapshot()
    registry = ir.async_get(hass)

    async def _broken(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        raise ExtractorError(error)

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_broken),
    ):
        for _ in range(2):
            coord._force_refresh = True
            await coord._maybe_refresh_snapshot()
    shown = registry.async_get_issue(DOMAIN, f"{issue}_{entry.entry_id}") is not None
    assert shown is raised
    assert (
        registry.async_get_issue(DOMAIN, f"extractor_unreachable_{entry.entry_id}")
        is None
    )
    assert coord._last_error == error


async def test_actionable_failure_raises_extractor_failed_immediately(
    hass: HomeAssistant,
) -> None:
    """A parse / layout failure won't self-heal, so it must raise the
    actionable extractor_failed card on the very first failure instead of
    waiting for the transient threshold, and must not raise the softer
    extractor_unreachable card."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    failed_id = f"extractor_failed_{entry.entry_id}"
    unreachable_id = f"extractor_unreachable_{entry.entry_id}"
    registry = ir.async_get(hass)

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        raise ExtractorError("could not parse Eneco fixed energy block")

    extractor = make_stub_extractor(fetch=_fake_fetch)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        await coord._maybe_refresh_snapshot()

    assert registry.async_get_issue(DOMAIN, failed_id) is not None
    assert registry.async_get_issue(DOMAIN, unreachable_id) is None


# Every distinct Repairs issue id this integration raises, by prefix.
# supplier_deprecated_no_successor is deliberately absent: it shares the
# supplier_deprecated id, since an entry only ever carries one of the two.
_REPAIR_ISSUE_KINDS = (
    "snapshot_stale",
    "extractor_failed",
    "extractor_unreachable",
    "extractor_unreadable",
    "extractor_unreadable_no_prices",
    "extractor_card_missing",
    "card_read_by_ocr",
    "entsoe_auth_failed",
    "supplier_deprecated",
    "contract_withdrawn",
    "exclusive_night_rate_missing",
    "impact_rates_missing",
    "connection_fee_missing",
    "prosumer_tariff_missing",
    "feed_in_uncredited",
    "register_pair_incomplete",
    "direct_debit_unanswered",
    "brussels_power_term_missing",
    "compensation_kva_missing",
    "excise_law_unread",
    "recorder_missing",
    "time_zone_not_belgian",
    "bill_check_off",
)


@pytest.mark.parametrize(
    ("zone", "raised"),
    [
        ("Europe/Brussels", False),
        ("Europe/Amsterdam", False),
        ("Europe/London", True),
        ("UTC", True),
        # An hour off in summer alone.
        ("Africa/Lagos", True),
    ],
)
async def test_a_clock_that_is_not_belgian_is_named(
    hass: HomeAssistant, zone: str, raised: bool
) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    await hass.config.async_set_time_zone(zone)
    coord._sync_time_zone_issue()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"time_zone_not_belgian_{entry.entry_id}"
    )
    assert (issue is not None) is raised
    if issue is not None:
        assert issue.translation_placeholders is not None
        assert issue.translation_placeholders["zone"] == zone


@pytest.fixture
def meters_recorded() -> Iterator[None]:
    """Count the stubbed meters as ones Home Assistant records."""
    with patch(
        "custom_components.be_electricity_prices.coordinator_meters.unrecorded_meters",
        return_value=[],
    ):
        yield


async def test_a_stopped_register_is_named_in_repairs_and_cleared(
    hass: HomeAssistant, freezer: Any, meters_recorded: None
) -> None:
    """A pair is billed only where both halves report, so a register that went
    silent leaves the running cost short with no error at all. The daily
    volume read names it, the injection pair included, and the card clears
    once the pair is whole again."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices import (
        compare_quote,
        coordinator_meters,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "bi",
            "day_consumption_kwh": "sensor.day_cons",
            "night_consumption_kwh": "sensor.night_cons",
            "day_injection_kwh": "sensor.day_inj",
            "night_injection_kwh": "sensor.night_inj",
            "solar_regime": "injection",
        },
        title="Eneco (Flanders)",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    volume = compare_quote._AnnualVolume(3500.0, 365, "measured", measured=True)
    broken = {
        "consumption": MeasuredKwh(3500.0, 262, "sensor.night_cons"),
        "injection": MeasuredKwh(900.0, 262, "sensor.night_inj"),
    }
    windows: list[date] = []

    async def _measured(
        _hass: object,
        _entry: object,
        start: date,
        _end: date,
        *,
        side: str = "consumption",
        warn: bool = False,
    ) -> MeasuredKwh:
        windows.append(start)
        return broken[side]

    with (
        patch.object(compare_quote, "_annual_volume", AsyncMock(return_value=volume)),
        patch.object(coordinator_meters, "_measured_kwh", new=_measured),
        patch.object(
            coordinator_meters, "_metered_sides", AsyncMock(return_value=None)
        ),
    ):
        await coord._ensure_annual_volume()
    assert coord._register_pair_fault == "sensor.night_cons, sensor.night_inj"
    # Read over the window the bill reads, whatever the volume's window.
    assert date(2026, 1, 1) in windows

    issue_id = f"register_pair_incomplete_{entry.entry_id}"
    registry = ir.async_get(hass)
    coord._sync_register_pair_issue()
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["entities"] == (
        "sensor.night_cons, sensor.night_inj"
    )

    # The sensor is fixed: the next day's read finds both pairs whole, and
    # the card goes through the same recompute that raised it.
    freezer.move_to("2026-09-21 12:00:00+02:00")
    with (
        patch.object(compare_quote, "_annual_volume", AsyncMock(return_value=volume)),
        patch.object(
            coordinator_meters,
            "_measured_kwh",
            AsyncMock(return_value=MeasuredKwh(900.0, 263)),
        ),
        patch.object(
            coordinator_meters, "_metered_sides", AsyncMock(return_value=None)
        ),
    ):
        await coord._ensure_annual_volume()
    assert coord._register_pair_fault == ""
    coord._sync_register_pair_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_a_restart_the_same_day_reads_no_meter_for_the_day(
    hass: HomeAssistant, freezer: Any, meters_recorded: None
) -> None:
    """The yearly volume, the yearly feed-in and the register check each read
    a year of every meter, once a day, and were kept in memory only: every
    restart read them again inside setup, which on a MariaDB on a NAS took
    most of a 287 s start (issue #107). The day's results are kept with the
    entry. A restart the same day reads nothing and keeps them; a setting
    edited since, or another day, reads again."""
    from custom_components.be_electricity_prices import (
        compare_quote,
        coordinator_meters,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "bi",
            "day_consumption_kwh": "sensor.day_cons",
            "night_consumption_kwh": "sensor.night_cons",
            "day_injection_kwh": "sensor.day_inj",
            "night_injection_kwh": "sensor.night_inj",
            "solar_regime": "injection",
        },
    )
    entry.add_to_hass(hass)
    volume = compare_quote._AnnualVolume(4200.0, 365, "measured", measured=True)
    reads: list[str] = []

    async def _volume(*_a: Any, **_k: Any) -> Any:
        reads.append("volume")
        return volume

    async def _measured(
        _hass: object,
        _entry: object,
        _start: date,
        _end: date,
        *,
        side: str = "consumption",
        warn: bool = False,
    ) -> MeasuredKwh:
        reads.append(side)
        if side == "injection":
            return MeasuredKwh(1800.0, 365, "sensor.night_inj")
        return MeasuredKwh(4200.0, 365)

    def _reads_patched() -> Any:
        return (
            patch.object(compare_quote, "_annual_volume", new=_volume),
            patch.object(coordinator_meters, "_measured_kwh", new=_measured),
            patch.object(
                coordinator_meters, "_metered_sides", AsyncMock(return_value=None)
            ),
        )

    coord = BePricesCoordinator(hass, entry)
    first, second, third = _reads_patched()
    with first, second, third:
        await coord._ensure_annual_volume()
    assert reads
    saved: dict[str, Any] = {}

    async def _save(payload: dict[str, Any]) -> None:
        saved.clear()
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_save):
        await coord._save_persistent()

    async def _load() -> dict[str, Any]:
        return saved

    async def _restarted() -> BePricesCoordinator:
        restored = BePricesCoordinator(hass, entry)
        with patch.object(restored._store, "async_load", new=_load):
            await restored.async_load_persistent()
        return restored

    restored = await _restarted()
    reads.clear()
    first, second, third = _reads_patched()
    with first, second, third:
        await restored._ensure_annual_volume()
    assert reads == [], "a restart the same day reads no meter"
    assert restored._annual_kwh == 4200.0
    assert restored._annual_kwh_full_year
    assert restored._annual_injection_kwh == coord._annual_injection_kwh
    assert restored._register_pair_fault == "sensor.night_inj"

    # The next day the figures stand in until the day's read replaces them.
    freezer.move_to("2026-09-21 08:00:00+02:00")
    restored = await _restarted()
    assert restored._annual_kwh == 4200.0
    reads.clear()
    first, second, third = _reads_patched()
    with first, second, third:
        await restored._ensure_annual_volume()
    assert "volume" in reads

    # A meter rewired since: nothing measured on the old wiring is kept.
    freezer.move_to("2026-09-20 18:00:00+02:00")
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "night_injection_kwh": "sensor.new_night_inj"}
    )
    restored = await _restarted()
    assert restored._annual_kwh is None
    assert restored._register_pair_fault == ""
    reads.clear()
    first, second, third = _reads_patched()
    with first, second, third:
        await restored._ensure_annual_volume()
    assert "volume" in reads


async def test_a_setting_edited_during_the_day_read_is_not_stored_with_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An edit saved while the day's meter read runs reloads the entry, but
    the read in flight finishes first and its figures were stored under the
    settings as they stood at the save, the new ones. The reloaded entry then
    took the old wiring's volume and register verdict for the rest of the
    day. The figures carry the settings their read started under."""
    from custom_components.be_electricity_prices import (
        compare_quote,
        coordinator_meters,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "bi",
            "day_consumption_kwh": "sensor.day_cons",
            "night_consumption_kwh": "sensor.night_cons",
        },
    )
    entry.add_to_hass(hass)
    volume = compare_quote._AnnualVolume(4200.0, 365, "measured", measured=True)

    async def _volume(*_a: Any, **_k: Any) -> Any:
        return volume

    async def _measured(*_a: Any, **_k: Any) -> MeasuredKwh:
        # The user rewires the night register while the read runs.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "night_consumption_kwh": "sensor.new_night"}
        )
        return MeasuredKwh(4200.0, 365, "sensor.night_cons")

    coord = BePricesCoordinator(hass, entry)
    with (
        patch.object(compare_quote, "_annual_volume", new=_volume),
        patch.object(coordinator_meters, "_measured_kwh", new=_measured),
        patch.object(
            coordinator_meters, "_metered_sides", AsyncMock(return_value=None)
        ),
    ):
        await coord._ensure_annual_volume()
    saved: dict[str, Any] = {}

    async def _save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    async def _load() -> dict[str, Any]:
        return saved

    with patch.object(coord._store, "async_save", new=_save):
        await coord._save_persistent()
    reloaded = BePricesCoordinator(hass, entry)
    with patch.object(reloaded._store, "async_load", new=_load):
        await reloaded.async_load_persistent()
    assert reloaded._annual_kwh is None
    assert reloaded._register_pair_fault == ""
    assert reloaded._annual_kwh_day is None, "the new wiring is read"


async def test_yesterdays_meter_results_outlive_a_second_restart(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A restart on a later day takes the stored figures without the day's
    stamp, so the day is read again. The first refresh after it reads no
    meter but still saves, and that save dropped the figures: a second
    restart before the day's read landed, or a read that failed, started with
    no yearly volume and cleared the register card they named."""
    from custom_components.be_electricity_prices import compare_quote

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "consumption_kwh": "sensor.cons",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._annual_kwh_day = date(2026, 9, 20)
    coord._annual_kwh = 6000.0
    coord._annual_kwh_full_year = True
    coord._register_pair_fault = "sensor.cons_night"
    saved: dict[str, Any] = {}

    async def _save(payload: dict[str, Any]) -> None:
        saved.clear()
        saved.update(payload)

    async def _load() -> dict[str, Any]:
        return dict(saved)

    async def _restart_and_save() -> BePricesCoordinator:
        restored = BePricesCoordinator(hass, entry)
        with patch.object(restored._store, "async_load", new=_load):
            await restored.async_load_persistent()
        with patch.object(restored._store, "async_save", new=_save):
            await restored._save_persistent()
        return restored

    with patch.object(coord._store, "async_save", new=_save):
        await coord._save_persistent()
    freezer.move_to("2026-09-21 08:00:00+02:00")
    await _restart_and_save()
    again = await _restart_and_save()
    assert again._annual_kwh == 6000.0
    assert again._annual_kwh_full_year
    assert again._register_pair_fault == "sensor.cons_night"
    assert again._annual_kwh_day is None, "the day is still read"

    async def _busy(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("recorder busy")

    with patch.object(compare_quote, "_annual_volume", new=_busy):
        await again._ensure_annual_volume()
    with patch.object(again._store, "async_save", new=_save):
        await again._save_persistent()
    assert saved["meter_day"]["day"] == "2026-09-20"
    assert saved["meter_day"]["annual_kwh"] == 6000.0


async def test_a_recorder_that_does_not_answer_keeps_the_day_results(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A busy or locked database does not raise out of the meter reads: each
    read answers it with no rows, the same as a meter that measured nothing.
    The day was stamped on that, with no yearly volume and the register card
    cleared, and stored, so neither a later tick nor a restart the same day
    read it again."""
    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "bi",
            "day_consumption_kwh": "sensor.cons_day",
            "night_consumption_kwh": "sensor.cons_night",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._annual_kwh_day = date(2026, 9, 20)
    coord._annual_kwh = 6000.0
    coord._annual_kwh_full_year = True
    coord._register_pair_fault = "sensor.cons_night"
    saved: dict[str, Any] = {}

    async def _save(payload: dict[str, Any]) -> None:
        saved.clear()
        saved.update(payload)

    async def _load() -> dict[str, Any]:
        return dict(saved)

    with patch.object(coord._store, "async_save", new=_save):
        await coord._save_persistent()
    freezer.move_to("2026-09-21 08:00:00+02:00")
    again = BePricesCoordinator(hass, entry, defer_meter_reads=True)
    with patch.object(again._store, "async_load", new=_load):
        await again.async_load_persistent()
    calls: list[int] = []

    def _locked(*_a: Any, **_k: Any) -> Any:
        calls.append(1)
        raise RuntimeError("database is locked")

    with patch("homeassistant.components.recorder.get_instance", _locked):
        await again._ensure_annual_volume()
    assert calls, "the recorder was asked"
    assert again._annual_kwh == 6000.0
    assert again._annual_kwh_full_year
    assert again._register_pair_fault == "sensor.cons_night"
    assert again._annual_kwh_day is None, "the day is read again"
    with patch.object(again._store, "async_save", new=_save):
        await again._save_persistent()
    assert saved["meter_day"]["day"] == "2026-09-20"
    assert saved["meter_day"]["annual_kwh"] == 6000.0
    calls.clear()
    with patch("homeassistant.components.recorder.get_instance", _locked):
        await again._ensure_annual_volume()
    assert calls, "the next tick asks again"


async def test_a_register_a_total_bills_for_has_its_own_wording(
    hass: HomeAssistant, freezer: Any, meters_recorded: None
) -> None:
    """A broken register whose side the totals sensor bills in full raised
    the card saying the running cost reads low, which was false. It is still
    named, under the same issue id, on a wording that says the cost is
    unaffected; beside a fault that does move the cost, the card names that
    one on the usual wording."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices import (
        compare_quote,
        coordinator_meters,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh
    from custom_components.be_electricity_prices.meter_hourly import (
        MeteredHours,
        MeteredSides,
    )

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "bi",
            "day_consumption_kwh": "sensor.day_cons",
            "night_consumption_kwh": "sensor.night_cons",
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
            "solar_regime": "injection",
        },
        title="Eneco (Flanders)",
    )
    entry.add_to_hass(hass)
    volume = compare_quote._AnnualVolume(3500.0, 365, "measured", measured=True)
    covered = MeasuredKwh(2600.0, 263, "sensor.night_cons", covered=True)
    registry = ir.async_get(hass)
    issue_id = f"register_pair_incomplete_{entry.entry_id}"

    async def _card(silent: tuple[str, ...]) -> tuple[str, str | None]:
        coord = BePricesCoordinator(hass, entry)
        sides = MeteredSides(
            MeteredHours({}, ("sensor.cons",)),
            MeteredHours({}, ("sensor.inj",)),
            silent,
        )
        with (
            patch.object(
                compare_quote, "_annual_volume", AsyncMock(return_value=volume)
            ),
            patch.object(
                coordinator_meters, "_measured_kwh", AsyncMock(return_value=covered)
            ),
            patch.object(
                coordinator_meters, "_metered_sides", AsyncMock(return_value=sides)
            ),
        ):
            await coord._ensure_annual_volume()
        coord._sync_register_pair_issue()
        issue = registry.async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.translation_placeholders is not None
        return issue.translation_placeholders["entities"], issue.translation_key

    assert await _card(()) == ("sensor.night_cons", "register_pair_covered")
    assert await _card(("sensor.inj",)) == ("sensor.inj", "register_pair_incomplete")


async def test_a_diverged_pair_is_logged_as_the_bill_reads_it(
    hass: HomeAssistant, freezer: Any, caplog: Any
) -> None:
    """The divergence warning came from the yearly volume read, over the
    trailing year, where the night register's 277 days outnumber a totals
    sensor that started in February, so it said only the days both registers
    report are billed. The year to date bills that totals sensor. The warning
    is logged once a day now, over the window the bill reads, and names the
    sensor the bill reads."""
    from custom_components.be_electricity_prices import energy_meters

    freezer.move_to("2026-09-26 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "bi",
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
            "consumption_kwh": "sensor.total",
        },
        title="Eneco (Flanders)",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    spans = {
        "sensor.day": (date(2025, 1, 1), date(2026, 9, 25), 6.0),
        "sensor.night": (date(2025, 1, 1), date(2026, 6, 30), 4.0),
        "sensor.total": (date(2026, 2, 1), date(2026, 9, 25), 10.0),
    }

    async def _daily(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        first, last, kwh = spans[entity_id]
        days = (min(end, last) - max(start, first)).days + 1
        return {max(start, first) + timedelta(days=i): kwh for i in range(days)}

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(energy_meters, "_sum_hourly_kwh", AsyncMock(return_value={})),
        caplog.at_level("WARNING"),
    ):
        await coord._ensure_annual_volume()
    logged = [r.getMessage() for r in caplog.records if "diverged" in r.getMessage()]
    # The meters by their settings: the entity ids are the household's own.
    assert logged == [
        "the day_consumption_kwh meter covers 268 days between 2026-01-01 and "
        "2026-09-26 while the night_consumption_kwh meter covers 181, so the "
        "consumption pair has diverged; its totals sensor, the consumption_kwh "
        "meter, is billed instead"
    ]


async def test_no_injection_repairs_card_without_a_solar_regime(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Without a solar regime the bill does not read the injection meters, so
    a broken injection register leaves nothing short, and the card that says
    the running cost reads low would be wrong. They are not read at all."""
    from custom_components.be_electricity_prices import (
        compare_quote,
        coordinator_meters,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "bi",
            "day_consumption_kwh": "sensor.day_cons",
            "night_consumption_kwh": "sensor.night_cons",
            "day_injection_kwh": "sensor.day_inj",
            "night_injection_kwh": "sensor.night_inj",
            "solar_regime": "none",
        },
        title="Eneco (Flanders)",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    volume = compare_quote._AnnualVolume(3500.0, 365, "measured", measured=True)
    sides: list[str] = []

    async def _measured(
        _hass: object,
        _entry: object,
        _start: date,
        _end: date,
        *,
        side: str = "consumption",
        warn: bool = False,
    ) -> MeasuredKwh:
        sides.append(side)
        return MeasuredKwh(0.0, 0, "sensor.night_inj" if side == "injection" else "")

    with (
        patch.object(compare_quote, "_annual_volume", AsyncMock(return_value=volume)),
        patch.object(coordinator_meters, "_measured_kwh", new=_measured),
    ):
        await coord._ensure_annual_volume()
    assert "injection" not in sides
    assert coord._register_pair_fault == ""


async def test_a_silent_meter_side_is_named_in_repairs(
    hass: HomeAssistant, freezer: Any, meters_recorded: None
) -> None:
    """A consumption meter that stopped while feed-in carries on is left out
    of both sides by the walks, which reads low with nothing else to say why.
    The daily volume read names it on the same card as a stopped register."""
    from custom_components.be_electricity_prices import (
        compare_quote,
        coordinator_meters,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh
    from custom_components.be_electricity_prices.meter_hourly import (
        MeteredHours,
        MeteredSides,
    )

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
        },
        title="Eneco (Flanders)",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    volume = compare_quote._AnnualVolume(3500.0, 365, "measured", measured=True)
    silent = MeteredSides(
        MeteredHours({}, ("sensor.cons",)),
        MeteredHours({}, ("sensor.inj",)),
        ("sensor.cons",),
    )
    with (
        patch.object(compare_quote, "_annual_volume", AsyncMock(return_value=volume)),
        patch.object(
            coordinator_meters,
            "_measured_kwh",
            AsyncMock(return_value=MeasuredKwh(3500.0, 365)),
        ),
        patch.object(
            coordinator_meters, "_metered_sides", AsyncMock(return_value=silent)
        ),
    ):
        await coord._ensure_annual_volume()
    assert coord._register_pair_fault == "sensor.cons"


@pytest.mark.parametrize("regime", ["none", "injection"])
async def test_a_consumption_meter_with_no_statistics_is_named_once(
    hass: HomeAssistant, freezer: Any, regime: str
) -> None:
    """A lone consumption sensor compiling no statistics bills the year on
    today's live reading alone. Without a solar regime nothing named it, and
    beside a working feed-in meter it was named twice, once as the volume
    read and once as the silent side."""
    from custom_components.be_electricity_prices import energy_meters

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
            "solar_regime": regime,
        },
        title="Eneco (Flanders)",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    first = dt_util.start_of_local_day(date(2025, 9, 1)).astimezone(UTC)

    async def _rows(
        _hass: object,
        entity_id: str,
        _start: date,
        _end: date,
        period: str,
        _fields: object = None,
    ) -> list[dict[str, float]]:
        if entity_id != "sensor.inj":
            return []
        step = timedelta(days=1) if period == "day" else timedelta(hours=1)
        count = 384 if period == "day" else 384 * 24
        return [
            {"start": (first + i * step).timestamp(), "change": 0.1}
            for i in range(count)
        ]

    async def _live(_hass: object, entity_id: str, _today: date) -> float | None:
        return 7.0 if entity_id == "sensor.cons" else 1.0

    with (
        patch.object(energy_meters, "_recorder_rows", new=_rows),
        patch.object(energy_meters, "_live_today_kwh", new=_live),
    ):
        await coord._ensure_annual_volume()
    assert coord._register_pair_fault == "sensor.cons"


async def test_a_year_of_sold_export_is_measured_for_the_feed_in_bonus(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A first-year feed-in bonus multiplies a year of the export the
    household sells. The daily volume read measures it, a full trailing year
    or nothing, and a compensation meter nets it instead of selling it, which
    is what a volume tranche does not fill."""
    from custom_components.be_electricity_prices import (
        compare_quote,
        coordinator_meters,
    )
    from custom_components.be_electricity_prices.annual_volume import (
        entry_annual_injection_kwh,
        entry_annual_netted_kwh,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh

    freezer.move_to("2026-09-20 12:00:00+02:00")
    volume = compare_quote._AnnualVolume(3500.0, 365, "measured", measured=True)

    async def measured(regime: str, days: int) -> tuple[float, float]:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "supplier": "mega",
                "contract": "mega_smart_fixed",
                "region": "flanders",
                "dso": "fluvius_antwerpen",
                "meter": "mono",
                "solar_regime": regime,
                "consumption_kwh": "sensor.cons",
                "injection_kwh": "sensor.inj",
            },
            title="Mega (Flanders)",
        )
        entry.add_to_hass(hass)
        coord = BePricesCoordinator(hass, entry)
        with (
            patch.object(
                compare_quote, "_annual_volume", AsyncMock(return_value=volume)
            ),
            patch.object(
                coordinator_meters,
                "_measured_kwh",
                AsyncMock(return_value=MeasuredKwh(2900.0, days)),
            ),
        ):
            await coord._ensure_annual_volume()
        return (
            entry_annual_injection_kwh(entry, coord),
            entry_annual_netted_kwh(entry, coord),
        )

    # 360 days of it covers the year and is scaled over the five missing.
    year = pytest.approx(2900.0 * 365 / 360)
    assert await measured("injection", 360) == (year, 0.0)
    # A summer is not a year.
    assert await measured("injection", 120) == (0.0, 0.0)
    assert await measured("compensation", 120) == (0.0, 0.0)
    # Netted, not sold.
    assert await measured("compensation", 360) == (0.0, year)
    # No solar, nothing read.
    assert await measured("none", 360) == (0.0, 0.0)


def test_repair_issue_kinds_match_the_declared_strings() -> None:
    """strings.json is the source of truth for what can be raised. Adding an
    issue there without adding it here (and to async_remove_entry) leaves it
    lingering in the Repairs panel after the entry is gone, which is how
    exclusive_night_rate_missing and impact_rates_missing were missed."""
    import json
    from pathlib import Path

    strings = json.loads(
        (
            Path(__file__).resolve().parent.parent
            / "custom_components"
            / "be_electricity_prices"
            / "strings.json"
        ).read_text(encoding="utf-8")
    )
    # The three supplier_deprecated variants share ONE issue id and differ
    # only in translation_key, so only the base name is a removable kind, and
    # register_pair_covered is register_pair_incomplete's second wording, as
    # brussels_power_term_indicative is brussels_power_term_missing's,
    # federal_levies_unread excise_law_unread's, contract_withdrawn_no_spots
    # contract_withdrawn's and feed_in_not_printed feed_in_uncredited's.
    declared = set(strings["issues"]) - {
        "supplier_deprecated_no_successor",
        "supplier_deprecated_ended",
        "supplier_deprecated_ended_no_successor",
        "register_pair_covered",
        "brussels_power_term_indicative",
        "federal_levies_unread",
        "contract_withdrawn_no_spots",
        "feed_in_not_printed",
    }
    assert declared == set(_REPAIR_ISSUE_KINDS)


async def test_async_remove_entry_clears_all_repair_issues(
    hass: HomeAssistant,
) -> None:
    """Every issue id embeds the entry id, so once the entry is gone the
    coordinator can no longer auto-resolve any of them: async_remove_entry
    has to clear each one or it lingers in the Repairs panel forever.

    Raised straight through the registry rather than via the coordinator:
    several are mutually exclusive by construction (extractor_failed vs
    extractor_unreachable), and what is under test is the removal list, not
    how each issue comes to be raised."""
    from custom_components.be_electricity_prices import async_remove_entry

    entry = _entry()
    entry.add_to_hass(hass)
    for kind in _REPAIR_ISSUE_KINDS:
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{kind}_{entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=kind,
        )

    registry = ir.async_get(hass)
    for kind in _REPAIR_ISSUE_KINDS:
        assert registry.async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}") is not None

    await async_remove_entry(hass, entry)

    for kind in _REPAIR_ISSUE_KINDS:
        assert registry.async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}") is None


async def test_evict_shared_caches_drops_rows_for_tuple(hass: HomeAssistant) -> None:
    """evict_shared_caches must remove every cache row pinned to the
    given (supplier, contract, region) tuple, leaving rows for other
    tuples untouched."""
    from custom_components.be_electricity_prices.snapshot_store import _SharedSnapshot

    key_us = ("eneco", "power_fix", "wallonia")
    key_other = ("bolt", "bolt_fix", "wallonia")

    snap = _fake_snapshot()
    fetched_at = dt_util.utcnow()
    _shared_snapshots(hass)[key_us] = _SharedSnapshot(
        snapshot=snap, fetched_at=fetched_at, probe_key="ours"
    )
    _shared_snapshots(hass)[key_other] = _SharedSnapshot(
        snapshot=snap, fetched_at=fetched_at, probe_key="theirs"
    )
    _shared_failed_fetches(hass)[key_us] = _failed_fetch(fetched_at, "ours-error")
    _shared_failed_fetches(hass)[key_other] = _failed_fetch(fetched_at, "theirs-error")
    monthly = _monthly_snapshots(hass)
    monthly[("eneco", "power_fix", "wallonia", "2026-01")] = snap
    monthly[("bolt", "bolt_fix", "wallonia", "2026-01")] = snap

    evict_shared_caches(hass, key_us, "eneco")

    assert key_us not in _shared_snapshots(hass)
    assert key_other in _shared_snapshots(hass)  # other tuple preserved
    assert key_us not in _shared_failed_fetches(hass)
    assert key_other in _shared_failed_fetches(hass)
    assert ("eneco", "power_fix", "wallonia", "2026-01") not in _monthly_snapshots(hass)
    assert ("bolt", "bolt_fix", "wallonia", "2026-01") in _monthly_snapshots(hass)


async def test_a_card_fetch_that_never_returns_fails_within_the_budget(
    hass: HomeAssistant,
) -> None:
    """The per-request timeouts bound the network, not the parse, so a parse
    that never returned held the tick and the per-key lock for good. It now
    fails as a timeout, named so last_error says what happened, and the lock
    is free for the next tick."""
    from custom_components.be_electricity_prices import snapshot_store

    async def _hang(*args: Any, **kwargs: Any) -> None:
        await asyncio.Event().wait()

    key = ("eneco", "power_fix", "wallonia")
    with patch.object(snapshot_store, "_CARD_FETCH_BUDGET_S", 0.05):
        got = await snapshot_store.fetch_shared(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(fetch=_hang),
            *key[1:],
            supplier=key[0],
        )
    assert got.source == "failed"
    assert isinstance(got.error, TimeoutError)
    assert got.error_message == "eneco: no card within 0.05 s"
    assert not _shared_lock(hass, key).locked()


async def test_evict_shared_caches_keeps_held_lock(hass: HomeAssistant) -> None:
    """A held lock must NOT be popped during eviction; otherwise a
    re-created entry on the same tuple would get a fresh lock and the
    dedup property would silently break."""
    key = ("eneco", "power_fix", "wallonia")
    lock = _shared_lock(hass, key)
    await lock.acquire()
    try:
        evict_shared_caches(hass, key, "eneco")
        # Held lock stays in the bucket: future _shared_lock(hass, key)
        # must return the same Lock object.
        assert _shared_lock(hass, key) is lock
    finally:
        lock.release()


async def test_async_remove_entry_clears_stale_issue(hass: HomeAssistant) -> None:
    """async_remove_entry must drop the per-entry repair issue so it
    doesn't linger after the entry that owns it is gone."""
    from custom_components.be_electricity_prices import async_remove_entry

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._sync_stale_issue(True)
    registry = ir.async_get(hass)
    issue_id = f"snapshot_stale_{entry.entry_id}"
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    await async_remove_entry(hass, entry)

    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_a_store_written_under_an_older_version_is_dropped(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The profiles and the held costs are both rebuilt by the next refresh,
    so a blob from an older store version is dropped. A plain Store raises
    NotImplementedError out of async_load instead, which fails setup."""
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    for key, data in (
        (f"{DOMAIN}_profiles", {"profiles": []}),
        (f"{DOMAIN}_costs_{entry.entry_id}", {"inputs": "old"}),
    ):
        hass_storage[key] = {"version": 0, "key": key, "data": data}
    coord = BePricesCoordinator(hass, entry)

    await coord.async_load_persistent()

    assert not coord._held_costs
    assert _profile_cache(hass) == {}


async def test_the_shared_profile_store_goes_with_the_last_entry(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The Synergrid curves are kept once per installation, not per entry,
    so removing an entry must leave them for the others; removing the last
    one left up to about 0,8 MB in .storage for good."""
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
        _save_profile_cache,
    )

    first = _entry()
    first.add_to_hass(hass)
    second = _entry()
    second.add_to_hass(hass)
    _profile_cache(hass)[("spp", 2026, "")] = (
        {(1, 1, 0): 0.5},
        dt_util.utcnow(),
    )
    await _save_profile_cache(hass)
    await hass.async_block_till_done()
    key = f"{DOMAIN}_profiles"
    assert key in hass_storage

    await hass.config_entries.async_remove(first.entry_id)
    await hass.async_block_till_done()
    assert key in hass_storage

    await hass.config_entries.async_remove(second.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_save_persistent_skipped_after_runtime_data_swapped(
    hass: HomeAssistant,
) -> None:
    """A slow tick that finishes after the entry has been reloaded
    (runtime_data points at a fresh coordinator) must not overwrite
    the new coord's saved file."""
    entry = _entry()
    entry.add_to_hass(hass)
    old_coord = BePricesCoordinator(hass, entry)
    new_coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = new_coord  # simulate post-reload state

    saved = False

    async def _fake_save(_payload: object) -> None:
        nonlocal saved
        saved = True

    with patch.object(old_coord._store, "async_save", new=_fake_save):
        await old_coord._save_persistent()

    assert saved is False, "obsolete coordinator must not overwrite the cache file"


async def test_save_persistent_skipped_once_the_entry_is_unloaded(
    hass: HomeAssistant,
) -> None:
    """A tick that resumes after the entry was removed must not write: it
    would recreate the storage blob async_remove_entry just deleted, and the
    reload guards beside this one do not fire on a removal, since the entry's
    data is unchanged. Deleting the guard left every test green."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    saved: list[object] = []

    async def _fake_save(payload: object) -> None:
        saved.append(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        coord._unloaded = True
        await coord._save_persistent()
        assert saved == [], "an unloaded coordinator must not write its file"
        # The same coordinator writes while it is live, so the silence above
        # is the guard's and not a save that could not have happened anyway.
        coord._unloaded = False
        await coord._save_persistent()
    assert len(saved) == 1


async def test_a_failed_unload_leaves_the_coordinator_live(
    hass: HomeAssistant,
) -> None:
    """The mute is set only once the platforms have unloaded. A failed unload
    leaves the entry loaded, and muting its coordinator anyway would stop its
    persistence and Repairs sync until Home Assistant restarts; setting the
    flag before the outcome was known passed every test."""
    from custom_components.be_electricity_prices import async_unload_entry

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError(
            "card has no text layer: 348 characters across 5 page(s)"
        )

    entry = _entry()
    entry.add_to_hass(hass)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_textless_fetch),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
    coord = entry.runtime_data
    assert isinstance(coord, BePricesCoordinator)

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)
    ):
        assert await async_unload_entry(hass, entry) is False
    assert coord._unloaded is False

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()


async def test_unloading_an_entry_mutes_its_coordinator(
    hass: HomeAssistant,
) -> None:
    """The one path that sets ``_unloaded``, run for real.

    No test unloaded an entry at all, so the flag the persistence and Repairs
    guards key on was never set by the code that owns it, and a regression in
    async_unload_entry would have left a slow tick free to write after it.
    """

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError(
            "card has no text layer: 348 characters across 5 page(s)"
        )

    entry = _entry()
    entry.add_to_hass(hass)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_textless_fetch),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
    coord = entry.runtime_data
    assert isinstance(coord, BePricesCoordinator)
    assert coord._unloaded is False

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert coord._unloaded is True


@pytest.mark.parametrize("stop", ["disable", "remove"])
async def test_an_entry_stopped_for_good_takes_its_repairs_cards_with_it(
    hass: HomeAssistant, stop: str
) -> None:
    """Disabled or removed, no setup follows, so no tick would ever delete the
    cards the entry raised."""
    from homeassistant.config_entries import ConfigEntryDisabler

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError(
            "card has no text layer: 348 characters across 5 page(s)"
        )

    entry = _entry()
    entry.add_to_hass(hass)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_textless_fetch),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
    registry = ir.async_get(hass)
    issue_id = f"extractor_unreadable_no_prices_{entry.entry_id}"
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    if stop == "disable":
        await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
    else:
        await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_a_reload_keeps_an_ignored_repairs_card_ignored(
    hass: HomeAssistant,
) -> None:
    """A reload unloads the entry, and saving the settings reloads it. Its
    cards were deleted there, which dropped the user's choice to ignore one,
    and the first tick raised it afresh. They stay through the unload, and
    the card the entry still holds stays ignored."""

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError(
            "card has no text layer: 348 characters across 5 page(s)"
        )

    entry = _entry()
    entry.add_to_hass(hass)
    registry = ir.async_get(hass)
    issue_id = f"extractor_unreadable_no_prices_{entry.entry_id}"
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_textless_fetch),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
        assert registry.async_get_issue(DOMAIN, issue_id) is not None
        registry.async_ignore(DOMAIN, issue_id, True)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.dismissed_version is not None


async def test_a_typed_card_clears_the_notice_of_a_picture_reading(
    hass: HomeAssistant,
) -> None:
    """An entry moved onto the custom supplier from one whose card was read
    off a picture keeps its Repairs cards through the reload, and its own
    figures are no reading of a picture: the first tick clears the notice."""
    from custom_components.be_electricity_prices.const import (
        CUSTOM_CONTRACT_FIXED,
        SUPPLIER_CUSTOM,
    )

    entry = make_entry(
        supplier=SUPPLIER_CUSTOM,
        contract=CUSTOM_CONTRACT_FIXED,
        custom_energy_single=0.3,
    )
    entry.add_to_hass(hass)
    issue_id = f"card_read_by_ocr_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="card_read_by_ocr",
    )
    coord = BePricesCoordinator(hass, entry)
    coord._card_read_by_ocr = True
    coord._refresh_custom_snapshot()
    assert not coord._card_read_by_ocr
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_disabling_a_retrying_entry_clears_its_repairs_cards(
    hass: HomeAssistant,
) -> None:
    """Home Assistant does not unload an entry whose setup is retrying, it
    only stops it, so its cards are cleared when it stops."""
    from homeassistant.config_entries import ConfigEntryDisabler

    entry = _entry()
    entry.add_to_hass(hass)
    issue_id = f"snapshot_stale_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="snapshot_stale",
    )

    async def _timeout_fetch(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_timeout_fetch),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is False
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_save_persistent_runs_during_first_refresh(
    hass: HomeAssistant,
) -> None:
    """Regression: BePricesCoordinator.async_config_entry_first_refresh
    triggers _save_persistent before HA's setup hook assigns
    entry.runtime_data. The identity guard must not raise (runtime_data
    is absent) and must allow the save to proceed."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    # Do not assign entry.runtime_data: that's the pre-first-refresh
    # state. The coordinator's _snapshot is None too, so the file
    # carries only the peak/identity payload, but the call must not
    # raise.
    saved_payload: dict[str, object] | None = None

    async def _fake_save(payload: dict[str, object]) -> None:
        nonlocal saved_payload
        saved_payload = payload

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()

    assert saved_payload is not None, (
        "first-refresh save must succeed (runtime_data not yet assigned)"
    )
    assert saved_payload["entry_supplier"] == entry.data["supplier"]


async def test_save_persistent_skips_when_entry_tuple_drifted(
    hass: HomeAssistant,
) -> None:
    """OptionsFlow mutates entry.data via async_update_entry before the
    reload listener swaps runtime_data. A slow tick on the OLD
    coordinator that resumes in that window must NOT write to disk:
    the save would either stamp the OLD tuple (which the load path
    later has to discard) or worse, race the new coord's first write.
    Skipping outright lets the new coord own the blob from the first
    save."""
    entry = _entry()
    entry.add_to_hass(hass)
    old_coord = BePricesCoordinator(hass, entry)

    # Simulate OptionsFlow: entry.data swapped to a different supplier.
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, "supplier": "bolt", "contract": "bolt_fix"},
    )

    saved_payload: dict[str, object] | None = None

    async def _fake_save(payload: dict[str, object]) -> None:
        nonlocal saved_payload
        saved_payload = payload

    with patch.object(old_coord._store, "async_save", new=_fake_save):
        await old_coord._save_persistent()

    assert saved_payload is None


async def test_save_persistent_skipped_during_reload_window(
    hass: HomeAssistant,
) -> None:
    """The OLD coordinator's tuple guard must skip the save when
    OptionsFlow has already swapped entry.data but the new coordinator
    isn't yet assigned to runtime_data.

    Production _save_persistent has two guards: (1) the runtime_data
    isinstance check (covered by
    test_save_persistent_skipped_when_runtime_data_replaced) and (2)
    the tuple guard against entry.data drift. This test exercises the
    second guard. Any runtime_data that is not a coordinator stands in
    for the brief window after async_unload but before
    async_setup_entry assigns the new coord; that branch is not what
    the assertion validates."""
    entry = _entry()
    entry.add_to_hass(hass)
    old_coord = BePricesCoordinator(hass, entry)

    # Not a coordinator, so the isinstance(BePricesCoordinator) check fails
    # as it does with runtime_data absent.
    entry.runtime_data = type("UndefinedType", (), {"_singleton": 0})()

    # Simulate OptionsFlow having swapped entry.data BEFORE the new
    # coord lands. The tuple guard must skip the save.
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, "supplier": "bolt", "contract": "bolt_fix"},
    )

    saved: list[dict[str, object]] = []

    async def _fake_save(payload: dict[str, object]) -> None:
        saved.append(payload)

    with patch.object(old_coord._store, "async_save", new=_fake_save):
        await old_coord._save_persistent()

    assert saved == [], (
        "obsolete coordinator must not write during the reload window "
        "when entry.data has drifted"
    )


async def test_load_persistent_discards_blob_for_other_supplier(
    hass: HomeAssistant,
) -> None:
    """async_load_persistent must reject a cached snapshot whose
    persisted (supplier, contract, region) tuple differs from the
    entry's current data, so an OptionsFlow change followed by a
    restart does not serve the previous supplier's rates."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",  # entry currently configured for eneco
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
            "api_key": "k",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    stale_payload: dict[str, object] = {
        "entry_supplier": "bolt",  # blob written under a different supplier
        "entry_contract": "bolt_fix",
        "entry_region": "wallonia",
        "snapshot": {
            "_cached_at": "2026-04-30T12:00:00+00:00",
            "_probe_key": "stale",
            "_schema_version": 7,
            "supplier": "bolt",
            "contract": "bolt_fix",
            "energy_kind": "fixed",
            "energy": {"single": 0.18},
            "dsos": {"ores": {"distribution_single": 0.10, "transport": 0.0145}},
            "taxes": {},
            "source_url": "test://",
            "publication_label": "april 2026",
            "valid_until": None,
            "injection": None,
        },
    }

    async def _fake_load() -> dict[str, object]:
        return stale_payload

    with patch.object(coord._store, "async_load", new=_fake_load):
        await coord.async_load_persistent()

    assert coord._snapshot is None
    assert coord._snapshot_fetched_at is None


async def test_load_persistent_drops_historical_spots_on_tuple_mismatch(
    hass: HomeAssistant,
) -> None:
    """When the persisted snapshot tuple differs from the current entry
    (e.g. user just swapped a Cociter dynamic contract for an Eneco
    fixed one via OptionsFlow), the ENTSO-E historical spots harvested
    under the previous tuple are no longer queried by any code path on
    the new contract. Loading them anyway leaves stale state in memory
    and re-saves it indefinitely; the load must skip them whenever the
    tuple guard rejects the snapshot."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
            "api_key": "k",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    stale_payload: dict[str, object] = {
        "entry_supplier": "cociter",
        "entry_contract": "cociter_dynamic",
        "entry_region": "wallonia",
        "historical_spots": {
            "2026-01-01T00:00:00+00:00": 0.123,
            "2026-01-01T01:00:00+00:00": 0.125,
        },
    }

    async def _fake_load() -> dict[str, object]:
        return stale_payload

    with patch.object(coord._store, "async_load", new=_fake_load):
        await coord.async_load_persistent()

    assert coord._historical_spots == {}, (
        "historical_spots from a different supplier tuple must be discarded"
    )


async def test_force_refresh_keeps_the_price_history_by_default(
    hass: HomeAssistant,
) -> None:
    """An ordinary refresh must not throw away the year's spot cache.

    Refilling it re-fetches every day since 1 January in week-sized chunks
    against a rate-limited endpoint, which is far too much to spend on a
    service users call to pick up a new tariff card."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hour = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    coord._historical_spots = {hour: 0.11}
    coord._complete_spot_days = {date(2026, 3, 1)}
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    await coord.async_force_refresh()

    assert coord._historical_spots == {hour: 0.11}
    assert coord._complete_spot_days == {date(2026, 3, 1)}
    # The live today/tomorrow cache still goes, as it always did.
    assert coord._spot_cache == {}


async def test_force_refresh_clears_the_price_history_on_request(
    hass: HomeAssistant,
) -> None:
    """clear_history is the only thing that can repair that cache.

    _ensure_historical_spots re-fetches a day holding fewer than 20 of its 24
    hours, so a day that is complete but WRONG is never revisited, and nothing
    else empties the dict before the year-end prune. Without this the only
    escape from one bad cached price was deleting and re-adding the entry.

    The day-completeness markers have to go with it: leaving them would tell
    the next fill that every day is already covered, and the cache would come
    back empty rather than refreshed."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hour = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    handed = coord._historical_spots = {hour: 62.5}
    handed_quarters = coord._historical_spot_quarters = {hour: [62.5] * 4}
    coord._complete_spot_days = {date(2026, 3, 1)}
    coord._spot_day_retry_at = {date(2026, 2, 2): datetime(2026, 2, 2, tzinfo=UTC)}
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    await coord.async_force_refresh(clear_history=True)

    assert coord._historical_spots == {}
    # Both caches come off the same fetch, so the repair has to take both or
    # it leaves half the bad hour behind.
    assert coord._historical_spot_quarters == {}
    assert coord._complete_spot_days == set()
    assert coord._spot_day_retry_at == {}
    # A backfill under way holds the ones it was handed: emptied under it, the
    # hours it had left were written at no energy.
    assert handed == {hour: 62.5}
    assert handed_quarters == {hour: [62.5] * 4}


async def test_year_end_walks_again_on_repaired_spots(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The year-end memo was keyed on the number of cached hours.

    clear_history refills the same hours, and a day fetched again on the
    15-minute product replaces hours already held, so the count did not move
    and projected_year_end_cost stayed on the wrong prices until the next
    day. A merge that only repeats what is held must still reuse the walk."""
    from custom_components.be_electricity_prices import coordinator_costs

    freezer.move_to("2026-09-26 12:30:00+02:00")
    entry = make_entry(consumption_kwh="sensor.cons")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="eneco",
        contract="power_fix",
        energy=SpotMonthlyRates(factor=1.1, base=0.02),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    hour = datetime(2026, 8, 10, 10, 0, tzinfo=UTC)
    coord._historical_spots = {hour: 1.5}

    async def refill(*_a: Any, **_k: Any) -> None:
        if not coord._historical_spots:
            coord._merge_spot_window({hour: 0.08}, False)

    coord._ensure_historical_spots = refill  # type: ignore[method-assign]
    walk = AsyncMock(return_value=812.5)
    with (
        patch.object(
            coordinator_costs, "_compute_current_year_cost", AsyncMock(return_value=0.0)
        ),
        patch.object(coordinator_costs, "_compute_year_end_cost", walk),
    ):
        await coord._async_update_data()
        let_the_fetch_interval_pass(coord)
        await coord._async_update_data()
        assert walk.await_count == 2
        await coord.async_force_refresh(clear_history=True, wait=True)
        assert coord._historical_spots == {hour: 0.08}
        assert walk.await_count == 3
        coord._merge_spot_window({hour: 0.08}, False)
        let_the_fetch_interval_pass(coord)
        await coord._async_update_data()
        assert walk.await_count == 3
        coord._merge_spot_window({hour: 0.09}, False)
        let_the_fetch_interval_pass(coord)
        await coord._async_update_data()
        assert walk.await_count == 4


async def test_load_persistent_drops_an_impossible_cached_spot(
    hass: HomeAssistant,
) -> None:
    """A cached price that could not have been published is discarded.

    A persisted spot used to be trusted forever: _ensure_historical_spots only
    fetches a day holding fewer than 20 of its 24 hours, so a day that is
    COMPLETE but wrong was never revisited, and nothing else clears the cache
    before the year-end prune. One value on the wrong scale therefore skewed a
    dynamic contract's whole year-to-date bill for the life of the entry, with
    no way for the user to correct it short of deleting the entry.

    Dropping it is what repairs the cache: the day falls under the refetch
    threshold and the next tick replaces it from ENTSO-E."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "api_key": "k",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    payload: dict[str, object] = {
        "entry_supplier": "cociter",
        "entry_contract": "cociter_dynamic",
        "entry_region": "wallonia",
        "historical_spots": {
            # Ordinary hour, and a negative one: Belgian day-ahead goes
            # negative routinely and must survive.
            "2026-01-01T00:00:00+00:00": 0.123,
            "2026-01-01T01:00:00+00:00": -0.04,
            # EUR/MWh left unscaled among EUR/kWh neighbours, three orders out.
            "2026-01-01T02:00:00+00:00": 62.5,
        },
    }

    async def _fake_load() -> dict[str, object]:
        return payload

    with patch.object(coord._store, "async_load", new=_fake_load):
        await coord.async_load_persistent()

    assert coord._historical_spots == {
        datetime(2026, 1, 1, 0, 0, tzinfo=UTC): 0.123,
        datetime(2026, 1, 1, 1, 0, tzinfo=UTC): -0.04,
    }


async def test_load_persistent_drops_an_hour_whose_quarter_is_impossible(
    hass: HomeAssistant,
) -> None:
    """The whole list goes, not the offending slot.

    A short quarter list would silently re-weight the hour's mean. The hourly
    value stays, because it passed its own check: the hour then prices energy
    as it always did and credits feed-in off that mean, which is the answer
    the slots refine rather than the one they replace.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "custom",
            "contract": "custom_dynamic",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "dynamic",
            "solar_regime": "injection",
            "api_key": "k",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    good = "2026-01-01T00:00:00+00:00"
    bad = "2026-01-01T01:00:00+00:00"
    payload: dict[str, object] = {
        "entry_supplier": "custom",
        "entry_contract": "custom_dynamic",
        "entry_region": "flanders",
        "historical_spots": {good: 0.1, bad: 0.1},
        "historical_spot_quarters": {
            # Negative slots are routine on the Belgian day-ahead and survive.
            good: [-0.06, -0.02, 0.01, 0.05],
            # EUR/MWh left unscaled among EUR/kWh neighbours.
            bad: [0.1, 0.1, 62.5, 0.1],
        },
    }

    async def _fake_load() -> dict[str, object]:
        return payload

    with patch.object(coord._store, "async_load", new=_fake_load):
        await coord.async_load_persistent()

    when = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert coord._historical_spot_quarters == {when: [-0.06, -0.02, 0.01, 0.05]}
    # The bad hour keeps its own hourly price, which passed its own check: it
    # prices that hour's energy as it always did and credits feed-in off the
    # mean, and a day one hour short is not re-fetched anyway, so taking the
    # hourly value out too would forfeit a sane energy price for good.
    assert coord._historical_spots == {
        when: 0.1,
        datetime(2026, 1, 1, 1, 0, tzinfo=UTC): 0.1,
    }


async def test_save_persistent_round_trips_the_quarter_cache(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A restart must not cost the entry its one-time year of 15-minute slots."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = _floored_quarter_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hour = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    coord._historical_spots = {hour: 0.20}
    coord._historical_spot_quarters = {hour: [0.05, 0.15, 0.25, 0.35]}
    saved: dict[str, object] = {}

    async def _fake_save(payload: dict[str, object]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()

    assert saved["historical_spot_quarters"] == {
        "2026-01-01T10:00:00+00:00": [0.05, 0.15, 0.25, 0.35]
    }

    restored = BePricesCoordinator(hass, entry)

    async def _fake_load() -> dict[str, object]:
        return saved

    with patch.object(restored._store, "async_load", new=_fake_load):
        await restored.async_load_persistent()

    assert restored._historical_spot_quarters == {hour: [0.05, 0.15, 0.25, 0.35]}


async def test_load_persistent_keeps_historical_spots_on_tuple_match(
    hass: HomeAssistant,
) -> None:
    """Symmetric to the discard test: when the persisted tuple matches
    the current entry, historical_spots survive the load. Without this
    a future refactor that always-drops historical_spots would still
    pass the discard test but silently lose every dynamic-contract
    entry's YTD spot cache across HA restarts."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "api_key": "k",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    payload: dict[str, object] = {
        "entry_supplier": "cociter",
        "entry_contract": "cociter_dynamic",
        "entry_region": "wallonia",
        "historical_spots": {
            "2026-01-01T00:00:00+00:00": 0.123,
            "2026-01-01T01:00:00+00:00": 0.125,
        },
    }

    async def _fake_load() -> dict[str, object]:
        return payload

    with patch.object(coord._store, "async_load", new=_fake_load):
        await coord.async_load_persistent()

    expected = {
        datetime(2026, 1, 1, 0, 0, tzinfo=UTC): 0.123,
        datetime(2026, 1, 1, 1, 0, tzinfo=UTC): 0.125,
    }
    assert coord._historical_spots == expected


@pytest.mark.parametrize(
    ("source", "restored"),
    [({}, False), ({"keyless_spots": True}, True), ({"api_key": "k"}, True)],
)
async def test_an_entry_left_without_a_day_ahead_source_restores_no_spots(
    hass: HomeAssistant, freezer: Any, source: dict[str, Any], restored: bool
) -> None:
    """A key removed, or the keyless setting unticked, reloads the entry with
    the day-ahead it gathered still on disk, and nothing refreshes it after
    that. Restored, the month means read two cached days of May as the
    month: a month-indexed feed-in credited -0,00004 EUR/kWh where the card
    prints 0,05059. Such an entry restores none of it and is priced as one
    that never had a source; one that can still fetch keeps its cache."""
    freezer.move_to("2026-05-20 14:30:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_flex",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "solar_regime": "injection",
            **source,
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hour = datetime(2026, 5, 2, 10, 0, tzinfo=UTC)
    today = datetime(2026, 5, 20, 10, 0, tzinfo=UTC)
    payload: dict[str, object] = {
        "entry_supplier": "eneco",
        "entry_contract": "power_flex",
        "entry_region": "flanders",
        "historical_spots": {hour.isoformat(): 0.03},
        "historical_spot_quarters": {hour.isoformat(): [0.03] * 4},
        "historical_spot_quarter_days": ["2026-05-02"],
        "spot_cache": {today.isoformat(): 0.05},
    }
    with patch.object(coord._store, "async_load", AsyncMock(return_value=payload)):
        await coord.async_load_persistent()

    assert bool(coord._historical_spots) is restored
    assert bool(coord._historical_spot_quarters) is restored
    assert bool(coord._quarter_grid_days) is restored
    assert bool(coord._spot_cache) is restored


async def test_evict_bumps_tuple_generation_blocks_inflight_write(
    hass: HomeAssistant,
) -> None:
    """A coroutine mid-fetch when eviction runs must NOT re-create the
    cache row on resume, otherwise the row would orphan and a future
    re-add of the same tuple could read stale data."""
    from custom_components.be_electricity_prices.snapshot_store import (
        _bump_tuple_generation,
        _shared_failed_fetches,
        _tuple_generation,
        evict_shared_caches,
    )

    key = ("eneco", "power_fix", "wallonia")
    gen_before = _tuple_generation(hass, key)

    # Simulate an in-flight cache writer that captured the generation
    # at lock entry, then the user removed the entry mid-fetch.
    gen_at_entry = gen_before
    evict_shared_caches(hass, key, "eneco")
    gen_after = _tuple_generation(hass, key)

    assert gen_after > gen_at_entry, "eviction must bump the tuple generation"

    # The writer's resume-side guard would compare the generation;
    # confirm that comparison rejects the write.
    assert _tuple_generation(hass, key) != gen_at_entry

    # And the explicit bump helper increments by one.
    _bump_tuple_generation(hass, key)
    assert _tuple_generation(hass, key) == gen_after + 1

    # Sanity: the failed-fetch bucket can be empty without this
    # affecting the generation.
    assert _shared_failed_fetches(hass).get(key) is None


async def test_first_refresh_end_to_end_does_not_crash(hass: HomeAssistant) -> None:
    """Regression for the v0.5.14 production crash: drive the actual
    coordinator tick (refresh → update → save → load) with a mocked
    extractor while ``entry.runtime_data`` is unset. The chain must
    complete without raising AttributeError.

    The previous regression test only called _save_persistent directly,
    which masked the production failure mode -- runtime_data being
    unset *because* we are inside the very first refresh entry-point."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    snap = make_snapshot(supplier="eneco", contract="power_fix")

    async def _fake_fetch(*_args: object, **_kwargs: object) -> SupplierSnapshot:
        return snap

    extractor = make_stub_extractor(extractor_id="eneco", fetch=_fake_fetch)
    # entry.runtime_data is intentionally NOT assigned: this is the
    # state HA core is in before async_setup_entry's coordinator =
    # ... line completes.
    assert getattr(entry, "runtime_data", None) is None

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        # async_refresh runs the same _async_update_data path as
        # async_config_entry_first_refresh; either would have crashed
        # under v0.5.14's bare runtime_data read at line 887. Use
        # async_refresh because the first-refresh helper requires
        # config_entry to be wired into DataUpdateCoordinator from
        # 2024.10+, and the bug manifests on the inner tick path
        # regardless of which entry-point invokes it.
        await coord.async_refresh()

    assert coord.last_update_success
    assert coord._snapshot_raw is snap


def _flanders_sensor_entry(peak_entity: str) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "capacity_mode": "sensor",
            "capacity_peak_sensor": peak_entity,
        },
        title="Eneco (Flanders)",
    )


async def test_capacity_peak_scales_watts_to_kilowatts(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Power sensors selected by the auto-pick land on Riemann
    integration sources, which report in W. Without unit awareness a
    4481 W reading was stored as 4481 kW and the capacity_cost
    sensor inflated by 1000x (issue #19)."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hass.states.async_set(entity_id, "4481", {"unit_of_measurement": "W"})

    await coord._track_monthly_peak()

    assert coord._peak_kw == 4.481


async def test_the_tick_bakes_each_cost_sensor_its_own_reset(
    hass: HomeAssistant, freezer: Any
) -> None:
    """current_year_cost and current_month_cost each publish the reset the
    tick baked beside the figure, and the cost compiler reads a wrong one as
    a meter reset: the yearly sensor would restart its sum every month. On an
    entry billing from its start date, mid-month, the two windows open on
    different days, which is where swapping them or building one through the
    other's helper shows."""
    from custom_components.be_electricity_prices.cohort import _CohortLegs
    from custom_components.be_electricity_prices.coordinator_data import (
        month_window_reset,
        ytd_window_reset,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates

    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = make_entry(contract_start_date="2026-06-30", ytd_from_contract_start=True)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_tick._cohort_legs",
            AsyncMock(return_value=_CohortLegs(None, None)),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    now = dt_util.now()
    assert data.current_year_cost_reset == ytd_window_reset(entry, now)
    assert data.current_month_cost_reset == month_window_reset(entry, now)
    assert data.current_year_cost_reset != data.current_month_cost_reset


async def test_a_month_closing_tick_past_midnight_bills_the_month_it_closes(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The month's closing tick fires at 23:59 on its last day and reads the
    clock once for the windows and the resets it publishes. The month is
    walked after the year, which a slow host can still be walking at
    midnight: read off the clock again for its end, December's figure,
    published with December's reset, took 1 January's standing charge too."""
    from custom_components.be_electricity_prices import ytd_cost
    from custom_components.be_electricity_prices.cohort import _CohortLegs
    from custom_components.be_electricity_prices.providers._rates import FixedRates

    freezer.move_to("2026-12-31 23:59:15+01:00")
    entry = make_entry(solar_regime="none")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        energy=FixedRates(single=0.30, yearly_fixed_fee=365.0)
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    # The first tick fetches the year's month cards in the background, from
    # Eneco's site, which a test must not reach.
    coord._fill_month_cards = AsyncMock()  # type: ignore[method-assign]
    real = ytd_cost._compute_current_year_cost
    walks: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def _year_past_midnight(*args: Any, **kwargs: Any) -> float | None:
        walks.append((args, kwargs))
        cost = await real(*args, **kwargs)
        if len(walks) == 1:
            freezer.move_to("2027-01-01 00:00:20+01:00")
        return cost

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_tick._cohort_legs",
            AsyncMock(return_value=_CohortLegs(None, None)),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            new=_year_past_midnight,
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    assert data.current_month_cost_reset == dt_util.start_of_local_day(
        date(2026, 12, 1)
    )
    args, kwargs = walks[1]
    assert kwargs["window_start_override"] == date(2026, 12, 1)

    async def december(when: str) -> float | None:
        """The month's walk as the tick asked for it, but with its day left
        to the clock, run at ``when``."""
        freezer.move_to(when)
        asked = {key: value for key, value in kwargs.items() if key != "today"}
        return await real(*args, **{**asked, "breakdown": {}})

    closed = await december("2026-12-31 23:59:15+01:00")
    straddled = await december("2027-01-01 00:00:20+01:00")
    assert closed is not None
    assert straddled is not None
    assert data.current_month_cost_eur == pytest.approx(closed)
    # What it published when it read the clock again: a day more.
    assert straddled > closed


async def _tick_with_credits(
    hass: HomeAssistant,
    start: str,
    credits: dict[tuple[Any, Any], float],
    regime: str = "none",
    eligible: dict[tuple[Any, Any], float] | None = None,
) -> tuple[Any, list[tuple[Any, Any]]]:
    """A tick whose bill over each window costs 100 EUR less that window's
    welcome credit in ``credits``, keyed on its (window start override, window
    end), and the windows it was asked for, on an entry on solar ``regime``.
    ``eligible`` is what each window charged for the components the credit
    may come off."""
    from custom_components.be_electricity_prices.cohort import _CohortLegs
    from custom_components.be_electricity_prices.providers._rates import FixedRates

    entry = make_entry(contract_start_date=start, solar_regime=regime)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = replace(
        make_snapshot(energy=FixedRates(single=0.30)), welcome_credit_eur=250.0
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    # A compensation entry's first tick fetches its load profile in the
    # background, from Synergrid, which a test must not reach.
    coord._fill_profiles = AsyncMock()  # type: ignore[method-assign]
    asked: list[tuple[Any, Any]] = []

    async def _bill(
        *_a: object,
        breakdown: dict[str, float] | None = None,
        window_start_override: date | None = None,
        window_end: date | None = None,
        **_k: object,
    ) -> float:
        window = (window_start_override, window_end)
        asked.append(window)
        if breakdown is not None:
            breakdown["welcome_credit_eur"] = credits[window]
            if eligible is not None:
                breakdown["welcome_credit_eligible_eur"] = eligible[window]
        return 100.0 - credits[window]

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_tick._cohort_legs",
            AsyncMock(return_value=_CohortLegs(None, None)),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            new=_bill,
        ),
        # The signing month's card, which no archive holds here.
        patch(
            "custom_components.be_electricity_prices.month_credit."
            "signing_month_snapshot",
            AsyncMock(return_value=coord._snapshot),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()
    return data, asked


async def test_a_months_welcome_credit_is_the_years_less_the_year_before_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month takes as much of a first-year welcome credit as the year to date
    took over its days: the year's credit less the year's to the day before the
    month. Capped on the month's own charges, a 2.500 kWh GS1800V contract
    signed on 10 July took 0,77 EUR less over July to September than its year,
    and the months stopped adding up to it."""
    freezer.move_to("2026-09-20 12:00:00+02:00")
    year, month = (None, None), (date(2026, 9, 1), None)
    data, asked = await _tick_with_credits(
        hass,
        "2026-07-10",
        {year: 50.0, month: 2.0},
        eligible={year: 245.0, month: 2.0},
    )
    # Priced off the two walks, with no third over the days before the month.
    assert asked == [year, month]
    # 10 July to 31 August is 53 credited days of the 250 EUR, under the 243
    # EUR those 243 days charged: 36,30 EUR reached before September.
    assert data.current_month_cost_eur == pytest.approx(
        100.0 - (50.0 - 250.0 * 53 / 365)
    )
    # And the month's breakdown names the credit its figure carries.
    assert data.month_diagnostics is not None
    assert data.month_diagnostics["welcome_credit_eur"] == pytest.approx(
        50.0 - 250.0 * 53 / 365
    )


async def test_a_compensation_month_keeps_its_own_welcome_credit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Under compensation the month nets its own window, and a per-kWh credit
    is valued on that window's net share, which a summer of export pulls down:
    the year's share of a Mega Smart Flex credit signed on 15 March came out
    negative in July and August. The month keeps its own window's credit
    there, as it keeps its own netting."""
    freezer.move_to("2026-07-20 12:00:00+02:00")
    year, month = (None, None), (date(2026, 7, 1), None)
    data, asked = await _tick_with_credits(
        hass, "2026-03-15", {year: 60.0, month: 7.0}, regime="compensation"
    )
    assert asked == [year, month]
    assert data.current_month_cost_eur == pytest.approx(100.0 - 7.0)
    assert data.month_diagnostics is not None
    assert data.month_diagnostics["welcome_credit_eur"] == pytest.approx(7.0)


async def test_a_credit_starting_in_the_month_needs_no_earlier_walk(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Signed in the running month, none of the credit reached the days before
    it, so the month takes the year's whole credit without walking them."""
    freezer.move_to("2026-09-20 12:00:00+02:00")
    year, month = (None, None), (date(2026, 9, 1), None)
    data, asked = await _tick_with_credits(
        hass, "2026-09-05", {year: 10.96, month: 4.0}
    )
    assert asked.count((None, date(2026, 8, 31))) == 0
    assert data.current_month_cost_eur == pytest.approx(100.0 - 10.96)


def test_a_credit_reaches_the_days_before_the_month_as_its_kind_says() -> None:
    """A pro-rata credit accrues on every first-year day before the month; a
    lump only where its anniversary fell among them."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.month_credit import (
        credit_accrued_before,
    )

    jan, sep = date(2026, 1, 1), date(2026, 9, 1)
    card = make_snapshot(welcome_credit_eur=250.0)
    lump = replace(card, welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY)
    assert credit_accrued_before(card, date(2026, 7, 10), jan, sep)
    # First year over before the year began, or not begun before the month.
    assert not credit_accrued_before(card, date(2025, 1, 1), jan, sep)
    assert not credit_accrued_before(card, date(2026, 9, 5), jan, sep)
    assert not credit_accrued_before(card, None, jan, sep)
    assert not credit_accrued_before(make_snapshot(), date(2026, 7, 10), jan, sep)
    # The lump of a contract signed on 15 March 2025 landed in March 2026.
    assert credit_accrued_before(lump, date(2025, 3, 15), jan, sep)
    assert not credit_accrued_before(lump, date(2025, 9, 15), jan, sep)


@pytest.mark.parametrize(
    ("energy", "injection"),
    [
        (SpotMonthlyRates(factor=1.0, base=0.0, quarter_indexed=True), None),
        (SpotMonthlyRates(factor=1.0, base=0.0), None),
        (
            FixedRates(single=0.2),
            InjectionRates(current=0.05, factor=1.0, base=0.0, month_indexed=True),
        ),
        (
            DynamicRates(factor=1.0, base=0.0),
            InjectionRates(current=None, factor=1.0, base=0.0, spp_indexed=True),
        ),
        (DynamicRates(factor=1.0, base=0.0), None),
    ],
    ids=["quarter", "month", "month_feed_in", "spp_feed_in", "hourly"],
)
async def test_the_tick_fetches_the_quarter_its_window_opens_in(
    hass: HomeAssistant,
    freezer: Any,
    energy: Any,
    injection: InjectionRates | None,
) -> None:
    """A month-indexed card bills the start month on the delivery month's mean,
    and Bolt a household that signed in the quarter's second month on the
    whole quarter's. Billing from that start date fetched the day-ahead from
    it, so a contract signed on 22 October 2026 was billed the rest of the
    month on the mean of its last week, 0,129 instead of 0,164 EUR/kWh, and
    the quarter's first month read as thin. A card whose every hour reads its
    own spot bills nothing before the start date either, but the comparison
    pages price the other cards on this cache: a dynamic household that
    signed on 22 October had a month-indexed card priced on 22 to 31 October.
    So the tick fetches the window's quarter whatever this card reads."""
    freezer.move_to("2026-11-20 12:00:00+01:00")
    entry = make_entry(
        contract_start_date="2026-11-10",
        ytd_from_contract_start=True,
        api_key="k",
        solar_regime="injection",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=energy, injection=injection)
    coord._profiles_deferred = False
    since = date(2026, 10, 1)
    fetch = AsyncMock()
    coord._ensure_historical_spots = fetch  # type: ignore[method-assign]
    coord._year_spots_deferred = False
    await coord._tick_profiles(coord._snapshot, {})
    assert fetch.await_args is not None
    assert fetch.await_args.args == (since, date(2026, 11, 20))

    # The first tick fetches the running month and hands the rest to the fill.
    scheduled: list[Any] = []

    def _capture_task(_hass: Any, coro: Any, _name: str) -> None:
        scheduled.append(coro)

    coord._year_spots_deferred = True
    with patch.object(entry, "async_create_background_task", _capture_task):
        await coord._tick_profiles(coord._snapshot, {})
    assert fetch.await_args.args == (date(2026, 11, 1), date(2026, 11, 20))
    await scheduled[0]
    assert fetch.await_args.args == (since, date(2026, 11, 20))


async def test_a_month_indexed_variable_card_fetches_its_whole_start_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A variable card indexed on the delivery month is priced as the
    spot-monthly leg the tick re-prices it on (``_month_indexed_leg``), and an
    entry billing its year from 10 November fetches November from before the
    1st: Mega Smart Flex, Luminus MaxxFlex, Engie Direct Online and the rest
    bill the whole month's mean, not the one from the start date."""
    freezer.move_to("2026-11-20 12:00:00+01:00")
    entry = make_entry(
        supplier="cociter",
        contract="cociter_variable",
        contract_start_date="2026-11-10",
        ytd_from_contract_start=True,
        api_key="k",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(
            current=0.17, month_indexed=True, formula_factor=1.1, formula_base=0.02
        ),
    )
    coord._year_spots_deferred = False
    coord._month_cards_deferred = False
    coord._profiles_deferred = False
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    fetch = AsyncMock()
    coord._ensure_historical_spots = fetch  # type: ignore[method-assign]
    with (
        patch(
            f"{_COORD}_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord._store, "async_save", AsyncMock()),
    ):
        await coord._update_body()
    assert coord._priced is not None
    assert isinstance(coord._priced.energy, SpotMonthlyRates)
    assert fetch.await_args is not None
    assert fetch.await_args.args == (date(2026, 10, 1), date(2026, 11, 20))


async def test_a_reading_from_before_the_month_does_not_open_the_next_one(
    hass: HomeAssistant, freezer: Any
) -> None:
    """HA's dsmr integration writes its entities at most every 30 s, so for up
    to 30 s after the meter resets its monthly maximum at midnight the entity
    still shows last month's. A rollover tick inside that window started
    October at September's 5,2 kW, and a running maximum never comes down:
    the month billed 5,2 where it peaked at 2,4, about 12 EUR a year at
    Fluvius Antwerpen's rate per affected rollover."""
    entity_id = "sensor.dsmr_maximum_demand_current_month"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    freezer.move_to("2026-09-30 23:40:00+02:00")
    hass.states.async_set(entity_id, "5.2", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()
    assert coord._peak_kw == 5.2

    # The rollover tick, before the entity has published the reset.
    freezer.move_to("2026-10-01 00:00:12+02:00")
    await coord._track_monthly_peak()
    assert coord._peak_history == {"2026-09-01": 5.2}
    assert coord._peak_kw == 0.0

    # The reset lands, and October is October's.
    freezer.move_to("2026-10-01 00:00:42+02:00")
    hass.states.async_set(entity_id, "2.4", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()
    assert coord._peak_kw == 2.4


async def test_a_reading_from_earlier_in_the_month_still_counts(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The guard above drops a reading written before the MONTH began, not
    before today. A maximum the meter set on the 5th and has not beaten since
    is still this month's on the 10th, and an entry starting then (or one
    whose running peak the options-flow reset just cleared) has nothing else to go
    on: skipping it billed the month at the regulated floor until the meter
    set a new maximum."""
    entity_id = "sensor.dsmr_maximum_demand_current_month"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)

    freezer.move_to("2026-10-05 19:15:00+02:00")
    hass.states.async_set(entity_id, "3.1", {"unit_of_measurement": "kW"})

    freezer.move_to("2026-10-10 12:00:00+02:00")
    coord = BePricesCoordinator(hass, entry)
    await coord._track_monthly_peak()
    assert coord._peak_kw == 3.1


async def test_the_peak_window_is_pruned_by_date_not_by_count(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month that banked no reading leaves no key, so counting keys kept a
    peak from outside the twelve-month window alive whenever the window had a
    gap, and it went on dragging the Fluvius mean: +0,48 kW, about 22 EUR a
    year, per month lost. Every fixture held eleven months in a row, where
    counting and dating drop the same key, so putting the count back left
    every test green. A May 2026 rollover with February missing keeps March
    2025 out of a window that starts in June 2025. The store keeps it, for
    the means of the months before (#203), and June 2022, the first month the
    oldest of those takes (#240), and drops May 2022."""
    entity_id = "sensor.dsmr_maximum_demand_current_month"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_history = {
        "2022-05-01": 9.0,
        "2022-06-01": 9.0,
        "2025-03-01": 9.0,
    } | {
        month: 5.0
        for month in (
            "2025-06-01",
            "2025-07-01",
            "2025-08-01",
            "2025-09-01",
            "2025-10-01",
            "2025-11-01",
            "2025-12-01",
            "2026-01-01",
            "2026-03-01",
        )
    }
    coord._peak_month = date(2026, 4, 1)
    coord._peak_kw = 4.0

    freezer.move_to("2026-05-01 00:05:00+02:00")
    await coord._track_monthly_peak()

    assert "2026-04-01" in coord._peak_history
    assert min(coord._peak_history) == "2022-06-01"
    assert "2025-03-01" in coord._peak_history
    # The ten months banked from June 2025 to April 2026, none at 9 kW.
    assert coord._peak_terms() == [5.0] * 9 + [4.0]


async def test_a_month_closed_by_failing_ticks_survives_a_restart(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Only a tick that runs to the end wrote the store, and the meter resets
    its own maximum when the month closes. A month that closed while ticks
    failed was banked in memory only, so a restart before a good tick banked
    the last maximum written instead of the month's."""
    entity_id = "sensor.peak_power_this_month"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    freezer.move_to("2026-11-25 10:00:00+01:00")
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    await coord.async_load_persistent()
    # The last tick that runs to the end.
    hass.states.async_set(entity_id, "5.0", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()
    await coord._save_persistent()
    # Every later tick fails after tracking the peak, so it saves nothing.
    freezer.move_to("2026-11-27 18:00:00+01:00")
    hass.states.async_set(entity_id, "6.4", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()
    freezer.move_to("2026-12-01 00:30:00+01:00")
    hass.states.async_set(entity_id, "0.8", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()
    assert coord._peak_history == {"2026-11-01": 6.4}
    # Home Assistant restarts before a tick succeeds.
    freezer.move_to("2026-12-02 08:00:00+01:00")
    coord._unloaded = True
    fresh = BePricesCoordinator(hass, entry)
    entry.runtime_data = fresh
    await fresh.async_load_persistent()
    hass.states.async_set(entity_id, "1.2", {"unit_of_measurement": "kW"})
    await fresh._track_monthly_peak()
    assert fresh._peak_history == {"2026-11-01": 6.4}


async def test_an_entry_removed_while_it_saves_leaves_no_store(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The costs are written first and the rest after them: an entry removed
    between the two had its cache file written back for good."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    coord._snapshot = coord._snapshot_raw = _fake_snapshot()
    coord._snapshot_fetched_at = dt_util.utcnow()

    async def removed(_costs: Any) -> bool:
        coord._unloaded = True
        return True

    coord._held_costs = {"inputs": "x"}
    with patch.object(coord._costs_store, "async_save_checked", removed):
        await coord._save_persistent()
    assert coord._unloaded
    assert coord._saved_payload is None
    assert not hass_storage


@pytest.mark.parametrize("remove", [True, False])
@pytest.mark.parametrize("writing", ["costs", "cache", "profiles"])
async def test_a_write_under_way_ends_before_the_entry_is_unloaded(
    hass: HomeAssistant, writing: str, remove: bool
) -> None:
    """A tick caught in the middle of a write put the file back after the
    removal had deleted it, and nothing deletes it again. HA cancels the tick
    once the entry is unloaded, which leaves the executor writing. A reload
    waits the same way and deletes nothing."""
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _save_profile_cache,
    )

    entry = _entry()
    entry.add_to_hass(hass)

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError("card has no text layer")

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_textless_fetch),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
    coord = entry.runtime_data
    coord._held_costs = {"inputs": "x"}
    coord._saved_costs = coord._saved_payload = None
    shared = writing == "profiles"
    key = f"{DOMAIN}_{writing}" + ("" if shared else f"_{entry.entry_id}")
    disk: set[str] = set()
    started, release = asyncio.Event(), threading.Event()

    def to_disk(name: str) -> None:
        if name == key:
            release.wait(10)
        disk.add(name)

    async def write(store: Any, _data: Any) -> None:
        if store.key == key:
            started.set()
        await hass.async_add_executor_job(to_disk, store.key)

    async def delete(store: Any) -> None:
        disk.discard(store.key)

    with (
        patch("homeassistant.helpers.storage.Store._async_write_data", write),
        patch("homeassistant.helpers.storage.Store.async_remove", delete),
    ):
        entry.async_create_background_task(
            hass, _save_profile_cache(hass) if shared else coord._save_persistent(), "s"
        )
        await started.wait()
        ending: asyncio.Task[Any] = hass.async_create_task(
            hass.config_entries.async_remove(entry.entry_id)
            if remove
            else hass.config_entries.async_unload(entry.entry_id)  # type: ignore[arg-type]
        )
        await asyncio.wait([ending], timeout=0.2)
        early = ending.done()
        release.set()
        await ending
        await hass.async_block_till_done()
    assert not early
    assert (key in disk) is not remove


async def test_capacity_peak_keeps_kilowatts_unscaled(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A native kW sensor must be passed through unchanged so the
    fix doesn't regress users who already had the right unit."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_power_kw"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hass.states.async_set(entity_id, "4.481", {"unit_of_measurement": "kW"})

    await coord._track_monthly_peak()

    assert coord._peak_kw == 4.481


async def test_capacity_peak_treats_missing_unit_as_kilowatts(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Sensors that never set unit_of_measurement existed in the wild
    before the fix and were treated as kW. Keep that legacy path so
    the fix is purely additive."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_power_unitless"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hass.states.async_set(entity_id, "3.0", {})

    await coord._track_monthly_peak()

    assert coord._peak_kw == 3.0


async def test_capacity_peak_scales_volt_amperes_to_kilowatts(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Some Belgian P1 readers expose apparent_power in VA. Treat
    VA the same way as W so those users don't see the same x1000
    inflation."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_apparent_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hass.states.async_set(entity_id, "4481", {"unit_of_measurement": "VA"})

    await coord._track_monthly_peak()

    assert coord._peak_kw == 4.481


async def test_capacity_peak_rejects_energy_sensor(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A user that mistakenly picked a kWh sensor must NOT see the
    cumulative kWh climb into the monthly-peak slot. Ignore the
    update; the billed quantity still falls back to the floor."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.monthly_consumption"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hass.states.async_set(entity_id, "4481", {"unit_of_measurement": "kWh"})

    await coord._track_monthly_peak()

    # The bogus 4481 kWh reading is ignored, so nothing is measured. The
    # measurement stays raw at 0; the VREG floor lives on the billed quantity.
    assert coord._peak_kw == 0.0
    assert coord._billed_peak_kw() == 2.5


async def test_reset_monthly_peak_drops_persisted_value(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The options-flow reset must clear the rolling max so a
    previously inflated value (e.g. 4481 stored when the W-as-kW bug
    was live) doesn't survive the upgrade. The next tick rebuilds the
    peak from the corrected sensor reading."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_kw = 4481.0  # legacy bad value
    coord._save_persistent = AsyncMock()  # type: ignore[method-assign]
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    await coord.reset_monthly_peak()

    assert coord._peak_kw == 0.0
    coord._save_persistent.assert_awaited_once()
    coord.async_request_refresh.assert_awaited_once()


async def test_variable_cohort_keeps_its_per_hour_injection_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A Cociter Variable contract with a start date re-prices its ENERGY leg
    to a SpotMonthlyRates cohort, but its INJECTION keeps its own per-hour
    index. The card indexes the two legs on different periods and says so:
    note (7) "le prix ... est indexe mensuellement ... moyenne arithmetique ...
    (BELIX) durant le mois de fourniture" for consumption, note (9) "le prix de
    l'injection varie chaque heure" for injection.

    The cohort re-price freezes the commodity coefficients the customer signed,
    not the feed-in formula, so the bake must not reach the injection. It used
    to, which priced the credit off a flat month mean; since PV output peaks
    when the day-ahead price troughs, that systematically over-credited."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
        VariableRates,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "api_key": "TESTKEY",
            "contract_start_date": "2025-11-10",
        },
        title="Cociter Variable cohort injection",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17, formula_factor=0.8, formula_base=0.05),
        injection=InjectionRates(current=None, factor=0.97, base=-0.021),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    freezer.move_to("2026-07-01 10:30:00+00:00")
    coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
        return_value={datetime(2026, 7, 1, h, tzinfo=UTC): 0.30 for h in range(24)}
    )
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    # Fix the month mean so a regression back to the bake is unambiguous.
    coord._monthly_spot_mean = MagicMock(return_value=0.10)  # type: ignore[method-assign]

    async def _cohort(*_a: object, **_k: object) -> Any:
        from custom_components.be_electricity_prices.cohort import _CohortLegs

        # Energy re-priced to the cohort, feed-in left alone: this card
        # indexes the two legs on different periods, so the injection half of
        # the cohort splice must not reach it.
        return _CohortLegs(
            energy=SpotMonthlyRates(factor=0.8, base=0.05), injection=None
        )

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_tick._cohort_legs",
            new=_cohort,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    # Priced at the hour's own spot: 0.97 * 0.30 - 0.021 = 0.270, NOT the
    # month mean 0.97 * 0.10 - 0.021 = 0.076.
    value = data.injection_price_eur_per_kwh
    assert value is not None and abs(value - 0.270) < 1e-9
    # And the today/tomorrow injection arrays carry the hour's own spot too,
    # not a baked month mean (issue #40 arrays).
    assert data.injection_hourly
    assert all(abs(v - 0.270) < 1e-9 for v in data.injection_hourly.values())


async def test_variable_cohort_without_key_still_prices(hass: HomeAssistant) -> None:
    """A variable contract with a past start date and no ENTSO-E key must load
    and price off the current card. The cohort re-price used to hand back a
    SpotMonthlyRates leg, which took the spot path and failed setup with
    "missing ENTSO-E API key" on a key the variable flow never asks for."""
    from custom_components.be_electricity_prices.providers._rates import VariableRates
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    dsos = {"fluvius_limburg": DsoOverlay(distribution_single=0.10, transport=0.0145)}
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_flex",
            "region": "flanders",
            "dso": "fluvius_limburg",
            "meter": "mono",
            "solar_regime": "injection",
            "contract_start_date": "2025-11-01",
        },
        title="Eneco Zon & Wind Flex cohort without key",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    # Coefficients as parsed from the real Zon & Wind Flex card.
    coord._snapshot = make_snapshot(
        supplier="eneco",
        contract="power_flex",
        dsos=dsos,
        energy=VariableRates(
            current=0.1219, formula_factor=1.0812, formula_base=0.0343122
        ),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]

    # The archived signing-month card carries its own coefficients, so the
    # cohort re-price is live here; _fetch_spot_prices is deliberately NOT
    # stubbed so a regression raises the real missing-key EntsoeError.
    async def _archived(*_a: object, **_k: object) -> object:
        return make_snapshot(
            supplier="eneco",
            contract="power_flex",
            dsos=dsos,
            energy=VariableRates(
                current=0.1219,
                formula_factor=1.0812,
                formula_base=0.03763,
                yearly_fixed_fee=65.0,
            ),
        )

    with (
        patch(
            "custom_components.be_electricity_prices.snapshot_months._snapshot_for_month",
            new=_archived,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    # A full hourly table priced off the current card's resolved rate. A
    # SpotMonthlyRates leg with no mean to price against yields an empty one.
    assert data.hourly
    assert data.last_error == ""


async def test_billed_peak_averages_the_last_twelve_months(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Fluvius bills the mean of the last twelve monthly peaks, not the month
    being accumulated. A seasonal household must therefore see a steady billed
    figure rather than one that tracks whichever month it is in."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_history = {
        f"2025-{m:02d}-01": kw
        for m, kw in zip(range(6, 12), [6.0, 5.5, 4.5, 3.5, 3.0, 2.8], strict=True)
    }
    hass.states.async_set(entity_id, "5.0", {"unit_of_measurement": "kW"})

    await coord._track_monthly_peak()

    assert coord._peak_kw == 5.0  # this month, raw
    # Every month clears the 2.5 kW floor, so the per-month Max is a no-op:
    # (6.0 + 5.5 + 4.5 + 3.5 + 3.0 + 2.8 + 5.0) / 7
    assert coord._billed_peak_kw() == pytest.approx(30.3 / 7)


async def test_billed_peak_floors_each_month_before_averaging(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Fluvius's methodology spells the formula out: "Rekenkundig gemiddelde
    van de Max (Maandpiek (m), 2.5)". The minimum lands on each month, not on
    the mean, so 11 x 1.0 plus one 20.0 bills (11 x 2.5 + 20) / 12 = 3.96 kW,
    not the 2.58 kW that flooring the mean would give."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    # Eleven months that are actually inside the twelve-month window ending in
    # May 2026. Seeding Jan-Nov 2025 instead would leave five of them older
    # than the window, which the age-based prune correctly drops.
    coord._peak_history = {f"2025-{m:02d}-01": 1.0 for m in range(6, 13)}
    coord._peak_history.update({f"2026-{m:02d}-01": 1.0 for m in range(1, 5)})
    hass.states.async_set(entity_id, "20.0", {"unit_of_measurement": "kW"})

    await coord._track_monthly_peak()

    assert coord._billed_peak_kw() == pytest.approx((11 * 2.5 + 20.0) / 12)
    assert coord._billed_peak_kw() > 2.6  # flooring the mean would give 2.58


async def test_billed_peak_ignores_the_unmeasured_running_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The running month is reset to 0 on the local 1st, and a zero floored to
    2,5 is not a measured peak.

    Counting it dragged the twelve-term mean down at every rollover: eleven
    banked months at 6,0 kW billed (11 x 6,0 + 2,5) / 12 = 5,71 kW for the
    first hours of the month, stepping capacity_cost and current_year_cost
    down and back up as the month accrued. The function already leaves out a
    month it never measured, on Fluvius's own estimate-the-gap rule; an
    in-progress month with no reading yet is exactly that.
    """
    freezer.move_to("2026-05-01 00:30:00+02:00")
    entry = _flanders_sensor_entry("sensor.house_power")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_history = {f"2025-{m:02d}-01": 6.0 for m in range(6, 12)}
    coord._peak_kw = 0.0  # just rolled over, nothing measured yet

    assert coord._billed_peak_kw() == pytest.approx(6.0)

    # Its first readings are not its peak either: it counts once they reach
    # the mean of the closed months.
    for reading in (0.4, 1.0, 5.9):
        coord._peak_kw = reading
        assert coord._billed_peak_kw() == pytest.approx(6.0)
    coord._peak_kw = 8.0
    assert coord._billed_peak_kw() == pytest.approx((6 * 6.0 + 8.0) / 7)
    # Closed, it counts at its own peak, however low.
    coord._peak_history["2026-04-01"] = 1.0
    coord._peak_kw = 0.4
    assert coord._billed_peak_kw() == pytest.approx((6 * 6.0 + 2.5) / 7)
    # With no month closed yet it is all there is.
    coord._peak_history = {}
    coord._peak_kw = 3.1
    assert coord._billed_peak_kw() == pytest.approx(3.1)


async def test_months_counted_matches_the_months_actually_averaged(
    hass: HomeAssistant, freezer: Any
) -> None:
    """capacity_peak_months must report the mean's real term count.

    It was computed at the call site as len(self._peak_history) + 1, which
    claims the in-progress month unconditionally -- but the mean leaves that
    month out until it has a reading, so the attribute over-reported for the
    whole window the skip exists for. Both now read the same list.
    """
    freezer.move_to("2026-05-01 00:30:00+02:00")
    entry = _flanders_sensor_entry("sensor.house_power")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_history = {f"2025-{m:02d}-01": 6.0 for m in range(6, 12)}

    # Just rolled over, nothing measured: six banked months, six averaged.
    coord._peak_kw = 0.0
    assert len(coord._peak_terms()) == 6
    assert coord._billed_peak_kw() == pytest.approx(6.0)

    # Its peak reaches the mean: the seventh term joins both the mean and the
    # count.
    coord._peak_kw = 7.0
    assert len(coord._peak_terms()) == 7
    assert coord._billed_peak_kw() == pytest.approx((6 * 6.0 + 7.0) / 7)

    # Nothing anywhere: the floor is returned without averaging anything.
    coord._peak_history = {}
    coord._peak_kw = 0.0
    assert coord._peak_terms() == []
    assert coord._billed_peak_kw() == pytest.approx(2.5)


async def test_the_peak_window_lists_the_months_averaged(
    hass: HomeAssistant, freezer: Any
) -> None:
    """monthly_peaks_kw names each month the mean takes, in date order and as
    measured (#222): a month out of the twelve is left out, one below the
    floor shows its own reading, and the running month joins once its peak
    reaches the others' mean."""
    freezer.move_to("2026-12-21 12:00:00+01:00")
    entry = _flanders_sensor_entry("sensor.house_power")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_month = date(2026, 12, 1)
    # Out of order, as a store written by hand may be.
    coord._peak_history = {
        "2026-11-01": 12.1,
        "2025-12-01": 9.0,
        "2026-01-01": 1.8,
        "2026-08-01": 4.2,
    }
    coord._peak_kw = 0.0
    assert coord._peak_window() == {
        "2026-01-01": 1.8,
        "2026-08-01": 4.2,
        "2026-11-01": 12.1,
    }
    coord._peak_kw = 6.3
    window = coord._peak_window()
    assert list(window) == ["2026-01-01", "2026-08-01", "2026-11-01", "2026-12-01"]
    assert window["2026-12-01"] == 6.3
    assert coord._peak_terms() == list(window.values())
    assert coord._billed_peak_kw() == pytest.approx((2.5 + 4.2 + 12.1 + 6.3) / 4)

    # A running month found banked too, as after the clock was set back a
    # month and forward again, counts once, at the running reading.
    coord._peak_history["2026-12-01"] = 5.0
    assert coord._peak_window()["2026-12-01"] == 6.3
    assert coord._billed_peak_kw() == pytest.approx((2.5 + 4.2 + 12.1 + 6.3) / 4)

    # Fixed mode takes no mean and lists no month.
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "capacity_mode": "fixed",
            "capacity_fixed_kw": 5.0,
        },
    )
    assert coord._peak_window() == {}


async def test_billed_peak_of_a_brand_new_entry_is_the_floor(
    hass: HomeAssistant, freezer: Any
) -> None:
    """No history and no reading yet: the regulated minimum, not a crash."""
    freezer.move_to("2026-05-01 00:10:00+02:00")
    entry = _flanders_sensor_entry("sensor.house_power")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_history = {}
    coord._peak_kw = 0.0
    assert coord._billed_peak_kw() == pytest.approx(2.5)


async def test_billed_peak_falls_back_to_the_floor_when_low(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_history = {f"2025-{m:02d}-01": 1.8 for m in range(1, 12)}
    hass.states.async_set(entity_id, "1.8", {"unit_of_measurement": "kW"})

    await coord._track_monthly_peak()

    assert coord._billed_peak_kw() == 2.5


async def test_month_rollover_banks_the_closed_month_and_prunes(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The closing month joins the window, and the mean takes the eleven most
    recent completed months with the running one. The older months are kept
    for their own means (#203)."""
    entity_id = "sensor.house_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_history = {f"2025-{m:02d}-01": 3.0 for m in range(1, 12)}
    coord._peak_month = date(2025, 12, 1)
    coord._peak_kw = 7.0

    freezer.move_to("2026-01-05 12:00:00+01:00")
    hass.states.async_set(entity_id, "4.0", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()

    assert "2025-12-01" in coord._peak_history
    assert coord._peak_history["2025-12-01"] == 7.0
    assert len(coord._peak_history) == 12
    assert coord._peak_terms() == [3.0] * 10 + [7.0, 4.0]  # January 2025 out
    assert coord._peak_month == date(2026, 1, 1)
    assert coord._peak_kw == 4.0


async def test_each_closed_month_is_billed_on_its_own_mean(
    hass: HomeAssistant, freezer: Any
) -> None:
    """#203: Fluvius billed November 2026 on the mean of December 2025 to
    November 2026, each month floored first, not on December's running mean.
    A window opening before the first month banked counts each month not seen
    at today's mean, for the eleven months before the running one: December
    2025 is older, and stays on _billed_peak_kw with the running month. A key
    that is not a date starts nothing."""
    freezer.move_to("2026-12-14 12:00:00+01:00")
    entry = _flanders_sensor_entry("sensor.house_power")
    coord = BePricesCoordinator(hass, entry)
    peaks = [6.0, 5.0, 4.0, 3.0, 3.0, 1.0, 3.0, 3.0, 3.0, 4.0, 5.0, 6.0]
    months = ["2025-12-01"] + [f"2026-{m:02d}-01" for m in range(1, 12)]
    coord._peak_history = dict(zip(months, peaks, strict=True)) | {"garbage": 9.0}
    coord._peak_month = date(2026, 12, 1)
    coord._peak_kw = 4.0

    billed = coord._billed_peaks_by_month()

    floored = [max(kw, 2.5) for kw in peaks]
    assert list(billed) == months[1:]
    assert billed["2026-11-01"] == pytest.approx(sum(floored) / 12)
    # November 2025 was never banked: it counts at today's mean.
    today_kw = (sum(floored[1:]) + 4.0) / 12
    assert billed["2026-10-01"] == pytest.approx((sum(floored[:11]) + today_kw) / 12)
    # December's running mean leaves December 2025 out and takes its own peak.
    assert coord._billed_peak_kw() == pytest.approx((sum(floored[1:]) + 4.0) / 12)


async def test_a_bill_of_more_than_a_year_ago_has_its_months_own_means(
    hass: HomeAssistant, freezer: Any
) -> None:
    """#240: the bill_cost action prices bills from years back, and the months
    before the last eleven were billed on today's mean, the peaks they were
    billed on pruned. As far back as the card archive keeps a card each has its
    own where all twelve of its peaks are held, and nothing is estimated where
    one is not: it stays on today's mean."""
    freezer.move_to("2026-12-14 12:00:00+01:00")
    coord = BePricesCoordinator(hass, _flanders_sensor_entry("sensor.house_power"))
    # 2 kW until 2024, billed the minimum, 5 kW in 2025, 9 kW this year.
    coord._peak_history = {
        f"{year}-{month:02d}-01": kw
        for year, kw in ((2022, 2.0), (2023, 2.0), (2024, 2.0), (2025, 5.0))
        for month in range(1, 13)
    } | {f"2026-{month:02d}-01": 9.0 for month in range(1, 12)}
    coord._peak_month = date(2026, 12, 1)
    coord._peak_kw = 9.0

    billed = coord._billed_peaks_by_month()

    assert (min(billed), max(billed), len(billed)) == ("2023-12-01", "2026-11-01", 36)
    assert billed["2024-06-01"] == 2.5
    assert billed["2025-06-01"] == pytest.approx((6 * 2.5 + 6 * 5.0) / 12)
    assert billed["2025-12-01"] == 5.0
    # The oldest window of the last eleven opens 22 months back.
    assert billed["2026-01-01"] == pytest.approx((11 * 5.0 + 9.0) / 12)
    assert billed["2026-11-01"] == pytest.approx((5.0 + 11 * 9.0) / 12)
    # What the store keeps holds the whole window of the oldest of them.
    coord._peak_month = date(2026, 11, 1)
    await coord._track_monthly_peak()
    assert min(coord._peak_history) == "2023-01-01"
    assert coord._billed_peaks_by_month() == billed

    # One peak missing: the twelve months whose window takes it.
    del coord._peak_history["2024-06-01"]
    held = coord._billed_peaks_by_month()
    gone = {f"2024-{m:02d}-01" for m in range(6, 13)}
    gone |= {f"2025-{m:02d}-01" for m in range(1, 6)}
    assert billed.keys() - held.keys() == gone
    assert held.items() <= billed.items()


@pytest.mark.parametrize(
    ("older", "own"),
    [
        # Two months of an earlier try, then none until the entry was set up.
        (("2024-01", "2024-02"), range(1, 12)),
        # Eleven months without a peak, and twelve.
        (("2024-11", "2024-12", "2025-01"), range(1, 12)),
        (("2024-11", "2024-12"), range(1, 12)),
        # The first peak the last eleven months look at missing.
        (("2024-12", "2025-01"), range(3, 12)),
        # None banked since.
        (("2024-11", "2024-12", "2025-01"), ()),
    ],
)
async def test_a_peak_of_years_ago_does_not_move_this_years_bill(
    hass: HomeAssistant, freezer: Any, older: tuple[str, ...], own: Iterable[int]
) -> None:
    """The store kept 22 closed months, and an older peak loaded from the
    meter's statistics turned the months never seen after it into a gap, which
    a mean leaves out: January was billed on its own winter peak, and the year
    43 EUR more."""
    freezer.move_to("2026-12-14 12:00:00+01:00")
    kws = (8.0, 7.0, 5.0, 3.5, 3.0, 3.0, 3.0, 3.0, 3.5, 4.0, 4.5)
    measured = {f"2026-{m:02d}-01": kws[m - 1] for m in own}

    def billed(history: dict[str, float]) -> dict[str, float]:
        coord = BePricesCoordinator(hass, _flanders_sensor_entry("sensor.house_power"))
        coord._peak_history = history
        coord._peak_month = date(2026, 12, 1)
        # Below the mean of the others, which it stays out of until it closes.
        coord._peak_kw = 3.0
        return coord._billed_peaks_by_month()

    alone = billed(measured)
    assert billed({f"{month}-01": 6.0 for month in older} | measured) == alone
    if measured:
        today_kw = sum(measured.values()) / len(measured)
        first = min(measured)
        assert alone[first] == pytest.approx((measured[first] + 11 * today_kw) / 12)
    # One peak, 22 months back: only January 2026's window of this year holds it.
    assert billed({"2025-02-01": 6.0}) == {"2026-01-01": 6.0}


async def test_the_tick_bills_each_closed_month_on_its_own_peak(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The year and the month to date take each closed month's own mean, as
    the bill_cost action does, or the bill held against the action would not
    be the one the sensors show (#203)."""
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    freezer.move_to("2026-12-14 12:00:00+01:00")
    entry = _flanders_sensor_entry("sensor.house_power")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.05, transport=0.0, capacity_eur_per_kw_year=52.0
            )
        },
    )
    coord._peak_history = {f"2026-{m:02d}-01": 4.0 for m in range(1, 12)}
    coord._peak_month = date(2026, 12, 1)
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._price_previous = AsyncMock()  # type: ignore[method-assign]
    walk = AsyncMock(return_value=0.0)
    year_end = AsyncMock(return_value=None)
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            walk,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_projected_year_cost",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_year_end_cost",
            year_end,
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        await coord._update_body()

    expected = coord._billed_peaks_by_month()
    assert len(expected) == 11
    assert walk.call_args_list
    assert all(c.kwargs["monthly_peaks"] == expected for c in walk.call_args_list)
    assert year_end.call_args.kwargs["monthly_peaks"] == expected


async def test_no_month_has_a_mean_of_its_own_where_none_is_taken(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A fixed peak bills every month on itself, and the months before an
    analog meter was replaced are billed the minimum per day downstream: no
    month before the replacement month takes a mean of its own."""
    freezer.move_to("2026-12-14 12:00:00+01:00")
    history = {f"2026-{m:02d}-01": 4.0 for m in range(1, 12)}
    fixed = MockConfigEntry(
        domain=DOMAIN,
        data={**_flanders_sensor_entry("sensor.p").data, "capacity_mode": "fixed"},
    )
    coord = BePricesCoordinator(hass, fixed)
    coord._peak_history = dict(history)
    assert coord._billed_peaks_by_month() == {}

    replaced = MockConfigEntry(
        domain=DOMAIN,
        data={
            **_flanders_sensor_entry("sensor.p").data,
            "analog_meter": False,
            "analog_meter_replaced": "2026-07-15",
        },
    )
    coord = BePricesCoordinator(hass, replaced)
    coord._peak_history = dict(history) | {"2026-08-01": 6.0}
    coord._peak_month = date(2026, 12, 1)
    billed = coord._billed_peaks_by_month()
    assert list(billed) == [f"2026-{m:02d}-01" for m in range(7, 12)]
    assert billed["2026-07-01"] == 4.0
    assert billed["2026-08-01"] == pytest.approx(5.0)


async def test_month_rollover_does_not_bank_a_month_with_no_reading(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A zero peak means the month never collected a reading (fresh entry, or
    HA down throughout). That is not a measured zero and must not drag the
    mean down."""
    entity_id = "sensor.house_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_month = date(2025, 12, 1)
    coord._peak_kw = 0.0

    freezer.move_to("2026-01-05 12:00:00+01:00")
    hass.states.async_set(entity_id, "3.0", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()

    assert coord._peak_history == {}


async def test_billed_peak_ignores_history_in_fixed_mode(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Fixed mode is the user stating a peak, not measuring one, so it bypasses
    the window entirely and behaves exactly as it did before."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "capacity_mode": "fixed",
            "capacity_fixed_kw": 6.0,
        },
        title="Eneco (Flanders)",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_history = {f"2025-{m:02d}-01": 1.0 for m in range(1, 12)}

    await coord._track_monthly_peak()

    assert coord._billed_peak_kw() == 6.0


async def test_a_fixed_peak_is_not_billed_after_a_switch_to_the_sensor(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Fixed mode wrote the configured kW into the running month and banked it
    into every closed one as if measured. After a switch to the meter's peak
    sensor the running maximum could not come down below it, and the banked
    months held the mean up for a year."""
    freezer.move_to("2026-01-10 12:00:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "capacity_mode": "fixed",
            "capacity_fixed_kw": 6.0,
        },
        title="Eneco (Flanders)",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    for month in range(1, 10):
        freezer.move_to(f"2026-{month:02d}-10 12:00:00+02:00")
        await coord._track_monthly_peak()
    assert coord._billed_peak_kw() == 6.0

    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "capacity_mode": "sensor",
            "capacity_peak_sensor": "sensor.maximum_demand_current_month",
        },
    )
    freezer.move_to("2026-09-20 12:00:00+02:00")
    hass.states.async_set(
        "sensor.maximum_demand_current_month", "3.2", {"unit_of_measurement": "kW"}
    )
    await coord._track_monthly_peak()

    assert coord._peak_kw == 3.2
    assert coord._peak_history == {}
    assert coord._billed_peak_kw() == 3.2


async def test_a_tick_in_fixed_mode_keeps_the_measured_months(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Entering fixed mode cleared the measured history, so one tick in it,
    a broken peak sensor worked around for an hour, lost a year of peaks for
    good: back on the sensor the mean restarted on the running month alone."""
    sensor = "sensor.maximum_demand_current_month"
    data = {
        "supplier": "eneco",
        "contract": "power_fix",
        "region": "flanders",
        "dso": "fluvius_antwerpen",
        "meter": "mono",
        "capacity_mode": "sensor",
        "capacity_peak_sensor": sensor,
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Eneco (Flanders)")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    measured = {f"2026-{m:02d}-01": (6.0 if m <= 3 else 4.0) for m in range(1, 9)}
    coord._peak_history = dict(measured)
    freezer.move_to("2026-09-10 12:00:00+02:00")
    hass.states.async_set(sensor, "4.0", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()
    # September is under the mean of the eight, so it waits for its end.
    assert len(coord._peak_terms()) == 8

    hass.config_entries.async_update_entry(
        entry, data={**data, "capacity_mode": "fixed", "capacity_fixed_kw": 5.0}
    )
    freezer.move_to("2026-10-11 12:00:00+02:00")
    await coord._track_monthly_peak()
    assert coord._billed_peak_kw() == 5.0
    assert coord._peak_terms() == []
    assert coord._peak_kw == 0.0

    hass.config_entries.async_update_entry(entry, data=data)
    freezer.move_to("2026-10-12 12:00:00+02:00")
    hass.states.async_set(sensor, "2.6", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()
    # September was banked on the rollover, and fixed mode banked nothing.
    assert coord._peak_history == {**measured, "2026-09-01": 4.0}
    assert coord._billed_peak_kw() == pytest.approx((3 * 6.0 + 6 * 4.0) / 9)


def _peak_blob_from_0_28_5() -> dict[str, object]:
    """A peak as 0.28.5 stored it after six months in fixed mode at 6 kW."""
    history = {f"2025-{m:02d}-01": 6.0 for m in range(10, 13)}
    history.update({f"2026-{m:02d}-01": 6.0 for m in range(1, 4)})
    history.update({"2026-04-01": 3.2, "2026-05-01": 3.4, "2026-06-01": 2.9})
    history.update({"2026-07-01": 3.1, "2026-08-01": 3.6})
    return {"peak": {"kw": 6.0, "month": "2026-09-01", "history": history}}


async def test_a_fixed_peak_banked_by_an_older_release_is_dropped_once(
    hass: HomeAssistant,
) -> None:
    """0.28.5 banked the fixed kW into every month spent in fixed mode, and
    after a switch to the peak sensor the twelve-month mean went on billing
    them as measured: 4,85 kW here against 3,24 measured. The first load by
    this release drops them, the running month too, and keeps the measured
    ones. The blob it saves says so, so a month measured later at exactly the
    same figure stays."""
    data = {
        "supplier": "eneco",
        "contract": "power_fix",
        "region": "flanders",
        "dso": "fluvius_antwerpen",
        "meter": "mono",
        "capacity_mode": "sensor",
        "capacity_peak_sensor": "sensor.maximum_demand_current_month",
        "capacity_fixed_kw": 6.0,
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Eneco (Flanders)")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    with patch.object(
        coord._store, "async_load", AsyncMock(return_value=_peak_blob_from_0_28_5())
    ):
        await coord.async_load_persistent()

    assert coord._peak_history == {
        "2026-04-01": 3.2,
        "2026-05-01": 3.4,
        "2026-06-01": 2.9,
        "2026-07-01": 3.1,
        "2026-08-01": 3.6,
    }
    assert coord._peak_kw == 0.0
    assert len(coord._peak_terms()) == 5
    assert coord._billed_peak_kw() == pytest.approx(3.24)

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    assert saved["peak"]["measured_only"] is True

    saved["peak"]["kw"] = 6.0
    saved["peak"]["history"]["2026-09-01"] = 6.0
    restored = BePricesCoordinator(hass, entry)
    with patch.object(restored._store, "async_load", AsyncMock(return_value=saved)):
        await restored.async_load_persistent()
    assert restored._peak_history["2026-09-01"] == 6.0
    assert restored._peak_kw == 6.0


@pytest.mark.parametrize(
    ("mode", "fixed_kw", "kept"),
    [
        # No fixed kW was ever stored, so nothing is told apart.
        ("sensor", None, 11),
        # Fixed mode bills the entry's figure, but the measured months stay
        # for a return to the sensor.
        ("fixed", 6.0, 5),
    ],
)
async def test_dropping_a_banked_fixed_peak_leaves_measured_months(
    hass: HomeAssistant, mode: str, fixed_kw: float | None, kept: int
) -> None:
    """Only a month holding exactly the configured kW goes."""
    data: dict[str, Any] = {
        "supplier": "eneco",
        "contract": "power_fix",
        "region": "flanders",
        "dso": "fluvius_antwerpen",
        "meter": "mono",
        "capacity_mode": mode,
    }
    if fixed_kw is not None:
        data["capacity_fixed_kw"] = fixed_kw
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Eneco (Flanders)")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    blob = _peak_blob_from_0_28_5()
    with patch.object(coord._store, "async_load", AsyncMock(return_value=blob)):
        await coord.async_load_persistent()

    assert len(coord._peak_history) == kept
    assert coord._peak_history["2026-08-01"] == 3.6


async def test_reset_monthly_peak_also_clears_the_history(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A bad value that already rolled into a completed month would otherwise
    drag the twelve-month mean for a year."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entry = _flanders_sensor_entry("sensor.house_power")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_kw = 4481.0
    coord._peak_history = {"2025-12-01": 4481.0}

    with patch.object(coord, "async_request_refresh", AsyncMock()):
        await coord.reset_monthly_peak()

    assert coord._peak_kw == 0.0
    assert coord._peak_history == {}


async def test_non_flanders_tick_clears_the_banked_peak_window(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Moving an entry out of Flanders drops the whole peak state, window
    included. Leaving the window behind would let a later move back to
    Flanders resume billing on year-old peaks from the previous address, and
    Fluvius restarts the window when the grid user changes."""
    freezer.move_to("2026-05-11 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "capacity_mode": "sensor",
            "capacity_peak_sensor": "sensor.house_power",
        },
        title="Eneco (Wallonia)",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._peak_kw = 7.0
    coord._peak_month = date(2026, 5, 1)
    coord._peak_history = {f"2025-{m:02d}-01": 6.0 for m in range(6, 12)}

    await coord._track_monthly_peak()

    assert coord._peak_kw == 0.0
    assert coord._peak_month is None
    assert coord._peak_history == {}


async def test_exclusive_night_gap_raises_a_repair_issue(hass: HomeAssistant) -> None:
    """network_eur_per_kwh bills an exclusive-night circuit at its own rate,
    then off-peak, then the day rate. TotalEnergies' Flemish card publishes an
    exclusive-night ENERGY rate but no exclusive-night distribution column, so
    the entry looks fully configured while the network side quietly falls all
    the way through to the day rate. The rate cannot be substituted (no EUR
    values in source), so surface it instead of hiding the meter type."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "totalenergies",
            "contract": "totalenergies_mycomfort",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "exclusive_night",
        },
        title="TE exclusive night",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"exclusive_night_rate_missing_{entry.entry_id}"
    registry = ir.async_get(hass)

    # No exclusive-night and no off-peak column -> the day rate is billed.
    coord._snapshot = make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(distribution_single=0.0535, transport=0.002)
        }
    )
    coord._sync_exclusive_night_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # A card that publishes the dedicated rate clears it again.
    coord._snapshot = make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.0535,
                distribution_exclusive_night=0.0454,
                transport=0.002,
            )
        }
    )
    coord._sync_exclusive_night_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # So does an off-peak rate, which the engine prefers over the day rate.
    coord._snapshot = make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.0535,
                distribution_offpeak=0.0460,
                transport=0.002,
            )
        }
    )
    coord._sync_exclusive_night_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # And a normal meter never raises it at all.
    hass.config_entries.async_update_entry(entry, data={**entry.data, "meter": "mono"})
    coord._snapshot = make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(distribution_single=0.0535, transport=0.002)
        }
    )
    coord._sync_exclusive_night_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_impact_mode_without_impact_rates_raises_a_repair_issue(
    hass: HomeAssistant,
) -> None:
    """Only Luminus' Wallonia DYNAMIC card prints the CWaPE Tarif Impact block;
    its static / variable / TOU Wallonia cards omit it. network_eur_per_kwh
    then falls back to bi-horaire while the energy side keeps routing through
    dso_impact_band, and the two disagree from 22:00 to 01:00 where Impact
    bills MEDIUM. Not the mono-rate fallback the overlay alone suggests (those
    cards do publish peak/offpeak), but the user opted into Impact and is not
    being billed on it, so surface it."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "luminus",
            "contract": "luminus_comfy",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "dso_tariff_mode": "impact",
        },
        title="Luminus impact",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"impact_rates_missing_{entry.entry_id}"
    registry = ir.async_get(hass)

    # Static Wallonia card: peak/offpeak present, Impact triplet absent.
    coord._snapshot = make_snapshot(
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.1087,
                distribution_peak=0.1205,
                distribution_offpeak=0.0666,
                transport=0.002,
            )
        }
    )
    coord._sync_impact_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # The dynamic card publishes the triplet, so it clears.
    coord._snapshot = make_snapshot(
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.1087,
                distribution_pic=0.1508,
                distribution_medium=0.0982,
                distribution_eco=0.0456,
                transport=0.002,
            )
        }
    )
    coord._sync_impact_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # A user not on Impact mode never sees it.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "dso_tariff_mode": "bi_horaire"}
    )
    coord._snapshot = make_snapshot(
        dsos={"ores": DsoOverlay(distribution_single=0.1087, transport=0.002)}
    )
    coord._sync_impact_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_missing_walloon_connection_fee_raises_and_clears_a_repair(
    hass: HomeAssistant,
) -> None:
    """EnergyVision stopped printing the connection fee on its Walloon cards
    in August 2026. The extractor bills 0 rather than taking the contract
    offline, so the gap has to be disclosed instead of silently under-billing,
    and it must clear the moment the row comes back."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.providers.base import TaxOverlay

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "energyvision",
            "contract": "energyvision_fixed_1y",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
        },
        title="EnergyVision Wallonia",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"connection_fee_missing_{entry.entry_id}"
    registry = ir.async_get(hass)

    coord._snapshot = make_snapshot(
        taxes=TaxOverlay(
            federal_excise=0.04876,
            energy_contribution=0.0,
            wallonia_renewables=0.03,
            region_connection_fee=0.0,
            region_connection_fee_unavailable=True,
        )
    )
    coord._sync_connection_fee_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # The row comes back: the fee is read again and the notice clears.
    coord._snapshot = make_snapshot(
        taxes=TaxOverlay(
            federal_excise=0.04876,
            energy_contribution=0.0,
            wallonia_renewables=0.03,
            region_connection_fee=0.00075,
        )
    )
    coord._sync_connection_fee_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_missing_walloon_prosumer_tariff_raises_and_clears_a_repair(
    hass: HomeAssistant,
) -> None:
    """Cociter's trihoraire card prints its own PV forfait "en regime de
    compensation" but drops the DSO "Tarif prosumer" column its variable card
    carries. _prosumer_monthly_fee contributes 0 for a missing rate, so the
    entry under-bills by 81 to 99 EUR/kVA/year without saying so."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable_impact",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "compensation",
            "solar_kva": 5.0,
        },
        title="Cociter trihoraire",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"prosumer_tariff_missing_{entry.entry_id}"
    registry = ir.async_get(hass)

    coord._snapshot = make_snapshot(
        dsos={"ores": DsoOverlay(distribution_single=0.1198, transport=0.0274)},
        supplier_prosumer_eur_per_kva_year=37.1,
    )
    coord._sync_prosumer_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # The column comes back: the DSO half is read again and the notice clears.
    coord._snapshot = make_snapshot(
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.1198,
                transport=0.0274,
                prosumer_eur_per_kva_year=85.84,
            )
        },
        supplier_prosumer_eur_per_kva_year=37.1,
    )
    coord._sync_prosumer_gap_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_prosumer_gap_is_silent_outside_the_compensation_regime(
    hass: HomeAssistant,
) -> None:
    """The same missing column on an injection-regime entry is not a gap: no
    prosumer tariff is due, so raising there would be noise on every Walloon
    card that legitimately omits the column."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable_impact",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "injection",
            "solar_kva": 5.0,
        },
        title="Cociter trihoraire injection",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        dsos={"ores": DsoOverlay(distribution_single=0.1198, transport=0.0274)},
    )
    coord._sync_prosumer_gap_issue()
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"prosumer_tariff_missing_{entry.entry_id}"
        )
        is None
    )


async def test_a_compensation_entry_without_an_inverter_is_named_in_repairs(
    hass: HomeAssistant,
) -> None:
    """The solar step refuses compensation with 0 kVA now, but an entry saved
    before it holds exactly that and bills no prosumer fee at all. Say so
    until the capacity is filled in."""
    from homeassistant.helpers import issue_registry as ir

    data = {
        "supplier": "cociter",
        "contract": "cociter_variable",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "solar_regime": "compensation",
        "solar_kva": 0.0,
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Cociter")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"compensation_kva_missing_{entry.entry_id}"
    registry = ir.async_get(hass)

    coord._sync_compensation_kva_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    hass.config_entries.async_update_entry(entry, data={**data, "solar_kva": 5.0})
    coord._sync_compensation_kva_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # No inverter on the injection regime is no gap: no fee is due there.
    hass.config_entries.async_update_entry(
        entry, data={**data, "solar_regime": "injection"}
    )
    coord._sync_compensation_kva_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


def test_every_repair_is_invoked_by_the_coordinator() -> None:
    """Each repair has a test that calls its ``_sync_*`` method directly, so
    deleting the CALL from the coordinator changes nothing any of them sees.
    Mutation measured that: every leaf of the last batch was guarded and every
    gap was a call site, and this is the widest instance, nine repairs.

    A repair nothing invokes raises nothing, and the entry then bills the gap in
    silence, which is the state each of these cards exists to end. Held on the
    source because the wiring is the whole claim; the individual behaviours are
    covered where each method is tested.
    """
    import inspect
    import pathlib as _pathlib

    from custom_components.be_electricity_prices import coordinator_issues

    pkg = _pathlib.Path(inspect.getfile(coordinator_issues)).parent
    # Every coordinator module, by glob: the tick moved to its own file once
    # already, and a hand-written list of files silently stops covering the
    # one the calls went to.
    called = "".join(path.read_text() for path in sorted(pkg.glob("coordinator*.py")))
    defined = {
        name
        for name in dir(coordinator_issues._IssuesMixin)
        if name.startswith("_sync_") and name.endswith("_issue")
    } - {"_sync_issue"}
    assert len(defined) >= 9, f"expected the whole family, found {sorted(defined)}"

    # ``self.<name>(``, not ``()``: four of them take an argument.
    missing = sorted(n for n in defined if f"self.{n}(" not in called)
    assert missing == [], (
        f"these repairs are defined and never invoked in production: {missing}"
    )


async def test_a_tick_that_changed_nothing_writes_nothing(
    hass: HomeAssistant,
) -> None:
    """The blob is rebuilt whole on every tick and is mostly slow-changing: the
    card, the peak history, the spot cache and the compare rows are identical
    on 23 ticks out of 24. An hourly entry rewrote 342 KB an hour for one
    unchanged payload and a quarter-hourly one about 1 MB, which is 24 MB a day
    per entry through HA's JSON encoder and onto the disk.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    saved = AsyncMock()
    coord._store.async_save = saved  # type: ignore[method-assign]

    await coord._save_persistent()
    assert saved.await_count == 1, "the first tick has to write"

    # Nothing moved: the same payload is not written again.
    await coord._save_persistent()
    await coord._save_persistent()
    assert saved.await_count == 1

    # Something moved: it is.
    coord._peak_kw = (coord._peak_kw or 0.0) + 1.0
    await coord._save_persistent()
    assert saved.await_count == 2

    # And a failed write is not remembered as written, or the state it could
    # not save would never be retried.
    saved.side_effect = OSError("disk full")
    coord._peak_kw += 1.0
    await coord._save_persistent()
    saved.side_effect = None
    await coord._save_persistent()
    assert saved.await_count == 4


@pytest.mark.parametrize("failing", ["_async_write_data", "async_save"])
@pytest.mark.parametrize("error", [WriteError, SerializationError, PermissionError])
async def test_a_failed_write_is_tried_again(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    failing: str,
    error: type[Exception],
) -> None:
    """HA's Store logs a failed write and returns as if it had succeeded, and
    from 2027.1 raises out of async_save. The blob and the held costs were
    remembered as written in the first case, and an unchanged payload was
    never written again, so a disk that filled up for one tick kept the state
    from before it until something else moved. A folder that cannot be made
    raises a bare OSError on every version."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._held_costs = {"inputs": "x"}
    blob = f"{DOMAIN}_cache_{entry.entry_id}"
    costs = f"{DOMAIN}_costs_{entry.entry_id}"

    with patch(
        f"homeassistant.helpers.storage.Store.{failing}",
        side_effect=error("disk full"),
    ):
        await coord._save_persistent()
    assert blob not in hass_storage
    assert costs not in hass_storage
    for key in (blob, costs):
        assert f"{key}: disk full" in caplog.text

    await coord._save_persistent()
    assert blob in hass_storage
    assert hass_storage[costs]["data"] == {"inputs": "x"}


async def test_an_older_blob_is_dropped_when_the_disk_refuses_the_write(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """HA's Store writes a migrated blob back while loading it, and from
    2027.1 raises when that fails. After an update that raised the storage
    version, a full disk kept the entry from setting up."""
    entry = _entry()
    entry.add_to_hass(hass)
    key = f"{DOMAIN}_cache_{entry.entry_id}"
    old = {"version": 1, "minor_version": 1, "key": key, "data": {"peak_kw": 9.0}}
    hass_storage[key] = old
    coord = BePricesCoordinator(hass, entry)
    with patch(
        "homeassistant.helpers.storage.Store.async_save",
        side_effect=WriteError("disk full"),
    ) as save:
        assert await coord._store.async_load() == {}
        await coord.async_load_persistent()
    assert save.await_count == 2
    assert coord._peak_kw == 0.0
    assert f"{key}: disk full" in caplog.text
    assert hass_storage[key] == old


async def test_a_disk_that_refuses_the_cache_does_not_fail_the_tick(
    hass: HomeAssistant,
) -> None:
    """From 2027.1 HA's Store raises a failed write out of async_save. That
    ended the tick, so a full or read-only disk made the price sensors
    unavailable although the prices were in memory."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot()
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]

    with patch(
        "homeassistant.helpers.storage.Store.async_save",
        side_effect=WriteError("disk full"),
    ) as save:
        await coord.async_refresh()
    assert save.await_count
    assert coord.last_update_success
    assert coord.data is not None


async def test_a_probe_restamp_alone_does_not_rewrite_the_blob(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A probe that finds the card unchanged restamps its fetch time on every
    tick, so the blob never compared equal to the one written before and the
    whole of it, spots and month cards included, was written every hour on
    every supplier with a probe. The restamp stays in memory and reaches the
    disk once it has moved the stamp by a day."""
    freezer.move_to("2026-10-04 10:00:00+00:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    snap = _fake_snapshot()

    async def _probe(*_a: object, **_k: object) -> str:
        return "same-card"

    extractor = replace(
        make_stub_extractor(fetch=AsyncMock(return_value=snap)), probe=_probe
    )
    saved = AsyncMock()
    coord._store.async_save = saved  # type: ignore[method-assign]
    coord._costs_store.async_save = AsyncMock()  # type: ignore[method-assign]
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        for hour in range(4):
            freezer.move_to(f"2026-10-04 {10 + hour}:00:00+00:00")
            await coord._maybe_refresh_snapshot()
            await coord._save_persistent()
        # Restamped in memory, so snapshot_age reads the last probe.
        assert coord._snapshot_fetched_at == dt_util.utcnow()
        assert saved.await_count == 1
        written = saved.await_args_list[0].args[0]
        assert written["snapshot"]["_cached_at"] == "2026-10-04T10:00:00+00:00"

        freezer.move_to("2026-10-05 10:00:00+00:00")
        await coord._maybe_refresh_snapshot()
        await coord._save_persistent()
    assert saved.await_count == 2
    written = saved.await_args_list[1].args[0]
    assert written["snapshot"]["_cached_at"] == "2026-10-05T10:00:00+00:00"


def _mega_ristourne_card() -> SupplierSnapshot:
    return make_snapshot(
        supplier="mega",
        contract="mega_cosy_flex",
        welcome_credit_eur=150.0,
        welcome_credit_requires_direct_debit=True,
    )


async def test_an_unanswered_direct_debit_question_raises_and_clears_a_repair(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Mega's Cosy Flex grants the whole ristourne to a direct-debit payer, and
    resolve_direct_debit clears the base, the per-kWh leg and the cap when the
    answer is no. An entry created before the question existed carries no answer
    at all and cannot be told apart from one that answered no, so it bills
    nothing where 0.27.0 billed 522,58 EUR a year. Say so instead of dropping it
    in silence."""
    from homeassistant.helpers import issue_registry as ir

    freezer.move_to("2026-09-24 12:00:00+02:00")
    data = {
        "supplier": "mega",
        "contract": "mega_cosy_flex",
        "region": "wallonia",
        "dso": "ores",
        "meter": "dynamic",
        "contract_start_date": "2026-02-01",
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Mega Cosy Flex")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    card = coord._snapshot_raw = _mega_ristourne_card()
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"
    registry = ir.async_get(hass)

    coord._sync_direct_debit_unanswered_issue(card)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # Answering NO is still an answer: the credit is correctly withheld and the
    # household has said so, so there is nothing left to disclose.
    hass.config_entries.async_update_entry(entry, data={**data, "direct_debit": False})
    coord._sync_direct_debit_unanswered_issue(card)
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    hass.config_entries.async_update_entry(entry, data={**data, "direct_debit": True})
    coord._sync_direct_debit_unanswered_issue(card)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    "start",
    [
        None,
        "2024-11-01",
    ],
)
async def test_direct_debit_question_is_silent_when_no_answer_moves_the_bill(
    hass: HomeAssistant, freezer: Any, start: str | None
) -> None:
    """The ristourne is a welcome credit placed in the first year from the
    contract start date, so without a start date, or with a first year that
    ended before this year's window opened, both answers bill the same. The
    card promised up to 522 EUR a year that no answer brought."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    data = {
        "supplier": "mega",
        "contract": "mega_cosy_flex",
        "region": "wallonia",
        "dso": "ores",
        "meter": "dynamic",
    }
    if start is not None:
        data["contract_start_date"] = start
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Mega Cosy Flex")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    card = coord._snapshot_raw = _mega_ristourne_card()
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"

    coord._sync_direct_debit_unanswered_issue(card)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    # A first year that ran into January still credits this year's window,
    # and so does an anniversary lump paid out this year.
    hass.config_entries.async_update_entry(
        entry, data={**data, "contract_start_date": "2025-01-15"}
    )
    coord._sync_direct_debit_unanswered_issue(card)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    hass.config_entries.async_update_entry(
        entry, data={**data, "contract_start_date": "2024-12-01"}
    )
    card = coord._snapshot_raw = replace(
        _mega_ristourne_card(),
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        welcome_credit_after_months=14,
    )
    coord._sync_direct_debit_unanswered_issue(card)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_direct_debit_question_waits_on_the_signing_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The credit is read off the card of the month the contract was signed,
    and the notice judged its window on today's card. Signed 2024-12-01 on a
    card whose lump lands after 14 months, 1 February 2026, inside this year's
    window: today's card waits 12, which put the lump in December 2025 and kept
    the notice down while the answer still moved the bill."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    data = {
        "supplier": "mega",
        "contract": "mega_cosy_flex",
        "region": "wallonia",
        "dso": "ores",
        "meter": "dynamic",
        "contract_start_date": "2024-12-01",
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Mega Cosy Flex")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    lump = replace(
        _mega_ristourne_card(), welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY
    )
    coord._snapshot_raw = replace(lump, welcome_credit_after_months=12)
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"

    coord._sync_direct_debit_unanswered_issue(
        replace(lump, welcome_credit_after_months=14)
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    coord._sync_direct_debit_unanswered_issue(coord._snapshot_raw)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_direct_debit_question_is_silent_when_the_signing_card_asks_nothing(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Signed in March on a card granting no welcome credit, the entry bills
    the same whichever way it pays, whatever ristourne today's card offers a
    new customer. The notice came up all the same. A supplement the signing
    card grants a direct-debit payer still raises it."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    data = {
        "supplier": "mega",
        "contract": "mega_cosy_flex",
        "region": "wallonia",
        "dso": "ores",
        "meter": "dynamic",
        "contract_start_date": "2026-03-01",
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Mega Cosy Flex")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot_raw = _mega_ristourne_card()
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"

    coord._sync_direct_debit_unanswered_issue(
        make_snapshot(supplier="mega", contract="mega_cosy_flex")
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    # Nor while the signing card is not in.
    coord._sync_direct_debit_unanswered_issue(None)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    coord._sync_direct_debit_unanswered_issue(
        make_snapshot(
            supplier="mega",
            contract="mega_cosy_flex",
            welcome_credit_eur=37.1,
            welcome_credit_direct_debit_eur=5.3,
        )
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


@pytest.mark.parametrize(
    ("dates", "asked"),
    [
        ({"contract_start_date": "2025-11-10"}, False),
        ({"contract_start_date": "2026-03-10"}, True),
        # Moved to it in March, and owed that card's from March on.
        (
            {"contract_start_date": "2024-11-10", "tariff_card_date": "2026-03-10"},
            True,
        ),
    ],
)
async def test_direct_debit_question_is_silent_on_a_contract_older_than_its_product(
    hass: HomeAssistant, freezer: Any, dates: dict[str, Any], asked: bool
) -> None:
    """Mega's Zen Fixed has cards since February 2026. A contract signed before
    gets no credit at all, and was asked for the answer that would have it
    billed."""
    freezer.move_to("2026-12-24 12:00:00+01:00")
    entry = make_entry(
        supplier="mega",
        contract="mega_zen_fixed",
        title="Mega Zen Fixed",
        **dates,
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot_raw = replace(_mega_ristourne_card(), contract="mega_zen_fixed")
    coord._sync_direct_debit_unanswered_issue(coord._snapshot_raw)
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"
    assert (ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None) is asked


async def test_an_ignored_direct_debit_question_stays_ignored(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An update drops the stored month cards, and the signing card is read
    again a tick later, or not while its sources are down. The notice was taken
    down until then and came back as new to a household that had ignored it."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        supplier="mega",
        contract="mega_cosy_flex",
        contract_start_date="2026-02-01",
        title="Mega Cosy Flex",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    card = coord._snapshot_raw = _mega_ristourne_card()
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"
    coord._sync_direct_debit_unanswered_issue(card)
    ir.async_ignore_issue(hass, DOMAIN, issue_id, True)

    coord._sync_direct_debit_unanswered_issue(None)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.dismissed_version is not None
    # A signing card that asks nothing takes it down.
    coord._sync_direct_debit_unanswered_issue(
        make_snapshot(supplier="mega", contract="mega_cosy_flex")
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_the_tick_asks_about_direct_debit_off_the_signing_card_as_parsed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Resolving the signing card settles the unanswered question as no, which
    clears a credit granted only to a direct-debit payer, so the notice has to
    read the card as parsed: here the month's archived row, while today's card
    grants nothing."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    data = {
        "supplier": "mega",
        "contract": "mega_cosy_flex",
        "region": "wallonia",
        "dso": "ores",
        "meter": "dynamic",
        "contract_start_date": "2026-02-01",
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Mega Cosy Flex")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(make_snapshot(supplier="mega", contract="mega_cosy_flex"))
    _monthly_snapshots(hass).clear()
    _monthly_snapshots(hass)[("mega", "mega_cosy_flex", "wallonia", "2026-02")] = (
        _mega_ristourne_card()
    )
    # Mega had one card that month, as answered for the day supply began.
    _monthly_snapshots(hass)[("mega", "mega_cosy_flex", "wallonia", "2026-02-01")] = (
        None
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]

    await coord._async_update_data()

    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"direct_debit_unanswered_{entry.entry_id}"
        )
        is not None
    )


async def test_direct_debit_on_the_standing_charge_raises_without_a_start_date(
    hass: HomeAssistant,
) -> None:
    """Brusol's reduction comes off the standing charge every year, so the
    answer moves the bill whatever the start date."""
    data = {
        "supplier": "energyvision",
        "contract": "energyvision_groene_stroom",
        "region": "brussels",
        "dso": "sibelga",
        "meter": "mono",
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Brusol Groene stroom")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"

    # Nothing is billed before the card is read.
    coord._sync_direct_debit_unanswered_issue(make_snapshot())
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    card = coord._snapshot_raw = replace(
        make_snapshot(), direct_debit_discount_eur=20.0
    )
    coord._sync_direct_debit_unanswered_issue(card)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_direct_debit_question_is_silent_where_no_card_prices_it(
    hass: HomeAssistant,
) -> None:
    """The flow never asks on a product whose card charges the same either way,
    so a missing answer there is not a gap and raising would be noise on every
    entry in the fleet."""
    from homeassistant.helpers import issue_registry as ir

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
        },
        title="Eneco Power Fix",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._sync_direct_debit_unanswered_issue(make_snapshot())
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"direct_debit_unanswered_{entry.entry_id}"
        )
        is None
    )


async def test_spot_monthly_mean_waits_for_the_historical_spot_fill(
    hass: HomeAssistant, freezer: Any
) -> None:
    """_monthly_spot_mean averages self._historical_spots, and
    _ensure_historical_spots is the only thing that fills it. The mean used to
    be computed first, so a tick starting with an empty cache averaged today's
    curve alone and called it the delivery month's mean. That flat rate is what
    the whole today+tomorrow table and the baked injection credit use until the
    next tick, so a cold start mis-priced the lot.

    Pins the ordering: by the time the mean is taken, the fill must have run.
    """
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )

    freezer.move_to("2026-07-22 10:30:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "custom",
            "contract": "custom_monthly",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "solar_regime": "none",
            "api_key": "TESTKEY",
        },
        title="spot monthly ordering",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        energy=SpotMonthlyRates(factor=0.96, base=-0.009),
        injection=InjectionRates(current=None, factor=0.9, base=-0.01),
    )

    order: list[str] = []

    async def _fill(*_a: object, **_k: object) -> None:
        order.append("fill")
        # What the fill would have put in the cache.
        coord._historical_spots.update(
            {
                datetime(2026, 7, d, h, tzinfo=UTC): 0.12
                for d in range(1, 22)
                for h in range(24)
            }
        )

    def _mean(*a: object, **k: object) -> float:
        order.append("mean")
        return 0.10

    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
        return_value={datetime(2026, 7, 22, h, tzinfo=UTC): 0.05 for h in range(24)}
    )
    coord._ensure_historical_spots = _fill  # type: ignore[method-assign]
    coord._monthly_spot_mean = MagicMock(side_effect=_mean)  # type: ignore[method-assign]

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        await coord._update_body()

    # A fill has to precede the first mean. Counting them would pin something
    # else: the first tick deliberately fills twice, the delivery month inline
    # and the rest of the year from a background task, and only the first of
    # those has to beat the mean.
    assert order.index("fill") < order.index("mean"), (
        f"the spot cache must be filled before the month mean is taken, got {order}"
    )


async def test_the_tick_hands_on_the_month_index_it_priced_on(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Discussion #161: a card prints its price on an estimate of the month's
    index, so only the index itself explains the energy component against
    it. The tick hands on the mean its month leg was priced on, weighted
    where the card names a profile, and nothing for a leg priced on anything
    else, a quarter's index included."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices.coordinator_data import (
        CoordinatorData,
    )
    from custom_components.be_electricity_prices.providers._rates import EnergyRates

    freezer.move_to("2026-11-05 12:30:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "custom",
            "contract": "custom_monthly",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
            "api_key": "TESTKEY",
        },
        title="month index",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    # A custom entry builds its card from its own boxes on every tick; the
    # legs under test are set by hand instead.
    coord._refresh_custom_snapshot = MagicMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
        return_value={datetime(2026, 11, 5, h, tzinfo=UTC): 0.25 for h in range(24)}
    )
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._monthly_spot_mean = MagicMock(return_value=0.2501)  # type: ignore[method-assign]
    # The load profile is held, so a leg indexed on it bills the weighted mean.
    coord._tick_profiles = AsyncMock(return_value=(False, True, False))  # type: ignore[method-assign]
    coord._rlp_weighted_month_mean = MagicMock(return_value=0.2559)  # type: ignore[method-assign]

    async def tick(energy: EnergyRates) -> CoordinatorData:
        coord._snapshot = make_snapshot(energy=energy)
        with (
            patch(
                "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
                AsyncMock(return_value=0.0),
            ),
            patch.object(coord, "_save_persistent", AsyncMock()),
        ):
            return await coord._update_body()

    data = await tick(
        SpotMonthlyRates(
            factor=1.1872, base=0.00848, rlp_indexed=True, rlp_blend="columns"
        )
    )
    assert data.energy_index_mtd == 0.2559
    assert {round(bd.energy, 6) for bd in data.hourly.values()} == {
        round(1.1872 * 0.2559 + 0.00848, 6)
    }
    data = await tick(SpotMonthlyRates(factor=1.0, base=0.0, quarter_indexed=True))
    assert data.energy_index_mtd is None
    data = await tick(FixedRates(single=0.2))
    assert data.energy_index_mtd is None


async def test_a_month_indexed_card_keeps_its_indicative_when_the_mean_is_missing(
    hass: HomeAssistant,
) -> None:
    """Eneco Power Fix and Flex index the credit on the plain arithmetic
    Belpex-injectie and print the last known value of it. With no spots there
    is no mean, and the printed figure has to be credited.

    The skip used to be gated on spp_indexed, on the belief that an SPP card
    was the only shape carrying an indicative. A month_indexed card carries
    one too, and fell through to the bake, which sets current, factor and base
    all to None: the feed-in credit disappears off the sensor rather than
    degrading by a month's lag. These contracts cannot be handed an ENTSO-E
    key from any flow step, so that was every entry on them.
    """
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )

    entry = make_entry(solar_regime="injection")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        energy=FixedRates(single=0.1234),
        injection=InjectionRates(
            current=0.0638, factor=0.84, base=-0.028, month_indexed=True
        ),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    # No key, so no spots anywhere: the shape every such entry is in.
    coord._historical_spots = {}
    coord._spot_cache = {}
    coord._spp_weights = {}
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]

    data = await coord._async_update_data()

    assert data.injection_price_eur_per_kwh == pytest.approx(0.0638)


async def test_a_formula_only_leg_still_bakes_to_none_without_a_mean(
    hass: HomeAssistant,
) -> None:
    """The other half of the same guard, and the reason it cannot simply skip
    the bake whenever the mean is missing. A card with coefficients and NO
    printed indicative has nothing to fall back to, and leaving factor/base
    standing is the shape _injection_is_spot_formula reads as "price this per
    hour" - turning a flat monthly credit into the current slot's spot.
    """
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )

    entry = make_entry(solar_regime="injection")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        injection=InjectionRates(current=None, factor=0.9, base=-0.01),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._historical_spots = {}
    coord._spot_cache = {}
    coord._spp_weights = {}
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]

    data = await coord._async_update_data()

    assert data.injection_price_eur_per_kwh is None


async def test_a_custom_fixed_entry_credits_its_feed_in_on_the_month_mean(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A custom entry with a fixed consumption price and a feed-in formula on
    the month's average spot (discussion #157), built from the entry as every
    tick builds it. The credit is the formula at the month's mean, floored at
    zero, not at the hour's spot the energy leg never asks for."""
    from unittest.mock import MagicMock

    freezer.move_to("2026-07-22 10:30:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "custom",
            "contract": "custom_fixed",
            "region": "brussels",
            "dso": "sibelga",
            "meter": "mono",
            "solar_regime": "injection",
            "api_key": "TESTKEY",
            "custom_energy_single": 0.12,
            "custom_injection_mode": "formula",
            "custom_injection_factor": 0.9,
            "custom_injection_base": -0.012,
            "custom_injection_floor": True,
        },
        title="custom fixed, month-indexed feed-in",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    # This hour's spot is 0,30 EUR/kWh and the month's mean 0,08: a credit
    # priced per hour would show 0,258.
    coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
        return_value={datetime(2026, 7, 22, h, tzinfo=UTC): 0.30 for h in range(24)}
    )
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]
    coord._monthly_spot_mean = MagicMock(return_value=0.08)  # type: ignore[method-assign]

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._async_update_data()

    assert coord._snapshot is not None and coord._snapshot.injection is not None
    assert coord._snapshot.injection.month_indexed
    assert data.injection_price_eur_per_kwh == pytest.approx(0.9 * 0.08 - 0.012)


async def test_live_tick_never_bakes_an_spp_formula_against_the_energy_mean(
    hass: HomeAssistant,
) -> None:
    """energie.be Variabel prices consumption on Belpex_RLP and injection on
    the solar-weighted Belpex_SPP. Those are different numbers, not a coarse
    and a fine version of one, so the live bake must resolve the injection
    formula against the SPP-weighted mean or not at all.

    Without the Synergrid profile there is no SPP mean, and the card's own
    printed indicative is credited instead. Baking against the energy leg's
    mean would pay 6,05 c/kWh where the contract owes 3,00 - and silently,
    because nothing downstream can tell which mean produced the number.
    """
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )

    # make_entry's default is Wallonia / ORES, matching make_snapshot's DSO.
    entry = make_entry(solar_regime="injection")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    # The shape the energie.be variable card parses to.
    coord._snapshot = make_snapshot(
        energy=SpotMonthlyRates(factor=1.1872, base=0.00848),
        injection=InjectionRates(
            current=0.0343, factor=0.60, base=-0.008, spp_indexed=True
        ),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    # A month of spots at the ENERGY index, and no SPP profile at all.
    coord._historical_spots = {
        datetime(2026, 7, 15, h, tzinfo=UTC): 0.1142 for h in range(24)
    }
    coord._spot_cache = dict(coord._historical_spots)
    coord._spp_weights = {}
    coord._fetch_spot_prices = AsyncMock(  # type: ignore[method-assign]
        return_value=dict(coord._historical_spots)
    )
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]

    data = await coord._async_update_data()

    # The card's printed indicative, not 0.60 * 0.1142 - 0.008 = 0.0605.
    assert data.injection_price_eur_per_kwh == pytest.approx(0.0343)


def _dynamic_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )


async def test_the_signing_month_card_is_kept_on_disk(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A contract start date makes _cohort_legs resolve the signing month's
    card on every tick, and it does that INSIDE setup, because the live price
    table is built from the rate it freezes. The signing month is usually
    outside the year-to-date window, so it fell outside what was persisted and
    was re-fetched on every restart. One extra row on disk retires that.

    A deadline was the other option and is the wrong one: a slow supplier
    would fail setup, and the retry rebuilds the coordinator and hits the same
    deadline, so the entry never comes up at all."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "contract_start_date": "2024-11-18"}
    )
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    tuple_key = ("cociter", "cociter_dynamic", "wallonia")
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    _monthly_snapshots(hass)[(*tuple_key, "2024-11")] = make_snapshot(
        publication_label="2024-11"
    )

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    assert "2024-11" in saved["monthly_cards"]

    _monthly_snapshots(hass).clear()
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()
    signing = _monthly_snapshots(hass)[(*tuple_key, "2024-11")]
    assert signing is not None and signing.publication_label == "2024-11"


async def test_the_resolved_signing_card_reaches_the_coordinator(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The label has to survive the trip from _cohort_legs to CoordinatorData.

    The cohort helper is where every other test of this looks, and a
    passthrough the coordinator never wired up would pass all of them while
    the sensor published nothing. What the entry shows is the whole feature
    (issue #96), so it is asserted where the sensor reads it.
    """
    freezer.move_to("2026-09-15 10:30:00+00:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "contract_start_date": "2026-06-10"}
    )
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_dynamic",
        energy=DynamicRates(factor=1.02, base=0.0049),
        publication_label="septembre 2026",
    )
    coord._month_cards_deferred = False
    coord._profiles_deferred = False
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    _monthly_snapshots(hass)[("cociter", "cociter_dynamic", "wallonia", "2026-06")] = (
        make_snapshot(
            supplier="cociter",
            contract="cociter_dynamic",
            energy=DynamicRates(factor=1.04, base=0.005),
            publication_label="juin 2026",
        )
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]

    with (
        patch.object(coord._store, "async_save", AsyncMock()),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
    ):
        data = await coord._update_body()

    # The June card was the one spliced in, and the entry says so rather than
    # reporting the September card it also fetched.
    assert data.signing_card == "juin 2026"
    assert data.snapshot_publication == "septembre 2026"


async def test_a_month_with_no_card_is_not_re_asked_every_restart(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Establishing that a supplier publishes nothing for a month costs the
    same download and parse a real card does -- Frank Energie spends 24 s
    saying so about March 2026 -- and the marker used to die with the process,
    so every restart paid it again.

    It is not a permanent answer, though: a supplier publishing in arrears
    turns "not out yet" into a real card days later, so the month is asked
    again on the same TTL as in memory."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    tuple_key = ("cociter", "cociter_dynamic", "wallonia")
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    _monthly_snapshots(hass)[(*tuple_key, "2026-03")] = None
    _monthly_fetched_at(hass)[(*tuple_key, "2026-03")] = dt_util.utcnow()
    # The running month is re-asked whatever the disk says.
    _monthly_snapshots(hass)[(*tuple_key, "2026-08")] = None
    _monthly_fetched_at(hass)[(*tuple_key, "2026-08")] = dt_util.utcnow()

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()

    assert set(saved["monthly_cards"]) == {"2026-03"}
    assert saved["monthly_cards"]["2026-03"]["_absent"] is True

    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()
    assert _monthly_snapshots(hass)[(*tuple_key, "2026-03")] is None

    # An extractor update may make the card retrievable before the TTL ends.
    marker = saved["monthly_cards"]["2026-03"]
    schema_version = marker["_schema_version"]
    for previous_version in (None, schema_version - 1):
        if previous_version is None:
            marker.pop("_schema_version")
        else:
            marker["_schema_version"] = previous_version
        _monthly_snapshots(hass).clear()
        _monthly_fetched_at(hass).clear()
        upgraded = BePricesCoordinator(hass, entry)
        with patch.object(upgraded._store, "async_load", AsyncMock(return_value=saved)):
            await upgraded.async_load_persistent()
        assert (*tuple_key, "2026-03") not in _monthly_snapshots(hass)
    marker["_schema_version"] = schema_version

    # A day later the month is asked again, in case the card was published in
    # the meantime.
    freezer.move_to("2026-09-01 12:00:00+02:00")
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    later = BePricesCoordinator(hass, entry)
    with patch.object(later._store, "async_load", AsyncMock(return_value=saved)):
        await later.async_load_persistent()
    published = make_snapshot(publication_label="2026-03")
    got = await sm.month_card(
        hass,
        None,  # type: ignore[arg-type]
        replace(
            make_stub_extractor(),
            id="cociter",
            fetch_for_month=AsyncMock(return_value=published),
        ),
        *tuple_key[1:],
        date(2026, 3, 1),
        entry,
    )
    assert got is not None and got.publication_label == "2026-03"


async def test_archived_month_cards_survive_a_restart(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A closed month's card is a historical fact, so it must round-trip
    through the Store. Without that every restart re-fetched one archived PDF
    per elapsed month -- 226 s of Raspberry Pi CPU on Frank Energie, which is
    what cancelled setup in issue #88.

    The running month is NOT written: its card can still be corrected, and
    this repo treats that as normal."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    tuple_key = ("cociter", "cociter_dynamic", "wallonia")
    closed = make_snapshot(publication_label="2026-07")
    running = make_snapshot(publication_label="2026-08")
    _monthly_snapshots(hass).clear()
    _monthly_snapshots(hass)[(*tuple_key, "2026-07")] = closed
    _monthly_snapshots(hass)[(*tuple_key, "2026-08")] = running
    # "The archive had nothing when asked" is a statement about the calendar,
    # not a fact about the month, so it is not written either.
    _monthly_snapshots(hass)[(*tuple_key, "2026-06")] = None

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()

    assert set(saved["monthly_cards"]) == {"2026-07"}

    _monthly_snapshots(hass).clear()
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()

    restored = _monthly_snapshots(hass)[(*tuple_key, "2026-07")]
    assert restored is not None
    assert restored.publication_label == "2026-07"
    assert (*tuple_key, "2026-08") not in _monthly_snapshots(hass), (
        "the running month has to be asked for again"
    )


async def test_a_card_a_short_month_reads_survives_a_restart(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A window from the contract's start date leaves out the months of the
    year before it, and a month whose card lacks the entry's network area is
    billed on another card of its year, which can be one of those
    (``_with_nearest_area``). Left off disk, the first tick after a restart
    dropped that month and the warm-up fetched the card again."""
    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from custom_components.be_electricity_prices.snapshot_months import (
        _snapshot_for_month,
    )

    freezer.move_to("2026-09-15 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "contract_start_date": "2026-06-10",
            "ytd_from_contract_start": True,
        },
    )
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    tuple_key = ("cociter", "cociter_dynamic", "wallonia")
    short = make_snapshot(
        dsos={"resa": DsoOverlay(distribution_single=0.07, transport=0.0145)}
    )
    may = make_snapshot(publication_label="2026-05")
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    for month in ("2026-06", "2026-07", "2026-08"):
        _monthly_snapshots(hass)[(*tuple_key, month)] = short
    _monthly_snapshots(hass)[(*tuple_key, "2026-05")] = may

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    assert "2026-05" in saved["monthly_cards"]

    _monthly_snapshots(hass).clear()
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()
    july = await _snapshot_for_month(
        hass,
        None,  # type: ignore[arg-type]
        get("cociter"),
        "cociter_dynamic",
        "wallonia",
        date(2026, 7, 1),
        make_snapshot(dsos={}),
        entry,
        cached_only=True,
    )
    assert july.dsos["ores"] == may.dsos["ores"]


async def test_a_provisional_month_card_bills_the_tick_after_a_restart(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An archive row parsed under the schema before the running one is billed
    but provisional, asked again daily until the archive's next run re-parses
    it, and was never written. A restart in that window, which follows every
    schema bump for about a day, had no card for those months, and its first
    tick, which reads the meters but may not fetch, billed them on the current
    card: up to 160 EUR off current_year_cost until the fill landed. It is
    written marked provisional and comes back as one, so that tick bills it
    and the first tick that can fetch asks again once its day is up."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices.snapshot_months import (
        ArchivedCard,
        _snapshot_for_month,
    )

    freezer.move_to("2026-09-30 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    tuple_key = ("cociter", "cociter_dynamic", "wallonia")
    august = replace(make_snapshot(publication_label="2026-08"), provisional=True)
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    _monthly_snapshots(hass)[(*tuple_key, "2026-08")] = august
    _monthly_fetched_at(hass)[(*tuple_key, "2026-08")] = dt_util.utcnow()

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    assert saved["monthly_cards"]["2026-08"]["_provisional"] is True

    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()
    restored = _monthly_snapshots(hass)[(*tuple_key, "2026-08")]
    assert restored is not None
    assert restored.provisional
    assert restored.publication_label == "2026-08"

    current = make_snapshot(publication_label="2026-09")
    settled = make_snapshot(publication_label="2026-08 settled")
    extractor = make_stub_extractor(extractor_id="cociter")
    github = AsyncMock(return_value=ArchivedCard(snapshot=settled, read_by_ocr=False))
    month = date(2026, 8, 1)
    with patch(
        "custom_components.be_electricity_prices.snapshot_months._archived_card_from_github",
        github,
    ):
        got = await _snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            *tuple_key[1:],
            month,
            current,
            cached_only=True,
        )
        assert got is restored
        freezer.move_to("2026-10-01 10:00:00+02:00")
        got = await _snapshot_for_month(
            hass, MagicMock(), extractor, *tuple_key[1:], month, current
        )
    assert got is settled
    assert github.await_count == 1


async def test_restored_month_cards_are_dropped_by_a_schema_bump(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Stored archive rows heal on a parser fix the same way the live
    snapshot does: a row written under an older snapshot schema is discarded
    rather than migrated, so the next walk re-parses that month's card.

    A row for a supplier tuple the entry no longer holds is never adopted at
    all -- it is another contract's published rates."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    row = _snapshot_to_dict(
        make_snapshot(publication_label="2026-07"), datetime(2026, 8, 1, tzinfo=UTC)
    )
    stale = dict(row, _schema_version=_SNAPSHOT_SCHEMA_VERSION - 1)
    payload = {
        "entry_supplier": "cociter",
        "entry_contract": "cociter_dynamic",
        "entry_region": "wallonia",
        "monthly_cards": {"2026-07": stale},
    }
    _monthly_snapshots(hass).clear()
    coord = BePricesCoordinator(hass, entry)
    with patch.object(coord._store, "async_load", AsyncMock(return_value=payload)):
        await coord.async_load_persistent()
    assert _monthly_snapshots(hass) == {}

    # Same row, current schema, but written for another contract.
    payload["monthly_cards"] = {"2026-07": row}
    payload["entry_contract"] = "cociter_variable"
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=payload)):
        await fresh.async_load_persistent()
    assert _monthly_snapshots(hass) == {}


async def test_spot_cache_survives_a_restart(hass: HomeAssistant, freezer: Any) -> None:
    """The day-ahead curve must round-trip through the Store, so an ENTSO-E
    outage spanning a Home Assistant restart still has something to price
    with. _historical_spots cannot stand in: it is only ever filled up to
    today, so it never carries tomorrow.

    It is restored as a FALLBACK, not as an authority: _spot_cache_day stays
    None so the first tick still fetches from ENTSO-E as usual."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    today = datetime(2026, 8, 31, 6, 0, tzinfo=UTC)
    tomorrow = datetime(2026, 9, 1, 6, 0, tzinfo=UTC)
    coord._spot_cache = {today: 0.12, tomorrow: 0.14}
    coord._spot_cache_day = date(2026, 8, 31)
    coord._spot_cache_includes_tomorrow = True

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()

    assert saved["spot_cache"] == {today.isoformat(): 0.12, tomorrow.isoformat(): 0.14}

    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()

    assert fresh._spot_cache == {today: 0.12, tomorrow: 0.14}, (
        "restart must not lose the curve, tomorrow included"
    )
    assert fresh._spot_cache_day is None, (
        "restored curve is a fallback; the first tick must still ask ENTSO-E"
    )


async def test_restored_spot_cache_drops_an_outlived_day(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A blob written before the day rolled over must not come back as the
    current curve. Only today's and tomorrow's slots survive the load."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    stale = datetime(2026, 8, 29, 6, 0, tzinfo=UTC)
    current = datetime(2026, 8, 31, 6, 0, tzinfo=UTC)
    payload = {
        "entry_supplier": "cociter",
        "entry_contract": "cociter_dynamic",
        "entry_region": "wallonia",
        "spot_cache": {stale.isoformat(): 0.90, current.isoformat(): 0.12},
    }
    coord = BePricesCoordinator(hass, entry)
    with patch.object(coord._store, "async_load", AsyncMock(return_value=payload)):
        await coord.async_load_persistent()

    assert coord._spot_cache == {current: 0.12}, (
        "a curve from an earlier day must not be restored"
    )


async def test_fallback_spots_prefers_the_day_ahead_cache(
    hass: HomeAssistant, freezer: Any
) -> None:
    """_spot_cache is at the resolution the contract bills on; _historical_spots
    is bucketed to the hour. When both cover today the fallback must return the
    former alone -- blending them would price a quarter-hourly entry's slots off
    two different day-ahead products."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    quarter = datetime(2026, 8, 31, 6, 15, tzinfo=UTC)
    hour = datetime(2026, 8, 31, 6, 0, tzinfo=UTC)
    coord._spot_cache = {quarter: 0.12}
    coord._historical_spots = {hour: 0.99}

    assert coord._fallback_spots() == {quarter: 0.12}


async def test_fallback_spots_uses_persisted_history_on_a_cold_start(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The headline restart case: _spot_cache is empty because the process just
    started, but the persisted year-to-date cache was restored before the first
    tick and already holds today. The entry must price from it rather than go
    unavailable."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hour = datetime(2026, 8, 31, 6, 0, tzinfo=UTC)
    yesterday = datetime(2026, 8, 30, 6, 0, tzinfo=UTC)
    coord._spot_cache = {}
    coord._historical_spots = {yesterday: 0.99, hour: 0.12}

    assert coord._fallback_spots() == {hour: 0.12}, (
        "today's hours must come back, and only today's"
    )


async def test_fallback_spots_refuses_a_curve_that_cannot_price_today(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Nothing on hand covers today, so there is no honest answer. Returning
    empty is what makes the caller fail the tick instead of showing a price
    carried over from an earlier day."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    yesterday = datetime(2026, 8, 30, 6, 0, tzinfo=UTC)
    coord._spot_cache = {yesterday: 0.90}
    coord._historical_spots = {yesterday: 0.90}

    assert coord._fallback_spots() == {}


async def test_spot_source_records_which_source_answered(
    hass: HomeAssistant, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The coordinator must carry the provenance of the curve it priced with.

    A fallback price is still a real price, but a user has to be able to tell
    it from a source-of-record one without reading the log, so it rides out to
    the current_price sensor as spot_source rather than being folded into
    last_error (which drives the staleness Repairs card). No source before a
    curve is fetched, but an entry with a key that starts on the fallback is
    told it is off ENTSO-E."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    assert coord._spot_source == "", "no source before a curve is fetched"

    slot = datetime(2026, 8, 31, 6, 0, tzinfo=UTC)

    async def _fallback_answered(
        _key: str,
        _session: Any,
        _start: datetime,
        _end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> tuple[dict[datetime, float], str]:
        return {slot: 0.12}, "energy-charts"

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_spots"
            ".fetch_day_ahead_or_fallback",
            _fallback_answered,
        ),
        caplog.at_level(logging.WARNING),
    ):
        prices = await coord._fetch_spot_prices()

    assert prices == {slot: 0.12}
    assert coord._spot_source == "energy-charts"
    assert "day-ahead source changed from entsoe to energy-charts" in caplog.text


async def test_backfill_falling_back_does_not_relabel_the_live_price(
    hass: HomeAssistant, freezer: Any
) -> None:
    """spot_source describes the curve current_price was built from.

    _ensure_historical_spots runs AFTER _fetch_spot_prices in the tick, so if
    the backfill is allowed to write the field, one historical chunk that had
    to fall back relabels a live price ENTSO-E served perfectly well. The
    year-to-date replay and the live curve are answered independently and can
    legitimately come from different sources.
    """
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    # The live curve came from the source of record.
    coord._spot_source = "entsoe"

    async def _entsoe_is_down(
        _self: Any,
        _start: datetime,
        _end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        raise EntsoeError("ENTSO-E HTTP 503")

    async def _keyless_answered(
        _self: Any,
        start: datetime,
        _end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        return {start + timedelta(hours=h): 0.10 for h in range(24)}

    with (
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _entsoe_is_down),
        patch(_API + ".EnergyChartsClient.fetch_day_ahead", _keyless_answered),
        patch(_API + ".SmardClient.fetch_day_ahead", _smard_is_down),
    ):
        await coord._ensure_historical_spots(date(2026, 8, 20), date(2026, 8, 21))

    assert coord._historical_spots, "the keyless leg still has to fill the cache"
    assert coord._spot_source == "entsoe", (
        "the backfill's source must not overwrite the live curve's"
    )


async def test_the_keyless_fallback_answers_the_whole_span_in_one_request(
    hass: HomeAssistant, freezer: Any
) -> None:
    """energy-charts limits /price to two requests per MINUTE per client IP.

    The historical walk chunks by week for ENTSO-E's benefit, and routing each
    chunk through the fallback asked that endpoint 35 times for a year: two
    chunks were answered and the rest came back HTTP 429, so an ENTSO-E outage
    left the replay with a fortnight of prices and a warning per week. The
    fallback takes plain dates with no length cap, so everything ENTSO-E could
    not answer is one request spanning the lot.
    """
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    entsoe_windows: list[tuple[datetime, datetime]] = []
    keyless_windows: list[tuple[datetime, datetime]] = []

    async def _entsoe_is_down(
        _self: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        entsoe_windows.append((start, end))
        raise EntsoeError("ENTSO-E HTTP 503")

    async def _keyless_answered(
        _self: Any,
        start: datetime,
        end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        keyless_windows.append((start, end))
        hours = int((end - start).total_seconds() // 3600)
        return {start + timedelta(hours=h): 0.10 for h in range(hours)}

    with (
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _entsoe_is_down),
        patch(_API + ".EnergyChartsClient.fetch_day_ahead", _keyless_answered),
        patch(_API + ".SmardClient.fetch_day_ahead", _smard_is_down),
    ):
        await coord._ensure_historical_spots(date(2026, 1, 1), date(2026, 8, 30))

    assert len(entsoe_windows) == 35, "the source of record is still asked week by week"
    assert len(keyless_windows) == 1, (
        f"the rate-limited fallback must be asked once, not {len(keyless_windows)}x"
    )
    # One window covering every week ENTSO-E refused, local-midnight anchored.
    assert keyless_windows[0][0] == entsoe_windows[0][0]
    assert keyless_windows[0][1] == entsoe_windows[-1][1]
    # And the year is actually filled, not merely requested.
    assert len(coord._historical_spots) > 5000


async def test_a_window_neither_source_could_serve_is_not_re_walked_hourly(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A double outage used to re-pull the whole year on every tick.

    Only an EntsoeAuthError marked its days, so a 5xx from ENTSO-E with the
    fallback rate-limited behind it left every day exactly as short as it was
    and nothing recorded the attempt: the next hourly tick walked all 35
    chunks again, and the one after that, for as long as the outage lasted.
    """
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    attempts = {"entsoe": 0, "keyless": 0}

    async def _entsoe_is_down(
        _self: Any,
        _start: datetime,
        _end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        attempts["entsoe"] += 1
        raise EntsoeError("ENTSO-E HTTP 503")

    async def _keyless_is_rate_limited(
        _self: Any,
        _start: datetime,
        _end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        attempts["keyless"] += 1
        raise EntsoeError("energy-charts HTTP 429: Too Many Requests")

    with (
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _entsoe_is_down),
        patch(_API + ".EnergyChartsClient.fetch_day_ahead", _keyless_is_rate_limited),
        patch(_API + ".SmardClient.fetch_day_ahead", _keyless_is_rate_limited),
    ):
        await coord._ensure_historical_spots(date(2026, 8, 1), date(2026, 8, 20))
        first = dict(attempts)
        # Same tick shape an hour later, still inside the outage TTL.
        freezer.move_to("2026-08-31 10:00:00+02:00")
        await coord._ensure_historical_spots(date(2026, 8, 1), date(2026, 8, 20))
        assert attempts == first, "the next tick must not re-walk a held window"

        # Today and yesterday are never held back: their data is still landing.
        assert date(2026, 8, 31) not in coord._spot_day_retry_at
        assert date(2026, 8, 30) not in coord._spot_day_retry_at

        # And the hold expires rather than lasting the day.
        freezer.move_to("2026-08-31 12:30:00+02:00")
        await coord._ensure_historical_spots(date(2026, 8, 1), date(2026, 8, 20))
        assert attempts["entsoe"] > first["entsoe"], (
            "a three-hour hold has to expire, the servers do come back"
        )


async def test_the_first_tick_fetches_the_month_not_the_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """async_config_entry_first_refresh runs inside setup, and setup is what
    the config flow's final step waits on. A cold cache spent that step
    fetching 35 week-chunks, which is minutes of spinner on a fresh install
    and far longer while ENTSO-E was down.

    The first tick fetches only the delivery month, which the monthly mean
    computed right after cannot do without, and schedules the rest of the year
    as a background task. Every later tick asks for the whole year again, which
    with a warm cache costs nothing.
    """
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))

    windows: list[tuple[date, date]] = []
    scheduled: list[Any] = []

    async def _fill(
        start: date, end: date, api_key: str | None = None, *, keyless: bool = False
    ) -> None:
        windows.append((start, end))
        # Stand in for what the walk would have cached, so the deferred fill
        # can tell "I fetched a year" from "the cache was already warm".
        coord._historical_spots[datetime(2026, 1, 1, len(windows), tzinfo=UTC)] = 0.1

    def _capture_task(_hass: Any, coro: Any, _name: str) -> Any:
        scheduled.append(coro)
        return None

    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = _fill  # type: ignore[method-assign]

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_costs"
            "._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord._store, "async_save", AsyncMock()),
        patch.object(entry, "async_create_background_task", _capture_task),
    ):
        await coord._update_body()
        assert windows == [(date(2026, 8, 1), date(2026, 8, 31))], (
            "the tick setup waits on must not walk back to 1 January"
        )
        deferred = {coro.__name__: coro for coro in scheduled}
        assert set(deferred) == {"_fill_year_spots", "_fill_month_cards"}, (
            "the rest of the year is deferred, not dropped"
        )
        # The archived cards have their own test; close it so the loop does
        # not warn about a coroutine nobody awaited.
        deferred["_fill_month_cards"].close()

        # What was deferred is the whole year, and it asks for a refresh so the
        # past hours the first tick could not price land in the sensor.
        coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
        await deferred["_fill_year_spots"]
        assert windows[-1] == (date(2026, 1, 1), date(2026, 8, 31))
        coord.async_request_refresh.assert_awaited_once()

        # A restart runs the same fill against a cache the Store already
        # warmed. Nothing is fetched, so nothing asks for an extra full tick.
        coord.async_request_refresh.reset_mock()
        coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
        await coord._fill_year_spots(date(2026, 1, 1))
        coord.async_request_refresh.assert_not_awaited()

        # And the deferral is once per coordinator, not once per tick.
        await coord._update_body()
        assert windows[-1] == (date(2026, 1, 1), date(2026, 8, 31))
        assert len(scheduled) == 2


async def test_the_first_tick_prices_the_year_from_cards_in_hand(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The year-to-date walk bills each past month with that month's own
    archived card, one PDF apiece. That runs inside config-entry setup, and a
    Frank Energie card takes about 25 s to lay out on a Raspberry Pi: 226 s
    for a September start, against the 300 s Home Assistant allows the whole
    of bootstrap stage 2. Setup was cancelled over it (issue #88).

    So the first tick prices the year from the cards already cached and
    schedules the fetch of the rest as a background task. Every later tick
    walks the months for real, which with a warm cache costs nothing.
    """
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))
    coord._year_spots_deferred = False

    modes: list[bool] = []
    scheduled: list[Any] = []

    async def _ytd(*_a: Any, **kw: Any) -> float:
        modes.append(bool(kw.get("cached_only")))
        return 0.0

    def _capture_task(_hass: Any, coro: Any, _name: str) -> Any:
        scheduled.append(coro)
        return None

    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_costs"
            "._compute_current_year_cost",
            _ytd,
        ),
        patch.object(coord._store, "async_save", AsyncMock()),
        patch.object(entry, "async_create_background_task", _capture_task),
    ):
        await coord._update_body()
        # Two passes per tick, the year and the running month, and BOTH have to
        # stay off the network here: either one fetching a card per elapsed
        # month is the setup stall this guards.
        assert modes == [True, True], "setup must not wait on one PDF per elapsed month"
        assert [coro.__name__ for coro in scheduled] == ["_fill_month_cards"]
        scheduled[0].close()

        # Once per coordinator, not once per tick: with the cache warm the
        # walk is free, and skipping it would keep serving the proxy card.
        await coord._update_body()
        assert modes == [True, True, False, False]
        assert len(scheduled) == 1


async def test_fill_month_cards_warms_the_year_then_asks_for_a_refresh(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The deferred fill fetches every month of the year-to-date window and
    then asks for a refresh, so the months the first tick billed against the
    current card are re-billed against their own.

    A restart on a warm cache fetches nothing and must not ask for an extra
    full tick per entry."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]

    asked: list[date] = []
    published = True

    async def _fetch_for_month(
        _session: Any, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot | None:
        asked.append(year_month)
        if not published:
            return None
        return make_snapshot(publication_label=f"{year_month:%Y-%m}")

    extractor = make_stub_extractor(extractor_id="cociter")
    extractor = replace(extractor, fetch_for_month=_fetch_for_month)
    _monthly_snapshots(hass).clear()

    with patch(
        "custom_components.be_electricity_prices.coordinator_costs.get_extractor",
        return_value=extractor,
    ):
        await coord._fill_month_cards()
        assert asked == [date(2026, m, 1) for m in range(1, 9)]
        coord.async_request_refresh.assert_awaited_once()

        # Second pass, straight away: every row is cached, the running
        # month's inside its TTL, so the walk touches the network at all.
        coord.async_request_refresh.reset_mock()
        asked.clear()
        await coord._fill_month_cards()
        assert asked == []
        coord.async_request_refresh.assert_not_awaited()

        # The month rolls over: August, read while it ran, is asked for once
        # more, and keeps its card where the supplier no longer offers one.
        # September is new and its card is not out yet. Asking and getting
        # nothing back is not a card the walk did not have, so it costs no
        # extra tick either.
        freezer.move_to("2026-09-01 10:00:00+02:00")
        published = False
        await coord._fill_month_cards()
        assert asked == [date(2026, 8, 1), date(2026, 9, 1)]
        coord.async_request_refresh.assert_not_awaited()
        august = _monthly_snapshots(hass)[(*coord._supplier_tuple, "2026-08")]
        assert august is not None and august.publication_label == "2026-08"

        asked.clear()
        await coord._fill_month_cards()
        assert asked == []


async def test_fill_month_cards_counts_a_card_a_short_month_reads(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Every month of a window from the contract's start date is in hand, but
    June's card lacks the entry's network area, and the card of May it is
    billed on was not. Fetching it is a card the tick did not have, so the
    fill asks for the refresh that bills June."""
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    freezer.move_to("2026-09-15 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "contract_start_date": "2026-06-10",
            "ytd_from_contract_start": True,
        },
    )
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    asked: list[date] = []

    async def _fetch_for_month(
        _session: Any, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot | None:
        asked.append(year_month)
        return make_snapshot() if year_month == date(2026, 5, 1) else None

    extractor = replace(
        make_stub_extractor(extractor_id="cociter"), fetch_for_month=_fetch_for_month
    )
    short = make_snapshot(
        dsos={"resa": DsoOverlay(distribution_single=0.07, transport=0.0145)}
    )
    tuple_key = ("cociter", "cociter_dynamic", "wallonia")
    _monthly_snapshots(hass).clear()
    for month in ("2026-06", "2026-07", "2026-08", "2026-09"):
        _monthly_snapshots(hass)[(*tuple_key, month)] = short
        _monthly_fetched_at(hass)[(*tuple_key, month)] = dt_util.utcnow()

    with patch(
        "custom_components.be_electricity_prices.coordinator_costs.get_extractor",
        return_value=extractor,
    ):
        await coord._fill_month_cards()
    assert asked == [date(2026, 5, 1)]
    coord.async_request_refresh.assert_awaited_once()


async def test_the_first_tick_gives_up_on_a_hanging_source(
    hass: HomeAssistant,
) -> None:
    """Scoping the first tick's window to the running month bounded the WORK,
    not the WAIT. Each week-chunk carries a 30 s client timeout and a chunk
    that times out is followed by the next one, so a month is about 180 s
    against a source that hangs rather than refuses -- inside the same
    bootstrap budget issue #88 was cancelled by.

    The tick has to come back and let the background fill deal with it."""
    # Deliberately NOT frozen: freezegun stops time.monotonic, which is the
    # clock asyncio.timeout runs on, so a frozen test can never see the
    # deadline it is here to prove.
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))
    coord._month_cards_deferred = False
    coord._profiles_deferred = False

    scheduled: list[Any] = []
    stuck = asyncio.Event()

    async def _hangs(*_a: Any, **_kw: Any) -> None:
        await stuck.wait()

    def _capture_task(_hass: Any, coro: Any, _name: str) -> Any:
        scheduled.append(coro)
        return None

    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = _hangs  # type: ignore[method-assign,assignment]

    with (
        patch(f"{_COORD}_prices._FIRST_TICK_SPOT_BUDGET", 0.05),
        patch.object(coord._store, "async_save", AsyncMock()),
        patch.object(entry, "async_create_background_task", _capture_task),
    ):
        data = await coord._update_body()

    assert data is not None, "a hanging source must not take setup with it"
    assert [coro.__name__ for coro in scheduled] == ["_fill_year_spots"], (
        "and what it could not fetch is still handed to the background fill"
    )
    scheduled[0].close()


async def test_the_first_tick_defers_the_synergrid_profile(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The Synergrid load profile is 18 s of download and xlsb parse on a
    Raspberry Pi, and EVERY compensation entry wants one. Awaiting it inside
    config-entry setup is the same mistake the archived cards were, so the
    first tick schedules it and prices the plain mean meanwhile, which is what
    a failed fetch already degrades to.
    """
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "solar_regime": "compensation", "solar_kva": 5.0}
    )
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))
    coord._year_spots_deferred = False
    coord._month_cards_deferred = False

    scheduled: list[Any] = []

    def _capture_task(_hass: Any, coro: Any, _name: str) -> Any:
        scheduled.append(coro)
        return None

    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._fetch_spot_prices = AsyncMock(return_value={})  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_rlp_weights = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]

    with (
        patch.object(coord._store, "async_save", AsyncMock()),
        patch.object(entry, "async_create_background_task", _capture_task),
    ):
        await coord._update_body()
        coord._ensure_rlp_weights.assert_not_awaited()
        assert [coro.__name__ for coro in scheduled] == ["_fill_profiles"]
        scheduled[0].close()

        # Once per coordinator: the next tick asks for it inline, where a
        # 30-day-old profile is refreshed without anyone waiting on setup.
        await coord._update_body()
        coord._ensure_rlp_weights.assert_awaited_once()
        assert len(scheduled) == 1


async def test_fill_profiles_refreshes_only_when_a_profile_landed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A restart restores both profiles from the Store, so the deferred fill
    fetches nothing and must not spend a full tick per entry on saying so."""
    freezer.move_to("2026-08-31 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_rlp_weights = AsyncMock()  # type: ignore[method-assign]

    await coord._fill_profiles(spp=False, rlp=True, blend="distinct")
    coord._ensure_rlp_weights.assert_awaited_once_with("distinct")
    coord.async_request_refresh.assert_not_awaited()

    # And when one does land, the tick that priced without it is asked to run
    # again so the weighted mean replaces the plain one.
    async def _land(_blend: str) -> None:
        coord._rlp_fetched_at = dt_util.utcnow()

    coord._ensure_rlp_weights = _land  # type: ignore[method-assign,assignment]
    await coord._fill_profiles(spp=False, rlp=True, blend="distinct")
    coord.async_request_refresh.assert_awaited_once()


def _ranking(ran_at: datetime) -> Any:
    from custom_components.be_electricity_prices.compare_table import (
        DailyCompare,
        RankedRow,
    )

    return DailyCompare(
        rows=(
            RankedRow(label="Mine", annual=1400.0, ytd=900.0, is_own=True),
            RankedRow(
                label="Cheaper", annual=1150.0, ytd=740.0, feed_in_uncredited=True
            ),
            RankedRow(label="Unpriced", annual=None, status="card unreadable"),
        ),
        own=1400.0,
        priced=2,
        total=3,
        ran_at=ran_at,
    )


async def test_potential_saving_survives_a_restart(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The ranking is produced once a day by a sweep that takes minutes. Held
    only in memory it was gone at the next restart, and the sensor read
    unknown until the following night's run."""
    freezer.move_to("2026-09-01 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    ran_at = datetime(2026, 9, 1, 3, 17, tzinfo=UTC)
    coord.daily_compare = _ranking(ran_at)

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()

    fresh = BePricesCoordinator(hass, entry)
    assert fresh.daily_compare is None, "a cold coordinator starts empty"
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()

    restored = fresh.daily_compare
    assert restored is not None
    assert restored.saving == pytest.approx(250.0)
    assert restored.ran_at == ran_at
    assert restored.priced == 2 and restored.total == 3
    # Every field, including the ones the sensor never shows: the options page
    # re-serves these rows, and a row short of a field it reads is what
    # crashed that page once before.
    assert [r.ytd for r in restored.rows] == [900.0, 740.0, None]
    assert [r.status for r in restored.rows] == ["", "", "card unreadable"]
    assert [r.is_own for r in restored.rows] == [True, False, False]
    assert [r.feed_in_uncredited for r in restored.rows] == [False, True, False]


async def test_a_ranking_for_a_different_contract_is_not_restored(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A ranking is priced against the household's own contract. After a
    supplier swap it compares them to one they no longer hold, and the sensor
    reads as a live figure either way, so it must not come back."""
    freezer.move_to("2026-09-01 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    coord.daily_compare = _ranking(datetime(2026, 9, 1, 3, 17, tzinfo=UTC))
    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()

    saved["entry_supplier"] = "eneco"  # the swap the gate exists for
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()

    assert fresh.daily_compare is None


async def test_a_ranking_priced_under_other_settings_is_not_restored(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A settlement, meter, regime or DSO mode edit reloads the entry with the
    same supplier and contract, so the tuple gate let the old ranking back in:
    a saving and a table for a household that no longer exists, served until
    the next night's sweep. Restored under the settings it was priced on only.
    """
    from custom_components.be_electricity_prices.coordinator_persist import (
        settings_digest,
    )

    freezer.move_to("2026-09-01 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    coord.daily_compare = _ranking(datetime(2026, 9, 1, 3, 17, tzinfo=UTC))
    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    # What a sweep run under these settings writes.
    saved["daily_compare"]["inputs"] = settings_digest(entry)

    same = BePricesCoordinator(hass, entry)
    with patch.object(same._store, "async_load", AsyncMock(return_value=saved)):
        await same.async_load_persistent()
    assert same.daily_compare is not None

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "solar_regime": "injection"}
    )
    edited = BePricesCoordinator(hass, entry)
    with patch.object(edited._store, "async_load", AsyncMock(return_value=saved)):
        await edited.async_load_persistent()
    assert edited.daily_compare is None


async def test_a_half_written_ranking_is_dropped_whole(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A ranking is a comparison between its rows. Restoring the readable half
    would re-rank the household against a subset and name a cheapest that only
    won because its rivals were dropped."""
    freezer.move_to("2026-09-01 09:00:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    blob = {
        "entry_supplier": entry.data["supplier"],
        "entry_contract": entry.data["contract"],
        "entry_region": entry.data["region"],
        "daily_compare": {
            "ran_at": "2026-09-01T03:17:00+00:00",
            "own": 1400.0,
            "priced": 2,
            "total": 3,
            "rows": [
                {
                    "label": "Mine",
                    "annual": 1400.0,
                    "ytd": None,
                    "status": "",
                    "is_own": True,
                },
                {
                    "label": "Cheaper",
                    "annual": "not-a-number",
                    "ytd": None,
                    "status": "",
                    "is_own": False,
                },
            ],
        },
    }
    with patch.object(coord._store, "async_load", AsyncMock(return_value=blob)):
        await coord.async_load_persistent()

    assert coord.daily_compare is None


def _stale_blob(schema_version: int) -> dict[str, Any]:
    """A persisted snapshot stamped at an OLD schema, as a real cache holds it.

    Built through the production serialiser and then stripped of three
    ``InjectionRates`` fields that postdate v16 (``spp_indexed`` v21,
    ``month_indexed`` v27, ``slot_indexed`` v35), so it loads the way a genuine
    old blob does: the missing keys come back at their dataclass defaults.
    Hand-writing the body instead would pin a field list that is not the thing
    under test, and would go stale the next time a field is added.
    """
    blob = _snapshot_to_dict(
        make_snapshot(supplier="ecofix", contract="ecofix_flexy"),
        datetime(2026, 8, 2, 6, 0, tzinfo=UTC),
        "jul-etag",
        schema_version=schema_version,
    )
    blob["injection"] = {
        k: v
        for k, v in (blob["injection"] or {}).items()
        if k not in ("spp_indexed", "month_indexed", "slot_indexed")
    }
    return blob


async def _load_then_fetch_an_unreadable_card(
    hass: HomeAssistant, coord: BePricesCoordinator, blob: dict[str, Any]
) -> None:
    """Restore ``blob`` from the store, then run a fetch that finds page images."""

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError(
            "card has no text layer: 348 characters across 5 page(s)"
        )

    async def _fake_load() -> dict[str, Any]:
        return {
            "entry_supplier": coord.entry.data["supplier"],
            "entry_contract": coord.entry.data["contract"],
            "entry_region": coord.entry.data["region"],
            "snapshot": blob,
        }

    with patch.object(coord._store, "async_load", new=_fake_load):
        await coord.async_load_persistent()
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_textless_fetch),
    ):
        await coord._maybe_refresh_snapshot()


async def test_an_unreadable_card_replays_the_schema_rejected_snapshot(
    hass: HomeAssistant,
) -> None:
    """A supplier that went to page images has no next fetch to heal with.

    The schema gate is right in every other case: it is how a parser fix
    reaches a cached user. But it assumes a re-fetch exists, and for a card
    published as images there is none, so discarding the blob left every
    Ecofix entry with no prices at all from the first restart after 0.11.32.
    """
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    await _load_then_fetch_an_unreadable_card(hass, coord, _stale_blob(16))

    assert coord._snapshot is not None, "the rejected card must be replayed"
    assert coord._snapshot_fetched_at == datetime(2026, 8, 2, 6, 0, tzinfo=UTC), (
        "the replayed card keeps the age it was fetched at, so snapshot_age "
        "reads honestly and the 7-day stale card still fires"
    )
    assert coord._snapshot_probe_key == "jul-etag"
    assert coord._snapshot_schema_version == 16, (
        "the replayed card is written back under its own version, so a later "
        "parser fix can still invalidate it"
    )


async def test_a_card_that_fails_to_parse_replays_the_schema_rejected_snapshot(
    hass: HomeAssistant,
) -> None:
    """An upgrade across a schema bump drops the stored card and counts on the
    next fetch. In October 2026 TotalEnergies served the Dutch myComfort card
    at the French address, the fetch failed to parse it, and every entity of
    an upgraded entry went unavailable. The rejected card is served instead,
    and without its probe key, so the next refresh still asks the supplier
    even when the card has not changed since: that is how a parser fix
    reaches the entry."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_failed_fetches,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _unparsable_fetch(*args: Any, **kwargs: Any) -> None:
        raise ExtractorError("TotalEnergies: yearly fee + renewables row not found")

    async def _fake_load() -> dict[str, Any]:
        return {
            "entry_supplier": coord.entry.data["supplier"],
            "entry_contract": coord.entry.data["contract"],
            "entry_region": coord.entry.data["region"],
            "snapshot": _stale_blob(16),
        }

    with patch.object(coord._store, "async_load", new=_fake_load):
        await coord.async_load_persistent()
    assert coord._snapshot is None
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_unparsable_fetch),
    ):
        await coord._maybe_refresh_snapshot()

    assert coord._snapshot is not None, "the rejected card must be served"
    assert coord._snapshot_schema_version == 16
    assert coord._snapshot_probe_key is None

    fetched: list[bool] = []

    async def _readable_fetch(*args: Any, **kwargs: Any) -> Any:
        fetched.append(True)
        return make_snapshot(supplier="ecofix", contract="ecofix_flexy")

    async def _unchanged_probe(*args: Any, **kwargs: Any) -> str:
        return "jul-etag"

    _shared_failed_fetches(hass).clear()
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=replace(
            make_stub_extractor(fetch=_readable_fetch), probe=_unchanged_probe
        ),
    ):
        await coord._maybe_refresh_snapshot()

    assert fetched == [True]
    assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION
    assert coord._stale_snapshot is None


async def _fail_with_archive(
    hass: HomeAssistant, coord: BePricesCoordinator, archived: Any
) -> AsyncMock:
    """One refresh whose card fails to parse, with ``archived`` as the card
    archive's answer; returns the archive read for the caller to inspect."""
    from custom_components.be_electricity_prices import snapshot_months

    async def _unparsable_fetch(*args: Any, **kwargs: Any) -> None:
        raise ExtractorError("TotalEnergies: yearly fee + renewables row not found")

    read = AsyncMock(return_value=archived)
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=make_stub_extractor(fetch=_unparsable_fetch),
        ),
        patch.object(snapshot_months, "_archived_card_from_github", read),
    ):
        await coord._maybe_refresh_snapshot()
    return read


async def test_an_entry_with_no_card_is_priced_off_the_archives_newest(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry set up while its supplier's card cannot be read holds no card
    at all, and every entity was unavailable. The card archive's newest row,
    this month's first, stands in. The failure's Repairs card stays up (past
    the 5th, before which a card in hand holds it back), and the card is
    dated a day back with no probe key, so the next refresh still asks the
    supplier."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to("2026-11-10 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    card = make_snapshot(supplier="eneco", contract="power_fix")
    read = await _fail_with_archive(
        hass, coord, ArchivedCard(snapshot=card, read_by_ocr=False)
    )

    month = dt_util.now().date().replace(day=1)
    read.assert_awaited_once_with(ANY, "eneco", "power_fix", "wallonia", month)
    assert coord._snapshot is not None
    assert coord._snapshot_fetched_at == dt_util.utcnow() - timedelta(days=1)
    assert coord._snapshot_probe_key is None
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}")


@pytest.mark.parametrize(
    ("now", "month", "dated", "out_of_date"),
    [
        ("2026-12-23 18:00:00+01:00", date(2026, 12, 1), True, False),
        ("2027-01-03 18:00:00+01:00", date(2026, 12, 1), True, False),
        ("2026-12-23 18:00:00+01:00", date(2026, 11, 1), True, True),
        ("2026-12-23 18:00:00+01:00", date(2026, 11, 1), False, False),
        ("2027-01-03 18:00:00+01:00", date(2026, 11, 1), False, False),
        ("2027-01-20 18:00:00+01:00", date(2026, 11, 1), False, True),
    ],
    ids=[
        "this month's",
        "last month's on the 3rd",
        "last month's on the 23rd",
        "ecopower's of last month",
        "ecopower's of two months ago on the 3rd",
        "ecopower's of two months ago on the 20th",
    ],
)
async def test_the_archives_card_is_out_of_date_a_week_after_its_month(
    hass: HomeAssistant,
    freezer: Any,
    now: str,
    month: date,
    out_of_date: bool,
    dated: bool,
) -> None:
    """An entry moved to EnergyVision's 5-year contract on 23 December holds
    no card, its download timed out, and the archive's December card priced
    it, valid until the 31st. Dated to the 1st of its month it counted as
    three weeks old, so the Repairs card called it out of date (#226).

    Ecopower's names the month its index settled and is in use the month
    after, "2026-11" all December: dated to the end of November, the newest
    card there is was called out of date from 8 December on."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(now)
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    row = make_snapshot(
        valid_until=_month_end(month) if dated else None,
        publication_label="" if dated else f"{month:%Y-%m}",
    )
    with _timing_out(_archive_holding({month: row})) as fetch:
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_raw is row
        assert coord._snapshot_overdue() is out_of_date
        # The supplier is asked again on the next refresh past the back-off.
        freezer.tick(timedelta(hours=1))
        await coord._maybe_refresh_snapshot()
        assert fetch.await_count == 2
        assert coord._snapshot_overdue() is out_of_date
        # Unread for a week it is out of date, this month's card or not.
        freezer.tick(timedelta(days=7))
        assert coord._snapshot_overdue()


@contextmanager
def _timing_out(
    archive: AsyncMock, probe: AsyncMock | None = None
) -> Iterator[AsyncMock]:
    """A supplier whose every download times out, with ``archive`` as the card
    archive; yields the download."""
    from custom_components.be_electricity_prices import snapshot_months

    fetch = AsyncMock(
        side_effect=ExtractorError(
            "network error fetching https://card.test/x: TimeoutError"
        )
    )
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=replace(make_stub_extractor(fetch=fetch), probe=probe),
        ),
        patch.object(snapshot_months, "_archived_card_from_github", archive),
    ):
        yield fetch


def _month_end(month: date) -> date:
    return (month + timedelta(days=31)).replace(day=1) - timedelta(days=1)


@pytest.mark.parametrize("own", [False, True], ids=["archived", "own"])
@pytest.mark.parametrize(
    ("since", "filed"),
    [
        ("2026-12-01 00:30:00+01:00", "2026-12-02 02:30:00+01:00"),
        ("2026-12-30 18:00:00+01:00", "2027-01-02 02:30:00+01:00"),
    ],
    ids=["set up on the 1st", "set up before the turn"],
)
async def test_the_archives_new_month_is_taken_once_it_is_filed(
    hass: HomeAssistant, freezer: Any, since: str, filed: str, own: bool
) -> None:
    """The archive files a new month's cards on the 2nd. An entry on the last
    month's, its supplier failing, takes the new one on the next refresh, be
    the card it holds the archive's or one it read itself. It stayed on it
    until that card had gone unread for a week."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(since)
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    new_month = datetime.fromisoformat(filed).date().replace(day=1)
    last_month = (new_month - timedelta(days=1)).replace(day=1)
    held = make_snapshot(valid_until=_month_end(last_month))
    new = make_snapshot(valid_until=_month_end(new_month))
    rows = {last_month: held}
    if own:
        coord._set_snapshot(held)
        coord._snapshot_fetched_at = dt_util.utcnow()
    with _timing_out(_archive_holding(rows)):
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_raw is held
        freezer.move_to(filed)
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_raw is held
        rows[new_month] = new
        freezer.tick(timedelta(hours=1))
        await coord._maybe_refresh_snapshot()
    assert coord._snapshot_raw is new
    assert not coord._snapshot_overdue()


@pytest.mark.parametrize("probe", [None, "key"], ids=["no probe", "probe"])
async def test_a_supplier_still_on_last_months_card_does_not_put_it_back(
    hass: HomeAssistant, freezer: Any, probe: str | None
) -> None:
    """In December's first week the supplier still serves November's card, the
    archive has December's, and a refresh fails now and then. Each failure
    took December's and each answer put November's back, 45 changes of the
    energy rate in the days up to the 8th."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to("2026-12-03 09:00:00+01:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    november = make_snapshot(valid_until=date(2026, 11, 30))
    december = make_snapshot(valid_until=date(2026, 12, 31))
    coord._set_snapshot(november)
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=2)
    down = ExtractorError("network error fetching https://card.test/x: TimeoutError")
    archive = _archive_holding({date(2026, 12, 1): december})
    asked = AsyncMock(return_value=probe)
    with _timing_out(archive, asked if probe else None) as fetch:
        fetch.return_value = november
        for hour in range(24 * 12):
            fetch.side_effect = asked.side_effect = None if hour % 6 else down
            await coord._maybe_refresh_snapshot()
            assert coord._snapshot_raw is december
            assert not coord._snapshot_overdue()
            assert coord._last_error == ("" if hour % 6 else str(down))
            freezer.tick(timedelta(hours=1))
        # Its own December card, or a later one, takes over.
        fetch.side_effect = asked.side_effect = None
        fetch.return_value = own = make_snapshot(valid_until=date(2026, 12, 31))
        coord._force_refresh = True
        await coord._maybe_refresh_snapshot()
    assert coord._snapshot_raw is own


@pytest.mark.freeze_time("2026-12-26 09:00:00+01:00")
@pytest.mark.parametrize("dated", [1, 25])
async def test_the_archives_new_reading_replaces_one_of_an_older_parser(
    hass: HomeAssistant, freezer: Any, dated: int
) -> None:
    """A December card stored by one release and read by its parser, started
    by the next while the supplier fails: it priced the entry until January's
    came, although the archive had read the same card again. An archived card
    the older release had dated to the 1st was called out of date all along.

    Not within two days: Bolt put its Plenty card of November 2026 up again
    on the 3rd, with a yearly fee of 47,88 EUR for 11,88, and the archive had
    only the first until its next run."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    card = make_snapshot(
        supplier="eneco", contract="power_fix_one", valid_until=date(2026, 12, 31)
    )
    older = _SNAPSHOT_SCHEMA_VERSION - 1
    stored = {
        "entry_supplier": "eneco",
        "entry_contract": "power_fix_one",
        "entry_region": "wallonia",
        "snapshot": _snapshot_to_dict(
            card, datetime(2026, 12, dated, tzinfo=UTC), None, schema_version=older
        ),
    }
    with patch.object(coord._store, "async_load", AsyncMock(return_value=stored)):
        await coord.async_load_persistent()
    assert coord._snapshot is None

    row = ArchivedCard(snapshot=replace(card), read_by_ocr=False, schema_version=older)
    archive = AsyncMock(return_value=row)
    with _timing_out(archive):
        # The archive has not read it again yet: the stored card prices.
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_schema_version == older
        assert coord._snapshot_overdue() is (dated == 1)

        archive.return_value = replace(row, schema_version=_SNAPSHOT_SCHEMA_VERSION)
        await coord._maybe_refresh_snapshot()
        if dated == 25:
            assert coord._snapshot_schema_version == older
            freezer.tick(timedelta(days=1))
            await coord._maybe_refresh_snapshot()
    assert coord._snapshot_raw is row.snapshot
    assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION
    assert not coord._snapshot_overdue()


@pytest.mark.freeze_time("2026-12-15 12:00:00+01:00")
@pytest.mark.parametrize(
    ("held", "older", "days", "taken"),
    [
        ("2026-10", False, 9, True),
        ("2026-11", True, 3, True),
        ("2026-11", False, 9, False),
        ("2026-12", False, 9, False),
    ],
    ids=["a later card", "read again", "the same card", "an earlier card"],
)
async def test_an_archived_ecopower_card_is_dated_by_its_title(
    hass: HomeAssistant, held: str, older: bool, days: int, taken: bool
) -> None:
    """Ecopower's card states no date and its title is the month its index
    settled, "2026-11" all December. Read as undated, the archive's was never
    taken over one held: an entry whose page did not parse stayed on October's
    17,59 c/kWh with November's 20,39 in the archive."""
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(make_snapshot(publication_label=held))
    coord._snapshot_schema_version = _SNAPSHOT_SCHEMA_VERSION - older
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=days)
    november = make_snapshot(publication_label="2026-11")
    with _timing_out(_archive_holding({date(2026, 11, 1): november})):
        await coord._maybe_refresh_snapshot()
    assert (coord._snapshot_raw is november) is taken


@pytest.mark.freeze_time("2026-12-15 12:00:00+01:00")
async def test_an_older_ecopower_card_does_not_replace_the_archives(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The page could not be read for days, then lists the card before the
    archive's for a while: taken, it moved the price back until the page
    listed the new one."""
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    october, november, own = (
        make_snapshot(publication_label=f"2026-{month}") for month in (10, 11, 11)
    )
    coord._set_snapshot(october)
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=9)
    with _timing_out(_archive_holding({date(2026, 11, 1): november})) as fetch:
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_raw is november
        fetch.side_effect = None
        fetch.return_value = october
        for _ in range(48):
            freezer.tick(timedelta(hours=1))
            await coord._maybe_refresh_snapshot()
            assert coord._snapshot_raw is november
        fetch.return_value = own
        freezer.tick(timedelta(days=1))
        await coord._maybe_refresh_snapshot()
    assert coord._snapshot_raw is own


@pytest.mark.freeze_time("2026-12-15 12:00:00+01:00")
@pytest.mark.parametrize(
    ("contract", "ends"),
    [("power_fix_one", date(2026, 12, 31)), ("power_fix", date(2026, 10, 31))],
    ids=["current", "withdrawn"],
)
async def test_a_failed_fetch_leaves_the_archive_alone(
    hass: HomeAssistant, contract: str, ends: date
) -> None:
    """The archive has nothing better than the month's own card read these two
    days, nor than the last one of a product its supplier withdrew, whenever
    that was read."""
    entry = make_entry(contract=contract)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    held = make_snapshot(valid_until=ends)
    coord._set_snapshot(held)
    days = 2 if ends.month == 12 else 20
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=days)
    archive = _archive_holding({date(2026, 12, 1): make_snapshot()})
    with _timing_out(archive) as fetch:
        await coord._maybe_refresh_snapshot()
    fetch.assert_awaited_once()
    archive.assert_not_awaited()
    assert coord._snapshot_raw is held


def _archive_holding(rows: dict[date, SupplierSnapshot], seen: str = "") -> AsyncMock:
    """The card archive's read, answering a row for the months in ``rows``,
    last changed on the day ``seen``."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    async def by_month(
        _session: Any, _supplier: str, _contract: str, _region: str, month: date
    ) -> ArchivedCard | None:
        card = rows.get(month)
        if card is None:
            return None
        return ArchivedCard(snapshot=card, read_by_ocr=False, seen_on=seen)

    return AsyncMock(side_effect=by_month)


def _plenty(fee: float) -> SupplierSnapshot:
    """Bolt's Plenty card of November 2026 with a yearly fee of ``fee``."""
    return make_snapshot(
        valid_until=date(2026, 11, 30),
        energy=FixedRates(single=0.1579, yearly_fixed_fee=fee),
    )


@pytest.mark.parametrize("answers", [False, True], ids=["down", "on October's"])
async def test_a_card_the_archive_puts_right_is_taken_again(
    hass: HomeAssistant,
    freezer: Any,
    hass_storage: dict[str, Any],
    answers: bool,
) -> None:
    """Bolt put its Plenty card of November 2026 up on the 2nd with a yearly
    fee of 11,88 EUR and again on the 3rd with 47,88. An entry whose supplier
    could not be read took the archive's first copy and billed 11,88 until the
    supplier answered, the month through if it did not. It takes the second
    whenever it next reaches the archive, over a restart too."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to("2026-11-02 15:40:00+01:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    october = make_snapshot(valid_until=date(2026, 10, 31))
    coord._set_snapshot(october)
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=1)
    first, right = _plenty(11.88), _plenty(47.88)
    archive = _archive_holding({date(2026, 11, 1): first}, "2026-11-02")
    with _timing_out(archive) as fetch:
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_raw is first
        if answers:
            fetch.side_effect, fetch.return_value = None, october
        archive.side_effect = OSError
        freezer.move_to("2026-11-06 15:00:00+01:00")
        await coord._maybe_refresh_snapshot()
        await coord._save_persistent()
        coord._unloaded = True
        coord = BePricesCoordinator(hass, entry)
        await coord.async_load_persistent()
        assert coord._snapshot_raw == first
        filed = _archive_holding({date(2026, 11, 1): right}, "2026-11-03")
        archive.side_effect = filed.side_effect
        freezer.tick(timedelta(hours=1))
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_raw is right
        # The same row again changes nothing, its age included.
        dated = coord._snapshot_fetched_at
        archive.side_effect = _archive_holding(
            {date(2026, 11, 1): _plenty(47.88)}, "2026-11-03"
        ).side_effect
        freezer.move_to("2026-11-08 16:00:00+01:00")
        await coord._maybe_refresh_snapshot()
    assert coord._snapshot_raw is right
    assert answers or coord._snapshot_fetched_at == dated


@pytest.mark.parametrize(
    ("read", "seen", "taken"),
    [
        ("2026-11-04", "2026-11-02", False),
        ("2026-11-03", "2026-11-03", False),
        ("2026-11-02", "2026-11-03", True),
    ],
    ids=["an earlier edition", "one of the same day", "a later edition"],
)
async def test_the_archives_edition_of_a_card_in_force_goes_by_its_day(
    hass: HomeAssistant, freezer: Any, read: str, seen: str, taken: bool
) -> None:
    """The card the entry read itself, its supplier failing since. Two days
    on, the archive's gives way to it or takes its place by the day each was
    read: an archive that could not reach the supplier either still holds the
    first edition. The entry's own stays over one of the same day."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(f"{read} 09:00:00+01:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    held, archived = _plenty(47.88), _plenty(11.88)
    coord._set_snapshot(held)
    coord._snapshot_fetched_at = dt_util.utcnow()
    archive = _archive_holding({date(2026, 11, 1): archived}, seen)
    with _timing_out(archive):
        freezer.tick(timedelta(hours=47))
        await coord._maybe_refresh_snapshot()
        archive.assert_not_awaited()
        freezer.tick(timedelta(hours=2))
        await coord._maybe_refresh_snapshot()
        archive.assert_awaited_once()
    assert coord._snapshot_raw is (archived if taken else held)


@pytest.mark.parametrize("probe", [None, "key"], ids=["no probe", "probe"])
async def test_the_archives_earlier_edition_leaves_the_entrys_own(
    hass: HomeAssistant, freezer: Any, probe: str | None
) -> None:
    """The entry read Bolt's corrected Plenty card on the morning of the 3rd,
    and an hour later the site answers October's again. The card held is
    dated back at each such answer, and by that date the archive's first
    edition was the later one: 11,88 EUR a year for 47,88."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to("2026-11-03 09:00:00+01:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    right, first = _plenty(47.88), _plenty(11.88)
    archive = _archive_holding({date(2026, 11, 1): first}, "2026-11-02")
    asked = AsyncMock(return_value=probe)
    with _timing_out(archive, asked if probe else None) as fetch:
        fetch.side_effect, fetch.return_value = None, right
        await coord._maybe_refresh_snapshot()
        fetch.return_value = make_snapshot(valid_until=date(2026, 10, 31))
        asked.return_value = "october's key"
        for hour in range(24 * 4):
            freezer.tick(timedelta(hours=1))
            coord._force_refresh = hour == 0
            await coord._maybe_refresh_snapshot()
            assert coord._snapshot_raw is right
            assert not coord._snapshot_overdue()
        archive.assert_awaited()
        # What the archive files on a later day does take its place.
        later = _archive_holding({date(2026, 11, 1): first}, "2026-11-06")
        archive.side_effect = later.side_effect
        freezer.tick(timedelta(hours=1))
        await coord._maybe_refresh_snapshot()
    assert coord._snapshot_raw is first


async def test_page_images_do_not_keep_an_older_reading(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An update read Ecofix's December card another way while January's came
    as page images the archive had not read yet. The entry asked for January's
    row alone and kept the older reading until the 8th. It asks for each row
    once."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to("2027-01-03 12:00:00+01:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    december = make_snapshot(valid_until=date(2026, 12, 31))
    coord._set_snapshot(december)
    coord._snapshot_schema_version = _SNAPSHOT_SCHEMA_VERSION - 1
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=3)
    row = ArchivedCard(snapshot=replace(december), read_by_ocr=True)
    asked: list[date] = []

    async def by_month(*args: Any) -> ArchivedCard | None:
        asked.append(args[-1])
        return row if args[-1] == date(2026, 12, 1) else None

    await _refresh_with_unreadable_card(hass, entry, by_month, coord)
    assert asked == [date(2027, 1, 1), date(2026, 12, 1)]
    assert coord._snapshot_raw is row.snapshot
    assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION


async def test_page_images_leave_a_new_entry_on_last_months_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An Ecofix entry set up on the 2nd of January, whose card the archive had
    not read yet, had no prices until it had, where one set up in December
    stayed on that month's. It is on December's too, and then on January's.
    Set up while the archive did not answer, it went on being told that it had
    no prices with December's in hand."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to("2027-01-02 12:00:00+01:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    december, january = (
        ArchivedCard(make_snapshot(valid_until=ends), read_by_ocr=True)
        for ends in (date(2026, 12, 31), date(2027, 1, 31))
    )
    filed = {date(2026, 12, 1): december}

    async def by_month(*args: Any) -> ArchivedCard | None:
        return filed.get(args[-1])

    def told_of_no_prices() -> bool:
        issue_id = f"extractor_unreadable_no_prices_{entry.entry_id}"
        return ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    away = AsyncMock(side_effect=TimeoutError)
    await _refresh_with_unreadable_card(hass, entry, away, coord)
    assert coord._snapshot_raw is None
    assert told_of_no_prices()
    _shared_failed_fetches(hass).clear()
    await _refresh_with_unreadable_card(hass, entry, by_month, coord)
    assert coord._snapshot_raw is december.snapshot
    assert coord.card_read_by_ocr
    assert not told_of_no_prices()
    filed[date(2027, 1, 1)] = january
    _shared_failed_fetches(hass).clear()
    await _refresh_with_unreadable_card(hass, entry, by_month, coord)
    assert coord._snapshot_raw is january.snapshot


async def _refresh_serving(
    coord: BePricesCoordinator, served: SupplierSnapshot, archive: AsyncMock
) -> None:
    """One refresh against a supplier that answers ``served``, its probe
    unchanged, with ``archive`` as the card archive."""
    from custom_components.be_electricity_prices import snapshot_months

    async def _fetch(*args: Any, **kwargs: Any) -> SupplierSnapshot:
        return served

    async def _probe(*args: Any, **kwargs: Any) -> str:
        return "same-etag"

    _shared_failed_fetches(coord.hass).clear()
    _shared_snapshots(coord.hass).clear()
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=replace(make_stub_extractor(fetch=_fetch), probe=_probe),
        ),
        patch.object(snapshot_months, "_archived_card_from_github", archive),
    ):
        await coord._maybe_refresh_snapshot()


@pytest.mark.freeze_time("2026-10-20 12:00:00+02:00")
async def test_a_card_past_its_validity_by_a_week_is_stale(
    hass: HomeAssistant,
) -> None:
    """A probe match restarts the card's age, so a supplier that kept
    serving September's card never had it go stale. It is stale a week past
    its validity, however recently it was fetched."""
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot_fetched_at = dt_util.utcnow()
    coord._set_snapshot(make_snapshot(valid_until=date(2026, 9, 30)))
    assert coord._snapshot_overdue()
    coord._set_snapshot(make_snapshot(valid_until=date(2026, 10, 14)))
    assert not coord._snapshot_overdue()
    # A card dated only by its title, as Bolt's and TotalEnergies' are.
    coord._set_snapshot(make_snapshot(publication_label="september 2026"))
    assert coord._snapshot_overdue()


async def test_a_card_a_week_past_its_validity_goes_stale_no_sooner(
    hass: HomeAssistant, freezer: Any
) -> None:
    """September's card still the one served in October, read afresh every
    tick: stale once its validity ended more than a week ago, on the 8th,
    local time, and not on the 7th."""
    freezer.move_to("2026-10-07 23:30:00+02:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(make_snapshot(valid_until=date(2026, 9, 30)))
    for moment, stale in (
        ("2026-10-07 23:30:00+02:00", False),
        ("2026-10-08 00:30:00+02:00", True),
    ):
        freezer.move_to(moment)
        coord._snapshot_fetched_at = dt_util.utcnow()
        assert coord._snapshot_overdue() is stale, moment


async def test_a_card_unread_for_a_week_goes_stale_no_sooner(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The card read on 2 September and every fetch failing since: not stale
    a week to the minute later, stale the minute after."""
    freezer.move_to("2026-09-02 10:00:00+02:00")
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(make_snapshot())
    coord._snapshot_fetched_at = dt_util.utcnow()
    for moment, stale in (
        ("2026-09-09 10:00:00+02:00", False),
        ("2026-09-09 10:01:00+02:00", True),
    ):
        freezer.move_to(moment)
        assert coord._snapshot_overdue() is stale, moment


@pytest.mark.freeze_time("2026-10-02 12:00:00+02:00")
async def test_a_supplier_still_serving_last_months_card_gives_way_to_the_archive(
    hass: HomeAssistant,
) -> None:
    """The supplier answers September's card in October while the card archive
    holds October's: the archive's card is priced on, dated a day back with no
    probe key, and a supplier card that is no older than the archive's is left
    alone. An entry an update had left with no card took September's until the
    8th."""
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    september = make_snapshot(
        supplier="eneco", contract="power_fix_one", valid_until=date(2026, 9, 30)
    )
    october = make_snapshot(
        supplier="eneco", contract="power_fix_one", valid_until=date(2026, 10, 31)
    )
    archive = _archive_holding({date(2026, 10, 1): october})

    await _refresh_serving(coord, september, archive)

    assert coord._snapshot_raw is not None
    assert coord._snapshot_raw.valid_until == date(2026, 10, 31)
    assert coord._snapshot_fetched_at == dt_util.utcnow() - timedelta(days=1)
    assert coord._snapshot_probe_key is None

    # The supplier is current again: its card is taken and the archive is
    # not asked.
    archive.reset_mock()
    current = make_snapshot(
        supplier="eneco", contract="power_fix_one", valid_until=date(2026, 10, 31)
    )
    await _refresh_serving(coord, current, archive)
    archive.assert_not_awaited()
    assert coord._snapshot_probe_key == "same-etag"


@pytest.mark.freeze_time("2026-10-20 12:00:00+02:00")
async def test_the_archive_is_walked_back_and_only_a_later_card_taken(
    hass: HomeAssistant,
) -> None:
    """The archive is asked this month first, then back a month at a time to
    the first row it holds, and that row stands in only if it is a later card
    than the one held."""
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    july = make_snapshot(valid_until=date(2026, 7, 31))
    august = make_snapshot(valid_until=date(2026, 8, 31))
    archive = _archive_holding({date(2026, 8, 1): august})

    await _refresh_serving(coord, july, archive)
    asked = [call.args[-1] for call in archive.await_args_list]
    assert asked == [date(2026, 10, 1), date(2026, 9, 1), date(2026, 8, 1)]
    assert coord._snapshot_raw is not None
    assert coord._snapshot_raw.valid_until == date(2026, 8, 31)

    # Held card no older than the archive's newest: kept.
    september = make_snapshot(valid_until=date(2026, 9, 30))
    await _refresh_serving(coord, september, archive)
    assert coord._snapshot_raw.valid_until == date(2026, 9, 30)


@pytest.mark.freeze_time("2026-10-20 12:00:00+02:00")
async def test_an_archive_row_short_of_the_entrys_area_does_not_stand_in(
    hass: HomeAssistant,
) -> None:
    """A closed month's row may lack an area, its card still being what
    the month is billed on. Standing in for the entry's card it left an
    entry on that area with no network figures, so the walk goes on to the
    newest row printing the area."""
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    july = make_snapshot(valid_until=date(2026, 7, 31))
    august = make_snapshot(valid_until=date(2026, 8, 31))
    september = make_snapshot(
        valid_until=date(2026, 9, 30),
        dsos={"resa": DsoOverlay(distribution_single=0.10, transport=0.0145)},
    )
    archive = _archive_holding({date(2026, 9, 1): september, date(2026, 8, 1): august})

    await _refresh_serving(coord, july, archive)
    asked = [call.args[-1] for call in archive.await_args_list]
    assert asked == [date(2026, 10, 1), date(2026, 9, 1), date(2026, 8, 1)]
    assert coord._snapshot_raw is not None
    assert coord._snapshot_raw.valid_until == date(2026, 8, 31)


async def test_the_archive_card_waits_for_the_archive_box_and_the_entrys_own(
    hass: HomeAssistant,
) -> None:
    """The card-archive box keeps the integration off GitHub, and a card the
    entry stored itself, set aside by an upgrade, is kept over the archive's
    unless the archive's is a later card."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    archived = ArchivedCard(
        snapshot=make_snapshot(supplier="ecofix", contract="ecofix_flexy"),
        read_by_ocr=False,
    )
    entry = make_entry(card_archive=False)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    read = await _fail_with_archive(hass, coord, archived)
    read.assert_not_awaited()
    assert coord._snapshot is None

    # Another region, since the first failure holds its own tuple off.
    entry = make_entry(region="flanders", dso="fluvius_antwerpen")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def _fake_load() -> dict[str, Any]:
        return {
            "entry_supplier": coord.entry.data["supplier"],
            "entry_contract": coord.entry.data["contract"],
            "entry_region": coord.entry.data["region"],
            "snapshot": _stale_blob(16),
        }

    with patch.object(coord._store, "async_load", new=_fake_load):
        await coord.async_load_persistent()
    await _fail_with_archive(hass, coord, archived)
    # The archive's card names no date, so it is no later card.
    assert coord._snapshot_schema_version == 16


async def test_an_entry_starting_in_a_siblings_back_off_gets_the_archive_card(
    hass: HomeAssistant,
) -> None:
    """A sibling's failure holds the tuple off for a while, and an entry that
    starts inside that window does not fetch at all. With no card of its own
    it falls back as the failure itself would have."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    archived = ArchivedCard(
        snapshot=make_snapshot(supplier="eneco", contract="power_fix"),
        read_by_ocr=False,
    )
    first = _entry()
    first.add_to_hass(hass)
    await _fail_with_archive(hass, BePricesCoordinator(hass, first), archived)

    second = _entry()
    second.add_to_hass(hass)
    coord = BePricesCoordinator(hass, second)
    read = await _fail_with_archive(hass, coord, archived)
    read.assert_awaited_once()
    assert coord._snapshot is not None
    assert "yearly fee" in coord._last_error


async def test_a_blob_below_the_replay_floor_is_still_refused(
    hass: HomeAssistant,
) -> None:
    """v16 is the floor, and the number is load-bearing rather than decorative.

    Before v16 the stored blob held the card as PRICED, so replaying one
    through _resolve_snapshot would gross a professional entry's rates by its
    VAT rate a second time. A pre-v16 blob is not stale, it is wrong.
    """
    from custom_components.be_electricity_prices.snapshot_codec import (
        _DEGRADED_MIN_SCHEMA_VERSION,
    )

    assert _DEGRADED_MIN_SCHEMA_VERSION == 16

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    await _load_then_fetch_an_unreadable_card(hass, coord, _stale_blob(15))

    assert coord._snapshot is None


async def test_a_replayed_entry_restamps_the_blob_once_the_card_is_readable(
    hass: HomeAssistant,
) -> None:
    """Recovery must not leave the entry writing v16 for ever.

    Without resetting the stamp in _set_snapshot, an entry that replayed once
    would keep persisting the old version even after its supplier went back to
    publishing text, and its own cache would be rejected on every boot.
    """
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    await _load_then_fetch_an_unreadable_card(hass, coord, _stale_blob(16))
    assert coord._snapshot_schema_version == 16

    async def _readable_fetch(*args: Any, **kwargs: Any) -> Any:
        return make_snapshot(supplier="ecofix", contract="ecofix_flexy")

    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_readable_fetch),
    ):
        coord._force_refresh = True
        await coord._maybe_refresh_snapshot()

    assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION
    assert coord._stale_snapshot is None


async def test_an_unreadable_card_sets_a_new_entry_up_with_no_prices(
    hass: HomeAssistant,
) -> None:
    """Asking again does not turn page images into text.

    ConfigEntryNotReady parks the entry in SETUP_RETRY with no entities at all
    and nothing ever gets it out, so a brand-new Ecofix entry was unusable and
    silent. Set up anyway: the entities exist, read unavailable, and the
    Repairs card explains the workaround.
    """

    async def _textless_fetch(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError(
            "card has no text layer: 348 characters across 5 page(s)"
        )

    entry = _entry()
    entry.add_to_hass(hass)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_textless_fetch),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    states = [
        hass.states.get(eid)
        for domain in ("sensor", "binary_sensor")
        for eid in hass.states.async_entity_ids(domain)
    ]
    assert states, "the entry must still create its entities"
    assert all(s is not None and s.state in ("unavailable", "unknown") for s in states)

    registry = ir.async_get(hass)
    assert (
        registry.async_get_issue(
            DOMAIN, f"extractor_unreadable_no_prices_{entry.entry_id}"
        )
        is not None
    )


async def test_a_transient_cold_start_failure_still_retries_setup(
    hass: HomeAssistant,
) -> None:
    """The guard above must not swallow every cold-start failure.

    A timeout on the first fetch is exactly what ConfigEntryNotReady is for,
    and HA's retry is what recovers it.
    """

    async def _timeout_fetch(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError

    entry = _entry()
    entry.add_to_hass(hass)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_timeout_fetch),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is False
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    # And no coordinator is left on the entry that did not come up: the
    # attribute is assigned before the first refresh, so the failure path has
    # to take it back, the way Home Assistant drops it on unload.
    assert not hasattr(entry, "runtime_data")


async def test_the_coordinator_is_on_the_entry_during_its_first_refresh(
    hass: HomeAssistant,
) -> None:
    """The tick resolves the archived month rows, the cohort card and the
    Flemish network ceiling against the yearly volume, and those read the
    measurement through entry.runtime_data. Assigned after the first refresh,
    as the usual pattern has it, the first tick of every restart could not
    see it and priced them on the typed figure or the household default, so
    a banded card billed the past months on the wrong tier for an hour and
    the year-to-date stepped down at the second tick."""
    seen: list[Any] = []

    async def _fetch(*args: Any, **kwargs: Any) -> Any:
        seen.append(getattr(entry, "runtime_data", None))
        return make_snapshot()

    async def _no_backfill(*args: Any, **kwargs: Any) -> None:
        return None

    entry = _entry()
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=make_stub_extractor(fetch=_fetch),
        ),
        # The one-shot backfill setup schedules would reach for a recorder
        # this harness does not run.
        patch(
            "custom_components.be_electricity_prices.backfill_if_missing", _no_backfill
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert seen and isinstance(seen[0], BePricesCoordinator)
    assert seen[0] is entry.runtime_data


async def test_a_month_indexed_credit_bakes_on_a_dynamic_contract_too(
    hass: HomeAssistant,
) -> None:
    """The month bake was gated on the ENERGY leg needing a mean.

    That is the wrong question for the feed-in leg. A dynamic contract fetches
    its own spots through the energy path, which is exactly what excluded it
    from ``_injection_needs_month_spot``, and the gate borrowed that predicate:
    a credit indexed on the delivery month was then left unbaked and the
    sensor showed the figure the card prints for the PREVIOUS month, while the
    year-to-date walk credited the month's own. The question the bake asks is
    whether the CREDIT settles on a month, and nothing else.
    """
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
    )

    entry = make_entry(solar_regime="injection", api_key="k")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02),
        injection=InjectionRates(
            current=0.0638, factor=0.84, base=-0.028, month_indexed=True
        ),
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    now = dt_util.now()
    spots = {
        dt_util.start_of_local_day(now).astimezone(UTC) + timedelta(hours=h): 0.09
        for h in range(24)
    }
    coord._historical_spots = dict(spots)
    coord._fetch_spot_prices = AsyncMock(return_value=dict(spots))  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]

    data = await coord._async_update_data()

    # The month's own mean, not the 6,38 c/kWh the card printed.
    assert data.injection_price_eur_per_kwh == pytest.approx(0.84 * 0.09 - 0.028)


def test_a_solar_weighted_formula_is_never_priced_at_one_slot() -> None:
    """``_injection_is_spot_formula`` excluded the plain month flag and not
    its solar-weighted sibling.

    On a static energy leg the exclusion never mattered, because such a card
    reaches the bake and comes back with no coefficients at all. On a DYNAMIC
    one the branch fires on the energy kind alone, so the plain flag was the
    only thing standing between an SPP month formula and the current
    quarter's spot -- and the two indices part company by roughly a factor of
    two in a sunny month, which is why the flag exists.
    """
    from custom_components.be_electricity_prices.injection import (
        _injection_is_spot_formula,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
    )

    energy = DynamicRates(factor=1.0, base=0.02)
    for flag in ("month_indexed", "spp_indexed"):
        leg = InjectionRates(current=0.05, factor=0.9, base=-0.01)
        leg = replace(leg, **{flag: True})  # type: ignore[arg-type]
        assert _injection_is_spot_formula(leg, energy) is False, flag
    # A leg carrying neither still prices per slot on a dynamic card.
    plain = InjectionRates(current=0.05, factor=0.9, base=-0.01)
    assert _injection_is_spot_formula(plain, energy) is True


def test_only_a_feed_in_on_the_day_ahead_formula_follows_the_spot() -> None:
    """Issue #146: a feed-in keeps its tomorrow past the card's last day only
    when every slot is credited on the day-ahead formula. A rate printed per
    time-of-use slot, register or Impact band is credited before the formula,
    a month index is not the hour's spot, and a leg the tick baked on the
    month's mean has no coefficients left."""
    from custom_components.be_electricity_prices.injection import (
        _injection_follows_spot,
    )

    dynamic = DynamicRates(factor=1.02, base=0.0049)
    fixed = FixedRates(single=0.18)
    formula = InjectionRates(current=0.0795, factor=1.01, base=-0.0098)
    assert _injection_follows_spot(formula, dynamic) is True
    # A static card credits its printed figure unless it bills per slot.
    assert _injection_follows_spot(formula, fixed) is False
    assert _injection_follows_spot(replace(formula, slot_indexed=True), fixed) is True
    assert _injection_follows_spot(replace(formula, current=None), fixed) is True
    for printed in (
        {"peak": 0.06, "offpeak": 0.04},
        {"impact_pic": 0.06, "impact_medium": 0.05, "impact_eco": 0.04},
        {"month_indexed": True},
        {"spp_indexed": True},
        {"factor": None, "base": None},
    ):
        leg = replace(formula, **printed)  # type: ignore[arg-type]
        assert _injection_follows_spot(leg, dynamic) is False, printed
    assert _injection_follows_spot(None, dynamic) is False


async def test_a_card_held_into_a_new_month_is_resolved_for_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The resolver dates the VREG ceiling by the month it runs in. A
    December card still held in January stands on the 2026 sheet until the
    2027 one is read, and takes the 2027 figure once it is: the card is
    resolved again for the new year, though none of the other stamped inputs
    moved. The excise law steps on the same day, which re-resolved the card by
    chance when the law had been read; without it nothing did."""
    from custom_components.be_electricity_prices import excise_law, fluvius
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    excise_law._HELD.clear()
    freezer.move_to("2026-12-31 23:00:00+01:00")
    entry = make_entry(region="flanders", dso="fluvius_antwerpen")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    overlay = DsoOverlay(distribution_single=0.10, transport=0.0145)
    coord._set_snapshot(make_snapshot(dsos={"fluvius_antwerpen": overlay}))
    assert coord._snapshot is not None
    december = coord._snapshot.dsos["fluvius_antwerpen"].network_ceiling_eur_per_kwh
    assert december is not None

    freezer.move_to("2027-01-02 09:00:00+01:00")
    coord._reresolve_snapshot()
    dso = coord._snapshot.dsos["fluvius_antwerpen"]
    assert dso.network_ceiling_eur_per_kwh == pytest.approx(december)

    fluvius._cache[2027] = fluvius.SheetTerms(0.4, 2.5)
    coord._reresolve_snapshot()
    dso = coord._snapshot.dsos["fluvius_antwerpen"]
    assert dso.network_ceiling_eur_per_kwh == pytest.approx(december * 0.4 / 0.3276168)


async def test_the_first_tick_splits_a_tiered_card_on_the_measured_volume(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Home Assistant assigns ``entry.runtime_data`` only after the first
    refresh has returned, and ``entry_annual_kwh`` reads the measured volume
    through it. The first tick therefore resolved a volume-tiered card against
    the 3.500 kWh household default, stamped the MEASURED figure as the one it
    had used, and ``_reresolve_snapshot`` then saw nothing to redo: a 6.000 kWh
    household on EnergyVision's 1.800 kWh vast was billed the default blend
    (88 EUR/year under its own card) until the trailing-year measurement next
    moved, which a flat meter never does. The three calls below are the ones
    ``_update_body`` opens with, in its order, on an entry with no
    ``runtime_data`` at all."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices import compare_quote
    from custom_components.be_electricity_prices.compare_quote import _AnnualVolume
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    freezer.move_to("2026-09-11 09:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "energyvision",
            "contract": "energyvision_tiered_1800",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "api_key": "test-token",
            "consumption_kwh": "sensor.cons",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    assert not hasattr(entry, "runtime_data"), "the first refresh runs before it exists"
    raw = make_snapshot(
        supplier="energyvision",
        contract="energyvision_tiered_1800",
        energy=SpotMonthlyRates(
            factor=1.12, base=0.02, tier_kwh=1800.0, tier_rate=0.106
        ),
    )
    measured = [6000.0]

    async def _vol(_h: Any, _e: Any, _s: Any, _end: Any) -> _AnnualVolume:
        return _AnnualVolume(measured[0], 365, "measured (365 days)", measured=True)

    def _want(kwh: float) -> Any:
        proxy = SimpleNamespace(
            data=dict(entry.data),
            runtime_data=SimpleNamespace(_annual_kwh=kwh, _annual_kwh_full_year=True),
        )
        return snapshot_resolve._resolve_snapshot(proxy, raw).energy  # type: ignore[arg-type]

    async def _tick(fresh: bool) -> None:
        with patch.object(compare_quote, "_annual_volume", _vol):
            await coord._ensure_annual_volume()
            if fresh:
                coord._set_snapshot(raw)  # what _maybe_refresh_snapshot does on a fetch
            coord._reresolve_snapshot()

    await _tick(fresh=True)
    assert coord._snapshot is not None
    assert coord._snapshot.energy == _want(6000.0)
    assert coord._snapshot.energy != _want(3500.0)
    assert coord._snapshot_annual_kwh == 6000.0

    # HA assigns runtime_data now; the next ticks of the day find nothing to redo.
    entry.runtime_data = coord
    await _tick(fresh=False)
    assert coord._snapshot.energy == _want(6000.0)

    # A card restored from the store is resolved before any measurement exists
    # and has to be picked up by the first tick too, again with no runtime_data.
    del entry.runtime_data
    coord3 = BePricesCoordinator(hass, entry)
    coord3._set_snapshot(raw)  # async_load_persistent, before the first tick
    assert coord3._snapshot is not None and coord3._snapshot.energy == _want(3500.0)
    with patch.object(compare_quote, "_annual_volume", _vol):
        await coord3._ensure_annual_volume()
        coord3._reresolve_snapshot()
    assert coord3._snapshot.energy == _want(6000.0)

    # And a moved measurement re-splits the card the next day.
    freezer.move_to("2026-09-12 09:00:00+02:00")
    measured[0] = 7000.0
    with patch.object(compare_quote, "_annual_volume", _vol):
        await coord3._ensure_annual_volume()
        coord3._reresolve_snapshot()
    assert coord3._snapshot.energy == _want(7000.0)


async def test_a_month_billed_per_quarter_hour_is_fetched_on_that_grid(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry on a monthly product whose archived January card bills per
    quarter-hour (Trevion LifePowr before June 2026) fetches January on the
    15-minute product and the rest of the window on the hourly one; a January
    day cached off the hourly product before the card was known is fetched
    again on the right one, and a day already on it costs nothing."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )

    freezer.move_to("2026-03-10 12:00:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "trevion",
            "contract": "lifepowr",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=SpotMonthlyRates(factor=0.11, base=0.001))
    _monthly_snapshots(hass)[("trevion", "lifepowr", "flanders", "2026-01")] = (
        make_snapshot(energy=DynamicRates(factor=0.1, base=0.0, quarter_hourly=True))
    )
    calls: list[tuple[datetime, datetime, bool]] = []

    async def _fake_fetch(
        start: datetime, end: datetime, *, quarter_hourly: bool = False
    ) -> dict[datetime, float]:
        calls.append((start, end, quarter_hourly))
        hours = int((end - start).total_seconds() // 3600)
        return {start + timedelta(hours=h): 0.1 for h in range(hours)}

    def midnight(day: date) -> datetime:
        return dt_util.start_of_local_day(day).astimezone(UTC)

    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 26), date(2026, 2, 4))
    assert calls == [
        (midnight(date(2026, 1, 26)), midnight(date(2026, 2, 1)), True),
        (midnight(date(2026, 2, 1)), midnight(date(2026, 2, 5)), False),
    ]
    assert coord._quarter_grid_days == {
        date(2026, 1, 26) + timedelta(days=i) for i in range(6)
    }
    calls.clear()
    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 26), date(2026, 2, 4))
    assert calls == []
    coord._quarter_grid_days.clear()
    with _patch_spot_fetch(_fake_fetch):
        await coord._ensure_historical_spots(date(2026, 1, 26), date(2026, 1, 31))
    assert calls == [(midnight(date(2026, 1, 26)), midnight(date(2026, 2, 1)), True)]


async def test_the_grid_marker_round_trips_through_the_store(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The days fetched on the 15-minute product are persisted with the spot
    cache, so a restart does not fetch a widened month again."""
    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="cociter",
        contract="cociter_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True),
    )
    coord._historical_spots = {
        datetime(2026, 1, 1, 10, 0, tzinfo=UTC): 0.20,
        datetime(2026, 1, 2, 10, 0, tzinfo=UTC): 0.21,
    }
    coord._quarter_grid_days = {date(2026, 1, 1)}
    saved: dict[str, object] = {}

    async def _fake_save(payload: dict[str, object]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    assert saved["historical_spot_quarter_days"] == ["2026-01-01"]

    async def _fake_load() -> dict[str, object]:
        return saved

    restored = BePricesCoordinator(hass, entry)
    with patch.object(restored._store, "async_load", new=_fake_load):
        await restored.async_load_persistent()
    assert restored._quarter_grid_days == {date(2026, 1, 1)}


async def test_an_adopted_profile_row_keeps_its_own_age(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A second entry, or the first after a restart, adopts the shared
    profile row without downloading. It stamped the adoption as fetched today,
    so a row adopted on its 29th day was held for 30 more and reached 59 days
    old, while the shared layer's own rule and the docs say monthly. The
    entry has to carry the row's stamp, so it asks again when the row is
    due, not when the adoption is."""
    from custom_components.be_electricity_prices import coordinator_profiles as cp

    freezer.move_to("2026-06-29 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    fetched = dt_util.utcnow() - timedelta(days=29)
    cp._profile_cache(hass)[("spp", 2026, "")] = ({(6, 1, 12): 1.0}, fetched)
    downloads = 0

    async def _fake_fetch(session: Any, year: int) -> dict[Any, float]:
        nonlocal downloads
        downloads += 1
        return {(6, 1, 13): 2.0}

    with patch.object(cp, "fetch_spp_weights", _fake_fetch):
        await coord._ensure_spp_weights()
        assert downloads == 0
        assert coord._spp_fetched_at == fetched
        # Five days later the row is 34 days old: due, adoption or not.
        freezer.tick(timedelta(days=5))
        await coord._ensure_spp_weights()
    assert downloads == 1
    assert coord._spp_weights == {(6, 1, 13): 2.0}


async def test_a_cleared_entsoe_blip_leaves_last_error(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A transient ENTSO-E failure writes its message into last_error and
    serves the cached curve. A probe match clears it on the next tick; on a
    probe-less supplier nothing did, so the sensor carried the blip beside
    spot_source entsoe for up to the 24 h TTL. A successful spot fetch clears
    that message, and only that one: an extractor failure kept this tick is
    not the spot fetch's to erase."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.02))
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    freezer.move_to("2026-07-01 10:30:00+00:00")
    curve = {datetime(2026, 7, 1, h, tzinfo=UTC): 0.10 for h in range(24)}
    coord._fetch_spot_prices = AsyncMock(return_value=curve)  # type: ignore[method-assign]

    async def _tick(message: str) -> str | None:
        coord._last_error = message
        with (
            patch(
                "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
                AsyncMock(return_value=0.0),
            ),
            patch.object(coord, "_save_persistent", AsyncMock()),
        ):
            await coord._update_body()
        return coord._last_error

    assert await _tick("ENTSO-E: HTTP 503") == ""
    assert await _tick("HTTP 500 fetching the card") == "HTTP 500 fetching the card"


async def test_a_spot_outage_names_entsoe_once(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The client, the fallback and the coordinator each put "ENTSO-E:" in
    front, so the sensor read "ENTSO-E: ENTSO-E: ENTSO-E HTTP 503". The
    fallback labels ENTSO-E's half once and the others pass it on as is."""
    freezer.move_to("2026-07-01 12:30:00+02:00")
    entry = _dynamic_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.02))
    today = dt_util.start_of_local_day(date(2026, 7, 1)).astimezone(UTC)
    coord._spot_cache = {today + timedelta(hours=h): 0.1 for h in range(24)}
    coord._spot_cache_day = date(2026, 6, 30)

    async def _down(_self: Any, *_a: Any, **_kw: Any) -> dict[datetime, float]:
        raise EntsoeError("HTTP 503: Service Unavailable")

    with (
        patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _down),
        patch(_API + ".EnergyChartsClient.fetch_day_ahead", _smard_is_down),
        patch(_API + ".SmardClient.fetch_day_ahead", _smard_is_down),
    ):
        await coord._tick_spot_prices(coord._snapshot)
    assert coord._last_error.startswith("ENTSO-E: HTTP 503: Service Unavailable;")
    assert coord._last_error.count("ENTSO-E") == 1

    # The prefix is also what clears it once the fetch succeeds again.
    async def _up(
        _self: Any, start: datetime, end: datetime, **_kw: Any
    ) -> dict[datetime, float]:
        hours = int((end - start).total_seconds() // 3600)
        return {start + timedelta(hours=h): 0.1 for h in range(hours)}

    with patch(_SPOTS + ".EntsoeClient.fetch_day_ahead", _up):
        await coord._tick_spot_prices(coord._snapshot)
    assert coord._last_error == ""


async def test_a_missing_key_names_entsoe_once(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.02))
    with pytest.raises(UpdateFailed, match=r"^ENTSO-E: missing API key$"):
        await coord._tick_spot_prices(coord._snapshot)


async def test_a_withdrawn_supplier_is_neither_asked_nor_flagged_stale(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Past deprecated_until the supplier's final card stays up and stays
    stale for good. Every hourly tick still fetched it, logged two warnings
    per tick and, a week after the last fetch, raised the stale card on top of
    the deprecation card already explaining it. Nothing in this repository
    can fix that staleness, so the entry keeps what it holds quietly."""
    freezer.move_to("2026-09-16 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(make_snapshot())
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=8)
    fetch = AsyncMock(side_effect=AssertionError("must not ask a supplier that left"))
    gone = replace(make_stub_extractor(fetch=fetch), deprecated_until=date(2026, 8, 31))
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=gone,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_issues.get_extractor",
            return_value=gone,
        ),
    ):
        await coord._maybe_refresh_snapshot()
        assert fetch.await_count == 0
        coord._sync_stale_issue(coord._snapshot_overdue())
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"snapshot_stale_{entry.entry_id}") is None


async def test_a_withdrawn_products_card_gone_keeps_the_entry_priced(
    hass: HomeAssistant, freezer: Any
) -> None:
    """OCTA+ withdrew Fixed on 1 October 2026 and its entries stay on its last
    card. Once OCTA+ takes the file down, an entry holding no card (a restart
    past a schema bump refused the stored one) went unavailable with two
    Repairs cards saying opposite things. The archive's copy of the last
    month it was sold stands in, then the refused blob, and the 404 raises
    nothing beside contract_withdrawn."""
    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.snapshot_codec import (
        _snapshot_to_dict,
    )

    freezer.move_to("2026-11-03 10:00:00+01:00")
    url = "https://files.octaplus.be/tariffs/E_OCTA_FIXED_RE_WL_FR.pdf"

    async def _gone(*_args: Any) -> Any:
        raise ExtractorError(f"HTTP 404 fetching {url}")

    octaplus = replace(get("octaplus"), fetch=_gone, probe=_gone)
    last = make_snapshot(
        supplier="octaplus", contract="octaplus_fixed", publication_label="09/2026"
    )
    registry = ir.async_get(hass)

    async def _tick(archived: snapshot_months.ArchivedCard | None, region: str) -> Any:
        entry = make_entry(
            supplier="octaplus", contract="octaplus_fixed", region=region
        )
        entry.add_to_hass(hass)
        coord = BePricesCoordinator(hass, entry)
        payload = _snapshot_to_dict(
            last, dt_util.utcnow() - timedelta(days=40), probe_key=url
        )
        blob = {
            "entry_supplier": "octaplus",
            "entry_contract": "octaplus_fixed",
            "entry_region": region,
            "snapshot": {**payload, "_schema_version": 73},
        }
        with patch.object(coord._store, "async_load", AsyncMock(return_value=blob)):
            await coord.async_load_persistent()
        assert coord._snapshot is None
        read = AsyncMock(return_value=archived)
        with (
            patch(
                "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
                return_value=octaplus,
            ),
            patch(
                "custom_components.be_electricity_prices.coordinator_issues.get_extractor",
                return_value=octaplus,
            ),
            patch.object(snapshot_months, "_archived_card_from_github", read),
        ):
            await coord._maybe_refresh_snapshot()
        read.assert_awaited_once_with(
            ANY, "octaplus", "octaplus_fixed", region, date(2026, 9, 1)
        )
        for kind in ("extractor_card_missing", "extractor_failed"):
            assert registry.async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}") is None
        return coord

    archived = snapshot_months.ArchivedCard(snapshot=last, read_by_ocr=False)
    coord = await _tick(archived, "wallonia")
    assert coord._snapshot is not None
    assert coord._snapshot.publication_label == "09/2026"
    assert coord._last_error == ""
    # No archive to read: the blob the schema gate refused is the last card.
    # Another region, since the first tick's failure holds its own tuple off.
    coord = await _tick(None, "flanders")
    assert coord._snapshot is not None
    assert coord._snapshot_schema_version == 73


async def test_a_withdrawn_products_card_off_an_older_parse_is_asked_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Mega withdrew Off-peak Fixed (pro) on 1 November 2026, and the card
    archive's row of its October card in Wallonia stayed as schema 88 read
    it, before the running parser read Impact on its pair. An entry left
    with no card took the row as its own, stamped the running schema on it,
    saved it, restored it as current after a restart and never asked the
    archive again: a mono meter on Impact billed the single rate in every
    band. The row is held under its own schema now, so a restart asks the
    archive again, and asked again once a day, so its re-read replaces it."""
    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.providers import get, mega

    freezer.move_to("2026-12-08 10:00:00+01:00")
    row = json.loads(
        (
            FIXTURES / "archive_row_mega_pro_offpeak_fixed_wallonia_2026_10.json"
        ).read_text(encoding="utf-8")
    )
    text = (FIXTURES / "archive_text_mega_pro_offpeak_fixed_w_2026-10.txt").read_text(
        encoding="utf-8"
    )
    own_schema = row["_schema_version"]
    assert own_schema < _SNAPSHOT_SCHEMA_VERSION
    # What the archive writes once it reads the row's text again.
    running = mega.parse_snapshot(
        "mega_pro_offpeak_fixed", text, "wallonia", row["_sources"][0]["url"]
    )
    assert isinstance(running.energy, FixedRates)
    assert running.energy.day_night_under_impact
    reread = {
        **_snapshot_to_dict(running, dt_util.utcnow()),
        **{key: value for key, value in row.items() if key.startswith("_")},
        "_schema_version": _SNAPSHOT_SCHEMA_VERSION,
    }
    served = {"row": row}
    asked: list[date] = []

    async def _row(*_args: Any, **_kw: Any) -> str:
        return json.dumps(served["row"])

    async def _read(*args: Any) -> Any:
        asked.append(args[-1])
        return await _archived_card_from_github(*args)

    async def _gone(*_args: Any) -> Any:
        raise ExtractorError(
            "HTTP 404 fetching https://my.mega.be/resources/tarif/"
            "Mega-FR-EL-B2B-WL-122026-Offpeak-Bi0112-Fix.pdf"
        )

    extractor = replace(get("mega"), fetch=_gone, probe=_gone)
    entry = make_entry(
        supplier="mega",
        contract="mega_pro_offpeak_fixed",
        region="wallonia",
        dso="ores",
        meter="mono",
        dso_tariff_mode="impact",
    )
    entry.add_to_hass(hass)

    async def _tick(coord: BePricesCoordinator, hours: float) -> None:
        freezer.tick(timedelta(hours=hours))
        with (
            patch(
                "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
                return_value=extractor,
            ),
            patch(
                "custom_components.be_electricity_prices.coordinator_issues.get_extractor",
                return_value=extractor,
            ),
            patch.object(snapshot_months, "_archived_card_from_github", _read),
            patch.object(snapshot_months, "fetch_text", _row),
        ):
            await coord._maybe_refresh_snapshot()

    async def _started(blob: dict[str, Any]) -> BePricesCoordinator:
        coord = BePricesCoordinator(hass, entry)
        with patch.object(coord._store, "async_load", AsyncMock(return_value=blob)):
            await coord.async_load_persistent()
        return coord

    async def _saved(coord: BePricesCoordinator) -> dict[str, Any]:
        save = AsyncMock(return_value=True)
        with patch.object(coord._store, "async_save_checked", save):
            await coord._save_persistent()
        assert save.await_args is not None
        return dict(save.await_args.args[0])

    # An upgrade across a bump refused the card stored before it.
    refused = _snapshot_to_dict(
        make_snapshot(supplier="mega", contract="mega_pro_offpeak_fixed"),
        dt_util.utcnow() - timedelta(days=40),
        schema_version=_SNAPSHOT_SCHEMA_VERSION - 1,
    )
    coord = await _started(
        {
            "entry_supplier": "mega",
            "entry_contract": "mega_pro_offpeak_fixed",
            "entry_region": "wallonia",
            "snapshot": refused,
        }
    )
    assert coord._snapshot is None
    await _tick(coord, 0)
    assert asked == [date(2026, 10, 1)]
    held = coord._snapshot_raw
    assert held is not None
    assert held.publication_label == "octobre 2026"
    assert isinstance(held.energy, FixedRates)
    assert not held.energy.day_night_under_impact
    assert not held.provisional
    assert coord._snapshot_schema_version == own_schema
    blob = await _saved(coord)
    assert blob["snapshot"]["_schema_version"] == own_schema

    # The archive reads the row again: a restart takes the re-read.
    served["row"] = reread
    restarted = await _started(blob)
    assert restarted._snapshot is None
    # Past the failure back-off the first tick left: a process starting
    # afresh holds none.
    await _tick(restarted, 0.5)
    assert restarted._snapshot_raw is not None
    assert restarted._snapshot_raw.energy.day_night_under_impact  # type: ignore[union-attr]
    assert restarted._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION

    # And without one, the next day's miss asks again, not every hour's.
    asked.clear()
    await _tick(coord, 1)
    assert asked == []
    await _tick(coord, 24)
    assert asked == [date(2026, 10, 1)]
    assert coord._snapshot_raw.energy.day_night_under_impact  # type: ignore[union-attr]
    assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION
    await _tick(coord, 25)
    assert asked == [date(2026, 10, 1)]


async def test_an_older_archive_row_does_not_replace_the_card_held(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Asked again for a card held under an older schema, the archive may
    answer with a row older still, as when it was out of reach on the restart
    and the refused card came back instead: the newer of the two stays."""
    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.providers import get

    freezer.move_to("2026-12-08 10:00:00+01:00")
    row = json.loads(
        (
            FIXTURES / "archive_row_mega_pro_offpeak_fixed_wallonia_2026_10.json"
        ).read_text(encoding="utf-8")
    )
    served: dict[str, Any] = {"row": None}

    async def _read(*args: Any) -> Any:
        if served["row"] is None:
            raise ExtractorError("network error fetching the card archive: reset")
        with patch.object(
            snapshot_months, "fetch_text", AsyncMock(return_value=json.dumps(row))
        ):
            return await _archived_card_from_github(*args)

    async def _gone(*_args: Any) -> Any:
        raise ExtractorError("HTTP 404 fetching https://my.mega.be/x.pdf")

    extractor = replace(get("mega"), fetch=_gone, probe=_gone)
    entry = make_entry(
        supplier="mega",
        contract="mega_pro_offpeak_fixed",
        region="wallonia",
        dso="ores",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    stored = make_snapshot(
        supplier="mega", contract="mega_pro_offpeak_fixed", publication_label="10/2026"
    )
    blob = {
        "entry_supplier": "mega",
        "entry_contract": "mega_pro_offpeak_fixed",
        "entry_region": "wallonia",
        "snapshot": _snapshot_to_dict(
            stored,
            dt_util.utcnow() - timedelta(days=2),
            schema_version=_SNAPSHOT_SCHEMA_VERSION - 1,
        ),
    }
    with patch.object(coord._store, "async_load", AsyncMock(return_value=blob)):
        await coord.async_load_persistent()
    patches = (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=extractor,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_issues.get_extractor",
            return_value=extractor,
        ),
        patch.object(snapshot_months, "_archived_card_from_github", _read),
    )
    with patches[0], patches[1], patches[2]:
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION - 1
        assert coord._snapshot_raw is not None
        assert coord._snapshot_raw.publication_label == "10/2026"
        served["row"] = row
        freezer.tick(timedelta(hours=1))
        await coord._maybe_refresh_snapshot()
    assert coord._snapshot_schema_version == _SNAPSHOT_SCHEMA_VERSION - 1
    assert coord._snapshot_raw.publication_label == "10/2026"


# Lays out two Bolt cards; 60 s and more with no text cached on a loaded
# Raspberry Pi 4.
@pytest.mark.timeout(300)
async def test_a_card_pair_caught_in_two_months_is_not_a_layout_change(
    hass: HomeAssistant,
) -> None:
    """Bolt's Plenty Online card is priced on the Online card's index, and
    the two are read off separate listing lookups. A timeout between them
    pairs October with September, and the refusal raised the "supplier
    changed its layout, open an issue" card on the first tick, although the
    next fetch pairs them again."""
    from custom_components.be_electricity_prices.providers import bolt
    from tests import fixture_text

    plenty = fixture_text("bolt_plenty_online_oct_reissue.pdf", layout=True)
    september = fixture_text("bolt_online_oct_reissue.pdf", layout=True).replace(
        "Octobre 2026", "Septembre 2026"
    )
    entry = make_entry(
        supplier="bolt", contract="bolt_plenty_online", region="flanders"
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    cards = AsyncMock(side_effect=[("u14", plenty), ("u13", september)])
    with (
        patch.object(bolt, "_fetch_pdf_text", cards),
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=make_stub_extractor(extractor_id="bolt", fetch=bolt.fetch),
        ),
    ):
        await coord._maybe_refresh_snapshot()
    assert coord._last_error is not None
    assert "not the same month" in coord._last_error
    registry = ir.async_get(hass)
    assert (
        registry.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is None
    )


async def test_a_withdrawn_product_with_no_card_left_says_why(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With nothing stored, the archive box unticked and the file gone, a
    withdrawn product has no card to keep and the sensors go unavailable.
    The missing-card card used to be cleared there too, leaving only the
    withdrawn-product card, which says the entry keeps pricing."""
    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.providers import get

    freezer.move_to("2026-11-03 10:00:00+01:00")
    url = "https://files.octaplus.be/tariffs/E_OCTA_FIXED_RE_WL_FR.pdf"

    async def _gone(*_args: Any) -> Any:
        raise ExtractorError(f"HTTP 404 fetching {url}")

    octaplus = replace(get("octaplus"), fetch=_gone, probe=_gone)
    entry = make_entry(
        supplier="octaplus",
        contract="octaplus_fixed",
        region="wallonia",
        card_archive=False,
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    read = AsyncMock(return_value=None)
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=octaplus,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_issues.get_extractor",
            return_value=octaplus,
        ),
        patch.object(snapshot_months, "_archived_card_from_github", read),
    ):
        await coord._maybe_refresh_snapshot()
    assert coord._snapshot is None
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, f"extractor_card_missing_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders is not None
    # Escaped for the markdown the card is shown as, so it reads as typed.
    assert escape_markdown(url) in issue.translation_placeholders["error"]


async def test_a_withdrawn_products_last_card_is_never_called_stale(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A withdrawn product's last card never moves again, and once OCTA+
    takes the file down nothing refreshes the time it was fetched. A week
    later the stale card came up for good, telling the user prices may no
    longer reflect the bill and to open an issue, beside contract_withdrawn
    saying the card stays right. A product still sold keeps the alarm."""
    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.snapshot_codec import (
        _snapshot_to_dict,
    )

    freezer.move_to("2026-11-09 10:00:00+01:00")
    registry = ir.async_get(hass)

    async def _stale_after_tick(contract: str) -> bool:
        url = f"https://files.octaplus.be/tariffs/{contract}.pdf"

        async def _gone(*_args: Any) -> Any:
            raise ExtractorError(f"HTTP 404 fetching {url}")

        octaplus = replace(get("octaplus"), fetch=_gone, probe=_gone)
        entry = make_entry(
            supplier="octaplus", contract=contract, region="wallonia", dso="ores"
        )
        entry.add_to_hass(hass)
        coord = BePricesCoordinator(hass, entry)
        last = make_snapshot(
            supplier="octaplus", contract=contract, publication_label="09/2026"
        )
        payload = _snapshot_to_dict(
            last, dt_util.utcnow() - timedelta(days=9), probe_key=url
        )
        blob = {
            "entry_supplier": "octaplus",
            "entry_contract": contract,
            "entry_region": "wallonia",
            "snapshot": payload,
        }
        with patch.object(coord._store, "async_load", AsyncMock(return_value=blob)):
            await coord.async_load_persistent()
        with (
            patch(
                "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
                return_value=octaplus,
            ),
            patch(
                "custom_components.be_electricity_prices.coordinator_issues.get_extractor",
                return_value=octaplus,
            ),
        ):
            await coord._update_body()
        return (
            registry.async_get_issue(DOMAIN, f"snapshot_stale_{entry.entry_id}")
            is not None
        )

    assert not await _stale_after_tick("octaplus_fixed")
    assert await _stale_after_tick("octaplus_dynamic")


async def test_a_withdrawn_suppliers_refused_blob_is_replayed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The withdrawal gate returns before the fetch, and the schema gate had
    just refused the older blob on load, so an entry on a supplier that left
    held nothing after the first restart past a schema bump, asked nobody and
    sat in SETUP_RETRY for good with no card saying so. With no fetch left to
    heal with, the refused blob is replayed the way an unreadable card's is."""
    from custom_components.be_electricity_prices.snapshot_codec import (
        _snapshot_to_dict,
    )

    freezer.move_to("2026-09-16 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "dats24",
            "contract": "dats24_groen_variabel",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    payload = _snapshot_to_dict(
        make_snapshot(supplier="dats24", contract="dats24_groen_variabel"),
        dt_util.utcnow() - timedelta(days=20),
        probe_key=None,
    )
    blob = {
        "entry_supplier": "dats24",
        "entry_contract": "dats24_groen_variabel",
        "entry_region": "flanders",
        "snapshot": {**payload, "_schema_version": 59},
    }
    with patch.object(coord._store, "async_load", AsyncMock(return_value=blob)):
        await coord.async_load_persistent()
    assert coord._snapshot is None
    assert coord._stale_snapshot is not None
    fetch = AsyncMock(side_effect=AssertionError("must not ask a supplier that left"))
    gone = replace(
        make_stub_extractor(extractor_id="dats24", fetch=fetch),
        deprecated_until=date(2026, 8, 31),
    )
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=gone,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_issues.get_extractor",
            return_value=gone,
        ),
    ):
        await coord._maybe_refresh_snapshot()
    assert fetch.await_count == 0
    assert coord._snapshot is not None
    assert coord._snapshot_schema_version == 59
    assert round(coord._snapshot_age_hours()) == 20 * 24


async def test_an_ocr_reading_is_not_offered_as_the_entrys_own_row(
    hass: HomeAssistant,
) -> None:
    """The archive's OCR reading was offered to the next tick as the entry's
    own row, with no probe key. A supplier with a probe re-fetched anyway,
    since no key matches None; a probe-less one kept the picture's figures for
    the whole TTL, seeded them into the shared cache for its siblings, and the
    notice was cleared on the sibling that adopted them. The reading is served,
    never offered: the tick asks the supplier again, as its docstring always
    said it would."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_failed_fetches,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    await _refresh_with_unreadable_card(
        hass, entry, ArchivedCard(snapshot=make_snapshot(), read_by_ocr=True)
    )
    coord = hass.data["_ocr_coord"]
    assert coord.card_read_by_ocr is True
    _shared_failed_fetches(hass).clear()
    fetch = AsyncMock(return_value=make_snapshot())
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=fetch),
    ):
        await coord._maybe_refresh_snapshot()
    assert fetch.await_count == 1
    assert coord.card_read_by_ocr is False


async def test_an_ocr_reading_survives_a_restart_as_what_it_is(
    hass: HomeAssistant,
) -> None:
    """The snapshot was persisted and the flag was not, so a restart on a
    probe-less supplier served the picture's figures as a text card for one
    TTL while the persisted notice stayed up beside them."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    entry = _entry()
    entry.add_to_hass(hass)
    await _refresh_with_unreadable_card(
        hass, entry, ArchivedCard(snapshot=make_snapshot(), read_by_ocr=True)
    )
    coord = hass.data["_ocr_coord"]
    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    assert saved["snapshot"]["_read_by_ocr"] is True
    restarted = BePricesCoordinator(hass, entry)
    with patch.object(restarted._store, "async_load", AsyncMock(return_value=saved)):
        await restarted.async_load_persistent()
    assert restarted._snapshot is not None
    assert restarted.card_read_by_ocr is True


async def test_a_replayed_ocr_blob_keeps_its_marker(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The load path restores the OCR marker, the degraded replay did not.
    An entry serving the archive's reading, restarted on a bumped schema
    while the archive answers nothing, served the picture's figures as a text
    card for a tick, saved the blob without the marker, and on a probe-less
    supplier offered the row as its own for the whole TTL."""
    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.providers.base import (
        CardNotReadableError,
    )
    from custom_components.be_electricity_prices.snapshot_codec import (
        _snapshot_to_dict,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_failed_fetches,
    )

    freezer.move_to("2026-09-16 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    payload = _snapshot_to_dict(
        make_snapshot(), dt_util.utcnow() - timedelta(hours=2), probe_key=None
    )
    payload.update({"_schema_version": 59, "_read_by_ocr": True})
    blob = {
        "entry_supplier": entry.data["supplier"],
        "entry_contract": entry.data["contract"],
        "entry_region": entry.data["region"],
        "snapshot": payload,
    }
    with patch.object(coord._store, "async_load", AsyncMock(return_value=blob)):
        await coord.async_load_persistent()
    assert coord._snapshot is None
    assert coord._stale_snapshot is not None

    async def _textless(*args: Any, **kwargs: Any) -> None:
        raise CardNotReadableError("card has no text layer: 172 characters")

    fetch = AsyncMock(side_effect=_textless)
    saved: dict[str, Any] = {}

    async def _fake_save(data: dict[str, Any]) -> None:
        saved.update(data)

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=make_stub_extractor(fetch=fetch),
        ),
        patch.object(
            snapshot_months, "_archived_card_from_github", AsyncMock(return_value=None)
        ),
        patch.object(coord._store, "async_save", new=_fake_save),
    ):
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot is not None
        assert coord.card_read_by_ocr is True
        await coord._save_persistent()
        assert saved["snapshot"]["_read_by_ocr"] is True
        # A probe-less supplier: the replayed row is served, not offered, so
        # the next tick asks the supplier again once the failure backoff on
        # the tuple has passed.
        _shared_failed_fetches(hass).clear()
        await coord._maybe_refresh_snapshot()
    assert fetch.await_count == 2
    assert coord.card_read_by_ocr is True


async def test_the_persistent_blob_holds_the_card_as_parsed(
    hass: HomeAssistant,
) -> None:
    """A restart must price what the run before it priced.

    The blob carries ``_snapshot_raw``, the card as the extractor returned it,
    and the load path re-resolves it through ``_set_snapshot``. Persisting the
    PRICED card instead looks identical on a residential VAT-inclusive card,
    which is what every load test here used, so the whole suite stayed green
    when the field was swapped. Checked by swapping it: 1225 tests, none
    failed.

    On an ex-VAT card it compounds. A 100 EUR/yr standing charge is grossed to
    121, persisted at 121, grossed again on the next load to 146,41, and again
    on the restart after that. It is also what unticking the quarter-hour box
    would fail to undo: the reload would keep a leg already converted for the
    old answer.
    """
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    raw = make_snapshot(
        energy=FixedRates(single=0.20, yearly_fixed_fee=100.0),
        taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.002, vat_rate=0.21),
    )
    coord._set_snapshot(raw)
    coord._snapshot_fetched_at = dt_util.utcnow()
    priced = coord._snapshot
    assert priced is not None
    # The card the extractor returned is not the card the entry is billed on,
    # which is the whole reason the two are held apart.
    assert priced != raw
    assert isinstance(priced.energy, FixedRates)
    assert priced.energy.yearly_fixed_fee == pytest.approx(121.0)

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    assert saved["snapshot"]["energy"]["yearly_fixed_fee"] == pytest.approx(100.0)

    async def _fake_load() -> dict[str, Any]:
        return dict(saved)

    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", new=_fake_load):
        await fresh.async_load_persistent()
    assert fresh._snapshot_raw == raw
    assert fresh._snapshot == priced
    # And a second restart is the same again, which is what compounding is not.
    saved2: dict[str, Any] = {}

    async def _fake_save2(payload: dict[str, Any]) -> None:
        saved2.update(payload)

    with patch.object(fresh._store, "async_save", new=_fake_save2):
        await fresh._save_persistent()
    assert saved2["snapshot"]["energy"] == saved["snapshot"]["energy"]


@pytest.mark.freeze_time("2026-10-10 10:00:00+02:00")
async def test_an_entry_that_may_ask_the_archive_ignores_a_no_card_cached_without_it(
    hass: HomeAssistant,
) -> None:
    """The month cache is shared by every entry on a tuple, while whether the
    project's archive may be asked is each entry's own box. An entry with the
    box off caches "no card" for a month only the archive holds; one with it
    on must still ask the archive rather than bill that month on its current
    card, and the marker it writes to its store says the same."""
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices import snapshot_months as sm

    off = make_entry(
        supplier="bolt",
        contract="bolt_variable",
        region="flanders",
        dso="fluvius_antwerpen",
        card_archive=False,
    )
    on = make_entry(
        supplier="bolt",
        contract="bolt_variable",
        region="flanders",
        dso="fluvius_antwerpen",
        card_archive=True,
    )
    off.add_to_hass(hass)
    on.add_to_hass(hass)
    extractor = replace(
        make_stub_extractor(),
        id="bolt",
        fetch_for_month=AsyncMock(return_value=None),
    )
    august = date(2026, 8, 1)
    archive = _archive_holding({august: make_snapshot(publication_label="august")})
    session: Any = None
    with patch.object(sm, "_archived_card_from_github", archive):
        assert (
            await sm.month_card(
                hass, session, extractor, "bolt_variable", "flanders", august, off
            )
            is None
        )
        assert archive.await_count == 0
        for entry, answered in ((off, True), (on, False)):
            assert answered is sm.month_card_cached(
                hass, "bolt", "bolt_variable", "flanders", august, entry
            )
        blob = rows.monthly_rows_to_store(
            hass, "bolt", "bolt_variable", "flanders", [august]
        )
        assert blob["2026-08"]["_archive_skipped"] is True
        got = await sm.month_card(
            hass, session, extractor, "bolt_variable", "flanders", august, on
        )
    assert got is not None
    assert got.publication_label == "august"
    assert archive.await_count == 1

    # The same marker restored from a store is not an answer for it either.
    sm._monthly_snapshots(hass).clear()
    sm._monthly_fetched_at(hass).clear()
    sm._monthly_sources(hass).clear()
    rows.restore_monthly_rows(hass, "bolt", "bolt_variable", "flanders", blob)
    archive.reset_mock()
    with patch.object(sm, "_archived_card_from_github", archive):
        got = await sm.month_card(
            hass, session, extractor, "bolt_variable", "flanders", august, on
        )
    assert got is not None
    assert archive.await_count == 1


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_card_asked_again_without_the_archive_is_still_asked_there(
    hass: HomeAssistant, freezer: Any, restarted: bool
) -> None:
    """The archive has read August's card again, and the refresh action asks
    for every month once more. The entry with the box off comes first, finds
    nothing itself and leaves the card standing: stamped as answered, it kept
    the entry that may ask the archive from doing so for good."""
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("dots", "dots_variable", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    extractor = replace(make_stub_extractor(), id="dots")
    august = date(2026, 8, 1)
    first, second = (make_snapshot(publication_label=name) for name in ("1", "2"))
    archive = _archive_holding({august: first})

    async def card(entry: Any) -> str:
        got = await sm.month_card(hass, None, extractor, *tup[1:], august, entry)  # type: ignore[arg-type]
        assert got is not None
        return str(got.publication_label)

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await card(on) == "1"
        archive.side_effect = _archive_holding({august: second}).side_effect
        recall_monthly_rows(hass, tup)
        assert await card(off) == "1"
        assert archive.await_count == 1
        if restarted:
            blob = rows.monthly_rows_to_store(hass, *tup, [august])
            sm._monthly_snapshots(hass).clear()
            sm._monthly_sources(hass).clear()
            assert rows.restore_monthly_rows(hass, *tup, blob) == 1
        assert await card(on) == "2"
        # Answered now, for both and for good.
        freezer.tick(timedelta(days=3))
        assert await card(off) == await card(on) == "2"
    assert archive.await_count == 2


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("box_off", [False, True])
@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_card_the_supplier_gave_instead_is_still_asked_of_the_archive(
    hass: HomeAssistant, freezer: Any, box_off: bool, restarted: bool
) -> None:
    """Luminus's own archive leaves the campaign for new customers out of the
    cards it keeps, and the project's has it. Read from Luminus once, while the
    project's did not answer or by an entry with the box off, October's card
    went without it for good: 256 EUR on a Comfy signed that month."""
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("luminus", "luminus_comfy", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    own = AsyncMock(return_value=make_snapshot())
    extractor = replace(make_stub_extractor(), id=tup[0], fetch_for_month=own)
    october = date(2026, 10, 1)
    read = replace(make_snapshot(), welcome_credit_pct_of_energy=0.3)
    archive = AsyncMock(side_effect=TimeoutError)

    async def campaign(entry: Any) -> float | None:
        got = await sm.month_card(hass, None, extractor, *tup[1:], october, entry)  # type: ignore[arg-type]
        assert got is not None
        return got.welcome_credit_pct_of_energy

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await campaign(off if box_off else on) is None
        if not box_off:
            # Asked again in a day, not on every tick.
            freezer.tick(timedelta(hours=1))
            assert await campaign(on) is None
            assert archive.await_count == own.await_count == 1
            freezer.tick(timedelta(days=1))
        archive.reset_mock()
        archive.side_effect = _archive_holding({october: read}).side_effect
        if restarted:
            blob = rows.monthly_rows_to_store(hass, *tup, [october])
            sm._monthly_snapshots(hass).clear()
            sm._monthly_sources(hass).clear()
            assert rows.restore_monthly_rows(hass, *tup, blob) == 1
        assert await campaign(on) == 0.3
        # Answered now, for both and for good.
        freezer.tick(timedelta(days=3))
        assert await campaign(off) == await campaign(on) == 0.3
    assert archive.await_count == own.await_count == 1


@pytest.mark.parametrize(
    ("read", "settles_in_place", "stays"),
    [
        ("2026-12-20", True, True),
        ("2026-12-20", False, True),
        ("1970-01-01", True, True),
        ("2026-11-20", True, False),
    ],
    ids=[
        "held",
        "of a supplier that settles nothing",
        "asked for by the refresh action",
        "read while its month ran",
    ],
)
@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_card_held_keeps_its_campaign_while_the_archive_is_down(
    hass: HomeAssistant,
    freezer: Any,
    read: str,
    settles_in_place: bool,
    stays: bool,
) -> None:
    """A row an older version read is asked for again every day. The day the
    archive did not answer, Luminus's own copy took its place, and the year
    cost went without the campaign until the next. One read while its month
    still ran gives way, since the card may have been replaced after."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("luminus", "luminus_comfy", "wallonia")
    entry = make_entry(supplier=tup[0], contract=tup[1], region=tup[2])
    own = AsyncMock(return_value=make_snapshot())
    extractor = replace(
        make_stub_extractor(),
        id=tup[0],
        fetch_for_month=own,
        settle_month=AsyncMock() if settles_in_place else None,
    )
    november = date(2026, 11, 1)
    held = replace(make_snapshot(), welcome_credit_pct_of_energy=0.3)
    sm._monthly_snapshots(hass)[(*tup, "2026-11")] = replace(held, provisional=True)
    sm._monthly_fetched_at(hass)[(*tup, "2026-11")] = datetime.fromisoformat(
        f"{read}T00:00:00+00:00"
    )
    archive = AsyncMock(side_effect=TimeoutError)

    async def campaign() -> float | None:
        got = await sm.month_card(hass, None, extractor, *tup[1:], november, entry)  # type: ignore[arg-type]
        assert got is not None
        return got.welcome_credit_pct_of_energy

    with patch.object(sm, "_archived_card_from_github", archive):
        for _ in range(2):
            assert await campaign() == (0.3 if stays else None)
            # Asked again in a day, not on every tick.
            freezer.tick(timedelta(hours=1))
        assert archive.await_count == 1
        assert own.await_count == int(not stays)
        freezer.tick(timedelta(days=1))
        archive.side_effect = _archive_holding({november: held}).side_effect
        assert await campaign() == 0.3
        freezer.tick(timedelta(days=3))
        assert await campaign() == 0.3
    assert archive.await_count == 2


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("settled", [False, True], ids=["to settle", "settled"])
@pytest.mark.parametrize("given_by", ["archive", "older parser", "Luminus"])
@pytest.mark.freeze_time("2026-12-20 10:00:00+01:00")
async def test_the_archives_card_stays_for_an_entry_with_the_box_off(
    hass: HomeAssistant, freezer: Any, given_by: str, settled: bool, restarted: bool
) -> None:
    """The archive gave October's card, with the campaign Luminus leaves out of
    its own copy, and the box was then unticked. The copy took its place at the
    second read: two days later on a ComfyFlex card, whose quarter had yet to
    settle, or the second time the refresh action asked, and at the first where
    an older parser had read the card. A copy Luminus gave itself is still asked
    for again."""
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("luminus", "luminus_comfyflex", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    copy = make_snapshot(
        energy=VariableRates(
            current=0.24, quarter_indexed=True, index_realised=0.13 if settled else None
        )
    )

    async def settle(*args: Any) -> SupplierSnapshot:
        return replace(args[-1], provisional=True)

    own = AsyncMock(return_value=copy)
    extractor = replace(
        make_stub_extractor(),
        id=tup[0],
        fetch_for_month=own,
        settle_month=settle,
        settles_on_next_card=True,
    )
    october = date(2026, 10, 1)
    older = given_by == "older parser"
    caught = replace(copy, welcome_credit_pct_of_energy=0.27, provisional=older)
    archive = AsyncMock(
        return_value=sm.ArchivedCard(caught, read_by_ocr=False, parsed_before=older)
    )

    async def campaign(entry: Any) -> float | None:
        got = await sm.month_card(hass, None, extractor, *tup[1:], october, entry)  # type: ignore[arg-type]
        assert got is not None
        return got.welcome_credit_pct_of_energy

    from_archive = given_by != "Luminus"
    kept = 0.27 if from_archive else None
    with patch.object(sm, "_archived_card_from_github", archive):
        assert await campaign(on if from_archive else off) == kept
        for again in range(1, 5):
            freezer.tick(timedelta(hours=25))
            if settled:
                recall_monthly_rows(hass, tup)
            if restarted:
                blob = rows.monthly_rows_to_store(hass, *tup, [october])
                sm._monthly_snapshots(hass).clear()
                sm._monthly_sources(hass).clear()
                assert rows.restore_monthly_rows(hass, *tup, blob) == 1
            assert await campaign(off) == kept
            assert archive.await_count == int(from_archive)
            assert own.await_count == (0 if from_archive else 1 + again)
        # The box ticked again, the archive is asked at once.
        assert await campaign(on) == 0.27
    assert archive.await_count == 1 + int(from_archive)


@pytest.mark.parametrize("given_by", ["archive", "older parser", "Bolt"])
@pytest.mark.freeze_time("2027-01-02 10:00:00+01:00")
async def test_a_month_bolt_no_longer_offers_settles_on_the_card_held(
    hass: HomeAssistant, freezer: Any, given_by: str
) -> None:
    """Bolt keeps no variable card of a past month. With the box unticked
    October's, read by an older parser, was asked of Bolt every day and never
    settled on January's card, and one Bolt itself had given went the same way
    once it was taken down."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("bolt", "bolt_variable", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    older = given_by == "older parser"
    rates = VariableRates(current=0.19, quarter_indexed=True)
    october = replace(make_snapshot(energy=rates), provisional=older)
    archive = AsyncMock(
        return_value=sm.ArchivedCard(october, read_by_ocr=False, parsed_before=older)
    )
    january: dict[str, Any] = {}

    async def settle(*args: Any) -> SupplierSnapshot:
        assert not args[-1].provisional
        settled = replace(rates, **january)
        return replace(args[-1], energy=settled, provisional=not january)

    own = AsyncMock(return_value=october)
    extractor = replace(
        make_stub_extractor(),
        id=tup[0],
        fetch_for_month=own,
        settle_month=settle,
        settles_on_next_card=True,
    )

    async def billed(entry: Any) -> tuple[float, bool]:
        got = await sm.month_card(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            *tup[1:],
            date(2026, 10, 1),
            entry,
        )
        assert got is not None and isinstance(got.energy, VariableRates)
        freezer.tick(timedelta(hours=25))
        return got.energy.current, got.provisional

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await billed(off if given_by == "Bolt" else on) == (0.19, True)
        own.return_value = None
        assert await billed(off) == (0.19, True)
        january.update(current=0.14, index_realised=0.09)
        assert await billed(off) == (0.14, False)
        asked = own.await_count
        assert await billed(off) == (0.14, False)
        assert own.await_count == asked


@pytest.mark.parametrize("may_ask", [False, True])
@pytest.mark.parametrize("names_its_index", [True, False])
@pytest.mark.freeze_time("2026-11-01 10:00:00+01:00")
async def test_a_month_taken_down_for_some_days_settles_once_it_is_back(
    hass: HomeAssistant, freezer: Any, may_ask: bool, names_its_index: bool
) -> None:
    """Luminus took Comfy's cards of October to December 2026 down from 18 to
    22 December. A home back from weeks away found neither October's card nor
    the one that settles it, and kept the estimate for good. Once its card is
    back, a month whose next one names no index for it, as BasicFlex's October,
    is asked for no more."""
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("luminus", "luminus_smartflex", "wallonia")
    entry = make_entry(
        supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
    )
    rates = VariableRates(current=0.19, month_indexed=True)
    october = make_snapshot(energy=rates)
    november = "not out yet"

    async def settle(*args: Any) -> SupplierSnapshot:
        if november == "listed" and names_its_index:
            settled = replace(rates, current=0.21, index_realised=0.17)
            return replace(args[-1], energy=settled)
        # A closed month's next card that is not there settles nothing, and
        # the card comes back as it was handed over.
        return replace(args[-1], provisional=november == "not out yet")

    own = AsyncMock(return_value=october)
    extractor = replace(
        make_stub_extractor(),
        id=tup[0],
        fetch_for_month=own,
        settle_month=settle,
        settles_on_next_card=True,
    )

    async def billed() -> tuple[float, bool]:
        got = await sm.month_card(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            *tup[1:],
            date(2026, 10, 1),
            entry,
        )
        assert got is not None and isinstance(got.energy, VariableRates)
        return got.energy.current, got.provisional

    with patch.object(sm, "_archived_card_from_github", AsyncMock(return_value=None)):
        assert await billed() == (0.19, True)
        november, own.return_value = "taken down", None
        freezer.move_to("2026-12-18 10:00:00+01:00")
        assert await billed() == (0.19, True)
        # Once a day, not on every tick.
        asked = own.await_count
        freezer.tick(timedelta(hours=2))
        assert await billed() == (0.19, True)
        assert own.await_count == asked
        november, own.return_value = "listed", october
        freezer.move_to("2026-12-22 10:00:00+01:00")
        price = 0.21 if names_its_index else 0.19
        assert await billed() == (price, False)
        asked = own.await_count
        freezer.tick(timedelta(days=2))
        assert await billed() == (price, False)
        assert own.await_count == asked
        # Nor again each day once a refresh found it taken down.
        own.return_value = None
        recall_monthly_rows(hass, tup)
        assert await billed() == (price, False)
        assert own.await_count > asked


@pytest.mark.parametrize("in_place", [False, True])
@pytest.mark.freeze_time("2026-12-20 10:00:00+01:00")
async def test_an_older_reading_is_asked_again_while_its_row_is_away(
    hass: HomeAssistant, freezer: Any, in_place: bool
) -> None:
    """A row taken out of the archive to be read again is a month nobody has a
    card of for a day. What the older parser read bills it until then, and gives
    way once the row is back."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    older = replace(make_snapshot(publication_label="older"), provisional=True)
    archive = AsyncMock(
        side_effect=[
            sm.ArchivedCard(older, read_by_ocr=False, parsed_before=True),
            None,
            None,
            sm.ArchivedCard(make_snapshot(publication_label="new"), read_by_ocr=False),
        ]
    )
    extractor = replace(
        make_stub_extractor(),
        fetch_for_month=AsyncMock(return_value=None),
        settle_month=AsyncMock() if in_place else None,
    )
    args = (extractor, "stub", "flanders", date(2026, 10, 1), make_entry())
    billed = []
    with patch.object(sm, "_archived_card_from_github", archive):
        for _ in range(5):
            got = await sm.month_card(hass, None, *args)  # type: ignore[arg-type]
            assert got is not None
            billed.append(got.publication_label)
            freezer.tick(timedelta(hours=25))
    assert billed == ["older", "older", "older", "new", "new"]


@pytest.mark.freeze_time("2026-12-20 10:00:00+01:00")
async def test_a_card_to_settle_is_downloaded_once_while_the_archive_is_down(
    hass: HomeAssistant, freezer: Any
) -> None:
    """October's ComfyFlex card, off Luminus because GitHub did not answer,
    settles on January's. What it settles on is asked for every day until then,
    the card itself no more."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("luminus", "luminus_comfyflex", "wallonia")
    entry = make_entry(supplier=tup[0], contract=tup[1], region=tup[2])
    card = make_snapshot(energy=VariableRates(current=0.24, quarter_indexed=True))
    own = AsyncMock(return_value=card)
    settle = AsyncMock(return_value=replace(card, provisional=True))
    extractor = replace(
        make_stub_extractor(),
        id=tup[0],
        fetch_for_month=own,
        settle_month=settle,
        settles_on_next_card=True,
    )
    archive = AsyncMock(side_effect=TimeoutError)
    october = date(2026, 10, 1)
    with patch.object(sm, "_archived_card_from_github", archive):
        for day in range(1, 5):
            got = await sm.month_card(hass, None, extractor, *tup[1:], october, entry)  # type: ignore[arg-type]
            assert got is not None and got.provisional
            assert archive.await_count == settle.await_count == day
            freezer.tick(timedelta(hours=25))
    own.assert_awaited_once()


@pytest.mark.parametrize("box_off", [False, True])
@pytest.mark.parametrize("in_place", [False, True])
@pytest.mark.freeze_time("2026-11-01 10:00:00+01:00")
async def test_a_month_settled_on_one_leg_keeps_it(
    hass: HomeAssistant, freezer: Any, in_place: bool, box_off: bool
) -> None:
    """November's BasicFlex card settles October's feed-in at 7,24 c/kWh and
    names no index for its energy. With the archive silent the feed-in stayed at
    the 6,38 c/kWh October's own card had estimated, for good where the box had
    been unticked, and one failed read took it back there."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("luminus", "luminus_basicflex", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )

    def october(
        label: str, *, energy: float | None = None, feed_in: float | None = None
    ) -> SupplierSnapshot:
        """October's card with each leg at the index it settled at, if any."""
        return make_snapshot(
            publication_label=label,
            energy=VariableRates(
                current=0.1972 if energy is None else 0.23,
                month_indexed=True,
                index_realised=energy,
            ),
            injection=InjectionRates(
                current=0.0638 if feed_in is None else 0.07241,
                month_indexed=True,
                index_realised=feed_in,
            ),
        )

    source = AsyncMock(return_value=replace(october("own"), provisional=True))
    extractor = replace(
        make_stub_extractor(),
        id=tup[0],
        fetch_for_month=AsyncMock() if in_place else source,
        settle_month=source if in_place else None,
        settles_on_next_card=True,
    )
    archive = AsyncMock(
        return_value=sm.ArchivedCard(
            october("archive"), read_by_ocr=False, captured_live=True
        )
    )
    entry = on

    async def billed() -> tuple[float | None, float | None, bool]:
        got = await sm.month_card(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            *tup[1:],
            date(2026, 10, 1),
            entry,
        )
        assert got is not None and isinstance(got.energy, VariableRates)
        assert got.injection is not None
        freezer.tick(timedelta(hours=25))
        return got.energy.current, got.injection.current, got.provisional

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await billed() == (0.1972, 0.0638, True)
        # The next card is out, and says nothing of the energy.
        answers, archive.side_effect = archive.side_effect, TimeoutError
        if box_off:
            entry = off
        source.return_value = replace(october("own", feed_in=0.17419), provisional=True)
        assert await billed() == (0.1972, 0.07241, True)
        # The archive is back with the card it caught, and Luminus is away.
        archive.side_effect, source.side_effect = answers, TimeoutError
        assert await billed() == (0.1972, 0.07241, True)
        source.side_effect = None
        source.return_value = october("own", energy=0.17, feed_in=0.17419)
        assert await billed() == (0.23, 0.07241, False)
        assert await billed() == (0.23, 0.07241, False)


@pytest.mark.freeze_time("2026-12-10 10:00:00+01:00")
async def test_the_archives_card_stays_until_the_suppliers_own_is_settled(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The archive had given November's card when its box was unticked. Asked
    each day for what the month settled at, the supplier's copy took its place
    on the second one, with the estimate still on it. Settled it does, and from
    then on the supplier alone is asked for the month."""
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("mega", "mega_smart_flex", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )

    def november(source: str, index: float | None = None) -> SupplierSnapshot:
        return make_snapshot(
            publication_label=source,
            energy=VariableRates(
                current=0.13, month_indexed=True, index_realised=index
            ),
        )

    own = AsyncMock(return_value=replace(november("Mega"), provisional=True))
    extractor = replace(
        make_stub_extractor(), id="mega", fetch_for_month=own, settles_on_next_card=True
    )
    caught = sm.ArchivedCard(november("archive"), read_by_ocr=False, captured_live=True)
    archive = AsyncMock(return_value=caught)

    async def billed(entry: MockConfigEntry) -> tuple[str, int, int]:
        got = await sm.month_card(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            *tup[1:],
            date(2026, 11, 1),
            entry,
        )
        assert got is not None
        freezer.tick(timedelta(hours=25))
        return got.publication_label, archive.await_count, own.await_count

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await billed(on) == ("archive", 1, 1)
        assert await billed(off) == ("archive", 1, 2)
        assert await billed(off) == ("archive", 1, 3)
        # A day it is not listed, which settles nothing.
        own.return_value = None
        assert await billed(off) == ("archive", 1, 4)
        own.return_value = november("Mega", 0.1)
        assert await billed(off) == ("Mega", 1, 5)
        assert await billed(off) == ("Mega", 1, 5)
        # The refresh action.
        recall_monthly_rows(hass, tup)
        assert await billed(off) == ("Mega", 1, 6)


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("offered", [False, True])
@pytest.mark.freeze_time("2026-12-26 10:00:00+01:00")
async def test_an_older_parsers_reading_is_not_kept_without_the_archive(
    hass: HomeAssistant, freezer: Any, offered: bool, restarted: bool
) -> None:
    """The day after an update the archive still holds what the older parser
    read. Its box unticked before the next one, a home kept that for good: on
    OCTA+'s Smart Variable the eleven months of 2026 billed 522 EUR for 543. The
    supplier is asked instead, and where it has no card the reading stays, to
    be asked for again. It stays while the archive is only away as well."""
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("octaplus", "octaplus_smartvariable", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    october = date(2026, 10, 1)
    older = replace(make_snapshot(publication_label="older"), provisional=True)
    archive = AsyncMock(
        return_value=sm.ArchivedCard(older, read_by_ocr=False, parsed_before=True)
    )
    own = AsyncMock(
        return_value=make_snapshot(publication_label="own") if offered else None
    )
    extractor = replace(make_stub_extractor(), id=tup[0], fetch_for_month=own)

    async def billed(entry: Any) -> tuple[str, bool]:
        got = await sm.month_card(hass, None, extractor, *tup[1:], october, entry)  # type: ignore[arg-type]
        assert got is not None
        freezer.tick(timedelta(hours=25))
        return got.publication_label, got.provisional

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await billed(on) == ("older", True)
        archive.side_effect = TimeoutError
        assert await billed(on) == ("older", True)
        assert own.await_count == 0
        for asked in (1, 2):
            if restarted:
                blob = rows.monthly_rows_to_store(hass, *tup, [october])
                sm._monthly_snapshots(hass).clear()
                sm._monthly_sources(hass).clear()
                assert rows.restore_monthly_rows(hass, *tup, blob) == 1
            assert await billed(off) == (("own", False) if offered else ("older", True))
            assert own.await_count == (1 if offered else asked)
    assert archive.await_count == 2


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("archived", ["away", "no card", "unsettled"])
@pytest.mark.parametrize("box", ["on", "off", "unticked", "one of two"])
@pytest.mark.freeze_time("2026-12-01 00:40:00+01:00")
async def test_the_refresh_action_asks_the_supplier_for_its_own_card_again(
    hass: HomeAssistant, freezer: Any, box: str, archived: str, restarted: bool
) -> None:
    """Bolt put November's Fixe Pro card up again on 1 December, at 11,99 a
    month for 5,99. A home that had read the first one off Bolt, because the
    archive did not answer, had no card or held an estimate, and unticked its
    box since, kept it for good, the refresh action included: 87 EUR a year
    under the contract."""
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("bolt", "bolt_pro_fix", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    november = date(2026, 11, 1)

    def card(label: str, index: float | None = 0.1) -> SupplierSnapshot:
        return make_snapshot(
            publication_label=label,
            energy=VariableRates(
                current=0.13, month_indexed=True, index_realised=index
            ),
        )

    own = AsyncMock(return_value=card("first"))
    extractor = replace(
        make_stub_extractor(), id=tup[0], fetch_for_month=own, settles_on_next_card=True
    )
    estimate = sm.ArchivedCard(
        card("archive", None), read_by_ocr=False, captured_live=True
    )
    archive = AsyncMock(
        side_effect=TimeoutError if archived == "away" else None,
        return_value=estimate if archived == "unsettled" else None,
    )

    async def billed(*entries: Any) -> str:
        """Whose card bills the month for the last of them, a day on."""
        if restarted:
            blob = rows.monthly_rows_to_store(hass, *tup, [november])
            sm._monthly_snapshots(hass).clear()
            sm._monthly_sources(hass).clear()
            assert rows.restore_monthly_rows(hass, *tup, blob) == len(blob)
        label = ""
        for entry in entries:
            got = await sm.month_card(
                hass,
                None,  # type: ignore[arg-type]
                extractor,
                *tup[1:],
                november,
                entry,
            )
            assert got is not None
            label = got.publication_label
        freezer.tick(timedelta(hours=25))
        return label

    first, then = {
        "on": ((on,), (on,)),
        "off": ((off,), (off,)),
        "unticked": ((on,), (off,)),
        "one of two": ((off, on), (off, on)),
    }[box]
    with patch.object(sm, "_archived_card_from_github", archive):
        assert await billed(*first) == "first"
        asked = own.await_count
        own.return_value = card("corrected")
        # A closed month's card is not asked for again by itself.
        for _ in range(2):
            assert await billed(*then) == "first"
        assert own.await_count == asked
        recall_monthly_rows(hass, tup)
        assert await billed(*then) == "corrected"
        # Bolt has it no more. That is an answer, not asked for every hour.
        own.return_value = None
        recall_monthly_rows(hass, tup)
        assert await billed(*then) == "corrected"
        asked = own.await_count
        for _ in range(2):
            assert await billed(*then) == "corrected"
        if archived != "unsettled":
            assert own.await_count == asked


@pytest.mark.parametrize("box_off", [False, True])
@pytest.mark.freeze_time("2026-11-30 21:00:00+01:00")
async def test_a_refresh_on_the_last_evening_does_not_close_the_month(
    hass: HomeAssistant, freezer: Any, box_off: bool
) -> None:
    """The refresh action pressed at 21:00 on 30 November, Bolt away: the row it
    asks for again no longer says it was read while the month ran, and passed
    for the closed month's card for good, though Bolt put another up on the 1st.
    """
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("bolt", "bolt_pro_fix", "wallonia")
    entry = make_entry(
        supplier=tup[0], contract=tup[1], region=tup[2], card_archive=not box_off
    )
    own = AsyncMock(return_value=make_snapshot(publication_label="first"))
    extractor = replace(make_stub_extractor(), id=tup[0], fetch_for_month=own)

    async def billed() -> str:
        got = await sm.month_card(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            *tup[1:],
            date(2026, 11, 1),
            entry,
        )
        assert got is not None
        freezer.tick(timedelta(hours=2))
        return got.publication_label

    with patch.object(
        sm, "_archived_card_from_github", AsyncMock(side_effect=TimeoutError)
    ):
        assert await billed() == "first"
        recall_monthly_rows(hass, tup)
        own.side_effect = TimeoutError
        # At 23:00 and at 01:00.
        assert await billed() == "first"
        assert await billed() == "first"
        own.side_effect = None
        own.return_value = make_snapshot(publication_label="corrected")
        assert await billed() == "corrected"


@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_supplier_is_asked_once_for_a_month_the_archive_does_not_give(
    hass: HomeAssistant, freezer: Any
) -> None:
    """GitHub blocked for good: the supplier's copy of every closed month was
    downloaded again every day, on a Mega contract 424 requests a day. The
    archive alone is asked again, by the entry that may, and the one that may
    not leaves the copy too."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("mega", "mega_cosy_fixed", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    own = AsyncMock(return_value=make_snapshot(publication_label="Mega's"))
    extractor = replace(
        make_stub_extractor(), id="mega", fetch_for_month=own, settles_on_next_card=True
    )
    archive = AsyncMock(side_effect=TimeoutError)
    with patch.object(sm, "_archived_card_from_github", archive):
        for day in range(1, 5):
            for entry in (off, on):
                got = await sm.month_card(
                    hass,
                    None,  # type: ignore[arg-type]
                    extractor,
                    *tup[1:],
                    date(2026, 10, 1),
                    entry,
                )
                assert got is not None and got.publication_label == "Mega's"
            assert (archive.await_count, own.await_count) == (day, 1)
            freezer.tick(timedelta(hours=25))


@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_settled_month_does_not_go_back_to_an_estimate(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Eneco settles a month on its next card, and the archive caught the
    month's own while it ran. Settled by Eneco while the archive was down, the
    month went back to that estimate for a day when Eneco was down in turn: a
    feed-in of 6,38 c/kWh for the 8,06 settled in August 2026."""
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("eneco", "eneco_fix", "flanders")
    entry = make_entry(supplier=tup[0], contract=tup[1], region=tup[2])

    def november(source: str, index: float | None) -> SupplierSnapshot:
        return make_snapshot(
            publication_label=source,
            energy=VariableRates(
                current=0.13, month_indexed=True, index_realised=index
            ),
        )

    own = AsyncMock(return_value=replace(november("Eneco", None), provisional=True))
    extractor = replace(
        make_stub_extractor(),
        id="eneco",
        fetch_for_month=own,
        settles_on_next_card=True,
    )
    caught = sm.ArchivedCard(
        november("archive", None), read_by_ocr=False, captured_live=True
    )
    archive = AsyncMock(return_value=caught)

    async def billed() -> tuple[str, bool, int, int]:
        """Whose card bills the month a day on, whether it is settled, and how
        often each has been asked."""
        freezer.tick(timedelta(hours=25))
        got = await sm.month_card(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            *tup[1:],
            date(2026, 11, 1),
            entry,
        )
        assert got is not None and isinstance(got.energy, VariableRates)
        settled = got.energy.index_realised is not None
        return got.publication_label, settled, archive.await_count, own.await_count

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await billed() == ("archive", False, 1, 1)
        # The archive away, Eneco is asked until its next card is out.
        archive.side_effect = TimeoutError
        assert await billed() == ("archive", False, 2, 2)
        own.return_value = november("Eneco", 0.1)
        assert await billed() == ("Eneco", True, 3, 3)
        assert await billed() == ("Eneco", True, 4, 3)
        archive.side_effect, own.side_effect = None, TimeoutError
        assert await billed() == ("Eneco", True, 5, 4)
        own.side_effect = None
        assert await billed() == ("Eneco", True, 6, 5)
        # Answered by both, and kept.
        assert await billed() == ("Eneco", True, 6, 5)
        # The refresh action, Eneco down once more: asked again the next day.
        recall_monthly_rows(hass, tup)
        own.side_effect = TimeoutError
        assert await billed() == ("Eneco", True, 7, 6)
        own.side_effect = None
        assert await billed() == ("Eneco", True, 8, 7)
        assert await billed() == ("Eneco", True, 8, 7)
        # A row put right in the archive, with no index to settle on, is taken.
        recall_monthly_rows(hass, tup)
        corrected = make_snapshot(
            publication_label="corrected", energy=VariableRates(current=0.14)
        )
        archive.return_value = replace(caught, snapshot=corrected)
        assert await billed() == ("corrected", False, 9, 7)


@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_an_entry_takes_the_card_its_sibling_read_while_it_waited(
    hass: HomeAssistant,
) -> None:
    """Both entries read the month as Home Assistant starts, the archive down.
    The one with the box off got the supplier's card, which then failed for
    the other: that one billed the month on the current card."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("luminus", "luminus_comfy", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    own = AsyncMock(side_effect=[make_snapshot(publication_label="own"), TimeoutError])

    async def later(*_args: Any) -> SupplierSnapshot:
        await asyncio.sleep(0)
        card: SupplierSnapshot = await own()
        return card

    extractor = replace(make_stub_extractor(), id=tup[0], fetch_for_month=later)
    with patch.object(
        sm, "_archived_card_from_github", AsyncMock(side_effect=TimeoutError)
    ):
        cards = await asyncio.gather(
            *(
                sm.month_card(hass, None, extractor, *tup[1:], date(2026, 9, 1), entry)  # type: ignore[arg-type]
                for entry in (off, on)
            )
        )
    assert [card and card.publication_label for card in cards] == ["own", "own"]


@pytest.mark.parametrize("recalled", [False, True])
@pytest.mark.freeze_time("2026-12-24 09:00:00+01:00")
async def test_a_restart_in_an_outage_keeps_the_credit_of_a_month_with_no_card(
    hass: HomeAssistant, freezer: Any, recalled: bool
) -> None:
    """Frank sold no JN card in March 2026, so a contract signed then is
    credited what today's card grants. Restarted while nobody answered, a day
    or more after that was last looked up or after the refresh action, the
    entry forgot it had been: the credit, 22 EUR, went until they answered."""
    from custom_components.be_electricity_prices import cohort
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("frank", "frank_variable_jn", "flanders")
    entry = make_entry(
        supplier=tup[0],
        contract=tup[1],
        region=tup[2],
        contract_start_date="2026-03-12",
    )
    own = AsyncMock(return_value=None)
    extractor = replace(make_stub_extractor(), id=tup[0], fetch_for_month=own)
    today = make_snapshot(supplier=tup[0], contract=tup[1], welcome_credit_eur=27.96)
    archive = _archive_holding({})

    async def credit() -> float | None:
        card = await cohort.signing_month_snapshot(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            *tup[1:],
            entry,
            today,
        )
        return card.welcome_credit_eur

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await credit() == 27.96
        freezer.tick(timedelta(hours=1 if recalled else 26))
        archive.side_effect = own.side_effect = TimeoutError
        if recalled:
            recall_monthly_rows(hass, tup)
        blob = rows.monthly_rows_to_store(hass, *tup, [date(2026, 3, 1)])
        _monthly_snapshots(hass).clear()
        _monthly_fetched_at(hass).clear()
        assert rows.restore_monthly_rows(hass, *tup, blob) == 1
        assert await credit() == 27.96
        assert archive.await_count == own.await_count == 2


@pytest.mark.parametrize("later_first", [False, True])
@pytest.mark.parametrize("later", ["corrected", None])
@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_restart_brings_back_the_card_read_last(
    hass: HomeAssistant, later: str | None, later_first: bool
) -> None:
    """The entries of one contract each store the months they share. One had
    March's card read again after a correction; the other had not saved since
    when Home Assistant restarted, and loading first it brought the old card
    back for good. A "no card" takes no card's place, whichever is later. The
    first card was read without the archive, and what says so goes with it."""
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices.snapshot_store import (
        SUPPLIER,
        RowSource,
        _monthly_sources,
    )

    tup = ("luminus", "luminus_comfy", "wallonia")
    march = (*tup, "2026-03")
    unasked = _monthly_sources(hass)[march] = RowSource(SUPPLIER, asked=False)
    blobs = []
    for day, label in ((1, "first"), (2, later)):
        _monthly_snapshots(hass)[march] = (
            None if label is None else make_snapshot(publication_label=label)
        )
        _monthly_fetched_at(hass)[march] = datetime(2026, 12, day, tzinfo=UTC)
        blobs.append(rows.monthly_rows_to_store(hass, *tup, [date(2026, 3, 1)]))
        _monthly_sources(hass).clear()
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    for blob in reversed(blobs) if later_first else blobs:
        rows.restore_monthly_rows(hass, *tup, blob)
    card = _monthly_snapshots(hass)[march]
    assert card is not None and card.publication_label == (later or "first")
    assert _monthly_fetched_at(hass)[march].day == (2 if later else 1)
    assert (_monthly_sources(hass)[march] == unasked) is (later is None)


@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_card_asked_again_in_vain_survives_a_restart(
    hass: HomeAssistant,
) -> None:
    """The refresh action asks for every month once more, no read succeeds and
    Home Assistant restarts. A card still waiting on the index of the next one
    was not in the store: its month was billed on the current card until a read
    came through."""
    from custom_components.be_electricity_prices import snapshot_month_rows as rows
    from custom_components.be_electricity_prices import snapshot_months as sm
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("dots", "dots_variable", "wallonia")
    entry = make_entry(supplier=tup[0], contract=tup[1], region=tup[2])
    extractor = replace(make_stub_extractor(), id="dots")
    november = date(2026, 11, 1)
    waiting = replace(make_snapshot(publication_label="november"), provisional=True)
    archive = _archive_holding({november: waiting})

    async def card() -> str | None:
        got = await sm.month_card(hass, None, extractor, *tup[1:], november, entry)  # type: ignore[arg-type]
        return None if got is None else got.publication_label

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await card() == "november"
        archive.side_effect = TimeoutError
        blob = rows.monthly_rows_to_store(hass, *tup, [november])
        recall_monthly_rows(hass, tup)
        # Another entry on the contract is reloaded before the answer.
        rows.restore_monthly_rows(hass, *tup, blob)
        assert await card() == "november"
        assert archive.await_count == 2
        blob = rows.monthly_rows_to_store(hass, *tup, [november])
        sm._monthly_snapshots(hass).clear()
        sm._monthly_fetched_at(hass).clear()
        sm._monthly_failed_fetches(hass).clear()
        assert rows.restore_monthly_rows(hass, *tup, blob) == 1
        assert await card() == "november"
    # And it is still asked for at once.
    assert archive.await_count == 3


@pytest.mark.parametrize("down", [False, True])
@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_an_entry_without_the_archive_does_not_unsay_its_no_card(
    hass: HomeAssistant, freezer: Any, down: bool
) -> None:
    """Neither the archive nor the supplier has August's card, so a contract
    signed on it is credited the current one's. The next day the entry with the
    box off asks its supplier again, for nothing or in vain, while the archive
    does not answer: the other entry lost its credit until it did."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("bolt", "bolt_variable", "flanders")
    off, on = (
        make_entry(
            supplier=tup[0],
            contract=tup[1],
            region=tup[2],
            dso="fluvius_antwerpen",
            card_archive=may_ask,
        )
        for may_ask in (False, True)
    )
    supplier = AsyncMock(return_value=None)
    extractor = replace(make_stub_extractor(), id="bolt", fetch_for_month=supplier)
    august = date(2026, 8, 1)
    archive = _archive_holding({})

    async def card(entry: Any) -> Any:
        return await sm.month_card(hass, None, extractor, *tup[1:], august, entry)  # type: ignore[arg-type]

    with patch.object(sm, "_archived_card_from_github", archive):
        assert await card(on) is None
        assert sm.month_card_cached(hass, *tup, august, on)
        freezer.tick(timedelta(hours=25))
        archive.side_effect = OSError
        supplier.side_effect = OSError if down else None
        for _ in range(2):
            assert await card(off) is None
            assert await card(on) is None
            assert sm.month_card_cached(hass, *tup, august, on)
        # Asked once more by each, then not before the failure marker is out.
        assert archive.await_count == 2
        assert supplier.await_count == 3
        freezer.tick(timedelta(minutes=31))
        found = make_snapshot(publication_label="found")
        archive.side_effect = _archive_holding({august: found}).side_effect
        assert await card(off) is None
        assert (await card(on)).publication_label == "found"


@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_supplier_that_fails_keeps_no_other_entry_from_the_archive(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The supplier refuses every month and the archive holds them all. The
    entry with the box off comes first and fails: the other waited half an hour
    before it asked, by which time the first had failed again, and billed its
    year on the current card."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("bolt", "bolt_variable", "flanders")
    off, on = (
        make_entry(
            supplier=tup[0],
            contract=tup[1],
            region=tup[2],
            dso="fluvius_antwerpen",
            card_archive=may_ask,
        )
        for may_ask in (False, True)
    )
    supplier = AsyncMock(side_effect=OSError)
    extractor = replace(make_stub_extractor(), id="bolt", fetch_for_month=supplier)
    august = date(2026, 8, 1)
    held = _archive_holding({august: make_snapshot(publication_label="archive")})
    archive = AsyncMock(side_effect=OSError)

    async def card(entry: Any) -> Any:
        return await sm.month_card(hass, None, extractor, *tup[1:], august, entry)  # type: ignore[arg-type]

    with patch.object(sm, "_archived_card_from_github", archive):
        for _ in range(2):
            assert await card(off) is None
            assert await card(on) is None
            assert sm.month_card_failed(hass, *tup, august)
        # Each failed once, and waits.
        assert archive.await_count == 1
        assert supplier.await_count == 2
        freezer.tick(timedelta(minutes=31))
        archive.side_effect = held.side_effect
        assert await card(off) is None
        assert (await card(on)).publication_label == "archive"
        assert (await card(off)).publication_label == "archive"
    assert not sm.month_card_failed(hass, *tup, august)
    assert not sm._monthly_failed_fetches(hass)


@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_an_entry_without_the_archive_leaves_the_card_another_found_there(
    hass: HomeAssistant, freezer: Any
) -> None:
    """November's card was read by an older parser, so it is asked for again
    after a day. The entry with the box off has nobody to ask then, and put
    "no card" over it: billed on December's card for that tick, and so was the
    entry that found it for as long as the archive could not be reached."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    tup = ("dots", "dots_variable", "wallonia")
    off, on = (
        make_entry(
            supplier=tup[0], contract=tup[1], region=tup[2], card_archive=may_ask
        )
        for may_ask in (False, True)
    )
    extractor = replace(make_stub_extractor(), id="dots")
    november = date(2026, 11, 1)
    held = replace(make_snapshot(publication_label="held"), provisional=True)
    archive = _archive_holding({november: held})

    async def card(entry: Any) -> Any:
        return await sm.month_card(hass, None, extractor, *tup[1:], november, entry)  # type: ignore[arg-type]

    with patch.object(sm, "_archived_card_from_github", archive):
        assert (await card(on)).publication_label == "held"
        freezer.tick(timedelta(hours=25))
        archive.side_effect = OSError("no route")
        assert (await card(off)).publication_label == "held"
        assert (await card(on)).publication_label == "held"
        assert archive.await_count == 2


@pytest.mark.freeze_time("2026-12-24 10:00:00+01:00")
async def test_a_running_month_no_longer_offered_is_billed_on_the_current_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The supplier's lookup had December's card yesterday and has none today:
    the live card is December's too, and newer than the one held."""
    from custom_components.be_electricity_prices import snapshot_months as sm

    lookup = AsyncMock(return_value=make_snapshot(publication_label="yesterday's"))
    extractor = replace(make_stub_extractor(), fetch_for_month=lookup)
    entry = make_entry(card_archive=False)
    args = (extractor, "stub", "flanders", date(2026, 12, 1), entry)
    assert await sm.month_card(hass, None, *args) is not None  # type: ignore[arg-type]
    freezer.tick(timedelta(hours=25))
    lookup.return_value = None
    assert await sm.month_card(hass, None, *args) is None  # type: ignore[arg-type]


async def test_a_card_that_could_not_be_read_is_not_parsed_again_every_hour(
    hass: HomeAssistant,
) -> None:
    """The probe says the card has not changed, so the same layout fails the
    same way: it is read again only every six hours, as soon as the probe key
    moves, or when a refresh is forced. A network failure is not remembered."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.snapshot_store import (
        _SharedSnapshot,
        fetch_shared,
    )

    fetches = 0
    probe_answer = "etag-NEW"
    error = ExtractorError("energy price not found on card")

    async def probe(*_args: Any) -> str:
        return probe_answer

    async def fetch(*_args: Any) -> SupplierSnapshot:
        nonlocal fetches
        fetches += 1
        raise error

    extractor = SimpleNamespace(id="bolt", probe=probe, fetch=fetch)
    held = _SharedSnapshot(make_snapshot(), dt_util.utcnow(), "etag-OLD")
    start = dt_util.utcnow()

    async def tick(hours: float, *, force: bool = False) -> str:
        with patch(
            "custom_components.be_electricity_prices.snapshot_store.dt_util.utcnow",
            return_value=start + timedelta(hours=hours),
        ):
            result = await fetch_shared(
                hass,
                None,  # type: ignore[arg-type]
                extractor,  # type: ignore[arg-type]
                "bolt_variable",
                "flanders",
                supplier="bolt",
                local=held,
                force=force,
            )
        return result.source

    sources = [await tick(hour) for hour in range(24)]
    assert fetches == 4  # hours 0, 6, 12 and 18
    assert sources.count("backoff") == 20
    # A new card behind a new key is read at once.
    probe_answer = "etag-NEWER"
    await tick(24)
    assert fetches == 5
    # The refresh service reads it whatever the key.
    await tick(24.5, force=True)
    assert fetches == 6
    # A transient failure says nothing about the card behind a new key: it is
    # asked again once the ordinary five-minute backoff has passed.
    probe_answer = "etag-NEWEST"
    error = ExtractorError("network error fetching https://card.test: TimeoutError")
    await tick(25)
    await tick(26)
    assert fetches == 8
    # Nor does a card with no text layer: it fails before any parse, and the
    # archive's OCR reading is only adopted on a download that fails this way,
    # so it is asked again on the next tick.
    probe_answer = "etag-IMAGE"
    error = CardNotReadableError("the card is an image with no text layer")
    await tick(27)
    await tick(28)
    assert fetches == 10


async def test_the_refresh_service_is_not_dropped_behind_a_long_tick(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The debouncer drops a request whose cooldown ends while a tick still
    holds its lock, so the refresh service asked during a long card parse did
    nothing until the next hourly tick. It now runs once that tick is done."""
    from tests.harness import async_fire_time_changed

    entry = make_entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    release = asyncio.Event()
    runs = 0

    async def _body() -> Any:
        nonlocal runs
        runs += 1
        if runs == 1:
            await release.wait()
        return None

    coord._async_update_data = _body  # type: ignore[method-assign]
    tick = hass.async_create_task(coord.async_refresh())
    await asyncio.sleep(0)
    await coord.async_force_refresh()
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass, dt_util.utcnow())
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()
    await tick
    await hass.async_block_till_done()
    assert runs == 2
    # The second run leaves the debouncer's cooldown running; an unload
    # stops it.
    await coord.async_shutdown()


async def test_billed_peak_floors_at_the_minimum_fluvius_publishes(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The floor is read off the year's Fluvius sheet, so a sheet stating a
    higher minimum contribution moves the billed peak with it."""
    from custom_components.be_electricity_prices import fluvius

    freezer.move_to("2026-05-11 12:00:00+02:00")
    entity_id = "sensor.house_power"
    entry = _flanders_sensor_entry(entity_id)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    hass.states.async_set(entity_id, "1.0", {"unit_of_measurement": "kW"})
    await coord._track_monthly_peak()
    assert coord._billed_peak_kw() == pytest.approx(2.5)

    fluvius._cache[2026] = fluvius.SheetTerms(0.3276168, 3.0)
    assert coord._billed_peak_kw() == pytest.approx(3.0)
