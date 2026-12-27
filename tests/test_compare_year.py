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

"""The year to date of the comparison pages: another contract's months each on
their own card and index, or no figure and what it lacks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    compare_engine,
    compare_placeholders,
    compare_year,
    contract_periods,
    energy_meters,
    snapshot_months,
    ytd_cost,
)
from custom_components.be_electricity_prices.compare_table import (
    YTD_METERS,
    YTD_UNREAD,
    DailyCompare,
    RankedRow,
    _ranking_table,
)
from custom_components.be_electricity_prices.contract_periods import PricedPeriod
from custom_components.be_electricity_prices.coordinator_persist import (
    _daily_compare_from_dict,
    _daily_compare_to_dict,
)
from custom_components.be_electricity_prices.providers import get
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    InjectionRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.sensor import PotentialSavingSensor
from custom_components.be_electricity_prices.snapshot_store import (
    _month_key,
    _monthly_snapshots,
)
from custom_components.be_electricity_prices.year_gaps import (
    YTD_NO_CARD,
    YTD_NO_INDEX,
    _index_held,
    _on_load_curve,
)
from tests import hold_month_cards, make_entry, make_snapshot

_NOW = "2026-12-23 12:00:00+01:00"
_TODAY = date(2026, 12, 23)
_CURVE = {(1, 1, 0): 1.0}


def _variable(**over: Any) -> VariableRates:
    """A variable card's energy, on 1,1 times its index plus 0,02."""
    fields = {"current": 0.15, "formula_factor": 1.1, "formula_base": 0.02}
    return VariableRates(**(fields | over))


def _days(first: date, last: date) -> dict[datetime, float]:
    """One hour of every local day from ``first`` to ``last``."""
    return {
        dt_util.start_of_local_day(first + timedelta(days=day)).astimezone(UTC)
        + timedelta(hours=12): 0.08
        for day in range((last - first).days + 1)
    }


