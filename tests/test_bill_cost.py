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

"""The bill_cost action: a closed run of days priced as one window of the
year-to-date bill (``bill_cost.py``)."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    backfill_window,
    bill_check,
    bill_cost,
    cohort,
    coordinator_profiles,
    cwape,
    energy_meters,
    ytd_cost,
)
from custom_components.be_electricity_prices.const import (
    CONF_PREVIOUS_CONTRACTS,
    DOMAIN,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    InjectionRates,
    SpotMonthlyRates,
    TimeOfUseRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.eneco import parse_snapshot
from tests import fixture_text, make_entry, make_snapshot, make_stub_extractor
from tests.harness import MockConfigEntry
from tests.test_eneco import _archived_text

SNAP = make_snapshot(energy=FixedRates(single=0.30))
INDEXED = VariableRates(
    current=0.20, formula_factor=1.0, formula_base=0.02, index_realised=0.10
)

# December 2025 banks 5 kWh a day; January 2026 draws 10 kWh a day.
DECEMBER = date(2025, 12, 1)
JANUARY = date(2026, 1, 1)
LAST = date(2026, 1, 31)


async def _daily(_h: Any, entity_id: str, start: date, end: date) -> dict[date, float]:
    out: dict[date, float] = {}
    day = max(start, DECEMBER)
    while day <= min(end, LAST):
        december = day < JANUARY
        if entity_id == "sensor.cons":
            out[day] = 5.0 if december else 10.0
        elif entity_id == "sensor.inj":
            out[day] = 10.0 if december else 0.0
        day += timedelta(days=1)
    return out


async def _entry(hass: HomeAssistant, **extra: Any) -> MockConfigEntry:
    from custom_components.be_electricity_prices import async_setup

    assert await async_setup(hass, {})
    data: dict[str, Any] = {
        "solar_regime": "compensation",
        "solar_kva": 4.0,
        "consumption_kwh": "sensor.cons",
        "injection_kwh": "sensor.inj",
    }
    entry = make_entry(**(data | extra))
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._set_snapshot(SNAP)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = coordinator
    return entry


@contextmanager
def _offline(
    curves: Mapping[int, dict[tuple[int, int, int], float] | None],
) -> Iterator[Any]:
    """No network: the stub supplier, the sheets and the profiles held, the
    load curve of each year ``curves`` gives."""
    holds: list[int] = []

    async def spots(coordinator: Any, *_a: Any) -> Any:
        holds.append(coordinator._spot_prune_holds)
        return {}, {}

    async def curve(_self: Any, year: int, _blend: str) -> Any:
        return curves.get(year), year in curves

    sheets = AsyncMock()
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(bill_cost, "get_extractor", return_value=make_stub_extractor()),
        patch.object(bill_cost, "_ensure_dynamic_spots", new=spots),
        patch.object(bill_cost, "ensure_year_sheets", new=sheets),
        patch.object(bill_check, "month_card", AsyncMock(return_value=SNAP)),
        patch.object(BePricesCoordinator, "_ensure_rlp_weights", AsyncMock()),
        patch.object(BePricesCoordinator, "rlp_year_curve", new=curve),
    ):
        yield holds, sheets


async def _cost(
    hass: HomeAssistant, entry_id: str, start: str, end: str, user: str | None = None
) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN,
        "bill_cost",
        {"entry_id": entry_id, "start": start, "end": end},
        blocking=True,
        return_response=True,
        context=Context(user_id=user),
    )
    assert isinstance(response, dict)
    return response


def _walk(hass: HomeAssistant, entry: MockConfigEntry, **window: Any) -> Any:
    return ytd_cost._compute_current_year_cost(
        hass,
        cast(aiohttp.ClientSession, None),
        make_stub_extractor(),
        SNAP,
        entry,
        **window,
    )


@pytest.mark.parametrize("flemish", [True, False])
async def test_a_flemish_bill_takes_each_months_own_peak(
    hass: HomeAssistant, freezer: Any, flemish: bool
) -> None:
    """#203: each closed month of the bill is held against the mean Fluvius
    billed it on, which the coordinator keeps per month, and a bill outside
    Flanders is handed none."""
    freezer.move_to("2026-02-10 12:00:00+01:00")
    seen: list[Any] = []

    async def _capture(*_a: Any, **kwargs: Any) -> float:
        seen.append(kwargs["monthly_peaks"])
        return 100.0

    peaks = {"2026-01-01": 3.4}
    extra = (
        {"region": "flanders", "dso": "fluvius_antwerpen", "solar_regime": "none"}
        if flemish
        else {}
    )
    entry = await _entry(hass, **extra)
    with (
        _offline({}),
        patch.object(bill_cost, "_compute_current_year_cost", new=_capture),
        patch.object(entry.runtime_data, "_billed_peaks_by_month", return_value=peaks),
    ):
        await _cost(hass, entry.entry_id, "2026-01-01", "2026-01-31")
    assert seen == [peaks if flemish else None]


async def test_a_past_bill_names_the_peak_it_was_billed_on(
    hass: HomeAssistant, freezer: Any
) -> None:
    """#240: every period asked for answered today's mean as its peak, though
    the capacity charge beside it was billed on the month's own. A month
    whose twelve peaks are not all held is billed on today's mean, and says
    that."""
    freezer.move_to("2026-02-10 12:00:00+01:00")
    entry = await _entry(
        hass,
        region="flanders",
        dso="fluvius_antwerpen",
        solar_regime="none",
        capacity_mode="sensor",
    )
    snap = make_snapshot(
        energy=FixedRates(single=0.30),
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.05, transport=0.0, capacity_eur_per_kw_year=52.0
            )
        },
    )
    coordinator = entry.runtime_data
    coordinator._set_snapshot(snap)
    # 3 kW all through 2024, 9 kW since.
    coordinator._peak_history = {
        f"{year}-{month:02d}-01": kw
        for year, kw in ((2024, 3.0), (2025, 9.0))
        for month in range(1, 13)
    } | {"2026-01-01": 9.0}
    coordinator._peak_month = date(2026, 2, 1)
    coordinator._peak_kw = 9.0
    assert coordinator._billed_peak_kw() == 9.0
    with (
        _offline({}),
        patch.object(bill_check, "month_card", AsyncMock(return_value=snap)),
    ):
        for start, end, kw in (
            ("2024-12-01", "2024-12-31", 3.0),
            ("2025-01-01", "2025-01-31", (11 * 3.0 + 9.0) / 12),
            ("2024-12-01", "2025-01-31", (3.0 + (11 * 3.0 + 9.0) / 12) / 2),
            ("2026-01-01", "2026-01-31", 9.0),
            # January to November 2024 held, and not December 2023.
            ("2024-11-01", "2024-11-30", 9.0),
        ):
            got = await _cost(hass, entry.entry_id, start, end)
            said = got["breakdown"]
            assert said["billed_peak_kw"] == pytest.approx(kw, abs=1e-4), start
            assert said["capacity_ytd_eur"] == pytest.approx(
                52.0
                * sum(
                    kw / (366 if day.year == 2024 else 365)
                    for day in (
                        date.fromisoformat(start) + timedelta(days=n)
                        for n in range(got["days"])
                    )
                ),
                abs=0.02,
            ), start


async def test_a_bill_across_new_year_nets_once(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    """The surplus December banked pays for January, as the readout closing
    the bill settles it: one window, not a year each, and the day-ahead the
    walk reads is held from the prune while it runs. Offline, no load curve
    is held for either year, so the net is spread as metered and the answer
    names both years and is not covered."""
    freezer.move_to("2026-03-20 12:00:00+01:00")
    entry = await _entry(hass)
    with _offline({}) as (holds, sheets):
        got = await _cost(
            hass, entry.entry_id, "2025-12-01", "2026-01-31", hass_admin_user.id
        )
        whole = await _walk(
            hass, entry, window_start_override=DECEMBER, window_end=LAST
        )
        split = await _walk(
            hass, entry, window_start_override=DECEMBER, window_end=date(2025, 12, 31)
        ) + await _walk(hass, entry, window_start_override=JANUARY, window_end=LAST)
    assert got["cost"] == round(whole, 2)
    # 155 kWh banked in December, worth 0,30 EUR/kWh of energy at least.
    assert split - whole > 40.0
    assert got["covered"] is False
    assert got["profiles_not_read"] == ["load 2025", "load 2026"]
    assert got["days"] == 62
    assert got["load_profile"] is False
    assert holds == [1]
    assert entry.runtime_data._spot_prune_holds == 0
    sheets.assert_awaited_once()
    assert sheets.await_args.args[3] == [2025, 2026]


async def test_each_hour_is_weighted_on_its_own_years_curve(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    freezer.move_to("2026-03-20 12:00:00+01:00")
    entry = await _entry(hass)
    flat = {
        (m, d, h): 1.0 for m in range(1, 13) for d in range(1, 32) for h in range(24)
    }
    curves = {2025: flat, 2026: {key: 2.0 for key in flat}}
    seen: dict[str, Any] = {}
    walk = ytd_cost._compute_current_year_cost

    async def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return await walk(*args, **kwargs)

    with _offline(curves), patch.object(bill_cost, "_compute_current_year_cost", spy):
        got = await _cost(
            hass, entry.entry_id, "2025-12-01", "2026-01-31", hass_admin_user.id
        )
    assert got["load_profile"] is True
    weights = seen["rlp_weights"]
    assert weights[(12, 31, 23)] == 1.0
    assert weights[(1, 1, 0)] == 2.0
    # Whole quarters only: nothing of September or April.
    assert (10, 1, 0) in weights and (3, 31, 23) in weights
    assert (9, 30, 12) not in weights and (4, 1, 0) not in weights


async def test_a_year_without_a_curve_prices_as_metered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    freezer.move_to("2026-03-20 12:00:00+01:00")
    entry = await _entry(hass)
    flat = {
        (m, d, h): 1.0 for m in range(1, 13) for d in range(1, 32) for h in range(24)
    }
    with _offline({2026: flat}):
        got = await _cost(
            hass, entry.entry_id, "2025-12-01", "2026-01-31", hass_admin_user.id
        )
    assert got["load_profile"] is False


async def test_the_curve_of_a_window_over_a_year() -> None:
    """Past a year a key names two hours, and the later one's year weights
    both. The rest of a month the window starts or ends in comes from the
    month's own year, and never over a day of the window."""

    def year(value: float) -> dict[tuple[int, int, int], float]:
        return {
            (m, d, h): value
            for m in range(1, 13)
            for d in range(1, 32)
            for h in range(24)
        }

    async def curve(y: int) -> dict[tuple[int, int, int], float]:
        return year(float(y - 2024))

    got = await bill_cost.window_curve(
        curve, date(2025, 2, 6), date(2026, 2, 5), bill_cost._local_key
    )
    assert got is not None
    # 10 February 2025 is in the window; 10 February 2026 only fills the month.
    assert got[(2, 10, 12)] == 1.0
    assert got[(2, 3, 12)] == 2.0
    assert got[(7, 1, 12)] == 1.0

    # Three days of a quarter weight the whole of it, for its month's mean and
    # its own: Eneco's old quarterly Flex took November alone for the quarter,
    # 238,10 EUR/MWh instead of 215,72.
    for month in (1, 2, 3):
        quarter = await bill_cost.window_curve(
            curve, date(2025, month, 10), date(2025, month, 12), bill_cost._local_key
        )
        assert quarter is not None
        assert (1, 1, 0) in quarter and (3, 31, 23) in quarter
        assert (4, 1, 0) not in quarter and (12, 31, 23) not in quarter
    assert bill_cost._quarter_end(date(2026, 12, 31)) == date(2026, 12, 31)
    assert bill_cost._quarter_end(date(2026, 4, 1)) == date(2026, 6, 30)

    async def none(_y: int) -> None:
        return None

    assert (
        await bill_cost.window_curve(
            none, date(2025, 2, 6), date(2025, 2, 7), bill_cost._local_key
        )
        is None
    )


