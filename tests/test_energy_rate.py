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

"""The energy_rate action: the energy price of each month, register by
register, to project a supplier's coming bill with (``energy_rate.py``)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import energy_rate, snapshot_months
from custom_components.be_electricity_prices.bill_check import has_own_card
from custom_components.be_electricity_prices.cohort import _month_snapshot_cache
from custom_components.be_electricity_prices.const import (
    CONF_KEYLESS_SPOTS,
    CONF_PREVIOUS_CONTRACTS,
    DOMAIN,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.providers import get as get_extractor
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    SpotMonthlyRates,
    TimeOfUseRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot
from custom_components.be_electricity_prices.snapshot_store import (
    _month_key,
    _monthly_snapshots,
)
from tests import make_entry, make_snapshot, make_stub_extractor
from tests.harness import MockConfigEntry
from tests.test_bill_cost import _eneco_card

NOW = "2026-12-18 12:00:00+01:00"
NOVEMBER = date(2026, 11, 1)
DECEMBER = date(2026, 12, 1)
JANUARY = date(2027, 1, 1)
# Evening hours weigh twice the others, as a load profile's peak would.
CURVE = {
    (m, d, h): 2.0 if 18 <= h <= 21 else 1.0
    for m in range(1, 13)
    for d in range(1, 32)
    for h in range(24)
}


def _spots(
    first: date, until: date, evening: float, rest: float
) -> dict[datetime, float]:
    """An hourly day-ahead price from ``first`` up to ``until``, local hours
    18 to 21 at ``evening`` and the others at ``rest``."""
    out: dict[datetime, float] = {}
    hour = dt_util.as_utc(dt_util.start_of_local_day(first))
    stop = dt_util.as_utc(dt_util.start_of_local_day(until))
    while hour < stop:
        local = dt_util.as_local(hour)
        out[hour] = evening if 18 <= local.hour <= 21 else rest
        hour += timedelta(hours=1)
    return out


async def _entry(
    hass: HomeAssistant, card: SupplierSnapshot, **extra: Any
) -> MockConfigEntry:
    from custom_components.be_electricity_prices import async_setup

    assert await async_setup(hass, {})
    data: dict[str, Any] = {"solar_regime": "none", CONF_KEYLESS_SPOTS: True}
    entry = make_entry(**(data | extra))
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._set_snapshot(card)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = coordinator
    return entry


@contextmanager
def _offline(
    current: SupplierSnapshot,
    cards: Mapping[date, SupplierSnapshot] | None = None,
    spots: dict[datetime, float] | None = None,
    *,
    own: bool = True,
) -> Iterator[dict[str, Any]]:
    """No network: each month on ``cards``' card, else ``current``; the
    day-ahead ``spots``; ``CURVE`` the load curve of every year."""
    seen: dict[str, Any] = {"curves": [], "shared": [], "holds": [], "asked": []}

    def cache(*_a: Any, **_k: Any) -> Any:
        async def card_for(day: date) -> SupplierSnapshot:
            seen["asked"].append(day)
            return (cards or {}).get(day.replace(day=1), current)

        return card_for

    async def fetch_spots(coordinator: Any, *_a: Any) -> Any:
        seen["holds"].append(coordinator._spot_prune_holds)
        return dict(spots or {}), {}

    async def curve(_self: Any, year: int, _blend: str) -> Any:
        seen["curves"].append(year)
        return CURVE, True

    async def shared(_self: Any, year: int) -> Any:
        seen["shared"].append(year)
        return {"distinct": CURVE}, {}

    with (
        patch.object(energy_rate, "get_extractor", return_value=make_stub_extractor()),
        patch.object(energy_rate, "_month_snapshot_cache", new=cache),
        patch.object(energy_rate, "_ensure_dynamic_spots", new=fetch_spots),
        patch.object(energy_rate, "has_own_card", AsyncMock(return_value=own)),
        patch.object(
            energy_rate, "signing_card_not_read", AsyncMock(return_value=None)
        ),
        patch.object(BePricesCoordinator, "rlp_year_curve", new=curve),
        patch.object(BePricesCoordinator, "_shared_rlp_blends", new=shared),
    ):
        yield seen


async def _rates(
    hass: HomeAssistant, entry_id: str, start: str, end: str, user: str | None = None
) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN,
        "energy_rate",
        {"entry_id": entry_id, "start": start, "end": end},
        blocking=True,
        return_response=True,
        context=Context(user_id=user),
    )
    assert isinstance(response, dict)
    return response


def _by_month(got: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["month"]: row for row in got["months"]}


@pytest.mark.parametrize(
    ("supplier", "contract", "fixed"),
    [
        ("totalenergies", "totalenergies_mycomfort_smart_fixed", True),
        ("totalenergies", "totalenergies_mycomfort_smart", False),
    ],
)
async def test_a_month_ahead_is_final_on_bands_fixed_for_the_term(
    hass: HomeAssistant, freezer: Any, supplier: str, contract: str, fixed: bool
) -> None:
    """TotalEnergies Smart Fixe: its bands are as fixed as a fixed card's."""
    freezer.move_to(NOW)
    card = make_snapshot(
        supplier=supplier,
        contract=contract,
        energy=TimeOfUseRates(peak=0.3, transition=0.25, offpeak=0.2),
    )
    entry = await _entry(hass, card, meter="dynamic")
    with _offline(card):
        got = await _rates(hass, entry.entry_id, "2026-12-01", "2027-01-31")
    assert _by_month(got)["2027-01"]["provisional"] is not fixed


