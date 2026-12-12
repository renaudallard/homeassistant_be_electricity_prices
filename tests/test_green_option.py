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

"""The green electricity option a card prices per kWh (issue #183)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.be_electricity_prices.cohort_legs import (
    _cohort_energy_from_archived,
    _manual_energy_leg,
)
from custom_components.be_electricity_prices.const import (
    CONF_GREEN_OPTION,
    CONF_INCLUDE_VAT,
    CONF_MANUAL_ENERGY_BASE,
    DOMAIN,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_electricity_prices.flow_card_answers import (
    _CardAnswersMixin,
)
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    dots,
    offers_green_option,
)
from custom_components.be_electricity_prices.providers._engie_overlays import (
    _extract_green_option,
)
from custom_components.be_electricity_prices.providers._green_option import (
    _VARIABLE_FIELDS,
    resolve_green_option,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.engie import parse_snapshot
from custom_components.be_electricity_prices.snapshot_codec import (
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.snapshot_resolve import _resolve_snapshot
from tests import fixture_text
from tests.harness import MockConfigEntry

# The cards that print the option, and the figure each prints for it: 1,060
# c€/kWh with VAT on the residential cards and 1,000 without it on the pro ones.
_CARDS = [
    ("engie_dynamic", "engie_dynamic_v.pdf", REGION_FLANDERS, 0.0106),
    ("engie_dynamic", "engie_dynamic_w.pdf", REGION_WALLONIA, 0.0106),
    ("engie_dynamic", "engie_dynamic_b.pdf", REGION_BRUSSELS, 0.0106),
    ("engie_dynamic", "engie_dynamic_v_2025-09.pdf", REGION_FLANDERS, 0.0106),
    ("engie_pro_dynamic", "engie_pro_dynamic_v.pdf", REGION_FLANDERS, 0.01),
    (
        "engie_pro_direct_online",
        "engie_pro_direct_online_w_2026-12.pdf",
        REGION_WALLONIA,
        0.01,
    ),
    (
        "engie_pro_direct_online",
        "engie_pro_direct_online_w_2025-12.pdf",
        REGION_WALLONIA,
        0.01,
    ),
]
_OFFERED = {
    ("engie", "engie_dynamic"),
    ("engie", "engie_pro_dynamic"),
    ("engie", "engie_pro_direct_online"),
    ("dots", "dots_dynamic"),
    ("dots", "dots_dynamic_insights"),
}


def _engie_dynamic() -> SupplierSnapshot:
    return parse_snapshot(
        "engie_dynamic", {REGION_FLANDERS: fixture_text("engie_dynamic_v.pdf")}
    )


def _entry(
    data: dict[str, Any] | None = None, contract: str = "engie_dynamic"
) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "engie",
            "contract": contract,
            "region": REGION_FLANDERS,
            "dso": "fluvius_antwerpen",
            "meter": "dynamic",
            **(data or {}),
        },
    )


@pytest.mark.parametrize(("contract", "fixture", "region", "option"), _CARDS)
def test_a_card_reads_its_green_option(
    contract: str, fixture: str, region: str, option: float
) -> None:
    snap = parse_snapshot(contract, {region: fixture_text(fixture)})
    assert snap.green_option_eur_per_kwh == pytest.approx(option)


@pytest.mark.parametrize(
    ("contract", "fixture"),
    [
        ("engie_easy_fixed", "engie_easy_fixed_v.pdf"),
        ("engie_empty_house", "engie_empty_house_v.pdf"),
    ],
)
def test_a_card_without_the_column_reads_none(contract: str, fixture: str) -> None:
    snap = parse_snapshot(contract, {REGION_FLANDERS: fixture_text(fixture)})
    assert snap.green_option_eur_per_kwh is None


def test_a_contract_not_asked_reads_no_figure() -> None:
    """The pro Easy Variable's cards up to September 2025 print the column
    too, and a contract signed on one is billed without it."""
    text = fixture_text("engie_pro_easy_variable_w_2024-12.pdf")
    assert _extract_green_option(text, dynamic=False) == pytest.approx(0.01)
    snap = parse_snapshot("engie_pro_easy_variable", {REGION_WALLONIA: text})
    assert snap.green_option_eur_per_kwh is None


@pytest.mark.parametrize(
    ("contract", "fixture"),
    [
        ("dots_dynamic", "dots_dynamic_2026-11.pdf"),
        ("dots_dynamic_insights", "dots_dynamic_insights_2026-11.pdf"),
    ],
)
def test_a_dots_card_reads_its_dynamic_green_option(
    contract: str, fixture: str
) -> None:
    """Read off the footnote both cards print, as printed with the VAT the
    card states for every figure it does not mark otherwise."""
    text = fixture_text(fixture, aligned=True)
    snap = dots.parse_snapshot(contract, text, "t://")
    assert snap.green_option_eur_per_kwh == pytest.approx(0.00419)
    footnote = "kiest voor Dynamic Green is er een meerkost van c€0,419/kWh"
    assert text.count(footnote) == 1
    plain = dots.parse_snapshot(contract, text.replace(footnote, ""), "t://")
    assert plain.green_option_eur_per_kwh is None


def test_a_green_option_column_short_of_its_figures_is_refused() -> None:
    """Two figures under three heads cannot say which one is the option."""
    text = fixture_text("engie_dynamic_v.pdf")
    row = "Consommation(2) 13,120 1,060 1,582"
    assert text.count(row) == 1
    short = text.replace(row, "Consommation(2) 13,120 1,582")
    with pytest.raises(ExtractorError, match="green option"):
        parse_snapshot("engie_dynamic", {REGION_FLANDERS: short})


def test_a_variable_row_short_of_its_figures_is_refused() -> None:
    """Five figures are neither one, four nor seven prices with the option
    and the renewables cost behind them."""
    text = fixture_text("engie_pro_direct_online_w_2026-12.pdf")
    row = "Consommation(2) 27,702 30,613 24,474 24,474 1,000 3,000"
    assert text.count(row) == 1
    short = text.replace(row, "Consommation(2) 27,702 30,613 24,474 1,000 3,000")
    with pytest.raises(ExtractorError, match="green option"):
        _extract_green_option(short, dynamic=False)


def test_only_the_cards_printing_the_option_ask_for_it() -> None:
    offered = {
        (sid, c.id)
        for sid, ex in EXTRACTORS.items()
        for c in ex.contracts
        if offers_green_option(sid, c.id)
    }
    assert offered == _OFFERED


def test_the_option_joins_the_base_and_is_cleared() -> None:
    snap = _engie_dynamic()
    assert isinstance(snap.energy, DynamicRates)
    took = resolve_green_option(snap, green=True)
    assert isinstance(took.energy, DynamicRates)
    assert took.energy.base == pytest.approx(snap.energy.base + 0.0106)
    assert took.energy.green_option_base == pytest.approx(0.0106)
    assert took.energy.factor == snap.energy.factor
    assert took.green_option_eur_per_kwh is None
    # Resolved again, the figure is gone and nothing is added twice.
    assert resolve_green_option(took, green=True) is took
    declined = resolve_green_option(snap, green=False)
    assert declined.energy == snap.energy
    assert declined.green_option_eur_per_kwh is None


def _pro_direct_online() -> SupplierSnapshot:
    return parse_snapshot(
        "engie_pro_direct_online",
        {REGION_WALLONIA: fixture_text("engie_pro_direct_online_w_2026-12.pdf")},
    )


def test_the_option_joins_every_rate_of_a_variable_card() -> None:
    """The pro Direct Online card prints the option beside four rates, each
    a formula on the delivery month's EPEXDAM: every rate and every base
    takes it, the factors stay as printed."""
    snap = _pro_direct_online()
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    took = resolve_green_option(snap, green=True)
    assert isinstance(took.energy, VariableRates)
    lifted = 0
    for name in _VARIABLE_FIELDS:
        before = getattr(energy, name)
        if before is None:
            assert getattr(took.energy, name) is None, name
            continue
        assert getattr(took.energy, name) == pytest.approx(before + 0.01), name
        lifted += 1
    # current, peak, offpeak, exclusive_night and their four bases.
    assert lifted == 8
    assert took.energy.current == pytest.approx(0.28702)
    assert took.energy.formula_factor == energy.formula_factor
    assert took.energy.green_option_base == pytest.approx(0.01)
    assert took.injection == snap.injection
    assert took.green_option_eur_per_kwh is None
    assert resolve_green_option(took, green=True) is took
    declined = resolve_green_option(snap, green=False)
    assert declined.energy == energy


def test_the_monthly_leg_of_a_variable_card_keeps_the_option() -> None:
    """A month-indexed card is billed through a monthly leg built from it,
    and a signing base typed over that leg's keeps the option on top."""
    took = resolve_green_option(_pro_direct_online(), green=True)
    leg = _cohort_energy_from_archived(took)
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.base == pytest.approx(0.013423 + 0.01)
    assert leg.base_peak == pytest.approx(0.012963 + 0.01)
    assert leg.green_option_base == pytest.approx(0.01)
    # At November's 232,86 EUR/MWh the leg gives back the rate with the option.
    assert leg.factor * 0.23286 + leg.base == pytest.approx(0.28702, abs=1e-5)
    typed = _manual_energy_leg(_entry({CONF_MANUAL_ENERGY_BASE: 0.012}), leg)
    assert isinstance(typed, SpotMonthlyRates)
    assert typed.base == pytest.approx(0.022)
    plain = _manual_energy_leg(
        _entry({CONF_MANUAL_ENERGY_BASE: 0.012}),
        replace(leg, green_option_base=None),
    )
    assert isinstance(plain, SpotMonthlyRates)
    assert plain.base == pytest.approx(0.012)