class _DayAhead:
    """What the comparison reads of a coordinator, with a source whose fetch
    brings the days of ``source`` not held yet, and notes the first one asked
    for and how many it brought."""

    def __init__(
        self,
        held: Mapping[datetime, float] | None = None,
        source: Mapping[datetime, float] | None = None,
    ) -> None:
        self._historical_spots = dict(held or {})
        self._historical_spot_quarters: dict[datetime, list[float]] = {}
        self._complete_spot_days: set[date] = set()
        self._quarter_grid_days: set[date] = set()
        self._spot_day_retry_at: dict[date, datetime] = {}
        self.source = dict(source or {})
        self.asked: list[date] = []
        self.brought: list[int] = []

    async def _ensure_historical_spots(
        self, start: date, end: date, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        self.asked.append(start)
        before = len(self._historical_spots)
        for hour, price in self.source.items():
            day = dt_util.as_local(hour).date()
            if start <= day <= end and day not in self._spot_day_retry_at:
                self._historical_spots[hour] = price
                self._historical_spot_quarters[hour] = [price] * 4
        self.brought.append(len(self._historical_spots) - before)

    def quoted_rlp_weights(self, _blend: str) -> None:
        return None

    def quoted_spp_weights(self) -> None:
        return None


def _home(entry: Any, **over: Any) -> SimpleNamespace:
    """What the year to date reads of a household."""
    fields: dict[str, Any] = {
        "spot_dict": {},
        "today_local": dt_util.now().date(),
        "ytd_from": date(2026, 1, 1),
        "quote_entry": entry,
        "overridden": False,
        "peak_kw": 0.0,
        "monthly_peaks": {},
        "regime": "none",
        "rolling_inj_kwh": 0.0,
        "compare_spot_injection": False,
    }
    return SimpleNamespace(**(fields | over))


async def _quoted(
    hass: HomeAssistant,
    entry: Any,
    coord: _DayAhead,
    card: SupplierSnapshot,
    page: dict[str, Any] | None = None,
    own: bool = False,
    **home: Any,
) -> tuple[float | None, str]:
    """The year to date of Eneco's Power Flex, billed on ``card`` today."""
    engine = compare_engine._SweepEngine(hass, entry, page or {})
    hh = _home(entry, **home)
    return await engine.quoted_year(
        hh,
        coord,
        engine.held_day_ahead(hh, coord),
        get("eneco"),
        "power_flex",
        entry,
        "mono",
        card,
        card,
        own=own,
    )


_FLAT = FixedRates(single=0.2)
_DEC = (date(2026, 12, 1), date(2026, 12, 22))


@pytest.mark.parametrize(
    ("start", "energy", "injection", "days", "curves"),
    [
        # The energy leg: a price the card states bills itself.
        (_DEC[0], _FLAT, None, None, ""),
        (_DEC[0], VariableRates(current=0.17), None, None, ""),
        (_DEC[0], _variable(month_indexed=True, index_realised=0.2), None, None, ""),
        (
            _DEC[0],
            _variable(month_indexed=True, settled_as_stated=True),
            None,
            None,
            "",
        ),
        # An index still open reads every day of its month, or its quarter, so
        # far, from the first one wherever the window opens in it.
        (_DEC[0], _variable(month_indexed=True), None, _DEC, ""),
        (date(2026, 12, 10), _variable(month_indexed=True), None, _DEC, ""),
        (date(2026, 12, 10), SpotMonthlyRates(factor=1.0, base=0.02), None, _DEC, ""),
        (_DEC[0], _variable(month_indexed=True, rlp_indexed=True), None, _DEC, "load"),
        (
            _DEC[0],
            _variable(quarter_indexed=True),
            None,
            (date(2026, 10, 1), date(2026, 12, 22)),
            "",
        ),
        # A closed period reads all of itself and no more.
        (
            date(2026, 11, 1),
            _variable(month_indexed=True),
            None,
            (date(2026, 11, 1), date(2026, 11, 30)),
            "",
        ),
        (
            date(2026, 8, 1),
            _variable(quarter_indexed=True),
            None,
            (date(2026, 7, 1), date(2026, 9, 30)),
            "",
        ),
        # A price per hour reads the days billed, not the whole month.
        (
            date(2026, 12, 10),
            DynamicRates(factor=1.0, base=0.01),
            None,
            (date(2026, 12, 10), date(2026, 12, 22)),
            "",
        ),
        # The feed-in.
        (_DEC[0], _FLAT, InjectionRates(current=0.05), None, ""),
        (_DEC[0], _FLAT, InjectionRates(current=0.05, month_indexed=True), None, ""),
        (_DEC[0], _FLAT, InjectionRates(factor=0.9, base=-0.01), _DEC, ""),
        (
            _DEC[0],
            _FLAT,
            InjectionRates(current=0.05, factor=0.9, base=-0.01, slot_indexed=True),
            _DEC,
            "",
        ),
        (
            date(2026, 12, 10),
            _FLAT,
            InjectionRates(current=0.05, factor=0.9, base=0.0, month_indexed=True),
            _DEC,
            "",
        ),
        (
            _DEC[0],
            _FLAT,
            InjectionRates(current=0.05, factor=0.9, base=0.0, spp_indexed=True),
            _DEC,
            "solar",
        ),
        (
            _DEC[0],
            _FLAT,
            InjectionRates(
                current=0.05,
                factor=0.9,
                base=0.0,
                month_indexed=True,
                index_realised=0.1,
            ),
            None,
            "",
        ),
        (
            _DEC[0],
            _FLAT,
            InjectionRates(
                peak=0.06, offpeak=0.03, spp_redistributed=True, spp_settled=True
            ),
            None,
            "",
        ),
        # A credit of its own hour beside an energy settled on the month.
        (
            _DEC[0],
            _variable(month_indexed=True, index_realised=0.2),
            InjectionRates(factor=0.9, base=-0.01),
            _DEC,
            "",
        ),
        # The same credit beside a leg billed on the month's mean rides that
        # mean, of the whole month.
        (
            date(2026, 12, 10),
            SpotMonthlyRates(factor=1.0, base=0.02, index_realised=0.1),
            InjectionRates(factor=0.9, base=-0.01),
            _DEC,
            "",
        ),
    ],
)
def test_a_month_is_billed_on_what_its_card_names(
    start: date,
    energy: Any,
    injection: InjectionRates | None,
    days: tuple[date, date] | None,
    curves: str,
) -> None:
    """``days`` are the ones the month cannot do without, and no other: with
    them it is billed, with the first or the last of them missing it is not.
    The index a card names by a Synergrid curve takes that curve too."""
    card = make_snapshot(energy=energy, injection=injection)
    held = {} if days is None else _days(*days)

    def billed(
        spots: dict[datetime, float], sells: bool = True, solar: Any = _CURVE
    ) -> bool:
        return _index_held(card, start, _TODAY, spots, solar, sells=sells)

    assert billed(held)
    if days is not None:
        assert not billed({})
        assert not billed(dict(list(held.items())[1:]))
        assert not billed(dict(list(held.items())[:-1]))
    assert billed(held, solar=None) is (curves != "solar")
    assert _on_load_curve(card) is (curves == "load")
    if injection is not None:
        # The feed-in moves nobody's bill who does not sell it.
        assert billed({}, sells=False) or energy is not _FLAT


@pytest.mark.parametrize(
    ("energy", "injection"),
    [
        # An index named and no formula printed to put on it.
        (VariableRates(current=0.17, rlp_indexed=True), None),
        # Figures per register at the quarter before's indices.
        (_FLAT, InjectionRates(peak=0.06, offpeak=0.03, spp_redistributed=True)),
    ],
)
def test_no_day_ahead_bills_a_card_that_does_not_say_how(
    energy: Any, injection: InjectionRates | None
) -> None:
    card = make_snapshot(energy=energy, injection=injection)
    everything = _days(date(2026, 1, 1), _TODAY)
    assert not _index_held(card, _DEC[0], _TODAY, everything, _CURVE, sells=True)


@pytest.mark.parametrize(
    ("now", "since", "card", "home", "asked"),
    [
        # What November settled at is on the card of December, which may not
        # be out yet, so a month's index is read from the month before.
        (_NOW, None, {"month_indexed": True}, {}, date(2026, 11, 1)),
        (
            "2026-12-02 12:00:00+01:00",
            None,
            {"month_indexed": True},
            {},
            date(2026, 11, 1),
        ),
        (_NOW, None, {"quarter_indexed": True}, {}, date(2026, 10, 1)),
        (
            "2026-10-10 12:00:00+02:00",
            None,
            {"quarter_indexed": True},
            {},
            date(2026, 7, 1),
        ),
        # Not past the window: last year is on no row.
        (
            "2026-01-10 12:00:00+01:00",
            None,
            {"month_indexed": True},
            {},
            date(2026, 1, 1),
        ),
        (_NOW, date(2026, 12, 10), {"month_indexed": True}, {}, date(2026, 12, 1)),
        # A price the card states takes no day-ahead, nor does a feed-in index
        # beside it where the household sells nothing.
        (_NOW, None, {}, {}, None),
        (_NOW, None, {"month_indexed": True, "settled_as_stated": True}, {}, None),
        (_NOW, None, {"feed_in": True}, {}, None),
        (
            _NOW,
            None,
            {"feed_in": True},
            {"regime": "injection", "rolling_inj_kwh": 900.0},
            date(2026, 11, 1),
        ),
    ],
)
async def test_the_page_reads_the_days_a_month_not_settled_yet_takes(
    hass: HomeAssistant,
    freezer: Any,
    now: str,
    since: date | None,
    card: dict[str, bool],
    home: dict[str, Any],
    asked: date | None,
) -> None:
    """The running month, or quarter, and the month before it, in one fetch
    with the page's own source and into a copy of the household's day-ahead.
    With no source the row stays empty where it needs them."""
    freezer.move_to(now)
    today = dt_util.now().date()
    opens = since or date(2026, 1, 1)
    feed_in = card.pop("feed_in", False)
    priced = make_snapshot(
        energy=_variable(**card),
        injection=InjectionRates(current=0.05, factor=0.9, base=0.0, month_indexed=True)
        if feed_in
        else None,
    )
    settled = make_snapshot(energy=_variable(month_indexed=True, index_realised=0.1))
    # Every closed month but the last, or but the last quarter, is settled.
    hold_month_cards(hass, "eneco", "power_flex", settled, range(1, today.month))
    entry = make_entry(solar_regime=home.get("regime", "none"))
    source = _days(date(2026, 1, 1), today)
    bill = AsyncMock(return_value=700.0)
    with patch.object(ytd_cost, "_compute_current_year_cost", bill):
        for page in ({"api_key": "typed"}, {"keyless_spots": True}):
            coord = _DayAhead(source=source)
            year = await _quoted(
                hass, entry, coord, priced, page, ytd_from=opens, **home
            )
            assert year == (700.0, "")
            assert coord.asked == ([] if asked is None else [asked])
            assert coord._historical_spots == {}
        without = await _quoted(
            hass, entry, _DayAhead(source=source), priced, ytd_from=opens, **home
        )
    assert without == ((700.0, "") if asked is None else (None, YTD_NO_INDEX))


@pytest.mark.parametrize("billed", ["energy", "feed-in", "a feed-in not sold"])
@pytest.mark.parametrize(
    ("now", "held", "asked"),
    [
        # The months the page reads are the year so far, or what the days held
        # still lack of it.
        ("2026-01-20 12:00:00+01:00", None, date(2026, 1, 1)),
        ("2026-02-10 12:00:00+01:00", None, date(2026, 1, 1)),
        ("2026-03-20 12:00:00+01:00", date(2026, 1, 31), date(2026, 2, 1)),
        # All held, or more to read than a page does.
        ("2026-03-20 12:00:00+01:00", date(2026, 3, 19), None),
        ("2026-03-20 12:00:00+01:00", date(2026, 1, 30), None),
        ("2026-03-20 12:00:00+01:00", None, None),
    ],
)
async def test_a_year_on_hourly_prices_takes_the_months_the_page_reads(
    hass: HomeAssistant,
    freezer: Any,
    now: str,
    held: date | None,
    asked: date | None,
    billed: str,
) -> None:
    """It needs the day-ahead of every hour, which in January and February is
    what the page reads anyway for a contract on the month's index."""
    freezer.move_to(now)
    today = dt_util.now().date()
    card = (
        make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))
        if billed == "energy"
        else make_snapshot(energy=_FLAT, injection=_PER_SLOT)
    )
    home: dict[str, Any] = (
        {"regime": "injection", "rolling_inj_kwh": 900.0} if billed == "feed-in" else {}
    )
    hold_month_cards(hass, "eneco", "power_flex", card, range(1, today.month))
    entry = make_entry(solar_regime=home.get("regime", "none"), api_key="k")
    opens = date(2026, 1, 1)
    coord = _DayAhead(
        held=_days(opens, held) if held else None, source=_days(opens, today)
    )
    bill = AsyncMock(return_value=700.0)
    with patch.object(ytd_cost, "_compute_current_year_cost", bill):
        year = await _quoted(hass, entry, coord, card, **home)
    if billed == "a feed-in not sold":
        assert (coord.asked, year) == ([], (700.0, ""))
        return
    if asked:
        # And their quarters, which a card billed on them takes.
        assert bill.await_args is not None
        fetched = _days(asked, today)
        assert bill.await_args.kwargs["spot_quarters"].keys() == fetched.keys()
    assert coord.asked == ([asked] if asked else [])
    whole = asked or held == today - timedelta(days=1)
    assert year == ((700.0, "") if whole else (None, YTD_NO_INDEX))