async def test_the_counted_days_say_whether_the_meters_cover_the_bill(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    """November has no reading: the cost is the walk's, but not covered."""
    freezer.move_to("2026-03-20 12:00:00+01:00")
    entry = await _entry(hass)
    with _offline({}):
        got = await _cost(
            hass, entry.entry_id, "2025-11-01", "2026-01-31", hass_admin_user.id
        )
    assert got["covered"] is False


@pytest.mark.parametrize("service", ["bill_cost", "energy_rate"])
async def test_a_date_with_a_time_is_refused_as_its_quoted_form(
    hass: HomeAssistant, hass_admin_user: Any, service: str
) -> None:
    """An unquoted date and time in a YAML automation comes as a datetime,
    which passed for a date and raised a TypeError at the first comparison."""
    from homeassistant.core import Context

    entry = await _entry(hass)
    for start in (datetime(2025, 2, 1), "2025-02-01 00:00:00"):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                service,
                {"entry_id": entry.entry_id, "start": start, "end": date(2025, 3, 1)},
                blocking=True,
                return_response=True,
                context=Context(user_id=hass_admin_user.id),
            )


async def test_days_that_cannot_be_priced_are_refused(
    hass: HomeAssistant, hass_admin_user: Any, hass_read_only_user: Any, freezer: Any
) -> None:
    freezer.move_to("2026-03-20 12:00:00+01:00")
    entry = await _entry(
        hass,
        **{
            CONF_PREVIOUS_CONTRACTS: [
                {
                    "until": "2026-01-15",
                    "data": dict(make_entry(contract="power_flex").data),
                }
            ]
        },
    )
    admin = hass_admin_user.id
    for start, end, key in (
        ("2026-01-20", "2026-01-19", "window_reversed"),
        ("2026-03-01", "2026-03-20", "window_not_closed"),
        ("2022-01-31", "2022-02-28", "window_too_early"),
        ("2023-01-01", "2025-01-01", "window_too_long"),
        ("2026-01-14", "2026-01-31", "window_before_switch"),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await _cost(hass, entry.entry_id, start, end, admin)
        assert err.value.translation_key == key, (start, end)
    with _offline({}):
        await _cost(hass, entry.entry_id, "2026-01-15", "2026-03-19", admin)
    with pytest.raises(ServiceValidationError) as err:
        await _cost(hass, "nope", "2026-01-15", "2026-01-31", admin)
    assert err.value.translation_key == "no_loaded_entry_with_id"
    # The meters' history says when a household is away.
    with pytest.raises(Unauthorized):
        await _cost(
            hass, entry.entry_id, "2026-01-15", "2026-01-31", hass_read_only_user.id
        )


async def test_the_floor_and_the_longest_window_are_allowed(freezer: Any) -> None:
    freezer.move_to("2026-03-20 12:00:00+01:00")
    today = date(2026, 3, 20)
    bill_cost.check_window({}, date(2022, 2, 1), date(2022, 2, 28), today)
    start = date(2024, 1, 1)
    bill_cost.check_window(
        {}, start, start + timedelta(days=bill_cost.MAX_DAYS - 1), today
    )
    bill_cost.check_window({}, date(2026, 3, 19), date(2026, 3, 19), today)


def test_the_hours_of_a_day_follow_the_clock() -> None:
    """Brussels' autumn change: 25 hours on 25 October 2026."""
    held = dt_util.DEFAULT_TIME_ZONE
    zone = dt_util.get_time_zone("Europe/Brussels")
    assert zone is not None
    dt_util.set_default_time_zone(zone)
    try:
        hours = bill_cost._hours(date(2026, 10, 25), date(2026, 10, 25))
    finally:
        dt_util.set_default_time_zone(held)
    assert len(hours) == 25
    assert all(isinstance(hour, datetime) for hour in hours)


ORES = DsoOverlay(distribution_single=0.10, transport=0.0145)

# 0,4 kWh every hour from December 2025 to January 2027.
_METERED = bill_cost._hours(date(2025, 12, 1), date(2027, 1, 31))


async def _deltas(
    _h: Any, entity_id: str, start: date, end: date, period: str
) -> list[tuple[datetime, float]]:
    if entity_id != "sensor.cons":
        return []
    lo = dt_util.as_utc(dt_util.start_of_local_day(start))
    hi = dt_util.as_utc(dt_util.start_of_local_day(end + timedelta(days=1)))
    rows = [(hour, 0.4) for hour in _METERED if lo <= hour < hi]
    if period == "hour":
        return rows
    days: dict[datetime, float] = {}
    for hour, kwh in rows:
        day = dt_util.as_utc(dt_util.start_of_local_day(dt_util.as_local(hour)))
        days[day] = days.get(day, 0.0) + kwh
    return sorted(days.items())


async def _priced(
    hass: HomeAssistant,
    user: str,
    snapshot: SupplierSnapshot,
    *,
    march: SupplierSnapshot | None = None,
    spots: dict[datetime, float] | None = None,
    own: Callable[[date], bool] = lambda _month: True,
    window: tuple[str, str] = ("2026-01-01", "2026-05-31"),
    **extra: Any,
) -> dict[str, Any]:
    """``window`` (January to May 2026) on ``snapshot``, March on ``march``
    when given, with ``spots`` as the cached day-ahead; ``own`` says which
    months the archive holds a card of their own for."""
    from custom_components.be_electricity_prices import async_setup

    assert await async_setup(hass, {})
    entry = make_entry(
        solar_regime="none", consumption_kwh="sensor.cons", api_key="k", **extra
    )
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._set_snapshot(snapshot)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = coordinator

    async def card(*args: Any, **_k: Any) -> SupplierSnapshot:
        month, current = args[5], args[6]
        if march is not None and month == date(2026, 3, 1):
            return march
        return cast(SupplierSnapshot, current)

    async def month_card(*args: Any, **_k: Any) -> SupplierSnapshot | None:
        return snapshot if own(args[5]) else None

    async def held(*_a: Any) -> Any:
        return dict(spots or {}), {}

    with (
        patch.object(energy_meters, "_read_deltas", new=_deltas),
        patch.object(cohort, "_snapshot_for_month", new=card),
        patch.object(bill_check, "month_card", new=month_card),
        patch.object(bill_cost, "get_extractor", return_value=make_stub_extractor()),
        patch.object(bill_cost, "_ensure_dynamic_spots", new=held),
        patch.object(bill_cost, "ensure_year_sheets", new=AsyncMock()),
    ):
        return await _cost(hass, entry.entry_id, *window, user)


async def test_a_month_left_off_the_bill_is_not_covered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    """March's card has no row for the entry's network: every day was read,
    but March is on no bill, so the cost is not the bill's."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    snap = make_snapshot(energy=FixedRates(single=0.30), dsos={"ores": ORES})
    no_row = make_snapshot(energy=FixedRates(single=0.30), dsos={"other": ORES})
    got = await _priced(hass, hass_admin_user.id, snap, march=no_row)
    breakdown = got["breakdown"]
    assert breakdown["days_seen"] == breakdown["days_elapsed"] == 151
    assert breakdown["days_priced"] == 120
    assert got["covered"] is False


@pytest.mark.parametrize("not_read", [[], ["2026-03"]])
async def test_a_month_whose_green_cost_card_was_not_read_is_not_covered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any, not_read: list[str]
) -> None:
    """A month billed on its own card whose green energy cost look-back
    passed a card that could not be read just now (``_figures_not_read``,
    driven on real Luminus cards in tests/test_luminus.py) is listed in
    ``months_not_read``, not among the months on a stand-in card, and the
    window is not covered."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    snap = make_snapshot(energy=FixedRates(single=0.30), dsos={"ores": ORES})

    async def figures_not_read(_coordinator: Any, month: date) -> bool:
        return f"{month:%Y-%m}" in not_read

    with patch.object(bill_cost, "_figures_not_read", new=figures_not_read):
        got = await _priced(hass, hass_admin_user.id, snap)
    assert got["breakdown"]["days_priced"] == 151
    assert got["months_not_read"] == not_read
    assert got["months_on_stand_in_card"] == []
    assert got["covered"] is (not not_read)


async def test_a_whole_window_read_and_priced_is_covered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    freezer.move_to("2026-06-15 12:00:00+02:00")
    snap = make_snapshot(energy=FixedRates(single=0.30), dsos={"ores": ORES})
    got = await _priced(hass, hass_admin_user.id, snap)
    assert got["breakdown"]["days_priced"] == 151
    assert got["covered"] is True


@pytest.mark.parametrize("gap", ["day_ahead", "card"])
async def test_hours_billed_without_their_energy_are_not_covered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any, gap: str
) -> None:
    """A dynamic contract: February has no day-ahead cached, and its hours
    bill only the network and the taxes; or March's card has no row for the
    entry's network and is left out."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    dynamic = DynamicRates(factor=1.0, base=0.02)
    snap = make_snapshot(energy=dynamic, dsos={"ores": ORES})
    spots = {hour: 0.10 for hour in _METERED}
    whole = await _priced(hass, hass_admin_user.id, snap, spots=spots, meter="dynamic")
    assert whole["covered"] is True
    if gap == "day_ahead":
        spots = {
            hour: price
            for hour, price in spots.items()
            if dt_util.as_local(hour).month != 2
        }
        got = await _priced(
            hass, hass_admin_user.id, snap, spots=spots, meter="dynamic"
        )
    else:
        no_row = make_snapshot(energy=dynamic, dsos={"other": ORES})
        got = await _priced(
            hass,
            hass_admin_user.id,
            snap,
            march=no_row,
            spots=spots,
            meter="dynamic",
        )
    breakdown = got["breakdown"]
    assert breakdown["hours_seen"] == breakdown["hours_elapsed"]
    assert breakdown["hours_priced"] < breakdown["hours_seen"]
    assert got["covered"] is False


def test_an_uncredited_export_hour_is_not_covered() -> None:
    """A feed-in credit that follows the day-ahead had none for an hour."""
    full = {"hours_seen": 24.0, "hours_priced": 24.0, "hours_elapsed": 24.0}
    assert bill_cost._covered(full)
    assert not bill_cost._covered(full | {"injection_hours_uncredited": 1.0})
    assert not bill_cost._covered(full | {"injection_days_uncredited": 1.0})
    assert not bill_cost._covered({})


async def test_a_month_on_the_current_card_is_not_covered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    """No card of its own is held for March: the walk bills it on the
    current card, as the year-to-date does, but the answer names it and
    is not covered, as the bill check refuses such a month."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    snap = make_snapshot(energy=FixedRates(single=0.30), dsos={"ores": ORES})
    whole = await _priced(hass, hass_admin_user.id, snap)
    got = await _priced(
        hass, hass_admin_user.id, snap, own=lambda month: month != date(2026, 3, 1)
    )
    assert got["cost"] == whole["cost"]
    assert got["breakdown"]["days_priced"] == 151
    assert got["covered"] is False
    assert whole["months_on_stand_in_card"] == []
    assert got["months_on_stand_in_card"] == ["2026-03"]