def test_a_card_offering_no_option_is_left_alone() -> None:
    snap = replace(_engie_dynamic(), green_option_eur_per_kwh=None)
    assert resolve_green_option(snap, green=True) is snap


@pytest.mark.parametrize(("green", "added"), [(True, 0.0106), (False, 0.0)])
def test_the_entry_s_answer_prices_the_option(green: bool, added: float) -> None:
    snap = _engie_dynamic()
    assert isinstance(snap.energy, DynamicRates)
    resolved = _resolve_snapshot(_entry({CONF_GREEN_OPTION: green}), snap)
    assert isinstance(resolved.energy, DynamicRates)
    assert resolved.energy.base == pytest.approx(snap.energy.base + added)
    assert resolved.green_option_eur_per_kwh is None


def test_a_professional_entry_takes_the_option_as_printed() -> None:
    """The pro card prints the option without VAT, like its formula, and the
    engine grosses both alike."""
    snap = parse_snapshot(
        "engie_pro_dynamic", {REGION_FLANDERS: fixture_text("engie_pro_dynamic_v.pdf")}
    )
    assert isinstance(snap.energy, DynamicRates)
    entry = _entry(
        {CONF_GREEN_OPTION: True, CONF_INCLUDE_VAT: True}, contract="engie_pro_dynamic"
    )
    resolved = _resolve_snapshot(entry, snap)
    assert isinstance(resolved.energy, DynamicRates)
    assert resolved.energy.base == pytest.approx(snap.energy.base + 0.01)