async def test_a_typed_key_does_not_reach_the_own_contract_quoted_on_itself(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Its sensor cannot see the key, and the two would part for a quote that
    changes nothing."""
    freezer.move_to("2026-01-20 12:00:00+01:00")
    entry = make_entry(supplier="eneco", contract="power_flex", solar_regime="none")
    coord = _DayAhead(source=_days(date(2026, 1, 1), date(2026, 1, 20)))
    bill = AsyncMock(return_value=70.0)
    with patch.object(ytd_cost, "_compute_current_year_cost", bill):
        await _quoted(
            hass,
            entry,
            coord,
            make_snapshot(energy=_variable(month_indexed=True)),
            {"api_key": "typed"},
            own=True,
        )
    assert coord.asked == []
    assert bill.await_args is not None
    assert bill.await_args.kwargs["historical_spots"] == {}


async def test_another_contract_s_year_is_what_a_home_on_it_pays(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The bill of a household on the contract with a source of its own: the
    month its supplier settled at that value, the others at their own index,
    though the entry quoting it has no source, only a key typed on the page.
    The rate its cards print, worked at an earlier index, is on no month."""
    freezer.move_to("2026-03-20 12:00:00+01:00")
    first = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    now = dt_util.utcnow()
    price = {1: 0.30, 2: 0.18, 3: 0.09}
    spots = {
        hour: price[dt_util.as_local(hour).month] + 0.001 * hour.hour
        for hour in (first + timedelta(hours=past) for past in range(24 * 79))
    }

    async def deltas(
        _hass: HomeAssistant, _entity: str, start: date, end: date, period: str
    ) -> list[tuple[datetime, float]]:
        hours = 1 if period == "hour" else 24
        slot = dt_util.start_of_local_day(start).astimezone(UTC)
        stop = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
        rows = []
        while slot < min(stop, now):
            rows.append((slot, 0.4 * hours))
            slot += timedelta(hours=hours)
        return rows

    card = make_snapshot(energy=_variable(month_indexed=True, yearly_fixed_fee=60.0))
    # A settled card carries the rate at the index its month closed at.
    settled = make_snapshot(
        energy=_variable(
            current=1.1 * 0.29 + 0.02,
            month_indexed=True,
            yearly_fixed_fee=60.0,
            index_realised=0.29,
        )
    )
    hold_month_cards(hass, "eneco", "power_flex", settled, (1, 2))
    february = _month_key("eneco", "power_flex", "wallonia", date(2026, 2, 1))
    _monthly_snapshots(hass)[february] = card
    wired: dict[str, Any] = {"consumption_kwh": "sensor.cons", "solar_regime": "none"}
    on_it = make_entry(contract="power_flex", api_key="k", **wired)
    base = "custom_components.be_electricity_prices.energy_meters"
    with (
        patch(f"{base}._recorder_deltas", new=deltas),
        patch(f"{base}._live_today_kwh", new=AsyncMock(return_value=None)),
    ):
        coord = _DayAhead(source=spots)
        quoted, gap = await _quoted(
            hass,
            make_entry(contract="power_fix_one", **wired),
            coord,
            card,
            {"api_key": "typed"},
        )
        billed = await ytd_cost._compute_current_year_cost(
            hass,
            async_get_clientsession(hass),
            get("eneco"),
            card,
            on_it,
            historical_spots=spots,
            billed_peak_kw=0.0,
        )
    assert coord.asked == [date(2026, 2, 1)]
    assert gap == ""
    assert quoted is not None and billed is not None
    assert quoted == pytest.approx(billed, abs=1e-9)
    # 31 days at 0,29, 28 at 0,18 and 0,09 since, against 0,15 on each.
    kwh = 0.4 * 24
    on_index = 31 * (1.1 * 0.29) + 28 * (1.1 * 0.1915) + 19.5 * (1.1 * 0.1015)
    assert quoted > 0.02 * 78.5 * kwh + on_index * kwh


@pytest.mark.parametrize("own", [False, True], ids=["another", "the household's own"])
@pytest.mark.parametrize(
    "lacks",
    [
        "area today",
        "area in every closed month",
        "card of May",
        "days the walk left out",
    ],
)
async def test_a_year_lacking_a_card_is_left_out(
    hass: HomeAssistant, freezer: Any, lacks: str, own: bool
) -> None:
    """A month standing in for another still makes a figure, 8,5% to 23,3%
    high. The household's own contract has one on a stand-in, as its sensor
    does, so a quote that changes nothing reads zero, but not where the sensor
    itself leaves the days of a month out."""
    freezer.move_to(_NOW)
    card = make_snapshot(energy=_FLAT)
    elsewhere = make_snapshot(energy=_FLAT, dsos={"aieg": card.dsos["ores"]})
    hold_month_cards(
        hass,
        "eneco",
        "power_flex",
        elsewhere if "closed" in lacks else card,
        {*range(1, 12)} - ({5} if "May" in lacks else set()),
    )

    async def walk(*_args: Any, breakdown: dict[str, float], **_kw: Any) -> float:
        left_out = 31.0 if "walk" in lacks else 0.0
        breakdown |= {"days_seen": 357.0, "days_priced": 357.0 - left_out}
        return 700.0

    with patch.object(ytd_cost, "_compute_current_year_cost", walk):
        year = await _quoted(
            hass,
            make_entry(solar_regime="none"),
            _DayAhead(),
            elsewhere if lacks == "area today" else card,
            own=own,
        )
    right = own and "walk" not in lacks
    assert year == ((700.0, "") if right else (None, YTD_NO_CARD))


@pytest.mark.parametrize(
    ("missing", "year"),
    [
        (0, (700.0, "")),
        # The switch's own month counts for the days it had before it.
        (3, (None, YTD_NO_CARD)),
        (6, (None, YTD_NO_CARD)),
        (7, (700.0, "")),
    ],
)
async def test_the_days_before_a_switch_are_quoted_on_their_own_cards(
    hass: HomeAssistant, freezer: Any, missing: int, year: tuple[float | None, str]
) -> None:
    """The household was never billed for them on the contract it switched to,
    so there is no sensor to agree with: quoted over the whole year, a contract
    with cards from September on had eight months on September's, unsaid."""
    freezer.move_to(_NOW)
    before = make_entry(supplier="engie", contract="engie_easy_fixed").data
    entry = make_entry(
        supplier="eneco",
        contract="power_flex",
        solar_regime="none",
        previous_contracts=[{"until": "2026-06-15", "data": dict(before)}],
    )
    card = make_snapshot(energy=_FLAT)
    hold_month_cards(hass, "eneco", "power_flex", card, {*range(1, 12)} - {missing})
    with patch.object(
        ytd_cost, "_compute_current_year_cost", AsyncMock(return_value=700.0)
    ):
        assert await _quoted(hass, entry, _DayAhead(), card, own=True) == year


@pytest.mark.parametrize(
    ("energy", "months"),
    [
        # Ruled out by the running month, on the card at hand.
        (_variable(month_indexed=True), []),
        (DynamicRates(factor=1.0, base=0.01), []),
        # And by January, whose card no archive gives.
        (_FLAT, [date(2026, 1, 1)]),
    ],
)
async def test_a_year_left_out_reads_no_more_cards_than_it_takes(
    hass: HomeAssistant, freezer: Any, energy: Any, months: list[date]
) -> None:
    """Each month's card is a file to fetch, 20 seconds where its host is
    silent, for some sixty rows in a ranking: the months were read one and all
    for the load curve their cards name before one was found missing."""
    freezer.move_to(_NOW)
    asked = AsyncMock(return_value=None)
    walked = AsyncMock(return_value=700.0)
    with (
        patch.object(snapshot_months, "_month_row", asked),
        patch.object(ytd_cost, "_compute_current_year_cost", walked),
    ):
        year = await _quoted(
            hass,
            make_entry(solar_regime="none"),
            _DayAhead(),
            make_snapshot(energy=energy),
        )
    assert year == (None, YTD_NO_CARD if months else YTD_NO_INDEX)
    assert [call.args[5] for call in asked.await_args_list] == months
    walked.assert_not_awaited()


def _page(entry: Any, engine: Any, contract: str) -> Any:
    """What the one-off page's year rows read of it."""
    page: Any = SimpleNamespace(
        config_entry=entry,
        _compare={"supplier": entry.data["supplier"], "contract": contract},
        _engine=engine,
        _quoted_day_ahead=AsyncMock(return_value=({}, {})),
    )
    page._quoted_year = partial(
        compare_placeholders._PlaceholdersMixin._quoted_year, page
    )
    return page


async def _own(
    hass: HomeAssistant,
    entry: Any,
    coord: _DayAhead,
    card: SupplierSnapshot,
    counts: dict[str, float],
    walked: list[dict[str, Any]] | None = None,
    **home: Any,
) -> tuple[tuple[float | None, str], tuple[float | None, str]]:
    """The household's own year on ``card``, whose walk leaves ``counts``, and
    the same contract quoted on the page as it is held. ``walked`` is given
    what each of the two was billed on."""
    engine = compare_engine._SweepEngine(hass, entry, {})
    cards = dict.fromkeys(("raw_snapshot", "parsed_snapshot", "current_snapshot"), card)
    hh = _home(entry, **cards, **home)

    async def walk(*_args: Any, breakdown: dict[str, float], **kw: Any) -> float:
        breakdown |= counts
        if walked is not None:
            walked.append(kw)
        return 700.0

    with patch.object(ytd_cost, "_compute_current_year_cost", walk):
        own = await engine.own_year(hh, coord)
        quoted = await engine.quoted_year(
            hh,
            coord,
            engine.held_day_ahead(hh, coord),
            get("eneco"),
            "power_flex",
            entry,
            "mono",
            card,
            card,
            own=True,
        )
    return own, quoted


_PER_SLOT = InjectionRates(factor=0.9, base=-0.01)
_EXPORT = {"injection_ytd_kwh": 900.0}


@pytest.mark.parametrize(
    ("card", "wired", "counts", "year"),
    [
        # A feed-in that follows the spot per slot, credited on nothing: a
        # solar home's bill with no solar in it.
        (
            {"energy": _FLAT, "injection": _PER_SLOT},
            {"solar_regime": "injection"},
            _EXPORT | {"injection_hours_uncredited": 24.0},
            (None, YTD_NO_INDEX),
        ),
        # Nothing exported, or no meter to say so: the bill is whole.
        (
            {"energy": _FLAT, "injection": _PER_SLOT},
            {"solar_regime": "injection"},
            {},
            (700.0, ""),
        ),
        # An hour or two the exchange never published are cents of a year.
        (
            {"energy": _FLAT, "injection": _PER_SLOT},
            {"solar_regime": "injection", "api_key": "k"},
            _EXPORT | {"injection_hours_uncredited": 23.0},
            (700.0, ""),
        ),
        # A typed formula of the month's index, a day of it credited nothing.
        (
            {
                "energy": _FLAT,
                "injection": InjectionRates(factor=0.8, base=0.0, month_indexed=True),
            },
            {"solar_regime": "injection"},
            _EXPORT | {"injection_days_uncredited": 1.0},
            (None, YTD_NO_INDEX),
        ),
        # A dynamic contract's hours without their price.
        (
            {"energy": DynamicRates(factor=1.0, base=0.01)},
            {"api_key": "k"},
            {"hours_seen": 8556.0, "hours_priced": 8532.0},
            (None, YTD_NO_INDEX),
        ),
        (
            {"energy": DynamicRates(factor=1.0, base=0.01)},
            {"api_key": "k"},
            {"hours_seen": 8556.0, "hours_priced": 8533.0},
            (700.0, ""),
        ),
        # A month with no rate to bill a day at.
        (
            {"energy": _FLAT},
            {},
            {"days_seen": 357.0, "days_priced": 326.0},
            (None, YTD_NO_CARD),
        ),
        # Billed as its sensor bills it, at a figure worked out on an earlier
        # index, for want of a day-ahead source.
        ({"energy": _variable(month_indexed=True)}, {}, {}, (700.0, YTD_NO_INDEX)),
        ({"energy": _variable(month_indexed=True)}, {"api_key": "k"}, {}, (700.0, "")),
        # On a mean the load curve its card names is not held to weigh.
        (
            {"energy": _variable(month_indexed=True, rlp_indexed=True)},
            {"api_key": "k"},
            {},
            (700.0, YTD_NO_INDEX),
        ),
        # A feed-in index is the bill of who sells some, and no other.
        (
            {
                "energy": _FLAT,
                "injection": InjectionRates(
                    current=0.05, factor=0.9, base=0.0, month_indexed=True
                ),
            },
            {"solar_regime": "injection"},
            _EXPORT,
            (700.0, YTD_NO_INDEX),
        ),
        (
            {
                "energy": _FLAT,
                "injection": InjectionRates(
                    current=0.05, factor=0.9, base=0.0, month_indexed=True
                ),
            },
            {"solar_regime": "none"},
            _EXPORT,
            (700.0, ""),
        ),
    ],
)
async def test_the_own_year_is_the_sensor_s_or_left_out_where_that_is_short(
    hass: HomeAssistant,
    freezer: Any,
    card: dict[str, Any],
    wired: dict[str, Any],
    counts: dict[str, float],
    year: tuple[float | None, str],
) -> None:
    """The figure beside the sensor is the sensor's, with what a month of it
    stands on something else for want of. Only a bill short of a day or more
    is left out: judged on the card alone, a home on a Bolt fixed contract
    that exports nothing had no year at all, and a dynamic one missing half
    its day-ahead was shown at two thirds of its bill."""
    freezer.move_to(_NOW)
    held = _days(date(2026, 1, 1), _TODAY) if "api_key" in wired else None
    entry = make_entry(contract="power_flex", **({"solar_regime": "none"} | wired))
    priced = make_snapshot(**card)
    hold_month_cards(hass, "eneco", "power_flex", priced, range(1, 12))
    own, quoted = await _own(hass, entry, _DayAhead(held), priced, counts)
    assert own == year
    # What it stands on is said of the own row; the quote reads the same.
    assert quoted == ((700.0, "") if year[0] else year)


async def test_both_years_run_to_the_household_s_day_on_its_load_profile(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Read on 31 December and billed past midnight, the own row counted one
    day of the new year beside candidates counting the old one. And what a home
    draws by the hour follows its grid's profile, not the curve a contract's
    index is weighted by."""
    read = date(2026, 12, 31)
    freezer.move_to("2026-12-31 23:55:00+01:00")
    entry = make_entry(contract="power_flex", solar_regime="none")
    card = make_snapshot(energy=_FLAT)
    hold_month_cards(hass, "eneco", "power_flex", card, range(1, 12))
    freezer.move_to("2027-01-01 00:05:00+01:00")
    profile, curve = {(1, 1, 0): 2.0}, {(1, 1, 0): 3.0}
    walked: list[dict[str, Any]] = []
    with (
        patch.object(compare_year, "_coordinator_rlp_weights", return_value=profile),
        patch.object(compare_year, "_own_rlp_index_weights", return_value=curve),
        patch.object(
            compare_year, "month_index_weights", AsyncMock(return_value=curve)
        ),
    ):
        years = await _own(hass, entry, _DayAhead(), card, {}, walked, today_local=read)
    assert years == ((700.0, ""), (700.0, ""))
    billed = ("today", "rlp_weights", "rlp_index_weights")
    assert [[walk[name] for name in billed] for walk in walked] == [
        [read, profile, curve],
        [read, profile, curve],
    ]


@pytest.mark.parametrize("held", [True, False], ids=["a curve", "none"])
async def test_compensation_picked_on_the_page_nets_on_the_installation_s_curve(
    hass: HomeAssistant, freezer: Any, held: bool
) -> None:
    """A home on the injection tariff loads no load curve, and one it does not
    hold left the net as metered, 39 EUR out on MaxxFlex and the difference of
    another sign. Taken from the installation, else no figure."""
    freezer.move_to(_NOW)
    card = make_snapshot(energy=_FLAT)
    hold_month_cards(hass, "eneco", "power_flex", card, range(1, 12))
    wired: dict[str, Any] = {"contract": "power_flex", "api_key": "k"}
    entry = make_entry(solar_regime="injection", **wired)
    what_if = make_entry(solar_regime="compensation", **wired)
    coord = _DayAhead(_days(date(2026, 1, 1), _TODAY))
    walked: list[dict[str, Any]] = []
    curve = {"distinct": _CURVE} if held else {}
    with patch.object(coord, "quoted_rlp_weights", curve.get):
        picked = {"quote_entry": what_if, "overridden": True}
        years = await _own(hass, entry, coord, card, {}, walked, **picked)
        bill = AsyncMock(return_value=650.0)
        with patch.object(ytd_cost, "_compute_current_year_cost", bill):
            another = await _quoted(hass, what_if, coord, card, **picked)
    if not held:
        # The household's contract quoted on itself is netted like its own row.
        assert (*years, another) == ((None, YTD_NO_INDEX),) * 3
        assert walked == []
        bill.assert_not_awaited()
        return
    assert (*years, another) == ((700.0, ""), (700.0, ""), (650.0, ""))
    assert [walk["rlp_weights"] for walk in walked] == [_CURVE, _CURVE]
    assert bill.await_args is not None
    assert bill.await_args.kwargs["rlp_weights"] == _CURVE


async def test_a_compensation_home_without_its_curve_keeps_its_own_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Billed as metered by its sensor, so shown as that beside it, and said.
    Another contract netted on a curve of the installation would be set
    against it on another basis: 40 EUR apart for 7."""
    freezer.move_to(_NOW)
    card = make_snapshot(energy=_FLAT)
    hold_month_cards(hass, "eneco", "power_flex", card, range(1, 12))
    entry = make_entry(contract="power_flex", solar_regime="compensation")
    coord = _DayAhead()
    walked: list[dict[str, Any]] = []
    with patch.object(coord, "quoted_rlp_weights", lambda _blend: _CURVE):
        years = await _own(hass, entry, coord, card, {}, walked)
        another = await _quoted(hass, entry, coord, card)
    assert years == ((700.0, YTD_NO_INDEX), (700.0, ""))
    assert another == (None, YTD_NO_INDEX)
    assert [walk["rlp_weights"] for walk in walked] == [None, None]


async def test_a_year_whose_past_months_name_a_curve_not_held_is_left_out(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Today's card names no load curve and an earlier month's does: that month
    would settle on the plain mean."""
    freezer.move_to(_NOW)
    now = make_snapshot(energy=_variable(month_indexed=True))
    then = make_snapshot(energy=_variable(month_indexed=True, rlp_indexed=True))
    hold_month_cards(hass, "eneco", "power_flex", then, range(1, 12))
    entry = make_entry(contract="power_fix_one", solar_regime="none", api_key="k")
    coord = _DayAhead(_days(date(2026, 1, 1), _TODAY))
    bill = AsyncMock(return_value=700.0)
    with patch.object(ytd_cost, "_compute_current_year_cost", bill):
        assert await _quoted(hass, entry, coord, now) == (None, YTD_NO_INDEX)
        bill.assert_not_awaited()
        with patch.object(coord, "quoted_rlp_weights", lambda _blend: _CURVE):
            assert await _quoted(hass, entry, coord, now) == (700.0, "")


async def test_the_own_year_names_a_missing_card_before_a_missing_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Whichever month comes first. Hours left off for want of a card with a
    price for the home are not said to want a day-ahead price, though the
    walk counts the two together."""
    freezer.move_to(_NOW)
    entry = make_entry(contract="power_flex", solar_regime="none")
    card = make_snapshot(energy=_variable(month_indexed=True))
    hold_month_cards(hass, "eneco", "power_flex", card, {*range(1, 12)} - {5})
    own, _quoted = await _own(hass, entry, _DayAhead(), card, {})
    assert own == (700.0, YTD_NO_CARD)

    counts = {"hours_seen": 8556.0, "hours_priced": 540.0}
    flat = make_snapshot(energy=_FLAT)
    elsewhere = replace(flat, dsos={"aieg": flat.dsos["ores"]})
    hold_month_cards(hass, "eneco", "power_flex", elsewhere, range(1, 12))
    own, _quoted = await _own(hass, entry, _DayAhead(), flat, counts)
    assert own == (None, YTD_NO_CARD)
    # On another month's card and with its prices missing, the prices are why
    # it is left out.
    spot = make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))
    hold_month_cards(hass, "eneco", "power_flex", spot, {*range(1, 12)} - {5})
    own, _quoted = await _own(hass, entry, _DayAhead(), spot, counts)
    assert own == (None, YTD_NO_INDEX)


@pytest.mark.parametrize(
    ("own_months", "before", "year"),
    [
        (range(1, 12), [{}, {}], (900.0, "")),
        # One of them on another month's card or index, or the own months.
        (range(1, 12), [{}, {"gap": YTD_NO_CARD}], (900.0, YTD_NO_CARD)),
        (range(1, 12), [{"gap": YTD_NO_INDEX}, {}], (900.0, YTD_NO_INDEX)),
        (range(1, 11), [{"gap": YTD_NO_INDEX}, {}], (900.0, YTD_NO_CARD)),
        # One of them short of its energy, or with no price at all.
        (range(1, 12), [{}, {"gap": YTD_NO_INDEX, "short": True}], (None, "index")),
        (range(1, 12), [{"cost": None}, {}], (None, YTD_NO_CARD)),
    ],
)
async def test_the_own_year_answers_for_the_contracts_before_it_too(
    hass: HomeAssistant,
    freezer: Any,
    own_months: Any,
    before: list[dict[str, Any]],
    year: tuple[float | None, str],
) -> None:
    """The sensor adds them, so what one of them lacks the year lacks."""
    freezer.move_to(_NOW)
    entry = make_entry(supplier="eneco", contract="power_flex", solar_regime="none")
    card = make_snapshot(energy=_FLAT)
    hold_month_cards(hass, "eneco", "power_flex", card, own_months)
    rows = [
        replace(
            PricedPeriod(
                start=date(2026, 1, 1),
                end=date(2026, 3, 31),
                supplier="engie",
                contract="engie_easy_fixed",
                cost=100.0,
                month_cost=None,
                stand_in=False,
            ),
            **lacks,
        )
        for lacks in before
    ]
    with patch.object(
        contract_periods, "previous_as_quoted", AsyncMock(return_value=rows)
    ):
        own, _quoted_as_held = await _own(hass, entry, _DayAhead(), card, {})
    assert own == year


async def test_an_own_year_that_cannot_be_made_says_so(hass: HomeAssistant) -> None:
    """It fell to a dash with nothing said, beside rows that each say why."""
    entry = make_entry(supplier="eneco", contract="power_flex")
    engine = compare_engine._SweepEngine(hass, entry, {})
    failing = AsyncMock(side_effect=ExtractorError("the supplier is gone"))
    own = RankedRow("Eneco", 1200.0, is_own=True)
    hh = _home(entry, raw_snapshot=make_snapshot())
    page = _page(entry, engine, "power_flex")
    shown = {"current_ytd": "-"}
    with patch.object(engine, "_own_bill", failing):
        (ranked,) = await engine.fill_ytd_column(
            {"household": hh, "rows": [own], "labels": {}}, _DayAhead()
        )
        notes = await compare_placeholders._PlaceholdersMixin._year_rows(
            page, shown, hh, SimpleNamespace(), entry, "mono", None
        )
    assert (ranked.ytd, ranked.ytd_gap) == (None, YTD_NO_CARD)
    assert shown == {"current_ytd": "-"}
    assert [note.split(",")[0] for note in notes] == [
        "your own year to date is left out"
    ]


@pytest.mark.parametrize(("silent", "walks"), [("own", 1), ("first", 2)])
async def test_no_year_is_shown_on_meters_the_recorder_did_not_answer_for(
    hass: HomeAssistant, freezer: Any, silent: str, walks: int
) -> None:
    """Such a read reads as a meter that measured nothing: the page put the
    household's year at 291,69 EUR of fees where it cost 1186,95, or set it
    against an alternative's fees, 899 EUR cheaper."""
    freezer.move_to(_NOW)
    entry = make_entry(supplier="eneco", contract="power_flex", solar_regime="none")
    entry.add_to_hass(hass)
    card = make_snapshot(energy=_FLAT)
    engine = compare_engine._SweepEngine(hass, entry, {})
    hh = _home(entry, raw_snapshot=card, parsed_snapshot=card, current_snapshot=card)
    contracts = {"first": "mega_online_fixed", "second": "mega_smart_fixed"}
    for contract in ("power_flex", *contracts.values()):
        supplier = "eneco" if contract == "power_flex" else "mega"
        hold_month_cards(hass, supplier, contract, card, range(1, 12))
    walked: list[str] = []

    async def walk(*_args: Any, contract_override: str = "own", **_kw: Any) -> float:
        walked.append(contract_override)
        if contract_override == {"own": "own", **contracts}[silent]:
            energy_meters._note_failed_read("sensor.cons")
        return 700.0

    sweep = {
        "region": "wallonia",
        "household": hh,
        "rows": [
            RankedRow("own", 1200.0, is_own=True),
            *(RankedRow(label, 1100.0) for label in contracts),
            RankedRow("third", None, status="could not be priced"),
        ],
        "labels": {k: ("mega", v, False) for k, v in contracts.items()},
    }
    held = {("wallonia", "mega", v): (card, False) for v in contracts.values()}
    side = AsyncMock(return_value=("mono", "mono", entry, card))
    page = _page(make_entry(supplier="mega"), engine, contracts["first"])
    shown = {"current_ytd": "-", "compare_ytd": "-", "delta_ytd": "-"}
    with (
        patch.object(ytd_cost, "_compute_current_year_cost", walk),
        patch.object(compare_engine, "_sweep_rows", return_value=held),
        patch.object(engine, "_target_side", side),
    ):
        rows = await engine.fill_ytd_column(sweep, _DayAhead())
        assert len(walked) == walks, "nothing is priced past the read that failed"
        notes = await compare_placeholders._PlaceholdersMixin._year_rows(
            page, shown, hh, _DayAhead(), entry, "mono", (card, card)
        )
    assert len(walked) == 2 * walks
    assert [(row.ytd, row.ytd_gap) for row in rows] == [
        *[(None, YTD_UNREAD)] * 3,
        (None, ""),
    ]
    assert set(shown.values()) == {"-"}
    said = "no year to date is shown, as Home Assistant's recorder did not answer"
    assert [note.startswith(said) for note in notes] == [True]
    # Once under the table, on no row.
    text = _ranking_table(rows, ran_at=None, deferred=0)
    assert text.count(said[1:]) == 1
    assert "YTD" not in text


async def test_a_typed_card_stands_for_every_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The custom supplier's card is in no archive, and its household's own
    year is billed on it all the same."""
    freezer.move_to(_NOW)
    entry = make_entry(supplier="custom", contract="custom", solar_regime="none")
    card = make_snapshot(supplier="custom", contract="custom", energy=_FLAT)
    own, _quoted = await _own(hass, entry, _DayAhead(), card, {})
    assert own == (700.0, "")


@pytest.mark.parametrize(
    ("held", "source", "asked", "covered"),
    [
        # The year an earlier contract on the spot left up to May: the days
        # since are read, into a copy.
        (date(2026, 5, 3), _TODAY, True, True),
        (_TODAY, _TODAY, False, True),
        (None, _TODAY, True, True),
        # A fetch cut off partway, or that brings nothing, leaves what is held.
        (date(2026, 5, 3), date(2026, 9, 30), True, False),
        (date(2026, 5, 3), None, True, False),
        (None, date(2026, 9, 30), True, False),
    ],
)
async def test_a_feed_in_priced_per_hour_reads_the_whole_window(
    hass: HomeAssistant,
    freezer: Any,
    held: date | None,
    source: date | None,
    asked: bool,
    covered: bool,
) -> None:
    """With the entry's own key as with a typed one: any day short of the
    window would leave a part of the export uncredited."""
    freezer.move_to(_NOW)
    entry = make_entry(solar_regime="injection", api_key="k")
    first = date(2026, 1, 1)
    days = {} if held is None else _days(first, held)
    coord = _DayAhead(days, None if source is None else _days(first, source))
    page: Any = SimpleNamespace(_engine=compare_engine._SweepEngine(hass, entry, {}))
    spots, _quarters = await compare_placeholders._PlaceholdersMixin._quoted_day_ahead(
        page, _home(entry, compare_spot_injection=True), coord
    )
    assert coord.asked == ([first] if asked else [])
    assert spots == (_days(first, _TODAY) if covered else days)
    assert coord._historical_spots == days
    if covered and asked:
        assert coord.brought == [len(spots) - len(days)]


async def test_a_typed_key_asks_again_for_the_days_an_earlier_one_missed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry with no source holds what an earlier contract's key brought,
    and the day that key failed on waits for it to be asked again. The key
    typed on the page is another one, and asks for every day."""
    freezer.move_to(_NOW)
    entry = make_entry(solar_regime="injection")
    first = date(2026, 1, 1)
    coord = _DayAhead(_days(first, date(2026, 5, 3)), _days(first, _TODAY))
    coord._spot_day_retry_at[date(2026, 5, 4)] = dt_util.utcnow() + timedelta(hours=1)
    engine = compare_engine._SweepEngine(hass, entry, {"api_key": "typed"})
    page: Any = SimpleNamespace(_engine=engine)
    hh = _home(entry, compare_spot_injection=True)
    assert engine.held_day_ahead(hh, coord) == ({}, {})
    spots, _quarters = await compare_placeholders._PlaceholdersMixin._quoted_day_ahead(
        page, hh, coord
    )
    assert spots == _days(first, _TODAY)


@pytest.mark.parametrize(
    ("contract", "settlement", "own", "year"),
    [
        ("bolt_variable", None, True, (600.0, YTD_NO_CARD)),
        ("bolt_variable", True, False, (600.0, YTD_NO_INDEX)),
        ("bolt_online", None, False, (None, YTD_NO_INDEX)),
    ],
)
async def test_only_the_contract_held_is_billed_as_its_sensor_bills_it(
    hass: HomeAssistant,
    contract: str,
    settlement: bool | None,
    own: bool,
    year: tuple[float | None, str],
) -> None:
    """Quoted on another settlement, the household's own contract is another
    one, and is asked for its cards and its index like any other."""
    held: dict[str, Any] = {
        "supplier": "bolt",
        "contract": "bolt_variable",
        "region": "flanders",
        "dso": "iverlek",
    }
    entry = make_entry(**held)
    if settlement is not None:
        held["quarter_hourly"] = settlement
    quote = make_entry(**held)
    engine = SimpleNamespace(
        own_year=AsyncMock(return_value=year),
        quoted_year=AsyncMock(return_value=(None, YTD_NO_INDEX)),
    )
    page = _page(entry, engine, contract)
    shown = {"current_ytd": "-", "compare_ytd": "-", "delta_ytd": "-"}
    notes = await compare_placeholders._PlaceholdersMixin._year_rows(
        page,
        shown,
        SimpleNamespace(
            today_local=_TODAY, ytd_from=date(2026, 1, 1), overridden=False
        ),
        SimpleNamespace(),
        quote,
        "mono",
        (object(), object()),
    )
    assert engine.quoted_year.await_args.kwargs["own"] is own
    figure = "-" if year[0] is None else "600.00"
    assert shown == {"current_ytd": figure, "compare_ytd": "-", "delta_ytd": "-"}
    assert [note.split(",")[0] for note in notes] == [
        "your own year to date is left out"
        if year[0] is None
        else "your own year to date bills at least one month on another month's card"
        if year[1] == YTD_NO_CARD
        else "your own year to date bills at least one month at another index "
        "than its own",
        "Bolt's year to date is left out",
    ]


def test_a_row_without_a_year_to_date_says_what_it_lacks() -> None:
    """On its line by a tag, once under the table what the tag means, in the
    sensor for an automation, and after a restart as before it. The meters are
    the household's, so they are said once and tag no row."""
    rows = (
        RankedRow("Engie Easy Fixed", 1200.0, 900.0, is_own=True, ytd_gap=YTD_NO_CARD),
        RankedRow("Eneco Zon & Wind Flex", 1210.0, 910.0),
        RankedRow("OCTA+ Boost Fix", 1220.0, ytd_gap=YTD_NO_CARD),
        RankedRow("Luminus BasicFlex", 1230.0, ytd_gap=YTD_NO_INDEX),
        RankedRow("Bolt Online", 1240.0, ytd_gap=YTD_METERS),
    )
    text = _ranking_table(rows, ran_at=None, deferred=0)
    said = {
        row.label: next(line for line in text.splitlines() if row.label in line)
        for row in rows
    }
    assert [
        [tag in line for tag in ("`NO CARD`", "`NO INDEX`", "YTD")]
        for line in said.values()
    ] == [
        [False, False, True],
        [False, False, True],
        [True, False, True],
        [False, True, True],
        [False, False, False],
    ]
    legends = [
        "`NO CARD` no year-to-date figure: the card of one of",
        "`NO INDEX` no year-to-date figure: a month of it settles on",
        "The alternatives' year to date is left out, as an earlier contract",
        "Your own year to date bills at least one month on another month's",
        "Your own year to date bills at least one month at another index",
        "Your own year to date is left out, as a day or more of it settles",
        "Your own year to date is left out, as at least one month of it could",
    ]
    assert [text.count(legend) for legend in legends] == [1, 1, 1, 1, 0, 0, 0]
    # An entry that reads no archive, an area a card leaves out, and a card
    # that names an index and prints no formula are among what each stands for.
    for cause in (
        "in no archive your entry reads, could not be read just now, or has no "
        "price for your home.",
        "not held here, or on a formula its card does not print (",
    ):
        assert cause in text
    # What the own row stands on is no reason to tag or explain the others.
    alone = _ranking_table(rows[:2], ran_at=None, deferred=0)
    assert [alone.count(legend) for legend in legends] == [0, 0, 0, 1, 0, 0, 0]
    printed = (replace(rows[0], ytd_gap=YTD_NO_INDEX), rows[1])
    alone = _ranking_table(printed, ran_at=None, deferred=0)
    assert [alone.count(legend) for legend in legends] == [0, 0, 0, 0, 1, 0, 0]
    # Without a figure it says what it lacks as they do, and why.
    for gap, tag, said_of in (
        (YTD_NO_INDEX, "`NO INDEX`", [0, 1, 0, 0, 0, 1, 0]),
        (YTD_NO_CARD, "`NO CARD`", [1, 0, 0, 0, 0, 0, 1]),
    ):
        empty = replace(rows[0], ytd=None, ytd_gap=gap)
        text = _ranking_table((empty, rows[1]), ran_at=None, deferred=0)
        assert f"YTD {tag}" in next(
            line for line in text.splitlines() if empty.label in line
        )
        assert [text.count(legend) for legend in legends] == said_of
    # A reason a stored ranking brings from another version is passed over.
    unknown = (replace(rows[0], ytd=None, ytd_gap="weather"), rows[1])
    text = _ranking_table(unknown, ran_at=None, deferred=0)
    assert [text.count(legend) for legend in legends] == [0] * 7

    ran = DailyCompare(
        rows=rows, own=1200.0, priced=5, total=5, ran_at=dt_util.utcnow()
    )
    kept = _daily_compare_to_dict(ran)
    assert _daily_compare_from_dict(kept) == ran
    # Stored by a version that did not say, whose figures stood on anything,
    # or damaged.
    del kept["rows"][1]["ytd_gap"], kept["rows"][2]["ytd_gap"]
    kept["rows"][3]["ytd_gap"] = 7
    restored = _daily_compare_from_dict(kept)
    assert restored is not None
    assert [(row.annual, row.ytd, row.ytd_gap) for row in restored.rows] == [
        (1200.0, 900.0, YTD_NO_CARD),
        (1210.0, None, ""),
        (1220.0, None, ""),
        (1230.0, None, ""),
        (1240.0, None, YTD_METERS),
    ]

    coord: Any = SimpleNamespace(
        data=None, entry=make_entry(), daily_compare=ran, intended_unique_ids={}
    )
    ranking = PotentialSavingSensor(coord).extra_state_attributes["ranking"]
    assert [row.get("ytd_gap") for row in ranking] == [
        YTD_NO_CARD,
        None,
        YTD_NO_CARD,
        YTD_NO_INDEX,
        YTD_METERS,
    ]
    # Last night's reasons are about last year.
    old = DailyCompare(
        rows=rows,
        own=1200.0,
        priced=5,
        total=5,
        ran_at=dt_util.utcnow() - timedelta(days=370),
    )
    assert {(row.ytd, row.ytd_gap) for row in old.current_rows} == {(None, "")}
