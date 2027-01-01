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

"""OCTA+ cards from January 2027 on.

Their prices hold the green cost printed beside them, their variable formulas
are on the plain monthly mean, the excise table has one column, and the network
table is still 2026's. They print no feed-in price.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_electricity_prices import (
    cohort,
    cwape,
    fluvius,
    snapshot_resolve,
)
from custom_components.be_electricity_prices.cohort_legs import (
    _cohort_injection_from_archived,
)
from custom_components.be_electricity_prices.const import (
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_electricity_prices.providers import octaplus
from custom_components.be_electricity_prices.providers._octaplus_overlays import (
    network_year,
    whole_rows,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    ImpactRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.snapshot_codec import (
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.snapshot_resolve import last_card_year
from tests import FIXTURES, fixture_text, make_entry, make_snapshot

_FIX, _FLEX = "octaplus_boostfix_w_2027-01.pdf", "octaplus_boostflex_w_2027-01.pdf"
_DYNAMIC = "octaplus_dynamic_v_2027-01.pdf"
_FIX_PLUS = "octaplus_boostfixplus_w_2027-01.pdf"
_FLEX_PLUS = "octaplus_boostflexplus_v_2027-01.pdf"
# c€/kWh TVAC, printed "Coûts énergie verte 3,2648", and "1,1660" with "Coûts
# cogénération 0,4300".
_GREEN_W, _GREEN_V = 0.032648, 0.01596
_READ_ON = datetime(2027, 1, 1, tzinfo=UTC)


def _card(contract: str, name: str, region: str = REGION_WALLONIA) -> SupplierSnapshot:
    return octaplus.parse_snapshot(contract, fixture_text(name), region)


def test_a_fixed_price_is_read_without_the_green_cost_it_holds() -> None:
    """23,02 on a mono meter, 25,95 and 20,97 by day and night, 21,41 on a
    night circuit, and 27,42, 23,61 and 20,09 on the Impact bands."""
    snap = _card("octaplus_boostfix", _FIX)
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert (
        energy.single,
        energy.peak,
        energy.offpeak,
        energy.exclusive_night,
        energy.impact_pic,
        energy.impact_medium,
        energy.impact_eco,
    ) == pytest.approx(
        tuple(
            price - _GREEN_W
            for price in (0.2302, 0.2595, 0.2097, 0.2141, 0.2742, 0.2361, 0.2009)
        )
    )
    assert energy.yearly_fixed_fee == 110.0
    impact = _card("octaplus_boostfix_impact", _FIX).energy
    assert isinstance(impact, ImpactRates)
    assert (impact.pic, impact.medium, impact.eco) == (
        energy.impact_pic,
        energy.impact_medium,
        energy.impact_eco,
    )
    assert snap.taxes.wallonia_renewables == pytest.approx(_GREEN_W)
    assert snap.taxes.renewables_signed


def test_a_variable_card_is_on_the_plain_monthly_mean() -> None:
    """Every rate printed is its own formula at one index, so the formulas hold
    the green cost as the rates do. Taking it out keeps that."""
    energy = _card("octaplus_boostflex", _FLEX).energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed
    assert not energy.rlp_indexed
    pairs = [
        (energy.current, energy.formula_factor, energy.formula_base, 1.110),
        (energy.peak, energy.formula_factor_peak, energy.formula_base_peak, 1.310),
        (
            energy.offpeak,
            energy.formula_factor_offpeak,
            energy.formula_base_offpeak,
            0.960,
        ),
        (
            energy.exclusive_night,
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
            1.000,
        ),
        (energy.impact_pic, energy.formula_factor_pic, energy.formula_base_pic, 1.410),
        (
            energy.impact_medium,
            energy.formula_factor_medium,
            energy.formula_base_medium,
            1.150,
        ),
        (energy.impact_eco, energy.formula_factor_eco, energy.formula_base_eco, 0.910),
    ]
    indices = []
    for rate, factor, base, printed in pairs:
        assert rate is not None and factor is not None and base is not None
        assert factor == pytest.approx(printed * 1.06)
        assert base == pytest.approx(0.037060 * 1.06 - _GREEN_W)
        indices.append((rate - base) / factor)
    # The rates are printed to 0,01 c€/kWh.
    assert max(indices) - min(indices) < 1.1e-4


def test_a_dynamic_formula_gives_up_the_green_cost_too() -> None:
    snap = _card("octaplus_dynamic", _DYNAMIC, REGION_FLANDERS)
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly
    assert snap.energy.factor == pytest.approx(1.020 * 1.06)
    assert snap.energy.base == pytest.approx(0.021370 * 1.06 - _GREEN_V)
    assert snap.taxes.flanders_renewables == pytest.approx(_GREEN_V)
    assert snap.supplier_prosumer_eur_per_kva_year is None


def test_the_plus_products_are_read_off_their_own_cards() -> None:
    """Boost Fix Plus 25,71 and the Impact bands 29,96, 26,15 and 22,63, Boost
    Flex Plus "Epex M * 1,100 + 4,8360" in Flanders, both at 150 EUR a year."""
    fixed = _card("octaplus_boostfixplus", _FIX_PLUS).energy
    assert isinstance(fixed, FixedRates)
    assert fixed.single == pytest.approx(0.2571 - _GREEN_W)
    impact = _card("octaplus_boostfixplus_impact", _FIX_PLUS).energy
    assert isinstance(impact, ImpactRates)
    assert (impact.pic, impact.medium, impact.eco) == pytest.approx(
        (0.2996 - _GREEN_W, 0.2615 - _GREEN_W, 0.2263 - _GREEN_W)
    )
    flex = _card("octaplus_boostflexplus", _FLEX_PLUS, REGION_FLANDERS).energy
    assert isinstance(flex, VariableRates)
    assert flex.month_indexed and flex.impact_pic is None
    assert flex.formula_factor == pytest.approx(1.100 * 1.06)
    assert flex.formula_base == pytest.approx(0.048360 * 1.06 - _GREEN_V)
    for energy in (fixed, impact, flex):
        assert energy.yearly_fixed_fee == 150.0


def test_the_eco_products_left_with_the_december_cards() -> None:
    withdrawn = {
        c.id for c in octaplus.EXTRACTOR.contracts if c.withdrawn == date(2027, 1, 1)
    }
    assert withdrawn == {
        "octaplus_ecodynamic",
        "octaplus_ecoboostfix",
        "octaplus_ecoboostfix_impact",
        "octaplus_ecoboostflex",
    }
    # So a month of 2027 takes its network off the regulator's sheet.
    assert {last_card_year("octaplus", c) for c in withdrawn} == {2026}


def test_no_key_is_offered_for_a_feed_in_price_no_card_has_printed() -> None:
    asked = {c.id for c in octaplus.EXTRACTOR.contracts if c.spot_indexed_injection}
    assert {"octaplus_boostfix", "octaplus_boostfix_impact"} <= asked
    assert asked.isdisjoint(
        {
            "octaplus_boostfixplus",
            "octaplus_boostfixplus_impact",
            "octaplus_boostflexplus",
        }
    )


@pytest.mark.parametrize(
    ("contract", "name", "region", "areas"),
    [
        ("octaplus_boostfix", _FIX, REGION_WALLONIA, 5),
        ("octaplus_boostflex", _FLEX, REGION_WALLONIA, 5),
        ("octaplus_dynamic", _DYNAMIC, REGION_FLANDERS, 8),
    ],
)
def test_a_card_is_dated_by_its_days_and_bills_one_excise(
    contract: str, name: str, region: str, areas: int
) -> None:
    snap = _card(contract, name, region)
    assert snap.publication_label == "01/2027"
    assert snap.valid_until == date(2027, 1, 31)
    assert snap.network_year == 2026
    assert len(snap.dsos) == areas
    assert snap.taxes.federal_excise == pytest.approx(0.044732)
    assert snap.taxes.federal_excise_bands is None
    assert snap.taxes.energy_contribution == 0.0
    assert snap.injection is None
    assert snap.welcome_credit_eur is None and snap.minimum_fee is None
    assert _snapshot_from_dict(_snapshot_to_dict(snap, _READ_ON)) == snap


@pytest.mark.parametrize(
    ("contract", "name", "region"),
    [
        ("octaplus_boostflex", _FLEX, REGION_WALLONIA),
        ("octaplus_dynamic", _DYNAMIC, REGION_FLANDERS),
    ],
)
def test_a_network_table_printed_a_cell_a_line_is_read(
    contract: str, name: str, region: str
) -> None:
    """As pypdf 6.21.2 prints it: Wallonia lost its network rows and Flanders
    its prosumer tariff."""
    lines = []
    for line in fixture_text(name).split("\n"):
        row = re.fullmatch(r"(\D+?)((?: (?:\d+,\d+|-)){7,})", line.strip())
        lines += [row[1], *row[2].split()] if row else [line]
    card = octaplus.parse_snapshot(contract, "\n".join(lines), region, "u")
    assert len(lines) > 150
    assert card.dsos == _card(contract, name, region).dsos
    assert all(dso.prosumer_eur_per_kva_year for dso in card.dsos.values())


@pytest.mark.timeout(60)
@pytest.mark.parametrize("cell", ["1\n", "-\n", "1", "-", "\n", "1 \n", "- "])
def test_a_long_run_of_cells_is_read_in_time_linear_in_its_length(cell: str) -> None:
    started = time.perf_counter()
    whole_rows("\n" + cell * 200_000 + "x")
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    ("cut", "message"),
    [
        ("du 01/01/2027 au 31/01/2027", "days the card is for"),
        ("Moyenne arithmétique", "does not define its Epex M"),
        ("Droits d'accise speciaux", "federal tax tier"),
        ("Redevance raccordement Wallonie", "connection fee row"),
        # Read by the rules of before, for want of the sentence.
        ("comprennent, dans leur composition", "feed-in price not found"),
    ],
)
def test_a_card_that_lost_a_part_is_refused(cut: str, message: str) -> None:
    card = fixture_text(_FLEX)
    text = re.sub(r"\s+".join(map(re.escape, cut.split())), "", card)
    assert text != card
    if message == "feed-in price not found":
        # The levies of before have two figures a row.
        text = text.replace("4,4732", "4,4732 0,2042")
    with pytest.raises(ExtractorError, match=message):
        octaplus.parse_snapshot("octaplus_boostflex", text, REGION_WALLONIA)


def test_a_card_that_prints_a_feed_in_formula_again_is_read_for_it() -> None:
    """In December's words."""
    text = fixture_text(_FIX) + (
        "\nLe prix de votre injection est indexé mensuellement, en €/kWh HTVA : "
        "Epex SPP M * 0,8790 – 0,016150."
    )
    injection = octaplus.parse_snapshot(
        "octaplus_boostfix", text, REGION_WALLONIA
    ).injection
    assert injection is not None and injection.spp_indexed
    assert injection.factor == pytest.approx(0.879)
    # A sentence with no formula that reads is no card without one.
    with pytest.raises(ExtractorError, match="feed-in price not found"):
        octaplus.parse_snapshot(
            "octaplus_boostfix",
            fixture_text(_FIX) + "\nLe prix de votre injection est indexé.",
            REGION_WALLONIA,
        )