async def test_a_fixed_card_gives_each_register_its_rate(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A bi-hourly fixed card: day and night at the card's rates, each month,
    and a month ahead on the card in hand is final, since the price is
    fixed. Nothing varies within a register, so no profile is read."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=FixedRates(single=0.30, peak=0.32, offpeak=0.25))
    entry = await _entry(hass, card, meter="bi")
    with _offline(card) as seen:
        got = await _rates(hass, entry.entry_id, "2026-11-01", "2027-01-31")
    months = _by_month(got)
    assert list(months) == ["2026-11", "2026-12", "2027-01"]
    for row in months.values():
        assert row["registers"] == {"offpeak": 0.25, "peak": 0.32}
        assert row["provisional"] is False
        assert row["stand_in_card"] is False
    assert got["signing_month_not_read"] is None
    assert got["profiles_not_read"] == []
    assert seen["curves"] == []
    # The day-ahead the months are priced on is held from the prune.
    assert seen["holds"] == [1]
    assert entry.runtime_data._spot_prune_holds == 0


async def test_each_month_bills_on_its_own_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A closed month on the card it was billed on, a month after this one on
    the card in hand, never asked of the supplier; one with no card of its
    own is named, the running month included until its card is out."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=FixedRates(single=0.30))
    october = make_snapshot(energy=FixedRates(single=0.28))
    entry = await _entry(hass, card)
    with _offline(card, {date(2026, 10, 1): october}, own=False) as seen:
        got = await _rates(hass, entry.entry_id, "2026-10-15", "2027-02-01")
    months = _by_month(got)
    assert months["2026-10"]["registers"] == {"single": 0.28}
    assert months["2026-10"]["stand_in_card"] is True
    assert months["2026-12"]["stand_in_card"] is True
    assert months["2027-02"]["stand_in_card"] is False
    assert months["2027-02"]["registers"] == {"single": 0.30}
    assert all(day < JANUARY for day in seen["asked"])


@pytest.mark.parametrize(
    ("contract", "in_hand", "extra", "named"),
    [
        ("power_fix_one", "2026-10", {}, True),
        ("power_fix_one", "2026-11", {}, False),
        # Signed on October's card, whose price is locked.
        ("power_fix_one", "2026-10", {"tariff_card_date": "2026-10-01"}, False),
        # Signed on November's, not out yet, or at the price typed.
        ("power_fix_one", "2026-10", {"tariff_card_date": "2026-11-01"}, True),
        (
            "power_fix_one",
            "2026-10",
            {"tariff_card_date": "2026-11-01", "manual_energy_single": 0.15},
            False,
        ),
        # Without the day-ahead the month is billed at the price its card
        # prints, and with it on the signed formula.
        (
            "power_flex",
            "2026-10",
            {"tariff_card_date": "2026-10-01", CONF_KEYLESS_SPOTS: False},
            True,
        ),
        ("power_flex", "2026-10", {"tariff_card_date": "2026-10-01"}, False),
        ("power_flex", "2026-10", {}, True),
    ],
)
async def test_the_running_month_is_named_until_its_card_is_out(
    hass: HomeAssistant,
    freezer: Any,
    contract: str,
    in_hand: str,
    extra: dict[str, Any],
    named: bool,
) -> None:
    """4 November 2026, Eneco's November card not read by any archive: the
    month is priced on October's, and said to be on its own card. A price the
    contract locked when it was signed is not that card's to change."""
    freezer.move_to("2026-11-04 12:00:00+01:00")
    october = _eneco_card(contract, "2026-10")

    async def row(*args: Any, **_k: Any) -> SupplierSnapshot | None:
        return october if args[5] == date(2026, 10, 1) else None

    entry = await _entry(
        hass, _eneco_card(contract, in_hand), contract=contract, **extra
    )
    spots = _spots(date(2026, 10, 1), date(2026, 11, 5), 0.2, 0.1)
    with (
        _offline(october, spots=spots),
        patch.object(energy_rate, "get_extractor", get_extractor),
        patch.object(energy_rate, "_month_snapshot_cache", _month_snapshot_cache),
        patch.object(energy_rate, "has_own_card", has_own_card),
        patch.object(snapshot_months, "_month_row", new=row),
    ):
        got = await _rates(hass, entry.entry_id, "2026-10-01", "2026-12-31")
    months = _by_month(got)
    assert {month: row["stand_in_card"] for month, row in months.items()} == {
        "2026-10": False,
        "2026-11": named,
        "2026-12": False,
    }


async def test_a_variable_card_ahead_may_still_change(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The running month's variable price is published; the months after it
    are on the card in hand, which next month's replaces."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=VariableRates(current=0.27))
    entry = await _entry(hass, card)
    with _offline(card):
        got = await _rates(hass, entry.entry_id, "2026-12-01", "2027-01-31")
    months = _by_month(got)
    assert months["2026-12"] == {
        "month": "2026-12",
        "registers": {"single": 0.27},
        "provisional": False,
        "stand_in_card": False,
    }
    assert months["2027-01"]["provisional"] is True


async def test_a_dynamic_month_is_weighted_on_the_load_profile(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Each hour's price weighted on the profile: the evening's dearer hours
    weigh twice. The running month is priced on its hours held and the rest
    on the last closed month's mean, and a month ahead on that mean, both
    provisional."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=DynamicRates(factor=1.0, base=0.01))
    entry = await _entry(hass, card)
    # The profile the entry's tick holds, which its walks weight on.
    entry.runtime_data._rlp_weights = CURVE
    entry.runtime_data._rlp_blend = "distinct"
    spots = _spots(NOVEMBER, DECEMBER, 0.20, 0.10) | _spots(
        DECEMBER, date(2026, 12, 18), 0.40, 0.30
    )
    with _offline(card, spots=spots) as seen:
        got = await _rates(hass, entry.entry_id, "2026-11-01", "2027-01-31")
    months = _by_month(got)

    # 4 evening hours at weight 2 against 20 at weight 1, every day.
    def weighted(evening: float, rest: float) -> float:
        return (4 * 2 * evening + 20 * rest) / (4 * 2 + 20)

    november = weighted(0.20, 0.10)
    # 1 to 17 December held, the 14 days after on November's mean.
    december = (17 * weighted(0.40, 0.30) + 14 * november) / 31
    for month, rate, provisional in (
        ("2026-11", november, False),
        ("2026-12", december, True),
        ("2027-01", november, True),
    ):
        row = months[month]
        assert row["registers"]["single"] == pytest.approx(rate + 0.01, abs=2e-6)
        assert row["provisional"] is provisional, month
    assert seen["curves"] == [2026, 2027]
    assert seen["shared"] == []


async def test_a_dynamic_bi_hourly_meter_is_weighted_per_register(
    hass: HomeAssistant, freezer: Any
) -> None:
    """On a bi-hourly meter each register is weighted on its own hours, and
    a month ahead takes each register's own price of the last closed
    month."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    entry = await _entry(hass, card, meter="bi")
    spots = _spots(NOVEMBER, DECEMBER, 0.20, 0.10) | _spots(
        DECEMBER, date(2026, 12, 18), 0.40, 0.30
    )
    with _offline(card, spots=spots):
        got = await _rates(hass, entry.entry_id, "2026-11-01", "2027-01-31")
    months = _by_month(got)
    november = months["2026-11"]["registers"]
    assert set(november) == {"offpeak", "peak"}
    # Every evening hour is a day hour on weekdays, so the day register is
    # dearer than the night one, which only weekends' evenings reach.
    assert november["peak"] > november["offpeak"]
    january = months["2027-01"]["registers"]
    assert january == pytest.approx(november, abs=2e-6)
    # December's own dearer hours are not what January is priced on.
    assert months["2026-12"]["registers"]["peak"] > november["peak"] + 0.05


async def test_a_month_whose_card_names_a_profile_is_weighted_on_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Luminus BasicFlex left the profile-weighted Belpex on its November 2026
    card. October, priced on its own card, takes the index that card names,
    as the year to date bills it, and not the profile the entry's net is
    spread on."""
    freezer.move_to(NOW)
    first = date(2026, 10, 1)
    plain = SpotMonthlyRates(factor=1.0, base=0.0)
    card = make_snapshot(energy=plain)
    october = make_snapshot(
        energy=replace(plain, rlp_indexed=True, rlp_blend="columns")
    )
    entry = await _entry(hass, card)
    key = _month_key(
        entry.data["supplier"], entry.data["contract"], entry.data["region"], first
    )
    _monthly_snapshots(hass)[key] = october
    flat = dict.fromkeys(CURVE, 1.0)
    blends = {"distinct": flat, "columns": CURVE}
    spots = _spots(first, date(2026, 12, 18), 0.20, 0.10)
    with (
        _offline(card, {first: october}, spots=spots),
        patch.object(
            BePricesCoordinator,
            "_shared_rlp_blends",
            AsyncMock(return_value=(blends, {})),
        ),
    ):
        got = await _rates(hass, entry.entry_id, "2026-10-01", "2026-11-30")
    months = _by_month(got)
    # 4 evening hours at weight 2 against 20 at weight 1.
    assert months["2026-10"]["registers"]["single"] == pytest.approx(
        (4 * 2 * 0.20 + 20 * 0.10) / 28, abs=2e-6
    )
    assert months["2026-11"]["registers"]["single"] == pytest.approx(
        (4 * 0.20 + 20 * 0.10) / 24, abs=2e-6
    )


async def test_the_month_before_the_window_only_gives_its_prices(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The last closed month is walked for the prices of the months ahead
    only: a card of it that cannot price the entry fails nothing."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    broken = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0), dsos={})
    entry = await _entry(hass, card)
    spots = _spots(NOVEMBER, date(2026, 12, 18), 0.10, 0.10)
    with _offline(card, {NOVEMBER: broken}, spots=spots):
        got = await _rates(hass, entry.entry_id, "2027-01-01", "2027-01-31")
    assert [row["month"] for row in got["months"]] == ["2027-01"]
    assert got["months"][0]["registers"] == {"single": pytest.approx(0.10)}


async def test_a_month_indexed_card_holds_the_latest_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A closed month settled at its published index is final; the running
    month's index is not out, nor a month ahead's, which is priced at the
    last one published, not at the running month's first days."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=SpotMonthlyRates(factor=1.0, base=0.02))
    november = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.02, index_realised=0.09)
    )
    entry = await _entry(hass, card)
    spots = _spots(DECEMBER, date(2026, 12, 18), 0.12, 0.12)
    with _offline(card, {NOVEMBER: november}, spots=spots):
        got = await _rates(hass, entry.entry_id, "2026-11-01", "2027-01-31")
    months = _by_month(got)
    assert months["2026-11"]["registers"] == {"single": 0.11}
    assert months["2026-11"]["provisional"] is False
    assert months["2026-12"]["registers"]["single"] == pytest.approx(0.14)
    assert months["2026-12"]["provisional"] is True
    assert months["2027-01"]["registers"]["single"] == pytest.approx(0.11)
    assert months["2027-01"]["provisional"] is True


async def test_a_later_month_of_the_quarter_waits_for_a_closed_one(
    hass: HomeAssistant, freezer: Any
) -> None:
    """On the first of a quarter ComfyFlex's later months took the quarter's
    first day for their index, 0,05 EUR/kWh too much on 1 April 2026."""
    freezer.move_to("2026-12-02 12:00:00+01:00")
    leg = SpotMonthlyRates(factor=1.0, base=0.0, quarter_indexed=True)
    card = make_snapshot(energy=leg)
    entry = await _entry(hass, card)
    spots = _spots(date(2026, 10, 1), date(2026, 12, 3), 0.1, 0.1)
    with _offline(card, spots=spots):
        got = await _rates(hass, entry.entry_id, "2026-12-01", "2026-12-31")
    assert _by_month(got)["2026-12"]["registers"]["single"] == pytest.approx(0.1)

    freezer.move_to("2026-10-01 12:00:00+02:00")
    september = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.0, index_realised=0.08)
    )
    spots = _spots(date(2026, 10, 1), date(2026, 10, 2), 0.3, 0.3)
    with _offline(card, {date(2026, 9, 1): september}, spots=spots):
        got = await _rates(hass, entry.entry_id, "2026-10-01", "2026-12-31")
    months = _by_month(got)
    assert [m["registers"]["single"] for m in months.values()] == pytest.approx(
        [0.3, 0.08, 0.08]
    )
    assert all(m["provisional"] for m in months.values())


