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

"""A comparison's candidates priced on the running month's index.

A card billed on the delivery month's index prints a rate worked at an earlier
one's. The household's own contract is priced on the month that runs, so the
others are too wherever the page holds every day of it so far; where it does
not, such a card keeps the rate it prints.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.compare_engine import (
    _sweep_rows,
    _SweepEngine,
)
from custom_components.be_electricity_prices.compare_inputs import _on_running_index
from custom_components.be_electricity_prices.providers._rates import (
    FixedRates,
    InjectionRates,
    SpotMonthlyRates,
    VariableRates,
)
from tests import make_entry
from tests.test_options_flow import (
    _compare_placeholders,
    _real_coordinator,
    _stub_snapshot,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

_TODAY = date(2026, 12, 20)
_MONTH = date(2026, 12, 1)
_QUARTER = date(2026, 10, 1)


def _days(first: date, price: float = 0.25) -> dict[datetime, float]:
    """Hours at ``price`` from ``first`` through yesterday."""
    start = dt_util.start_of_local_day(first).astimezone(UTC)
    today = dt_util.start_of_local_day(_TODAY).astimezone(UTC)
    return {
        start + timedelta(hours=h): price
        for h in range(int((today - start).total_seconds() // 3600))
    }


def _without(spots: dict[datetime, float], day: date) -> dict[datetime, float]:
    return {ts: v for ts, v in spots.items() if dt_util.as_local(ts).date() != day}


def _card(
    injection: InjectionRates | None = None, *, quarter: bool = False, **more: Any
) -> Any:
    """A card billing 1,0 x index + 0,02 and printing 0,10 for it, the index
    being the month's, or the quarter's."""
    return replace(
        _stub_snapshot("cociter", "cociter_variable", 0.1),
        energy=VariableRates(
            current=0.10,
            formula_factor=1.0,
            formula_base=0.02,
            yearly_fixed_fee=60.0,
            month_indexed=not quarter,
            quarter_indexed=quarter,
            **more,
        ),
        injection=injection,
    )


def _printed(card: Any) -> Any:
    """``card`` as a contract billing the rate it prints."""
    return replace(card, energy=FixedRates(single=0.10, yearly_fixed_fee=60.0))


async def _ranking(
    hass: HomeAssistant,
    own: Any,
    cards: list[Any],
    spots: dict[datetime, float],
    *,
    typed: dict[str, Any] | None = None,
    **settings: Any,
) -> tuple[Any, list[Any], list[date]]:
    """The own row, ``cards`` ranked against it, and the first day of each
    day-ahead walk the page asked for, which finds nothing new. The household
    is on the Cociter contract ``own`` is the card of and holds ``spots``."""
    entry = make_entry(supplier="cociter", contract="cociter_variable", **settings)
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, own)
    entry.runtime_data = coord
    coord._historical_spots = dict(spots)
    asked: list[date] = []

    async def walk(_self: Any, first: date, *_a: Any, **_k: Any) -> None:
        asked.append(first)

    engine = _SweepEngine(hass, entry, typed or {})
    rows = []
    with patch.object(type(coord), "_ensure_historical_spots", walk):
        hh = await engine._resolve_household(coord, candidates=[("mega", "x", False)])
        own_row = await engine._sweep_own_row(hh)
        for card in cards:
            _sweep_rows(hass, entry.entry_id, "wallonia")[
                ("wallonia", "mega", "mega_smart_flex")
            ] = (card, False)
            rows.append(
                await engine._sweep_one(
                    {"region": "wallonia", "household": hh, "listings": {}},
                    "mega",
                    "mega_smart_flex",
                )
            )
    assert own_row is not None and all(row.annual is not None for row in rows)
    # The page's own copy, never the household's.
    assert coord._historical_spots == spots
    return own_row, rows, asked


@pytest.mark.parametrize(("quarter", "first"), [(False, _MONTH), (True, _QUARTER)])
async def test_a_candidate_is_ranked_on_the_index_the_own_card_is(
    hass: HomeAssistant, freezer: Any, quarter: bool, first: date
) -> None:
    """The household's card and the same card as a candidate cost the same
    year, both on the index of the month, or the quarter, that runs. The
    candidate kept its printed rate, 595 EUR a year under it here."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    card = _card(quarter=quarter)
    own, (row, again, printed), asked = await _ranking(
        hass, card, [card, card, _printed(card)], _days(first), api_key="k"
    )
    assert row.annual == pytest.approx(own.annual)
    assert again.annual == row.annual
    # 0,27 for the 0,10 printed, over the 3500 kWh a year without meters is
    # priced at.
    assert row.annual - printed.annual == pytest.approx(0.17 * 3500)
    # Still marked as open to move with the rest of the period.
    assert row.provisional and own.provisional
    # One walk of the period for the own side and every row on it.
    assert asked.count(first) == 1