def test_a_contract_signed_in_2026_keeps_its_feed_in_formula() -> None:
    """January's card names no feed-in price. The one signed in November credits
    "Epex SPP M" on its own terms whatever month is billed, and a card of
    January itself has nothing to lock."""
    signed = octaplus.parse_snapshot(
        "octaplus_boostflex",
        fixture_text("octaplus_boostflex_w_nov_reissue.pdf", aligned=True),
        REGION_WALLONIA,
    )
    january = _card("octaplus_boostflex", _FLEX)
    leg = _cohort_injection_from_archived(signed, january)
    assert leg is not None and leg == signed.injection
    assert leg.factor is not None and leg.spp_indexed
    assert _cohort_injection_from_archived(january, signed) is None
    # A figure alone is the month's own terms and locks nothing.
    printed = make_snapshot(injection=octaplus.InjectionRates(current=0.05))
    assert _cohort_injection_from_archived(printed, january) is None


@pytest.mark.parametrize("month", [None, date(2027, 1, 1)])
async def test_a_contract_signed_in_november_is_billed_january_on_its_own_terms(
    hass: Any, freezer: Any, month: date | None
) -> None:
    """On the live tick and on a past month: the energy and the feed-in formula
    of November's card, and the green cost January's prints beside its price."""
    freezer.move_to("2027-01-20 12:00:00+01:00")
    signed = octaplus.parse_snapshot(
        "octaplus_boostflex",
        fixture_text("octaplus_boostflex_w_nov_reissue.pdf", aligned=True),
        REGION_WALLONIA,
    )
    january = _card("octaplus_boostflex", _FLEX)
    entry = make_entry(
        supplier="octaplus",
        contract="octaplus_boostflex",
        contract_start_date="2026-11-10",
        solar_regime="injection",
        keyless_spots=True,
    )
    args = (
        hass,
        AsyncMock(),
        octaplus.EXTRACTOR,
        "octaplus_boostflex",
        REGION_WALLONIA,
    )
    with (
        patch.object(cohort, "month_card", AsyncMock(return_value=signed)),
        patch.object(cohort, "_snapshot_for_month", AsyncMock(return_value=january)),
    ):
        if month is None:
            legs = await cohort._cohort_legs(*args, entry, january)
            billed = legs.splice(january)
        else:
            billed = await cohort._effective_snapshot_for_month(
                *args, month, january, entry
            )
    assert billed.injection == signed.injection
    assert isinstance(signed.energy, VariableRates)
    assert isinstance(billed.energy, SpotMonthlyRates)
    assert billed.energy.rlp_indexed and billed.energy.rlp_blend == "columns"
    assert billed.energy.base == pytest.approx(signed.energy.formula_base)
    assert billed.taxes.wallonia_renewables == pytest.approx(_GREEN_W)