async def test_a_stated_index_is_what_the_months_ahead_are_priced_on(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A closed Mega month bills the rates its card states, at an index it
    names too. The hours' own prices were handed on instead, per register:
    4,4 c/kWh too much by day and 3,2 too little by night."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=SpotMonthlyRates(factor=1.0, base=0.0))
    november = make_snapshot(
        energy=VariableRates(
            current=0.2, peak=0.22, offpeak=0.18, month_indexed=True, index_realised=0.1
        )
    )
    entry = await _entry(hass, card, meter="bi")
    spots = _spots(NOVEMBER, date(2026, 12, 18), 0.4, 0.02)
    with _offline(card, {NOVEMBER: november}, spots=spots):
        got = await _rates(hass, entry.entry_id, "2026-11-01", "2027-01-31")
    months = _by_month(got)
    assert months["2026-11"]["registers"] == {"offpeak": 0.18, "peak": 0.22}
    assert months["2026-11"]["provisional"] is False
    assert months["2027-01"]["registers"] == {"offpeak": 0.1, "peak": 0.1}


async def test_a_price_printed_at_an_earlier_index_is_provisional(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With no day-ahead source the running month is billed at the printed
    price, an estimate until the month's index is out."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=VariableRates(current=0.27, month_indexed=True))
    entry = await _entry(hass, card, keyless_spots=False)
    with _offline(card):
        got = await _rates(hass, entry.entry_id, "2026-12-01", "2026-12-31")
    assert got["months"][0]["registers"] == {"single": 0.27}
    assert got["months"][0]["provisional"] is True


async def test_a_closed_month_with_missing_prices_is_provisional(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A closed month the day-ahead is not all held for is priced on the
    hours that are, and may still move."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    entry = await _entry(hass, card)
    spots = _spots(date(2026, 11, 10), date(2026, 12, 18), 0.10, 0.10)
    with _offline(card, spots=spots):
        got = await _rates(hass, entry.entry_id, "2026-11-01", "2026-11-30")
    (row,) = got["months"]
    assert row["registers"] == {"single": pytest.approx(0.10)}
    assert row["provisional"] is True


async def test_a_month_that_cannot_be_priced_is_refused(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card without the entry's network row prices nothing, nor a dynamic
    month with no day-ahead at all held to price it on."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=FixedRates(single=0.30), dsos={})
    entry = await _entry(hass, card)
    with _offline(card), pytest.raises(HomeAssistantError) as err:
        await _rates(hass, entry.entry_id, "2026-12-01", "2026-12-31")
    assert err.value.translation_key == "window_not_priced"
    assert "no row for DSO ores" in str(err.value.translation_placeholders)
    dynamic = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    entry = await _entry(hass, dynamic)
    with _offline(dynamic), pytest.raises(HomeAssistantError) as err:
        await _rates(hass, entry.entry_id, "2027-01-01", "2027-01-31")
    assert err.value.translation_key == "window_not_priced"


async def test_months_outside_the_cards_or_the_contract_are_refused(
    hass: HomeAssistant, hass_admin_user: Any, hass_read_only_user: Any, freezer: Any
) -> None:
    freezer.move_to(NOW)
    card = make_snapshot(energy=FixedRates(single=0.30))
    entry = await _entry(
        hass,
        card,
        **{
            CONF_PREVIOUS_CONTRACTS: [
                {
                    "until": "2026-06-15",
                    "data": dict(make_entry(contract="power_flex").data),
                }
            ]
        },
    )
    admin = hass_admin_user.id
    for start, end, key in (
        ("2026-08-02", "2026-08-01", "window_reversed"),
        ("2026-06-14", "2026-08-01", "window_before_switch"),
        ("2026-07-01", "2028-03-01", "rate_end_too_late"),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await _rates(hass, entry.entry_id, start, end, admin)
        assert err.value.translation_key == key, (start, end)
    with _offline(card):
        got = await _rates(hass, entry.entry_id, "2026-06-15", "2028-02-29", admin)
    assert got["months"][-1]["month"] == "2028-02"
    today = date(2026, 12, 18)
    with pytest.raises(ServiceValidationError) as err:
        energy_rate.check_months({}, date(2023, 12, 31), date(2024, 1, 31), today)
    assert err.value.translation_key == "bill_start_too_early"
    assert err.value.translation_placeholders == {"earliest": "2024-01-01"}
    energy_rate.check_months({}, date(2024, 1, 1), date(2024, 1, 31), today)
    assert energy_rate.earliest_month(date(2023, 6, 1)) == date(2022, 2, 1)
    with pytest.raises(Unauthorized):
        await _rates(
            hass, entry.entry_id, "2026-12-01", "2026-12-31", hass_read_only_user.id
        )


async def test_a_profile_not_held_by_the_entry_leaves_it_alone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry whose tick holds no load profile has it read from the curves
    held for the installation, its own state untouched, and a year not
    published yet stands on this one's and is named."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    entry = await _entry(hass, card)
    coordinator = entry.runtime_data
    spots = _spots(NOVEMBER, date(2026, 12, 18), 0.20, 0.10)
    with _offline(card, spots=spots) as seen:
        got = await _rates(hass, entry.entry_id, "2026-12-01", "2027-01-31")
    assert seen["curves"] == []
    assert coordinator._rlp_weights == {}
    assert got["profiles_not_read"] == ["load 2027"]
    # November is walked for the latest prices too; 2027 is never asked.
    assert set(seen["shared"]) == {2026}


async def test_the_months_on_the_real_card_path(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Through the walk's own month cards: a closed month's own card, with
    no signing cohort to splice in."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=FixedRates(single=0.30))
    october = make_snapshot(energy=FixedRates(single=0.26))

    async def month_card(*args: Any, **_k: Any) -> SupplierSnapshot | None:
        return october if args[5] == date(2026, 10, 1) else None

    entry = await _entry(hass, card)
    with (
        patch.object(energy_rate, "get_extractor", return_value=make_stub_extractor()),
        patch.object(snapshot_months, "month_card", new=month_card),
        patch.object(energy_rate, "has_own_card", AsyncMock(return_value=True)),
        patch.object(
            energy_rate, "signing_card_not_read", AsyncMock(return_value=None)
        ),
        patch.object(
            energy_rate, "_ensure_dynamic_spots", AsyncMock(return_value=({}, {}))
        ),
    ):
        got = await _rates(hass, entry.entry_id, "2026-10-01", "2026-12-31")
    months = _by_month(got)
    assert months["2026-10"]["registers"] == {"single": 0.26}
    assert months["2026-12"]["registers"] == {"single": 0.30}


async def test_a_month_indexed_time_of_use_leg_is_weighted_too(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A time-of-use card re-priced on its month's index moves by the slot
    within a register, as the printed card does: both are weighted on the
    profile, and at the same index price the same."""
    freezer.move_to(NOW)
    spots = _spots(NOVEMBER, date(2026, 12, 18), 0.10, 0.10)
    leg = SpotMonthlyRates(
        factor=1.0,
        base=0.30,
        factor_peak=1.0,
        base_peak=0.30,
        factor_transition=1.0,
        base_transition=0.20,
        factor_offpeak=1.0,
        base_offpeak=0.10,
        weekend_rule="weekend_no_peak",
        index_realised=0.10,
    )
    printed = TimeOfUseRates(
        peak=0.40, transition=0.30, offpeak=0.20, weekend_rule="weekend_no_peak"
    )
    got: list[dict[str, float]] = []
    for energy in (leg, printed):
        card = make_snapshot(energy=energy)
        entry = await _entry(hass, card, meter="dynamic")
        entry.runtime_data._rlp_weights = CURVE
        with _offline(card, spots=spots) as seen:
            answer = await _rates(hass, entry.entry_id, "2026-11-01", "2026-11-30")
        assert seen["curves"] == [2026]
        got.append(_by_month(answer)["2026-11"]["registers"])
    assert got[0] == pytest.approx(got[1], abs=2e-6)


async def test_each_year_is_weighted_on_its_own_curve(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month is priced the same in a window over a year as asked alone:
    each year's hours on that year's curve, not the later one's."""
    freezer.move_to(NOW)
    card = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    entry = await _entry(hass, card)
    entry.runtime_data._rlp_weights = CURVE
    flat = dict.fromkeys(CURVE, 1.0)
    spots = _spots(date(2025, 12, 1), date(2026, 12, 18), 0.20, 0.10)

    async def curve(_self: Any, year: int, _blend: str) -> Any:
        return (flat if year == 2025 else CURVE), True

    with (
        _offline(card, spots=spots),
        patch.object(BePricesCoordinator, "rlp_year_curve", new=curve),
    ):
        alone = await _rates(hass, entry.entry_id, "2025-12-01", "2025-12-31")
        both = await _rates(hass, entry.entry_id, "2025-12-01", "2026-12-31")
    december = _by_month(alone)["2025-12"]["registers"]["single"]
    assert december == pytest.approx((4 * 0.20 + 20 * 0.10) / 24, abs=2e-6)
    assert _by_month(both)["2025-12"]["registers"]["single"] == december
    assert both["profiles_not_read"] == []