def _eneco_card(contract: str, month: str) -> SupplierSnapshot:
    """Eneco's Walloon Fix One card of October or November 2026, or its Flex
    card of October."""
    text = {
        ("power_fix_one", "2026-10"): lambda: fixture_text("eneco_fix_one.pdf"),
        ("power_fix_one", "2026-11"): lambda: _archived_text("eneco_fix_one_2026-11"),
        ("power_flex", "2026-10"): lambda: _archived_text("eneco_flex_2026-10"),
    }[contract, month]()
    return parse_snapshot(text, contract, "", "wallonia")


@pytest.mark.parametrize(
    ("in_hand", "found", "stand_in"),
    [
        ("2026-10", False, ["2026-11"]),
        # The supplier's own archive has it before the refresh reads it.
        ("2026-10", True, []),
        ("2026-11", False, []),
    ],
)
async def test_the_running_month_on_last_months_card_is_not_covered(
    hass: HomeAssistant,
    hass_admin_user: Any,
    freezer: Any,
    in_hand: str,
    found: bool,
    stand_in: list[str],
) -> None:
    """4 November 2026 with October's card in hand: the first days of
    November were billed on it and the answer said to be covered, though
    November's card prints another price and another excise. It is once that
    card is read."""
    freezer.move_to("2026-11-04 12:00:00+01:00")
    got = await _priced(
        hass,
        hass_admin_user.id,
        _eneco_card("power_fix_one", in_hand),
        own=lambda month: found or month < date(2026, 11, 1),
        window=("2026-10-20", "2026-11-03"),
        contract="power_fix_one",
    )
    assert got["breakdown"]["days_priced"] == 15
    assert got["months_on_stand_in_card"] == stand_in
    assert got["covered"] is (not stand_in)