@pytest.mark.parametrize(
    ("label", "year"),
    [("12/2026", None), ("01/2027", 2026), ("02/2027", 2026), ("01/2028", 2027)],
)
def test_every_month_from_2027_names_the_network_year_before(
    label: str, year: int | None
) -> None:
    assert network_year(label) == year


@pytest.fixture
def _sheets_held() -> Iterator[None]:
    """The CWaPE's grid of RESA and Fluvius's sheet of Antwerpen for 2027."""
    grid = cwape.parse_grid((FIXTURES / "cwape_resa_elec_2027.xlsx").read_bytes())
    assert grid is not None
    cwape._grids["resa"] = {"2027": grid}
    terms = fluvius.parse_area_terms(
        (FIXTURES / "fluvius_antwerpen_2027.xlsx").read_bytes(), 2027
    )
    assert terms is not None
    held = dict(fluvius._area)
    fluvius._area[(2027, "fluvius_antwerpen")] = terms
    yield
    cwape._grids.clear()
    fluvius._area.clear()
    fluvius._area.update(held)


@pytest.mark.parametrize(
    ("contract", "name", "region", "dso", "printed", "billed"),
    [
        # Eneco's card of January prints the 2027 tariffs, 12,70 for RESA and
        # 5,68 for Antwerpen with VAT.
        ("octaplus_boostfix", _FIX, REGION_WALLONIA, "resa", 0.1107, 0.1270),
        (
            "octaplus_dynamic",
            _DYNAMIC,
            REGION_FLANDERS,
            "fluvius_antwerpen",
            0.0535,
            0.0568,
        ),
    ],
)
def test_january_is_billed_off_the_regulators_sheet_once_read(
    contract: str,
    name: str,
    region: str,
    dso: str,
    printed: float,
    billed: float,
    request: pytest.FixtureRequest,
) -> None:
    card = _card(contract, name, region)
    entry = make_entry(supplier="octaplus", contract=contract, region=region, dso=dso)
    assert snapshot_resolve.reads_network_sheet(entry.data)

    def january() -> float:
        out = snapshot_resolve._resolve_snapshot(
            entry, card, delivery_month=date(2027, 1, 1)
        )
        return float(out.dsos[dso].distribution_single)

    assert january() == pytest.approx(printed)
    request.getfixturevalue("_sheets_held")
    assert january() == pytest.approx(billed, abs=5e-5)


