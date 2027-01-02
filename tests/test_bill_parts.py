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

"""The parts of the running bill, as its attributes name them, add up to it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import energy_meters
from custom_components.be_electricity_prices.providers import energiebe, engie
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot
from custom_components.be_electricity_prices.ytd_cost import _compute_current_year_cost
from tests import fixture_text, make_entry, make_stub_extractor

_DSO = "fluvius_antwerpen"
_START = date(2026, 12, 1)
_DRAWN = 0.45
_SPOT = 0.10


def _engie_dynamic() -> SupplierSnapshot:
    return engie.parse_snapshot(
        "engie_dynamic", {"flanders": fixture_text("engie_dynamic_v.pdf")}
    )


def _energiebe(kind: str) -> SupplierSnapshot:
    name = f"energiebe_{kind}_nov.pdf"
    return energiebe.parse_snapshot(
        fixture_text(name, layout=True),
        "test://energiebe",
        f"energiebe_{kind}",
        plain=fixture_text(name),
    )


def _with_vat(card: SupplierSnapshot) -> SupplierSnapshot:
    return replace(card, taxes=replace(card.taxes, vat_rate=0.21))


async def _bill(
    hass: HomeAssistant,
    card: SupplierSnapshot,
    regime: str,
    *,
    spots: bool = True,
    meter: str = "mono",
) -> tuple[float, dict[str, float]]:
    """Two days of December on ``card``: 0,45 kWh drawn in every hour and
    0,3 kWh exported in the five around noon. A ``bi`` meter has the hours
    from 7 to 22 on its day register."""
    first = dt_util.start_of_local_day(datetime(2026, 12, 1)).astimezone(UTC)
    hours = [first + timedelta(hours=i) for i in range(48)]

    def _kwh(entity_id: str, hour: datetime) -> float:
        local = dt_util.as_local(hour).hour
        if entity_id == "sensor.cons":
            return _DRAWN
        if entity_id == "sensor.day":
            return _DRAWN if 7 <= local < 22 else 0.0
        if entity_id == "sensor.night":
            return 0.0 if 7 <= local < 22 else _DRAWN
        return 0.3 if 10 <= local < 15 and entity_id == "sensor.inj" else 0.0

    async def _hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {hour: _kwh(entity_id, hour) for hour in hours}

    async def _daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        days: dict[date, float] = {}
        for hour in hours:
            day = dt_util.as_local(hour).date()
            days[day] = days.get(day, 0.0) + _kwh(entity_id, hour)
        return days

    wired: dict[str, Any] = (
        {
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
            "day_injection_kwh": "sensor.inj",
            "night_injection_kwh": "sensor.night_inj",
        }
        if meter == "bi"
        else {"consumption_kwh": "sensor.cons", "injection_kwh": "sensor.inj"}
    )
    entry = make_entry(
        supplier="test",
        contract="test",
        meter=meter,
        region="flanders",
        dso=_DSO,
        solar_regime=regime,
        **wired,
    )
    parts: dict[str, float] = {}
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            card,
            entry,
            historical_spots=dict.fromkeys(hours, _SPOT) if spots else {},
            breakdown=parts,
            billed_peak_kw=4.0,
            window_start_override=_START,
            window_end=date(2026, 12, 2),
        )
    assert cost is not None
    return cost, parts


def _network_and_taxes(card: SupplierSnapshot) -> float:
    """What a kWh pays in Flanders beside the energy and the green
    contribution, off the card's own rows."""
    dso, taxes = card.dsos[_DSO], card.taxes
    levies = taxes.federal_excise + taxes.energy_contribution
    return (dso.distribution_single + dso.transport + levies) * (1.0 + taxes.vat_rate)


@pytest.mark.parametrize("regime", ["injection", "none"])
@pytest.mark.parametrize(
    ("card", "spots"),
    [
        (_engie_dynamic, True),
        (_engie_dynamic, False),
        (lambda: _energiebe("dynamic"), True),
        (lambda: _energiebe("fixed"), True),
        (lambda: _with_vat(_energiebe("fixed")), True),
        (lambda: _with_vat(_energiebe("dynamic")), True),
    ],
    ids=["engie", "no spot", "energie.be", "per day", "per day VAT", "hourly VAT"],
)
async def test_the_parts_of_the_bill_add_up_to_it(
    hass: HomeAssistant,
    freezer: Any,
    card: Callable[[], SupplierSnapshot],
    spots: bool,
    regime: str,
) -> None:
    """A household charting its bill by part got one that missed the network
    and the taxes of its kWh, which no attribute named (#218)."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    snap = card()
    cost, parts = await _bill(hass, snap, regime, spots=spots)

    assert parts["network_taxes_ytd_eur"] == pytest.approx(
        48 * _DRAWN * _network_and_taxes(snap)
    )
    assert parts["network_taxes_ytd_eur"] > 1.0
    # With the VAT of a card priced without it, like the parts beside it.
    assert parts["green_component_ytd_eur"] == pytest.approx(
        48 * _DRAWN * snap.taxes.flanders_renewables * (1.0 + snap.taxes.vat_rate)
    )
    assert parts["green_component_ytd_eur"] > 0.1
    assert cost == pytest.approx(
        parts["energy_component_ytd_eur"]
        + parts["green_component_ytd_eur"]
        + parts["network_taxes_ytd_eur"]
        + parts["capacity_ytd_eur"]
        + parts["standing_charges_ytd_eur"]
        - parts.get("injection_credit_ytd_eur", 0.0)
    )


@pytest.mark.parametrize("regime", ["injection", "none"])
async def test_each_register_pays_its_own_network(
    hass: HomeAssistant, freezer: Any, regime: str
) -> None:
    """On a day and night meter the kWh of each register count at that
    register's own network and energy rates."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    snap = _energiebe("fixed")
    own = snap.dsos[_DSO]
    dso = replace(own, distribution_peak=0.09, distribution_offpeak=0.05)
    snap = replace(snap, dsos={**snap.dsos, _DSO: dso})
    cost, parts = await _bill(hass, snap, regime, meter="bi")
    levies = snap.taxes.federal_excise + snap.taxes.energy_contribution
    assert parts["network_taxes_ytd_eur"] == pytest.approx(
        30 * _DRAWN * 0.09 + 18 * _DRAWN * 0.05 + 48 * _DRAWN * (own.transport + levies)
    )
    assert cost == pytest.approx(
        parts["energy_component_ytd_eur"]
        + parts["green_component_ytd_eur"]
        + parts["network_taxes_ytd_eur"]
        + parts["fees_ytd_eur"]
        - parts.get("injection_credit_ytd_eur", 0.0)
    )


@pytest.mark.parametrize("kind", ["fixed", "dynamic"])
async def test_a_netted_bill_names_what_the_kwh_drawn_pay(
    hass: HomeAssistant, freezer: Any, kind: str
) -> None:
    """Under compensation it counts the kWh drawn, as the energy component
    beside it does, and not the net ones the bill charges."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    snap = _energiebe(kind)
    _cost, parts = await _bill(hass, snap, "compensation")
    assert parts["network_taxes_ytd_eur"] == pytest.approx(
        48 * _DRAWN * _network_and_taxes(snap)
    )