@pytest.mark.parametrize(
    ("today", "label", "until", "contract", "own"),
    [
        ("2026-12-02", "november 2026", None, "power_flex", False),
        ("2026-12-02", "", date(2026, 11, 30), "power_flex", False),
        ("2026-12-02", "december 2026", None, "power_flex", True),
        # Next month's, put up before it begins.
        ("2026-12-30", "januari 2027", date(2027, 1, 31), "power_flex", False),
        # A card in force for its quarter, or its year.
        ("2026-12-02", "Q4 2026", date(2026, 12, 31), "power_flex", True),
        ("2026-12-02", "januari 2026", date(2026, 12, 31), "power_flex", True),
        # OCTA+'s of March 2026, sold until the 16th.
        ("2026-03-20", "03/2026", date(2026, 3, 16), "power_flex", True),
        # Ecopower's names the month its index settled, and Bolt's of
        # December 2025 none.
        ("2026-12-02", "2026-10", None, "power_flex", True),
        ("2026-12-02", "", None, "power_flex", True),
        # Withdrawn on 30 October 2026: its last card bills it for good.
        ("2026-12-02", "oktober 2026", date(2026, 10, 31), "power_fix", True),
    ],
)
async def test_the_card_in_hand_is_the_running_months_once_it_begins(
    hass: HomeAssistant,
    freezer: Any,
    today: str,
    label: str,
    until: date | None,
    contract: str,
    own: bool,
) -> None:
    """Told by the day the card is good until, or the month in its title. A
    card that tells neither is never held against the month, which would name
    it for good."""
    freezer.move_to(f"{today} 12:00:00+01:00")
    coordinator = cast(
        BePricesCoordinator,
        SimpleNamespace(
            hass=hass,
            entry=None,
            _session=None,
            _supplier_tuple=("eneco", contract, "wallonia"),
            _snapshot=make_snapshot(publication_label=label, valid_until=until),
        ),
    )
    running = date.fromisoformat(today).replace(day=1)
    with patch.object(bill_check, "month_card", AsyncMock(return_value=None)):
        assert await bill_check.has_own_card(coordinator, running) is own


async def test_a_custom_entrys_card_is_its_own_every_month() -> None:
    """The card typed in is the one every month bills on: no archive is
    asked, and none would hold it."""
    coordinator = cast(
        BePricesCoordinator,
        SimpleNamespace(_supplier_tuple=("custom", "custom", "wallonia")),
    )
    with patch.object(bill_check, "month_card", AsyncMock(return_value=None)) as card:
        assert await bill_check.has_own_card(coordinator, date(2025, 7, 1))
    card.assert_not_awaited()


def _rows(entity_id: str, start: date, end: date, period: str) -> list[Any]:
    """Recorder rows of a meter drawing 0,5 kWh an hour (consumption) or
    exporting 0,3 (injection), with a running sum from 2025."""
    origin = dt_util.as_utc(dt_util.start_of_local_day(date(2025, 1, 1)))
    per_hour = 0.5 if entity_id == "sensor.cons" else 0.3
    out = []
    if period == "hour":
        for hour in bill_cost._hours(start, end):
            total = ((hour - origin).total_seconds() / 3600 + 1) * per_hour
            out.append({"start": hour.timestamp(), "change": per_hour, "sum": total})
        return out
    day = start
    while day <= end:
        lo = dt_util.as_utc(dt_util.start_of_local_day(day))
        hi = dt_util.as_utc(dt_util.start_of_local_day(day + timedelta(days=1)))
        hours = (hi - lo).total_seconds() / 3600
        total = (hi - origin).total_seconds() / 3600 * per_hour
        out.append({"start": lo.timestamp(), "change": hours * per_hour, "sum": total})
        day += timedelta(days=1)
    return out