async def test_a_january_card_is_read_plain_and_an_older_one_aligned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The files of the products no longer sold keep December's cards."""
    plain = AsyncMock(return_value=fixture_text(_FLEX))
    aligned = AsyncMock(
        return_value=fixture_text("octaplus_boostflex_w_nov_reissue.pdf", aligned=True)
    )
    monkeypatch.setattr(octaplus, "fetch_pdf_text", plain)
    monkeypatch.setattr(octaplus, "fetch_pdf_text_aligned", aligned)
    session: Any = SimpleNamespace()
    january = await octaplus.fetch(session, "octaplus_boostflex", REGION_WALLONIA)
    assert january.publication_label == "01/2027"
    aligned.assert_not_awaited()
    plain.return_value = fixture_text("octaplus_boostflex_w_nov_reissue.pdf")
    november = await octaplus.fetch(session, "octaplus_boostflex", REGION_WALLONIA)
    assert november.publication_label == "11/2026"
    aligned.assert_awaited_once()


@pytest.mark.parametrize(
    ("month", "name", "variants"),
    [
        (date(2027, 1, 1), _FLEX, ["plain"]),
        (date(2026, 11, 1), "octaplus_boostflex_w_nov_reissue.pdf", ["aligned"]),
        # Another month's card is answered with nothing.
        (date(2027, 2, 1), _FLEX, ["plain"]),
    ],
)
async def test_the_archive_renders_a_month_the_way_its_cards_read(
    monkeypatch: pytest.MonkeyPatch, month: date, name: str, variants: list[str]
) -> None:
    rendered: list[str] = []

    async def render(variant: str, *_args: Any) -> str:
        rendered.append(variant)
        return fixture_text(name, aligned=variant == "aligned")

    monkeypatch.setattr(
        octaplus, "_resolve_archive_name", AsyncMock(return_value="card.pdf")
    )
    monkeypatch.setattr(octaplus, "_fetch_archive_pdf", AsyncMock(return_value=b""))
    monkeypatch.setattr(octaplus, "render_pdf", render)
    session: Any = SimpleNamespace()
    snap = await octaplus.fetch_for_month(
        session, "octaplus_boostflex", REGION_WALLONIA, month
    )
    assert rendered == variants
    if month == date(2027, 2, 1):
        assert snap is None
    else:
        assert snap is not None and snap.publication_label == f"{month:%m/%Y}"
