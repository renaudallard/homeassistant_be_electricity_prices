"""A solar regime picked on the comparison page, on both of its sides.

A home on compensation sells nothing, so its coordinator holds no day-ahead
for its feed-in. With the injection tariff picked on the page its own side was
credited the figures its cards print while the contract quoted was credited on
the day-ahead the page fetched: a contract quoted on itself cost more than
itself, with a note that its sensor bills it that way.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import compare_flow, energy_meters
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    InjectionRates,
    VariableRates,
)
from tests import hold_month_cards, make_entry
from tests.harness import MockConfigEntry
from tests.test_compare_unread import _Recorder
from tests.test_options_flow import (
    _compare_placeholders,
    _real_coordinator,
    _stub_snapshot,
)

_CARD = replace(
    _stub_snapshot("eneco", "power_fix_one", 0.18),
    injection=InjectionRates(current=0.09, factor=0.8, base=-0.03, month_indexed=True),
)


def _hours(start: date, end: date) -> dict[datetime, float]:
    """A flat day-ahead of 0,05 EUR/kWh for every hour of these days."""
    at = dt_util.start_of_local_day(start).astimezone(UTC)
    stop = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
    return {
        at + timedelta(hours=hour): 0.05
        for hour in range(int((stop - at).total_seconds() // 3600))
    }


@pytest.fixture
def fetched(freezer: Any) -> Iterator[list[date]]:
    """The first day of each day-ahead window asked for with a source."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    asked: list[date] = []

    async def fetch(
        self: Any, start: date, end: date, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        if api_key:
            asked.append(start)
            self._historical_spots.update(_hours(start, end))

    with (
        patch.object(energy_meters, "_query_rows", _Recorder().rows),
        patch.object(BePricesCoordinator, "_ensure_historical_spots", fetch),
        patch.object(
            compare_flow, "_validate_entsoe_key", AsyncMock(return_value=None)
        ),
        patch(
            "custom_components.be_electricity_prices.api.fetch_day_ahead_or_fallback",
            AsyncMock(return_value=({}, "entsoe")),
        ),
    ):
        yield asked


def _home(hass: HomeAssistant, card: Any, regime: str, **extra: Any) -> MockConfigEntry:
    entry = make_entry(
        supplier="eneco",
        contract="power_fix_one",
        solar_regime=regime,
        solar_kva=5.0,
        consumption_kwh="sensor.c",
        injection_kwh="sensor.i",
        **extra,
    )
    entry.add_to_hass(hass)
    hold_month_cards(hass, "eneco", "power_fix_one", card, range(1, 5))
    entry.runtime_data = _real_coordinator(hass, entry, card)
    return entry


async def _on_itself(
    hass: HomeAssistant, entry: MockConfigEntry, card: Any, regime: str, key: str = " "
) -> dict[str, str]:
    return await _compare_placeholders(
        hass,
        entry,
        supplier="eneco",
        contract="power_fix_one",
        target_snapshot=card,
        solar_regime=regime,
        api_key=key,
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("own_key", [True, False])
async def test_a_contract_on_a_picked_regime_costs_what_it_costs_itself(
    hass: HomeAssistant, fetched: list[date], own_key: bool
) -> None:
    """With the entry's own key or one typed on the page: both sides are on
    the one window, and read what a home billed that way reads."""
    sold = _home(hass, _CARD, "injection", api_key="k")
    sold.runtime_data._historical_spots = _hours(date(2026, 1, 1), date(2026, 4, 29))
    billed = await _on_itself(hass, sold, _CARD, "injection")
    assert billed["delta_ytd"] == "+0.00"
    fetched.clear()

    netted = _home(hass, _CARD, "compensation", **({"api_key": "k"} if own_key else {}))
    page = await _on_itself(hass, netted, _CARD, "injection", "TYPED")
    assert (page["delta_annual"], page["delta_ytd"]) == ("+0.00", "+0.00")
    assert page["current_ytd"] == billed["current_ytd"] != "-"
    assert page["current_annual"] == billed["current_annual"]
    assert "sensor" not in page["card_note"]
    assert fetched.count(date(2026, 1, 1)) == 1
    assert netted.runtime_data._historical_spots == {}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_regime_as_configured_asks_for_no_other_window(
    hass: HomeAssistant, fetched: list[date]
) -> None:
    entry = _home(hass, _CARD, "compensation", api_key="k")
    page = await _on_itself(hass, entry, _CARD, "compensation")
    assert page["current_annual"] != "-"
    assert date(2026, 1, 1) not in fetched


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_picked_regime_without_a_source_does_not_name_the_sensor(
    hass: HomeAssistant, fetched: list[date]
) -> None:
    """Neither side has the day-ahead: both stand on what the cards print, and
    the sensor bills no feed-in to agree with."""
    entry = _home(hass, _CARD, "compensation")
    page = await _on_itself(hass, entry, _CARD, "injection")
    assert (page["delta_annual"], page["delta_ytd"]) == ("+0.00", "+0.00")
    note = page["card_note"]
    assert "every feed-in indexed on a month is credited at the index" in note
    assert "your own year to date bills at least one month at another index" in note
    assert "sensor" not in note
    # As configured the own row is its sensor's, and says so.
    sold = _home(hass, _CARD, "injection")
    note = (await _on_itself(hass, sold, _CARD, "injection"))["card_note"]
    assert "another index than its own, as its sensor does, since" in note


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_typed_key_leaves_the_own_energy_at_the_printed_rate(
    hass: HomeAssistant, fetched: list[date]
) -> None:
    """Without a source of the entry's own its energy is billed at the index
    each card was printed at, whatever the page fetched for the feed-in."""
    card = replace(
        _CARD,
        energy=VariableRates(
            current=0.15, formula_factor=1.1, formula_base=0.02, month_indexed=True
        ),
    )
    entry = _home(hass, card, "compensation")
    page = await _on_itself(hass, entry, card, "injection", "TYPED")
    assert page["delta_ytd"] == "+0.00"
    assert (
        "your own year to date bills at least one month at another index"
        in (page["card_note"])
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_contract_before_a_switch_keeps_its_days(
    hass: HomeAssistant, fetched: list[date]
) -> None:
    """An entry with no source holds the day-ahead of a contract it left, for
    that contract's days alone, and those still price it."""
    before = make_entry(
        supplier="engie",
        contract="engie_dynamic",
        api_key="k",
        solar_regime="compensation",
        consumption_kwh="sensor.c",
        injection_kwh="sensor.i",
    ).data
    entry = _home(
        hass,
        _CARD,
        "compensation",
        previous_contracts=[{"until": "2026-03-01", "data": dict(before)}],
    )
    old = replace(
        _stub_snapshot("engie", "engie_dynamic", 0.18),
        energy=DynamicRates(factor=1.0, base=0.02),
        injection=InjectionRates(factor=1.0, base=-0.01),
    )
    hold_month_cards(hass, "engie", "engie_dynamic", old, range(1, 5))
    entry.runtime_data._historical_spots = _hours(date(2026, 1, 1), date(2026, 2, 28))
    page = await _on_itself(hass, entry, _CARD, "injection")
    assert page["current_ytd"] != "-"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_contract_before_a_switch_is_on_the_same_window(
    hass: HomeAssistant, fetched: list[date]
) -> None:
    """Two contracts of one price and one feed-in formula cost over the year
    what either of them does."""
    before = make_entry(
        supplier="eneco",
        contract="power_fix",
        api_key="k",
        solar_regime="compensation",
        solar_kva=5.0,
        consumption_kwh="sensor.c",
        injection_kwh="sensor.i",
    ).data
    entry = _home(
        hass,
        _CARD,
        "compensation",
        api_key="k",
        previous_contracts=[{"until": "2026-03-01", "data": dict(before)}],
    )
    hold_month_cards(hass, "eneco", "power_fix", _CARD, range(1, 5))
    page = await _on_itself(hass, entry, _CARD, "injection")
    assert page["current_ytd"] != "-"
    assert page["delta_ytd"] == "+0.00"