async def test_a_failed_recorder_read_is_not_covered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    """The injection read fails: it reads as a meter that exported nothing,
    so consumption bills without its netting while every day still reads
    as seen. The answer names the meter and is not covered."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    entry = await _entry(hass)
    answers: dict[str, Any] = {}
    # Read through the recorder, under the stand-in _offline puts on it.
    daily = energy_meters._recorder_daily_kwh
    # The year's own load curve held, so only the meter read is in question.
    flat = {
        (m, d, h): 1.0 for m in range(1, 13) for d in range(1, 32) for h in range(24)
    }

    async def query(
        _h: Any, entity_id: str, start: date, end: date, period: str, _f: Any
    ) -> Any:
        if entity_id in answers.get("fail", ()):
            return None
        return _rows(entity_id, start, end, period)

    with (
        _offline({2026: flat}),
        patch.object(energy_meters, "_query_rows", new=query),
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        got = {}
        for name, fail in (("ok", ()), ("failed", ("sensor.inj",))):
            answers["fail"] = fail
            got[name] = await _cost(
                hass, entry.entry_id, "2026-02-01", "2026-04-30", hass_admin_user.id
            )
    assert got["ok"]["covered"] is True
    assert got["failed"]["cost"] > got["ok"]["cost"] + 100
    assert got["failed"]["covered"] is False
    assert got["ok"]["meters_not_read"] == []
    assert got["failed"]["meters_not_read"] == ["sensor.inj"]
    # It reads as a feed-in meter gone silent too, and is named once.
    assert got["ok"]["meters_silent"] == got["failed"]["meters_silent"] == {}


_FEED_IN = InjectionRates(current=0.05)


@pytest.mark.parametrize("regime", ["compensation", "injection"])
@pytest.mark.parametrize(
    "energy",
    [FixedRates(single=0.30), TimeOfUseRates(peak=0.35, transition=0.30, offpeak=0.25)],
    ids=["per day", "hourly"],
)
@pytest.mark.parametrize(
    ("first", "last", "named"),
    [
        # Stopped on 5 April while consumption carries on.
        (date(2026, 1, 1), date(2026, 4, 5), 25),
        # Added to Home Assistant on 1 March, its first hour with none before it.
        (date(2026, 3, 1), date(2026, 4, 30), 29),
    ],
    ids=["stopped", "added later"],
)
async def test_a_feed_in_meter_short_of_the_window_is_not_covered(
    hass: HomeAssistant,
    hass_admin_user: Any,
    freezer: Any,
    regime: str,
    energy: Any,
    first: date,
    last: date,
    named: int,
) -> None:
    """The walk bills the days the feed-in meter has no reading for without
    their feed-in and counts them as seen, by the day as by the hour, so the
    answer names the meter with those days and is not covered."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    snap = make_snapshot(energy=energy, injection=_FEED_IN)
    entry = await _entry(hass, solar_regime=regime)
    entry.runtime_data._set_snapshot(snap)
    daily = energy_meters._recorder_daily_kwh
    flat = {
        (m, d, h): 1.0 for m in range(1, 13) for d in range(1, 32) for h in range(24)
    }
    begin = dt_util.start_of_local_day(first).timestamp()
    stop = dt_util.start_of_local_day(last + timedelta(days=1)).timestamp()
    stopped = False

    async def query(
        _h: Any, entity_id: str, start: date, end: date, period: str, _f: Any
    ) -> Any:
        rows = _rows(entity_id, start, end, period)
        if stopped and entity_id == "sensor.inj":
            return [row for row in rows if begin <= row["start"] < stop]
        return rows

    got = {}
    with (
        _offline({2026: flat}),
        patch.object(bill_check, "month_card", AsyncMock(return_value=snap)),
        patch.object(energy_meters, "_query_rows", new=query),
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        for stopped in (False, True):
            got[stopped] = await _cost(
                hass, entry.entry_id, "2026-02-01", "2026-04-30", hass_admin_user.id
            )
    whole, cut = got[False], got[True]
    assert whole["covered"] is True
    assert whole["meters_silent"] == {}
    unit = "days" if isinstance(energy, FixedRates) else "hours"
    counted = cut["breakdown"]
    assert counted[f"{unit}_seen"] == counted[f"{unit}_elapsed"]
    assert counted[f"{unit}_priced"] == counted[f"{unit}_seen"]
    assert cut["cost"] > whole["cost"]
    assert cut["covered"] is False
    assert cut["meters_silent"] == {"sensor.inj": named}
    assert cut["meters_not_read"] == []


@pytest.mark.parametrize(
    "energy",
    [FixedRates(single=0.30), TimeOfUseRates(peak=0.35, transition=0.30, offpeak=0.25)],
    ids=["per day", "hourly"],
)
async def test_a_consumption_meter_silent_all_window_is_named(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any, energy: Any
) -> None:
    """The consumption meter reports no day of the window while the feed-in
    meter reports every one. The per-day walk then has no day left to bill
    and takes the fees floor without counting a day, where the hourly walk
    counts none seen: both name the meter with the 89 days."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    snap = make_snapshot(energy=energy, injection=_FEED_IN)
    entry = await _entry(hass, solar_regime="injection")
    entry.runtime_data._set_snapshot(snap)
    daily = energy_meters._recorder_daily_kwh

    async def query(
        _h: Any, entity_id: str, start: date, end: date, period: str, _f: Any
    ) -> Any:
        return (
            [] if entity_id == "sensor.cons" else _rows(entity_id, start, end, period)
        )

    with (
        _offline({}),
        patch.object(bill_check, "month_card", AsyncMock(return_value=snap)),
        patch.object(energy_meters, "_query_rows", new=query),
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        got = await _cost(
            hass, entry.entry_id, "2026-02-01", "2026-04-30", hass_admin_user.id
        )
    assert got["covered"] is False
    assert got["meters_silent"] == {"sensor.cons": 89}
    assert got["meters_not_read"] == []


_INJ_PAIR: dict[str, Any] = {
    "solar_regime": "injection",
    "injection_kwh": None,
    "day_injection_kwh": "sensor.inj_day",
    "night_injection_kwh": "sensor.inj_night",
}


@pytest.mark.parametrize(
    ("dead", "wired"),
    [
        (["sensor.cons_day"], {"solar_regime": "injection"}),
        (["sensor.cons_night"], {"solar_regime": "injection"}),
        (["sensor.cons_night"], {"solar_regime": "none"}),
        (["sensor.inj_night"], _INJ_PAIR),
        (["sensor.cons_night", "sensor.inj_night"], _INJ_PAIR),
        (["sensor.cons_day", "sensor.cons_night", "sensor.inj_night"], _INJ_PAIR),
        (["sensor.cons_night", "sensor.inj_day", "sensor.inj_night"], _INJ_PAIR),
        (["sensor.cons_night", "sensor.inj"], {"solar_regime": "injection"}),
        (["sensor.cons_day", "sensor.cons_night"], {"solar_regime": "none"}),
        (
            ["sensor.cons_day", "sensor.cons_night", "sensor.inj"],
            {"solar_regime": "injection"},
        ),
    ],
    ids=[
        "day",
        "night",
        "night-no-solar",
        "feed-in",
        "one-of-each",
        "consumption-and-a-half",
        "a-half-and-feed-in",
        "a-half-and-one-feed-in-meter",
        "no-consumption",
        "nothing",
    ],
)
@pytest.mark.parametrize(
    "energy",
    [FixedRates(single=0.30), TimeOfUseRates(peak=0.35, transition=0.30, offpeak=0.25)],
    ids=["per day", "hourly"],
)
async def test_the_dead_half_of_a_register_pair_is_named(
    hass: HomeAssistant,
    hass_admin_user: Any,
    freezer: Any,
    energy: Any,
    dead: list[str],
    wired: dict[str, Any],
) -> None:
    """One register of a day/night pair records nothing, so the pair is not
    billed. The answer named the feed-in meter for a dead half of the
    consumption pair, which reported every day of the window, and nobody
    without solar or for a dead half of the feed-in pair. With one dead in
    each pair it named the feed-in one alone, and with one dead beside a
    whole side that is, only the half: the meter emptying the bill was found
    once the first was repaired. With no meter recording it named none."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    snap = make_snapshot(energy=energy, injection=_FEED_IN)
    entry = await _entry(
        hass,
        meter="bi",
        consumption_kwh=None,
        day_consumption_kwh="sensor.cons_day",
        night_consumption_kwh="sensor.cons_night",
        **wired,
    )
    entry.runtime_data._set_snapshot(snap)
    daily = energy_meters._recorder_daily_kwh

    async def query(
        _h: Any, entity_id: str, start: date, end: date, period: str, _f: Any
    ) -> Any:
        return [] if entity_id in dead else _rows(entity_id, start, end, period)

    with (
        _offline({}),
        patch.object(bill_check, "month_card", AsyncMock(return_value=snap)),
        patch.object(energy_meters, "_query_rows", new=query),
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        got = await _cost(
            hass, entry.entry_id, "2026-02-01", "2026-04-30", hass_admin_user.id
        )
    assert got["covered"] is False
    assert got["meters_silent"] == dict.fromkeys(dead, 89)
    assert got["meters_not_read"] == []


_BY_DAY_AND_HOUR = (
    FixedRates(single=0.30),
    TimeOfUseRates(peak=0.35, transition=0.30, offpeak=0.25),
)


async def _april(
    hass: HomeAssistant,
    user_id: str,
    energy: Any,
    wired: dict[str, Any],
    on: dict[str, Callable[[date, int], bool]],
    change: Callable[[str, Any], Any] = lambda _entity_id, row: row,
) -> Any:
    """What twelve days of April cost with each meter reporting the hours
    ``on`` says, all of them for one it does not name, and each row the
    recorder holds as ``change`` leaves it."""
    snap = make_snapshot(energy=energy, injection=_FEED_IN)
    entry = await _entry(hass, **({"solar_regime": "injection"} | wired))
    entry.runtime_data._set_snapshot(snap)
    daily = energy_meters._recorder_daily_kwh

    async def query(
        _h: Any, entity_id: str, start: date, end: date, period: str, _f: Any
    ) -> Any:
        reports = on.get(entity_id, lambda _day, _hour: True)

        def kept(row: Any) -> bool:
            at = dt_util.as_local(dt_util.utc_from_timestamp(row["start"]))
            hours = range(24) if period == "day" else (at.hour,)
            return any(reports(at.date(), hour) for hour in hours)

        rows = _rows(entity_id, start, end, period)
        return [change(entity_id, row) for row in rows if kept(row)]

    with (
        _offline({}),
        patch.object(bill_check, "month_card", AsyncMock(return_value=snap)),
        patch.object(energy_meters, "_query_rows", new=query),
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        return await _cost(hass, entry.entry_id, "2026-04-01", "2026-04-12", user_id)


_PAIR: dict[str, Any] = {
    "meter": "bi",
    "consumption_kwh": None,
    "day_consumption_kwh": "sensor.cons_day",
    "night_consumption_kwh": "sensor.cons_night",
}


@pytest.mark.parametrize(
    ("wired", "on", "silent"),
    [
        ({}, {"sensor.inj": lambda _day, hour: 6 <= hour < 22}, {}),
        (
            _PAIR | {"solar_regime": "none"},
            {"sensor.cons_night": lambda day, _hour: day <= date(2026, 4, 5)},
            {"sensor.cons_night": 7},
        ),
        (
            _PAIR | {"solar_regime": "none"},
            {
                "sensor.cons_day": lambda day, _hour: day <= date(2026, 4, 5),
                "sensor.cons_night": lambda day, _hour: day >= date(2026, 4, 7),
            },
            {"sensor.cons_day": 7, "sensor.cons_night": 7},
        ),
        (
            {},
            {
                "sensor.cons": lambda _day, _hour: False,
                "sensor.inj": lambda day, _hour: day <= date(2026, 4, 5),
            },
            {"sensor.cons": 12, "sensor.inj": 7},
        ),
        (
            _INJ_PAIR,
            {"sensor.inj_night": lambda day, _hour: day >= date(2026, 4, 7)},
            {"sensor.inj_night": 7},
        ),
        (
            {},
            {"sensor.cons": lambda day, _hour: day <= date(2026, 4, 11)},
            {"sensor.cons": 1},
        ),
        (
            _PAIR,
            {"sensor.cons_night": lambda day, _hour: day <= date(2026, 4, 10)},
            {"sensor.cons_night": 2},
        ),
        (
            {},
            {
                "sensor.inj": lambda day, hour: (
                    day <= date(2026, 4, 10) and 6 <= hour < 22
                )
            },
            {"sensor.inj": 2},
        ),
        (
            {},
            {"sensor.inj": lambda day, _hour: day.day not in (5, 6)},
            {"sensor.inj": 2},
        ),
        (
            _INJ_PAIR,
            {"sensor.inj_night": lambda day, _hour: day.day not in (5, 6)},
            {"sensor.inj_night": 2},
        ),
        (
            _PAIR,
            {"sensor.cons_night": lambda day, _hour: day.day not in (5, 6)},
            {"sensor.cons_night": 2},
        ),
        (
            {},
            dict.fromkeys(
                ("sensor.cons", "sensor.inj"), lambda day, _hour: day.day != 12
            ),
            {"sensor.cons": 1, "sensor.inj": 1},
        ),
    ],
    ids=[
        "asleep-at-night",
        "a-half-stopped-no-solar",
        "halves-never-together",
        "no-consumption-and-half-the-feed-in",
        "a-feed-in-half-added-later",
        "dark-on-the-last-day",
        "a-half-dark-on-the-last-two",
        "feed-in-dark-on-the-last-two",
        "a-gap-in-the-feed-in",
        "a-gap-in-a-feed-in-half",
        "a-gap-in-a-consumption-half",
        "all-dark-on-the-last-day",
    ],
)
@pytest.mark.parametrize("energy", _BY_DAY_AND_HOUR, ids=["per day", "hourly"])
async def test_each_meter_answers_for_its_own_days(
    hass: HomeAssistant,
    hass_admin_user: Any,
    freezer: Any,
    energy: Any,
    wired: dict[str, Any],
    on: dict[str, Callable[[date, int], bool]],
    silent: dict[str, int],
) -> None:
    """Twelve days of April. A feed-in sensor that sleeps with the inverter
    has no reading for the first hours of any window, and by the hour that
    left every bill not covered. A register that stopped was named only under a
    feed-in meter, the two of a pair that never report on one day both with
    the whole window, a consumption meter with no reading at all with the days
    the feed-in meter has, and a feed-in register added on the 7th beside its
    twin, which missed none. The first reading of a meter carries no kWh. A
    meter dark on the last day or two of the window, or a feed-in one with a
    gap in it, was named nowhere and its bill said to be covered."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    got = await _april(hass, hass_admin_user.id, energy, wired, on)
    assert got["meters_silent"] == silent
    assert got["covered"] is not bool(silent)


@pytest.mark.parametrize("meter", ["sensor.cons", "sensor.inj"])
@pytest.mark.parametrize("energy", _BY_DAY_AND_HOUR, ids=["per day", "hourly"])
async def test_a_meter_whose_sum_started_over_is_named(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any, energy: Any, meter: str
) -> None:
    """A meter back after an outage longer than the recorder keeps its short
    rows has its sum start over: what it measured meanwhile is lost, and the
    drop is no reading. The bill was said to be covered under a feed-in one."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    fell = dt_util.start_of_local_day(date(2026, 4, 6)).timestamp()

    def drop(entity_id: str, row: Any) -> Any:
        started_over = entity_id == meter and row["start"] == fell
        return row | {"change": -500.0} if started_over else row

    got = await _april(hass, hass_admin_user.id, energy, {}, {}, drop)
    assert got["meters_silent"] == {meter: 1}
    assert got["covered"] is False


@pytest.mark.parametrize(
    ("energy", "silent"),
    zip(_BY_DAY_AND_HOUR, ({}, {"sensor.cons_night": 1}), strict=True),
    ids=["per day", "hourly"],
)
async def test_the_meters_the_walk_billed_are_the_ones_judged(
    hass: HomeAssistant,
    hass_admin_user: Any,
    freezer: Any,
    energy: Any,
    silent: dict[str, int],
) -> None:
    """The night register is away until 18:00 on the first day, beside a
    totals sensor that is not. By the day its first reading, which holds what
    came before the window, takes the 1st with it, so the total is billed and
    every day was read. By the hour both registers report that day, so they
    are billed, short of the night register's first hours: the total was
    judged there too, and the bill said to be covered."""
    freezer.move_to("2026-06-15 12:00:00+02:00")

    def half(entity_id: str, row: Any) -> Any:
        if entity_id == "sensor.cons":
            return row
        return row | {key: row[key] * 5 / 6 for key in ("change", "sum")}

    got = await _april(
        hass,
        hass_admin_user.id,
        energy,
        _PAIR | {"consumption_kwh": "sensor.cons", "solar_regime": "none"},
        {"sensor.cons_night": lambda day, hour: (day, hour) >= (date(2026, 4, 1), 18)},
        half,
    )
    assert got["meters_silent"] == silent
    assert got["covered"] is not bool(silent)


async def test_an_hour_only_the_feed_in_reported_is_not_seen(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any
) -> None:
    """The consumption meter goes dark at noon on the last day of a contract
    priced by the hour, beside a feed-in meter that does not. What was drawn
    in those twelve hours is not known, but they were counted as seen, on the
    feed-in meter's readings, and the bill was said to be covered."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    got = await _april(
        hass,
        hass_admin_user.id,
        _BY_DAY_AND_HOUR[1],
        {},
        {"sensor.cons": lambda day, hour: (day, hour) < (date(2026, 4, 12), 12)},
    )
    hours = {key: got["breakdown"][f"hours_{key}"] for key in ("seen", "priced")}
    assert hours == {"seen": 276, "priced": 276}
    assert got["breakdown"]["hours_elapsed"] == 288
    assert got["covered"] is False


@pytest.mark.parametrize(
    ("contract", "stand_in"), [("power_fix", []), ("power_flex", ["2026-11"])]
)
async def test_a_withdrawn_product_bills_on_its_last_card_for_good(
    hass: HomeAssistant,
    hass_admin_user: Any,
    freezer: Any,
    contract: str,
    stand_in: list[str],
) -> None:
    """Eneco withdrew Zon & Wind Vast on 30 October 2026: no card of its own
    will ever be found for November, which is billed on the last card, as
    every later month of the contract is. A product still sold is waiting
    for its card instead."""
    freezer.move_to("2026-12-02 12:00:00+01:00")
    snap = make_snapshot(energy=FixedRates(single=0.30), dsos={"ores": ORES})
    got = await _priced(
        hass,
        hass_admin_user.id,
        snap,
        own=lambda month: month <= date(2026, 10, 1),
        window=("2026-11-01", "2026-11-30"),
        contract=contract,
    )
    assert got["breakdown"]["days_priced"] == 30
    assert got["covered"] is (not stand_in)
    assert got["months_on_stand_in_card"] == stand_in


def _signed_on_november(archive: str) -> Any:
    """A supplier whose November 2025 card prices 0,20 EUR/kWh, every other
    month 0,30, and whose November read times out when ``archive`` "fails",
    or finds no card when it holds "none". One "without a formula" prints
    November's price alone. One that "settles" bills every month on a formula
    at the index that month settled at, and one that "names" its index at the
    futures average the month's card prints, as Engie's Easy Variable."""

    async def fetch_for_month(
        _s: Any, _c: str, _r: str, month: date
    ) -> SupplierSnapshot | None:
        if archive == "settles":
            return replace(SNAP, energy=INDEXED)
        if archive == "names":
            return replace(SNAP, energy=replace(INDEXED, forward_indexed=True))
        if month == date(2025, 11, 1):
            if archive == "fails":
                raise ExtractorError("network error fetching the card: timeout")
            if archive == "none":
                return None
            if archive == "without a formula":
                return replace(SNAP, energy=VariableRates(current=0.20))
            return replace(SNAP, energy=FixedRates(single=0.20))
        return SNAP

    return replace(make_stub_extractor(), fetch_for_month=fetch_for_month)


@pytest.mark.parametrize(
    ("archive", "start", "unread", "own_card"),
    [
        ("holds", None, None, []),
        ("fails", None, "2025-11", []),
        ("fails", "2026-02-01", None, ["2026-01"]),
        ("none", None, None, ["2026-01"]),
        ("settles", None, None, []),
        ("names", None, None, []),
        ("without a formula", None, None, ["2026-01"]),
    ],
    ids=[
        "read",
        "failed",
        "failed, supplied from February",
        "not archived",
        "a formula",
        "a formula on futures",
        "no formula",
    ],
)
async def test_a_signing_card_not_read_is_not_covered(
    hass: HomeAssistant,
    hass_admin_user: Any,
    freezer: Any,
    archive: str,
    start: str | None,
    unread: str | None,
    own_card: list[str],
) -> None:
    """A fixed contract signed on November 2025's card: January bills at the
    rate it locked. Where that card's read fails just now, the walk bills
    January on its own card until it works, so the answer names the month
    signed and is not covered. Supplied from February, January was on a
    contract the entry does not know, and where no archive holds November's
    card, or it prints no formula, its terms are not known either: January is
    named, and not covered."""
    from custom_components.be_electricity_prices import async_setup

    freezer.move_to("2026-03-20 12:00:00+01:00")
    assert await async_setup(hass, {})
    extra: dict[str, Any] = {} if start is None else {"contract_start_date": start}
    entry = make_entry(
        contract="power_fix_one",
        solar_regime="none",
        consumption_kwh="sensor.cons",
        card_archive=False,
        tariff_card_date="2025-11-15",
        **extra,
    )
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._set_snapshot(SNAP)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = coordinator
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(
            bill_cost, "get_extractor", return_value=_signed_on_november(archive)
        ),
        patch.object(
            bill_cost, "_ensure_dynamic_spots", AsyncMock(return_value=({}, {}))
        ),
        patch.object(bill_cost, "ensure_year_sheets", new=AsyncMock()),
        patch.object(bill_check, "month_card", AsyncMock(return_value=SNAP)),
    ):
        got = await _cost(
            hass, entry.entry_id, "2026-01-01", "2026-01-31", hass_admin_user.id
        )
    assert got["covered"] is (unread is None and not own_card)
    assert got["signing_month_not_read"] == unread
    assert got["months_on_own_card"] == own_card
    assert got["months_on_stand_in_card"] == got["months_not_read"] == []


@pytest.mark.parametrize(
    ("held", "last", "own_card"),
    [
        (True, "2026-01-31", []),
        (True, "2026-02-28", ["2026-02"]),
        (False, "2026-01-31", ["2026-01"]),
    ],
)
async def test_the_month_signed_in_needs_no_formula(
    hass: HomeAssistant,
    hass_admin_user: Any,
    freezer: Any,
    held: bool,
    last: str,
    own_card: list[str],
) -> None:
    """A contract signed in January on a card without a formula, as Mega's pro
    Smart Flex in Flanders since October 2026: January bills on that very card,
    and only February on one the household did not sign. January was named too.
    It is where nothing holds a January card, as for an Eneco Vast supplied from
    November 2026, whose last card is October's: which one was signed on is not
    known, and the answer said it was covered."""
    from custom_components.be_electricity_prices import async_setup

    freezer.move_to("2026-03-20 12:00:00+01:00")
    assert await async_setup(hass, {})
    entry = make_entry(
        contract="power_fix_one",
        solar_regime="none",
        consumption_kwh="sensor.cons",
        card_archive=False,
        contract_start_date="2026-01-01",
    )
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._set_snapshot(SNAP)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = coordinator
    card = replace(SNAP, energy=VariableRates(current=0.20)) if held else None
    extractor = replace(
        make_stub_extractor(), fetch_for_month=AsyncMock(return_value=card)
    )
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(bill_cost, "get_extractor", return_value=extractor),
        patch.object(
            bill_cost, "_ensure_dynamic_spots", AsyncMock(return_value=({}, {}))
        ),
        patch.object(bill_cost, "ensure_year_sheets", new=AsyncMock()),
        patch.object(bill_check, "month_card", AsyncMock(return_value=SNAP)),
    ):
        got = await _cost(hass, entry.entry_id, "2026-01-01", last, hass_admin_user.id)
    assert got["months_on_own_card"] == own_card
    assert got["covered"] is (not own_card)


@pytest.fixture
def _cwape_held() -> Iterator[None]:
    yield
    cwape._grids.clear()
    cwape._transport.clear()


@pytest.mark.usefixtures("_cwape_held")
@pytest.mark.parametrize("read", [True, False])
async def test_a_month_whose_network_sheet_was_not_read_is_not_covered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any, read: bool
) -> None:
    """Eneco Zon & Wind Vast, withdrawn in 2026, takes its 2027 network off
    the CWaPE's grids. Until ORES's 2027 grid is read its days are billed on
    the card's 2026 table, which the backfill leaves out for a later run: the
    answer names the month and is not covered."""
    freezer.move_to("2027-01-20 12:00:00+01:00")
    if read:
        fixtures = Path(__file__).parent / "fixtures"
        grid = cwape.parse_grid((fixtures / "cwape_ores_2027.xlsx").read_bytes())
        transport = cwape.parse_transport(
            (fixtures / "cwape_transport_2026.xlsx").read_bytes()
        )
        assert grid is not None and transport is not None
        cwape._grids["ores"] = {"2027": grid}
        cwape._transport["2026"] = transport
    snap = make_snapshot(energy=FixedRates(single=0.30), dsos={"ores": ORES})
    with patch.object(backfill_window, "ensure_custom_network", AsyncMock()):
        got = await _priced(
            hass, hass_admin_user.id, snap, window=("2027-01-01", "2027-01-19")
        )
    assert got["breakdown"]["days_priced"] == 19
    assert got["covered"] is read
    assert got["network_months_not_read"] == ([] if read else ["2027-01"])
    assert got["months_on_stand_in_card"] == got["months_not_read"] == []


@pytest.mark.parametrize("own", [True, False])
async def test_a_year_weighted_on_another_year_s_curve_is_not_covered(
    hass: HomeAssistant, hass_admin_user: Any, freezer: Any, own: bool
) -> None:
    """A compensation net over December 2025 is spread on 2025's load curve,
    fetched for it. Where that file cannot be had the curve held for 2026
    stands in, on another year's weekdays: the answer names the year and is
    not covered, though a load profile was used."""
    freezer.move_to("2026-03-20 12:00:00+01:00")
    entry = await _entry(hass)
    coordinator = entry.runtime_data
    flat = {
        (m, d, h): 1.0 for m in range(1, 13) for d in range(1, 32) for h in range(24)
    }
    coordinator._rlp_weights = {key: 2.0 for key in flat}
    coordinator._rlp_weights_year = 2026
    coordinator._rlp_blend = "distinct"

    async def fetch(_session: Any, year: int, blends: Any) -> dict[str, Any]:
        return {blend: flat for blend in blends} if own and year == 2025 else {}

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(bill_cost, "get_extractor", return_value=make_stub_extractor()),
        patch.object(
            bill_cost, "_ensure_dynamic_spots", AsyncMock(return_value=({}, {}))
        ),
        patch.object(bill_cost, "ensure_year_sheets", new=AsyncMock()),
        patch.object(bill_check, "month_card", AsyncMock(return_value=SNAP)),
        patch.object(BePricesCoordinator, "_ensure_rlp_weights", AsyncMock()),
        patch.object(coordinator_profiles, "fetch_rlp_blends", new=fetch),
    ):
        got = await _cost(
            hass, entry.entry_id, "2025-12-01", "2025-12-31", hass_admin_user.id
        )
    assert got["load_profile"] is True
    assert got["covered"] is own
    assert got["profiles_not_read"] == ([] if own else ["load 2025"])


@pytest.mark.parametrize("regime", ["none", "compensation"])
async def test_a_month_s_card_is_read_before_its_load_profile_is_asked(
    hass: HomeAssistant, freezer: Any, regime: str
) -> None:
    """October's card names a load profile the running one does not. With no
    card held yet the first answer billed October on the plain mean and the
    next one on the profile, two costs for the same days."""
    freezer.move_to("2027-02-10 12:00:00+01:00")
    plain = SpotMonthlyRates(factor=1.0, base=0.02)
    today = make_snapshot(energy=plain)
    october = make_snapshot(
        energy=replace(plain, rlp_indexed=True, rlp_blend="columns")
    )
    entry = await _entry(hass, solar_regime=regime, api_key="k", card_archive=False)
    coordinator = entry.runtime_data
    coordinator._set_snapshot(today)

    async def for_month(*args: Any, **_k: Any) -> SupplierSnapshot:
        return october if date(2026, 10, 1) in args else today

    extractor = replace(
        make_stub_extractor(extractor_id=entry.data["supplier"]),
        fetch_for_month=for_month,
    )
    evening = range(17, 22)
    first, last = date(2026, 10, 1), date(2026, 10, 31)
    spots = {
        hour: 0.20 if dt_util.as_local(hour).hour in evening else 0.05
        for hour in bill_cost._hours(first, last)
    }

    def curve(peak: float) -> dict[tuple[int, int, int], float]:
        return {
            (10, day, hour): peak if hour in evening else 1.0
            for day in range(1, 32)
            for hour in range(24)
        }

    async def fetch(_session: Any, _year: int, blends: Any) -> dict[str, Any]:
        return {blend: curve(3.0 if blend == "columns" else 2.0) for blend in blends}

    async def query(
        _h: Any, entity_id: str, start: date, end: date, period: str, _f: Any
    ) -> Any:
        rows = _rows(entity_id, start, end, period)
        if entity_id == "sensor.inj":
            return [row | {"change": 0.0} for row in rows]
        return rows

    with (
        patch.object(bill_cost, "get_extractor", return_value=extractor),
        patch.object(bill_check, "get_extractor", return_value=extractor),
        patch.object(
            bill_cost, "_ensure_dynamic_spots", AsyncMock(return_value=(spots, {}))
        ),
        patch.object(bill_cost, "ensure_year_sheets", new=AsyncMock()),
        patch.object(energy_meters, "_query_rows", new=query),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
        patch.object(coordinator_profiles, "fetch_rlp_blends", new=fetch),
    ):
        asked, again = [
            await bill_cost.window_cost(coordinator, first, last) for _ in range(2)
        ]
    assert asked["cost"] == again["cost"]
    assert asked["load_profile"] is again["load_profile"] is True