@pytest.mark.parametrize(
    ("held", "settings"),
    [
        ("short of a day", {"api_key": "k"}),
        ("nothing", {"api_key": "k"}),
        # No source: the days held are an earlier contract's.
        ("the month", {}),
        ("nothing", {}),
    ],
)
async def test_a_month_not_wholly_held_leaves_the_printed_rate(
    hass: HomeAssistant, freezer: Any, held: str, settings: dict[str, Any]
) -> None:
    """Part of a month is not its index: the candidate stays on the rate its
    card prints, which the ranking marks."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    month = _days(_MONTH)
    spots = {
        "the month": month,
        "short of a day": _without(month, date(2026, 12, 5)),
        "nothing": {},
    }[held]
    card = _card()
    _own, (row, printed), _asked = await _ranking(
        hass, _printed(card), [card, _printed(card)], spots, **settings
    )
    assert row.annual == pytest.approx(printed.annual)
    assert row.provisional and not printed.provisional


async def test_a_quarter_short_of_a_month_leaves_the_printed_rate(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The quarter's index reads October and November too: December alone
    prices a card on the month and not one on the quarter."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    month, quarter = _card(), _card(quarter=True)
    own, (on_month, on_quarter, printed), _asked = await _ranking(
        hass, month, [month, quarter, _printed(month)], _days(_MONTH), api_key="k"
    )
    assert on_month.annual == pytest.approx(own.annual)
    assert on_quarter.annual == pytest.approx(printed.annual)


async def test_a_key_typed_on_the_page_leaves_two_printed_rates_side_by_side(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry with no day-ahead source is billed the rate its card prints,
    and so is its own row, whatever key is typed on the page. A candidate
    billed the same way then stays on its printed rate: moved alone, it read
    595 EUR a year dearer than the very same card. Beside a fixed contract the
    typed key does price it on the month."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    card = _card()
    typed = {"api_key": "typed"}
    # Held for the page: what the walk would have fetched with the typed key.
    own, (row,), _asked = await _ranking(hass, card, [card], _days(_MONTH), typed=typed)
    assert row.annual == pytest.approx(own.annual)
    _own, (row, printed), _asked = await _ranking(
        hass, _printed(card), [card, _printed(card)], _days(_MONTH), typed=typed
    )
    assert row.annual - printed.annual == pytest.approx(0.17 * 3500)


async def test_an_hourly_feed_in_stays_hourly_beside_a_monthly_energy(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Cociter credits the feed-in per hour while its energy is billed on the
    month: with the energy on the running month the credit is still asked of
    the card, as the own row's is, and is not taken on the month's mean."""
    from custom_components.be_electricity_prices import compare_household
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh

    freezer.move_to("2026-12-20 12:00:00+01:00")

    async def measured(*_a: Any, side: str = "consumption", **_k: Any) -> Any:
        return MeasuredKwh(3000.0 if side == "injection" else 3500.0, 365)

    card = _card(InjectionRates(current=None, factor=1.0, base=-0.02))
    with patch.object(compare_household, "_measured_kwh", measured):
        own, (row,), _asked = await _ranking(
            hass,
            card,
            [card],
            _days(_MONTH),
            api_key="k",
            solar_regime="injection",
            injection_kwh="sensor.i",
        )
    # No full year of day-ahead is held, so the credit is left out on both.
    assert own.feed_in_uncredited and row.feed_in_uncredited
    assert row.annual == pytest.approx(own.annual)


def test_only_a_rate_of_an_earlier_index_moves() -> None:
    """The card's own month and one billed on no month are left alone: a fixed
    card, a month mean, a Bolt card already on its running month, and a rate
    its supplier states the month settled at."""
    moved = _on_running_index(_card(), _TODAY)
    assert moved is not None and moved[1] == _MONTH
    assert moved[0].energy == SpotMonthlyRates(
        factor=1.0, base=0.02, yearly_fixed_fee=60.0
    )
    quarter = _on_running_index(_card(quarter=True), _TODAY)
    assert quarter is not None and quarter[1] == _QUARTER
    for card in (
        _printed(_card()),
        moved[0],
        _card(register_months=True),
        _card(settled_as_stated=True),
        replace(_card(), energy=VariableRates(current=0.1, month_indexed=True)),
    ):
        assert _on_running_index(card, _TODAY) is None


@pytest.mark.parametrize("whole", [True, False])
async def test_the_one_off_quote_moves_with_the_ranking(
    hass: HomeAssistant, freezer: Any, whole: bool
) -> None:
    """The one-off page prices the same card as the ranking does, and its note
    says which rate that is."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    card = _card()
    entry = make_entry(api_key="k")
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    held = _days(_MONTH)
    coord._historical_spots = held if whole else _without(held, date(2026, 12, 5))

    async def walk(*_a: Any, **_k: Any) -> None:
        return None

    with patch.object(type(coord), "_ensure_historical_spots", walk):
        quotes = [
            await _compare_placeholders(
                hass,
                entry,
                supplier="cociter",
                contract="cociter_variable",
                target_snapshot=target,
            )
            for target in (card, _printed(card))
        ]
    quote, printed = quotes
    moved = float(quote["compare_annual"]) - float(printed["compare_annual"])
    assert moved == pytest.approx(0.17 * 3500 if whole else 0.0, abs=0.02)
    assert ("computed on an earlier month's index" in quote["card_note"]) is not whole
    assert ("this month's day-ahead index so far" in quote["card_note"]) is whole