def test_an_answer_does_not_reach_a_card_that_offers_no_option() -> None:
    """The compare page resolves another card through a proxy holding this
    entry's answer: a card the registry does not flag adds nothing, even one
    carrying a figure."""
    snap = replace(_engie_dynamic(), contract="engie_empty_house")
    resolved = _resolve_snapshot(_entry({CONF_GREEN_OPTION: True}), snap)
    assert resolved.energy == snap.energy


def test_a_typed_signing_base_keeps_the_option() -> None:
    """The base typed is the formula's, as the contract states it."""
    energy = DynamicRates(
        factor=1.1, base=0.0306, yearly_fixed_fee=100.7, green_option_base=0.0106
    )
    leg = _manual_energy_leg(_entry({CONF_MANUAL_ENERGY_BASE: 0.01}), energy)
    assert isinstance(leg, DynamicRates)
    assert leg.base == pytest.approx(0.0206)
    assert leg.green_option_base == pytest.approx(0.0106)
    plain = _manual_energy_leg(
        _entry({CONF_MANUAL_ENERGY_BASE: 0.01}),
        replace(energy, green_option_base=None),
    )
    assert isinstance(plain, DynamicRates)
    assert plain.base == pytest.approx(0.01)


def test_the_figure_survives_the_store() -> None:
    snap = _engie_dynamic()
    row = _snapshot_to_dict(snap, datetime(2026, 11, 29, tzinfo=UTC))
    assert _snapshot_from_dict(row).green_option_eur_per_kwh == pytest.approx(0.0106)


class _Flow(_CardAnswersMixin):
    """The two steps alone, with the flow's form and next step recorded."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self.shown: str | None = None

    def async_show_form(self, **kwargs: Any) -> Any:
        self.shown = kwargs["step_id"]
        return kwargs

    async def _after_meter(self) -> Any:
        return "after_meter"


async def test_the_step_is_asked_on_a_card_printing_the_option() -> None:
    flow = _Flow({"supplier": "engie", "contract": "engie_dynamic"})
    await flow._ask_direct_debit()
    assert flow.shown == "green_option"
    assert await flow.async_step_green_option({CONF_GREEN_OPTION: True}) == (
        "after_meter"
    )
    assert flow._data[CONF_GREEN_OPTION] is True


async def test_a_stored_answer_goes_with_a_card_that_prints_none() -> None:
    """Left behind it would come back into force on the next card offering it."""
    flow = _Flow(
        {"supplier": "engie", "contract": "engie_easy_fixed", CONF_GREEN_OPTION: True}
    )
    assert await flow._ask_direct_debit() == "after_meter"
    assert flow.shown is None
    assert CONF_GREEN_OPTION not in flow._data
