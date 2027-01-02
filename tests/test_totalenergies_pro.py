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
"""TotalEnergies' professional cards, against the November 2026 cards."""

from __future__ import annotations

import re
from dataclasses import asdict
from datetime import date
from typing import Any

import pytest

from custom_components.be_electricity_prices.const import DSO_SIBELGA
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    _totalenergies_cards,
    totalenergies,
)
from custom_components.be_electricity_prices.providers._rates import (
    FixedRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._resolve import (
    apply_vat,
    resolve_excise_band,
)
from custom_components.be_electricity_prices.providers._settle import is_settled
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.totalenergies import (
    parse_injection_card,
    parse_snapshot,
)
from tests import fixture_text
from tests.test_totalenergies import _serve

_BANDS = ((20000.0, 0.0111), (50000.0, 0.009), (1000000.0, 0.0083))


def _card(name: str, contract: str, region: str) -> SupplierSnapshot:
    return parse_snapshot(contract, fixture_text(name, layout=True), region)


def _bands(snap: SupplierSnapshot) -> list[tuple[float, float]]:
    bands = snap.taxes.federal_excise_bands
    assert bands is not None
    return [(upper, round(rate, 6)) for upper, rate in bands]


def test_the_five_products_are_professional_contracts() -> None:
    contracts = {c.id: c for c in EXTRACTORS["totalenergies"].contracts}
    pro = {cid for cid, c in contracts.items() if c.professional}
    assert pro == {
        "totalenergies_pro_procomfort",
        "totalenergies_pro_procomfort_fixed",
        "totalenergies_pro_prodrive",
        "totalenergies_pro_proessential",
        "totalenergies_pro_proessential_fixed",
    }
    assert all(len(contracts[cid].regions) == 3 for cid in pro)
    assert contracts["totalenergies_pro_procomfort"].month_indexed_energy
    assert not contracts["totalenergies_pro_procomfort_fixed"].month_indexed_energy


def test_the_cards_are_read_from_the_professional_folder() -> None:
    by_id = totalenergies._CONTRACTS_BY_ID
    pro = by_id["totalenergies_pro_procomfort"]
    assert totalenergies._document_url(pro, "flanders") == (
        "https://totalenergies.be/static/marketing-documents/b2b/tariff-card/"
        "latest/PROCOMFORT_ELECTRICITY_VL_FR.pdf"
    )
    assert totalenergies._injection_url(pro, "brussels", "NL").endswith(
        "/b2b/tariff-card/latest/INJECTION_PROCOMFORT_ELECTRICITY_BXL_NL.pdf"
    )
    residential = by_id["totalenergies_mycomfort"]
    assert "/b2c/" in totalenergies._document_url(residential, "flanders")


def test_procomfort_flanders_reads_whole() -> None:
    """Every figure of the French card, excluding VAT. The green energy
    contribution is billed apart from the rates (1,382 c€/kWh), the excise is
    the professional schedule from 0 kWh although the card heads its first
    tranche 3.000 to 20.000, and the energy fund is the low-voltage row."""
    snap = _card(
        "totalenergies_pro_procomfort_v_2026-11.pdf",
        "totalenergies_pro_procomfort",
        "flanders",
    )
    energy = snap.energy
    taxes = snap.taxes
    assert isinstance(energy, VariableRates)
    assert energy.yearly_fixed_fee == 90.0
    # The monthly block at the last known index, not the regulator's
    # estimate in the table (21,54 / 23,08 / 20,02 / 20,76).
    assert (energy.current, energy.peak, energy.offpeak, energy.exclusive_night) == (
        pytest.approx(0.2173),
        pytest.approx(0.2329),
        pytest.approx(0.2020),
        pytest.approx(0.2094),
    )
    # 0.1064 * BELPEXM_RLP + 2.38 c€/kWh, not grossed by any VAT.
    assert energy.month_indexed
    assert energy.formula_factor == pytest.approx(1.064)
    assert energy.formula_base == pytest.approx(0.0238)
    assert energy.formula_base_exclusive_night == pytest.approx(0.0232)
    assert taxes.flanders_renewables == pytest.approx(0.01382)
    assert _bands(snap) == list(_BANDS)
    assert taxes.federal_excise == pytest.approx(0.0111)
    assert taxes.energy_contribution == 0.0
    assert taxes.energy_fund_eur_per_month == 10.07
    assert taxes.vat_rate == 0.21
    assert taxes.card_vat_rate is None
    assert taxes.assumed_vat_rate is None
    assert snap.publication_label == "novembre 2026"
    assert snap.injection is None
    antwerp = snap.dsos["fluvius_antwerpen"]
    assert antwerp.distribution_single == pytest.approx(0.0505)
    assert antwerp.capacity_eur_per_kw_year == 49.40
    assert antwerp.data_management_per_year == 17.85
    assert len(snap.dsos) == 8


def test_the_rates_solve_to_the_index_the_residential_cards_print_at() -> None:
    """Read excluding VAT, the monthly rates are the formula at about 181,8
    EUR/MWh, the index the residential cards of the month print at. With the
    formula grossed by the residential 6% they solved to 170,3, and a month
    re-priced on it billed 6% over the card."""
    snap = _card(
        "totalenergies_pro_procomfort_v_2026-11.pdf",
        "totalenergies_pro_procomfort",
        "flanders",
    )
    index = _totalenergies_cards._printed_energy_index(snap.energy)
    assert index == pytest.approx(0.18184, abs=5e-5)


@pytest.mark.parametrize(
    ("fixture", "pairs", "index"),
    [
        # In decimal commas, "0,1032 * BELPEXM_RLP + 0,97", at January's index.
        (
            "totalenergies_pro_proessential_v_2026-02.pdf",
            [(0.11, 1.08), (0.119, 1.08), (0.1013, 1.08), (0.1032, 0.97)],
            0.11103,
        ),
        # "0.1012 * BELPEXM_RLP + 0.98", at February's.
        (
            "totalenergies_pro_proessential_v_2026-03.pdf",
            [(0.1105, 1.1), (0.1211, 1.1), (0.1004, 1.1), (0.1012, 0.98)],
            0.08745,
        ),
    ],
)
def test_a_base_below_one_is_a_base(
    fixture: str, pairs: list[tuple[float, float]], index: float
) -> None:
    """proEssential prints its exclusive-night base below 1 c€/kWh from
    October 2025 to May 2026. Told apart from the factors by size it read as
    a fifth factor, the formula was dropped and the month billed at the
    index the month before closed at for good. Read by position, every
    column solves to the index the rest of the range prints at."""
    text = fixture_text(fixture, layout=True)
    assert _totalenergies_cards._consumption_month_formula(text) == pairs
    energy = parse_snapshot("totalenergies_pro_proessential", text, "flanders").energy
    assert isinstance(energy, VariableRates) and energy.month_indexed
    factor, base = pairs[3]
    assert energy.formula_factor_exclusive_night == pytest.approx(factor * 10)
    assert energy.formula_base_exclusive_night == pytest.approx(base / 100)
    printed = _totalenergies_cards._printed_energy_index(energy)
    assert printed == pytest.approx(index, abs=1e-5)


# proEssential's February and March 2026 cards in Flanders, kept beside the
# live one, and proComfort's of March.
_PROESSENTIAL_KEPT = {
    "2026_2_PROESSENTIAL_ELECTRICITY_VL_FR.pdf": (
        "totalenergies_pro_proessential_v_2026-02.pdf"
    ),
    "2026_3_PROESSENTIAL_ELECTRICITY_VL_FR.pdf": (
        "totalenergies_pro_proessential_v_2026-03.pdf"
    ),
    "2026_3_PROCOMFORT_ELECTRICITY_VL_FR.pdf": (
        "totalenergies_pro_procomfort_v_2026-03.pdf"
    ),
}


async def test_proessential_settles_with_the_rest_of_the_range(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A closed month of proEssential settles on the next card like proComfort
    and proDrive: February 2026 on March's card, at the 87,45 EUR/MWh its
    rates are printed at and proComfort's March card agrees on, and its
    feed-in on the block March's card prints, 1,19 c€/kWh at a Belpex_M of
    85,13, which the residential cards settled February at too."""
    serve = _serve(_PROESSENTIAL_KEPT)
    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", serve)
    freezer.move_to("2026-12-08 12:00:00+01:00")
    session: Any = None
    contract = "totalenergies_pro_proessential"
    month = date(2026, 2, 1)
    card = await totalenergies.fetch_for_month(session, contract, "flanders", month)
    assert card is not None and card.publication_label == "février 2026"
    settled = await totalenergies.settle_month(
        session, contract, "flanders", month, card
    )
    assert is_settled(settled) and not settled.provisional
    energy = settled.energy
    assert isinstance(energy, VariableRates)
    index = energy.index_realised
    assert index is not None
    assert index == pytest.approx(0.08745, abs=1e-5)
    assert energy.current == pytest.approx(1.1 * index + 0.0108)
    assert energy.exclusive_night == pytest.approx(1.032 * index + 0.0097)
    feed_in = settled.injection
    assert feed_in is not None and feed_in.month_indexed
    belpex = feed_in.index_realised
    assert belpex is not None
    assert belpex == pytest.approx(0.08513, abs=1e-5)
    assert feed_in.current == pytest.approx(0.2132 * belpex - 0.00625)


def test_a_variable_card_of_january_2027_is_on_the_plain_mean() -> None:
    """Its formulas name BELPEXM while the text below still describes a
    BELPEX_M_RLP. The printed rates tell which: they solve to 183,4 EUR/MWh,
    December 2026's plain mean, where the weighted one is 187,4."""
    energy = _card(
        "totalenergies_pro_procomfort_w_2027-01.pdf",
        "totalenergies_pro_procomfort",
        "wallonia",
    ).energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and not energy.rlp_indexed
    assert (energy.formula_factor, energy.formula_base) == pytest.approx(
        (1.097, 0.0244)
    )
    assert energy.formula_factor is not None and energy.formula_base is not None
    index = (energy.current - energy.formula_base) / energy.formula_factor
    assert index == pytest.approx(0.1834, abs=0.0001)


def test_a_variable_card_without_its_formula_is_refused() -> None:
    """Accepted, it billed the printed price, last month's index, all month."""
    text = fixture_text("totalenergies_pro_procomfort_w_2027-01.pdf", layout=True)
    assert text.count("BELPEXM") == 4
    with pytest.raises(ExtractorError):
        parse_snapshot(
            "totalenergies_pro_procomfort",
            text.replace("BELPEXM", "BELPEXY"),
            "wallonia",
        )
    bare = re.sub(r"(?m)^.*\* BELPEXM.*\n", "", text)
    assert "BELPEXM" not in bare
    with pytest.raises(ExtractorError, match="variable formula not found"):
        parse_snapshot("totalenergies_pro_procomfort", bare, "wallonia")


@pytest.mark.parametrize("columns", [1, 4])
@pytest.mark.parametrize(
    "spelt", ["BELPEXM-Q", "BELPEXM SPP", "BELPEXH", "BELPEXM_RLP"]
)
def test_a_professional_formula_on_another_index_is_not_read_as_the_plain_one(
    spelt: str, columns: int
) -> None:
    text = fixture_text("totalenergies_pro_procomfort_w_2027-01.pdf", layout=True)
    text = text.replace("BELPEXM", spelt, columns)
    if spelt == "BELPEXM_RLP" and columns == 4:
        energy = parse_snapshot("totalenergies_pro_procomfort", text, "wallonia").energy
        assert isinstance(energy, VariableRates) and energy.rlp_indexed
        return
    with pytest.raises(ExtractorError):
        parse_snapshot("totalenergies_pro_procomfort", text, "wallonia")


def test_a_gas_card_under_an_electricity_name_is_refused() -> None:
    """TotalEnergies served proEssential's gas card there in January 2027."""
    with pytest.raises(ExtractorError, match="is not the wallonia electricity card"):
        _card(
            "totalenergies_pro_proessential_w_2027-01_gas.pdf",
            "totalenergies_pro_proessential",
            "wallonia",
        )


@pytest.mark.parametrize(
    ("fixture", "contract", "region", "formula", "figure"),
    [
        # "Injection*** (Compensation pour la rétrocession)", read beside a
        # variable card's rates, 1,19 for the month.
        (
            "totalenergies_pro_proessential_v_2026-03.pdf",
            "totalenergies_pro_proessential",
            "flanders",
            (0.2132, -0.00625),
            0.0119,
        ),
        # The Dutch card's "Injectie*** (Vergoeding voor de overdracht)" on a
        # fixed card, 1,47 for the month. The French card of the month does
        # not read (its first excise tranche), so this one is billed.
        (
            "totalenergies_pro_procomfort_fixed_w_2026-06_nl.pdf",
            "totalenergies_pro_procomfort_fixed",
            "wallonia",
            (0.228, -0.00625),
            0.0147,
        ),
        # A Dutch variable card's monthly block, headed "Verbruik Injectie":
        # 1,16 for the month as on the French card, not the 1,40 estimate.
        (
            "totalenergies_pro_procomfort_v_2026-05_nl.pdf",
            "totalenergies_pro_procomfort",
            "flanders",
            (0.2258, -0.00625),
            0.0116,
        ),
    ],
)
def test_a_card_before_october_2026_prints_its_own_feed_in(
    fixture: str,
    contract: str,
    region: str,
    formula: tuple[float, float],
    figure: float,
) -> None:
    """Up to September 2026 every professional card prints its feed-in offer,
    for customers under 100 MWh a year with a digital meter: the month's
    figure at the Belpex_M of the month before, beside the formula that
    re-prices the delivery month, as a residential card prints it. Left
    unread, and no feed-in card kept before October 2026, every professional
    month before then credited nothing."""
    snap = _card(fixture, contract, region)
    leg = snap.injection
    assert leg is not None and leg.month_indexed
    assert (leg.factor, leg.base) == pytest.approx(formula)
    assert leg.current == pytest.approx(figure)
    # The card says nothing of its VAT; the same offer on its own card from
    # October 2026 is exempt, so an entry with VAT is credited as printed.
    assert not leg.vat_applies
    assert apply_vat(snap, include_vat=True).injection == leg


async def test_a_kept_card_before_october_2026_carries_its_feed_in(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A closed month before October 2026 takes its feed-in off its own card,
    no feed-in card being kept before then."""
    serve = _serve(_PROESSENTIAL_KEPT)
    asked: list[str] = []

    async def counted(session: object, url: str) -> str:
        asked.append(url.rsplit("/", 1)[1])
        text: str = await serve(session, url)  # type: ignore[operator]
        return text

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", counted)
    freezer.move_to("2026-12-08 12:00:00+01:00")
    session: Any = None
    card = await totalenergies.fetch_for_month(
        session, "totalenergies_pro_proessential", "flanders", date(2026, 3, 1)
    )
    assert card is not None
    own = _card(
        "totalenergies_pro_proessential_v_2026-03.pdf",
        "totalenergies_pro_proessential",
        "flanders",
    )
    assert card.injection is not None and card.injection == own.injection
    assert asked == ["2026_3_PROESSENTIAL_ELECTRICITY_VL_FR.pdf"]


def test_the_dutch_card_reads_like_the_french_one() -> None:
    french = asdict(
        _card(
            "totalenergies_pro_procomfort_v_2026-11.pdf",
            "totalenergies_pro_procomfort",
            "flanders",
        )
    )
    dutch = asdict(
        _card(
            "totalenergies_pro_procomfort_v_2026-11_nl.pdf",
            "totalenergies_pro_procomfort",
            "flanders",
        )
    )
    assert dutch == french


def test_procomfort_wallonia() -> None:
    snap = _card(
        "totalenergies_pro_procomfort_w_2026-11.pdf",
        "totalenergies_pro_procomfort",
        "wallonia",
    )
    taxes = snap.taxes
    assert taxes.wallonia_renewables == pytest.approx(0.0302)
    assert taxes.flanders_renewables == 0.0
    assert taxes.region_connection_fee == pytest.approx(0.0007)
    assert taxes.energy_fund_eur_per_month == 0.0
    assert _bands(snap) == list(_BANDS)
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1025)
    assert aieg.data_management_per_year == 18.39
    assert len(snap.dsos) == 5


def test_procomfort_brussels_in_dutch() -> None:
    """The Sibelga row carries transport, metering and both capacity terms,
    and the energy contribution heads the excise columns."""
    snap = _card(
        "totalenergies_pro_procomfort_b_2026-11_nl.pdf",
        "totalenergies_pro_procomfort",
        "brussels",
    )
    taxes = snap.taxes
    assert taxes.brussels_renewables == pytest.approx(0.023134)
    assert taxes.energy_contribution == 0.0
    assert _bands(snap) == list(_BANDS)
    sibelga = snap.dsos[DSO_SIBELGA]
    assert sibelga.distribution_single == pytest.approx(0.0939)
    assert sibelga.distribution_exclusive_night == pytest.approx(0.0710)
    assert sibelga.transport == pytest.approx(0.0214)
    # Metering 13,90 and the capacity term up to 13 kVA, 47,24, or above it,
    # 94,48.
    assert sibelga.data_management_per_year == pytest.approx(61.14)
    assert sibelga.brussels_power_term_above_13kva == pytest.approx(108.38)
    assert sibelga.brussels_osp_by_tier is not None
    assert sibelga.brussels_osp_by_tier["le13"] == 25.20


def test_the_fixed_card_prints_its_fee_first() -> None:
    snap = _card(
        "totalenergies_pro_procomfort_fixed_b_2026-11.pdf",
        "totalenergies_pro_procomfort_fixed",
        "brussels",
    )
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert energy.yearly_fixed_fee == 90.0
    assert (energy.single, energy.peak, energy.offpeak, energy.exclusive_night) == (
        pytest.approx(0.2373),
        pytest.approx(0.2522),
        pytest.approx(0.2240),
        pytest.approx(0.2305),
    )
    assert snap.taxes.brussels_renewables == pytest.approx(0.023134)


def test_the_title_spelled_apart_still_gives_the_month() -> None:
    """The Flemish proComfort Fixe card titles itself "pro Comfort Fixe"."""
    snap = _card(
        "totalenergies_pro_procomfort_fixed_v_2026-11.pdf",
        "totalenergies_pro_procomfort_fixed",
        "flanders",
    )
    assert snap.publication_label == "novembre 2026"
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.2373)


def test_proessential_fixed_and_prodrive() -> None:
    essential = _card(
        "totalenergies_pro_proessential_fixed_w_2026-11_nl.pdf",
        "totalenergies_pro_proessential_fixed",
        "wallonia",
    )
    assert isinstance(essential.energy, FixedRates)
    assert essential.energy.yearly_fixed_fee == 35.0
    assert essential.energy.single == pytest.approx(0.2332)
    drive = _card(
        "totalenergies_pro_prodrive_b_2026-11.pdf",
        "totalenergies_pro_prodrive",
        "brussels",
    )
    assert isinstance(drive.energy, VariableRates)
    assert drive.energy.current == pytest.approx(0.2173)
    assert drive.energy.month_indexed


def test_a_blank_first_tranche_is_refused() -> None:
    """The Dutch proEssential card in Flanders leaves its 0 to 20.000 kWh
    figure blank. Read from the next row, every kWh up to 50 MWh would be
    billed at 0,90."""
    with pytest.raises(ExtractorError, match="first excise tranche"):
        _card(
            "totalenergies_pro_proessential_v_2026-11_nl.pdf",
            "totalenergies_pro_proessential",
            "flanders",
        )


def test_a_residential_card_is_not_taken_for_a_professional_one() -> None:
    with pytest.raises(ExtractorError, match="proComfort Variable"):
        _card(
            "totalenergies_mycomfort_v.pdf", "totalenergies_pro_procomfort", "flanders"
        )


@pytest.mark.parametrize(
    "fixture",
    [
        "totalenergies_injection_pro_procomfort_v_2026-11.pdf",
        "totalenergies_injection_pro_procomfort_v_2026-11_nl.pdf",
    ],
)
def test_the_feed_in_card_is_exempt_from_vat(fixture: str) -> None:
    """ "Injection Variable Pro", 0.04288 * BELPEXM - 0.502, "exonérée de TVA":
    so apply_vat leaves it as printed."""
    leg, month = parse_injection_card(
        "totalenergies_pro_procomfort", fixture_text(fixture, layout=True), "flanders"
    )
    assert month == "novembre 2026"
    assert leg is not None
    assert leg.current == pytest.approx(0.0697)
    assert leg.factor == pytest.approx(0.4288)
    assert leg.base == pytest.approx(-0.00502)
    assert leg.month_indexed
    assert not leg.vat_applies


def test_a_residential_feed_in_card_is_refused() -> None:
    with pytest.raises(ExtractorError, match="Injection Variable Pro"):
        parse_injection_card(
            "totalenergies_pro_procomfort",
            fixture_text(
                "totalenergies_injection_mycomfort_v_2026-10.pdf", layout=True
            ),
            "flanders",
        )


@pytest.mark.parametrize(
    "fixture",
    [
        "totalenergies_injection_pro_procomfort_v_2026-11.pdf",
        "totalenergies_injection_pro_procomfort_v_2026-11_nl.pdf",
    ],
)
def test_the_professional_feed_in_card_is_refused_to_a_household(
    fixture: str,
) -> None:
    """ "Injection Variable Pro" begins with the residential "Injection
    Variable", so a household's entry fed the professional card at its own
    address would have credited 6,97 c/kWh for the professional offer."""
    with pytest.raises(ExtractorError, match="is not"):
        parse_injection_card(
            "totalenergies_mycomfort", fixture_text(fixture, layout=True), "flanders"
        )


def test_an_entry_bills_the_card_with_vat_and_the_blended_excise() -> None:
    """At 30 000 kWh a year the excise is 20 000 kWh at 1,11 and 10 000 at
    0,90; with VAT the fee is 90 x 1,21 and the energy fund stays as printed."""
    snap = _card(
        "totalenergies_pro_procomfort_v_2026-11.pdf",
        "totalenergies_pro_procomfort",
        "flanders",
    )
    billed = resolve_excise_band(apply_vat(snap, include_vat=True), 30000.0)
    assert billed.taxes.federal_excise == pytest.approx(
        (20000 * 0.0111 + 10000 * 0.009) / 30000
    )
    assert billed.energy.yearly_fixed_fee == pytest.approx(108.9)
    assert billed.taxes.energy_fund_eur_per_month == 10.07
    assert billed.taxes.vat_rate == 0.21
    deducting = apply_vat(snap, include_vat=False)
    assert deducting.energy.yearly_fixed_fee == 90.0
    assert deducting.taxes.vat_rate == 0.0


@pytest.mark.parametrize(
    ("fixture", "contract", "region", "single"),
    [
        (
            "totalenergies_pro_procomfort_w_2026-11.pdf",
            "totalenergies_pro_procomfort",
            "wallonia",
            True,
        ),
        (
            "totalenergies_pro_procomfort_fixed_w_2026-06_nl.pdf",
            "totalenergies_pro_procomfort_fixed",
            "wallonia",
            True,
        ),
        (
            "totalenergies_pro_procomfort_v_2026-11.pdf",
            "totalenergies_pro_procomfort",
            "flanders",
            False,
        ),
    ],
)
def test_a_walloon_card_bills_its_single_rate_under_impact(
    fixture: str, contract: str, region: str, single: bool
) -> None:
    """The professional cards carry the residential ones' footnote, "Le tarif
    bihoraire n'est pas compatible avec la structure tarifaire incitative". It
    was read and dropped, so an Impact connection was billed the day/night
    pair."""
    energy = _card(fixture, contract, region).energy
    assert isinstance(energy, (FixedRates, VariableRates))
    assert energy.single_under_impact is single
