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

"""Luminus cards printed on sheets of their own, the feed-in apart, as its
January 2027 cards are. Four fixtures are those cards as Luminus had them online
on 27 December 2026, titled "Novembre 2026" and priced as November's were, and
the MaxxFix and the published SmartFlex are the cards titled "Janvier 2027"."""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest

from custom_components.be_electricity_prices.providers import luminus, social
from custom_components.be_electricity_prices.providers._luminus_cards import (
    _ANNUAL_ESTIMATE_RE,
    _INJECTION_ROW_RE,
    _extract_yearly_fee,
)
from custom_components.be_electricity_prices.providers._luminus_overlays import (
    _tax_block_values,
)
from custom_components.be_electricity_prices.providers._luminus_sheets import (
    card_sheets,
    sheets_month,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    TimeOfUseRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from tests import fixture_text

_CARDS = {
    "comfyflex": ("luminus_comfyflex_v_2027-01.pdf", "flanders"),
    "basicflex": ("luminus_basicflex_w_2027-01.pdf", "wallonia"),
    "smartflex": ("luminus_smartflex_w_2027-01.pdf", "wallonia"),
    "dynamic": ("luminus_dynamic_w_2027-01.pdf", "wallonia"),
}


def _text(product: str) -> str:
    return fixture_text(_CARDS[product][0])


def _read(product: str, text: str | None = None) -> SupplierSnapshot:
    return luminus.parse_snapshot(
        f"luminus_{product}",
        _text(product) if text is None else text,
        _CARDS[product][1],
    )


def _with(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)


def test_a_quarterly_card_on_sheets_reads_every_figure() -> None:
    """ComfyFlex in Flanders: "21,68 23,46 19,26 19,26" over its formulas on
    the third quarter's 131,39, one fee across the meter columns, a tax block
    headed by no region and the feed-in on the next sheet."""
    snap = _read("comfyflex")
    energy = snap.energy
    assert isinstance(energy, VariableRates) and energy.quarter_indexed
    assert (
        energy.current,
        energy.peak,
        energy.offpeak,
        energy.exclusive_night,
    ) == pytest.approx((0.2168, 0.2346, 0.1926, 0.1926))
    for factor, base, card_factor, card_base in (
        (energy.formula_factor, energy.formula_base, 0.1099, 6.0157),
        (energy.formula_factor_peak, energy.formula_base_peak, 0.1237, 5.8841),
        # "et heures creuses", with no capital.
        (energy.formula_factor_offpeak, energy.formula_base_offpeak, 0.0967, 5.4701),
        (
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
            0.0967,
            5.4701,
        ),
    ):
        assert factor == pytest.approx(card_factor * 10.0 * 1.06)
        assert base == pytest.approx(card_base / 100.0 * 1.06)
    assert energy.yearly_fixed_fee == 65.0
    # "par raccordement", so an exclusive night circuit owes none of its own,
    # as the "-" of the December card's third column says.
    assert energy.yearly_fixed_fee_exclusive_night == 0.0

    inj = snap.injection
    assert inj is not None and inj.month_indexed and not inj.bi_hourly
    assert inj.current == pytest.approx(0.0568)
    assert (inj.factor, inj.base) == pytest.approx((0.481, -0.006392))

    taxes = snap.taxes
    assert taxes.federal_excise == pytest.approx(0.050329)
    assert taxes.federal_excise_bands is not None
    assert taxes.federal_excise_bands[-1] == pytest.approx((50000.0, 0.048188))
    assert taxes.energy_contribution == 0.0
    assert taxes.energy_fund_eur_per_month == 0.0
    # "les coûts énergie verte (CEV) et les coûts de la cogénération (COG)"
    # are in the energy row, so none is billed beside it.
    assert taxes.renewables_in_energy and taxes.flanders_renewables == 0.0

    antwerp = snap.dsos["fluvius_antwerpen"]
    assert (
        antwerp.data_management_per_year,
        antwerp.capacity_eur_per_kw_year,
        antwerp.distribution_single,
        antwerp.distribution_exclusive_night,
        antwerp.prosumer_eur_per_kva_year,
        antwerp.network_ceiling_eur_per_kwh,
    ) == pytest.approx((18.92, 52.37, 0.0535, 0.0481, 54.63, 0.3472738))

    assert snap.publication_label == "novembre 2026"
    # "Cette réduction est valable du 01/11/2026 au 30/11/2026" dates the
    # loyalty discounts, not the card.
    assert snap.valid_until is None
    assert [(d.after_months, d.pct_of_energy) for d in snap.loyalty_discounts] == [
        (12, 0.05),
        (24, 0.10),
    ]
    # "En cas de résiliation du contrat, la redevance fixe est facturée
    # uniquement au prorata".
    assert snap.minimum_fee is None
    assert snap.welcome_credit_pct_of_energy is None


def test_a_monthly_card_on_sheets_reads_every_figure() -> None:
    snap = _read("basicflex")
    energy = snap.energy
    assert isinstance(energy, VariableRates) and energy.month_indexed
    assert (
        energy.current,
        energy.peak,
        energy.offpeak,
        energy.exclusive_night,
        energy.yearly_fixed_fee,
    ) == pytest.approx((0.3303, 0.3797, 0.2906, 0.2906, 25.0))
    assert energy.formula_factor_offpeak == pytest.approx(0.0941 * 10.0 * 1.06)
    assert energy.formula_base_offpeak == pytest.approx(0.054952 * 1.06)
    inj = snap.injection
    assert inj is not None and inj.month_indexed
    assert (inj.current, inj.factor, inj.base) == pytest.approx(
        (0.1006, 0.481, -0.011377)
    )
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    ores = snap.dsos["ores"]
    assert (
        ores.distribution_single,
        ores.distribution_peak,
        ores.distribution_offpeak,
        ores.distribution_exclusive_night,
        ores.transport,
        ores.data_management_per_year,
        ores.prosumer_eur_per_kva_year,
    ) == pytest.approx((0.1198, 0.1327, 0.0739, 0.0739, 0.0274, 14.10, 85.84))


def test_a_smartflex_card_on_sheets_reads_its_own_prices() -> None:
    """Both sheets print the MaxxFlex prices billed in the meantime under
    their own, the cadence sentence of either after them."""
    snap = _read("smartflex")
    energy = snap.energy
    assert isinstance(energy, TimeOfUseRates) and energy.month_indexed
    assert (energy.peak, energy.transition, energy.offpeak) == pytest.approx(
        (0.3842, 0.3290, 0.1636)
    )
    # "Happy Sunday 0", free, on "0 x Belpex + 0".
    assert (
        energy.sunday,
        energy.formula_factor_sunday,
        energy.formula_base_sunday,
    ) == (
        0.0,
        0.0,
        0.0,
    )
    assert energy.formula_factor_peak == pytest.approx(0.1303 * 10.0 * 1.06)
    assert energy.formula_base_offpeak == pytest.approx(0.058126 * 1.06)
    assert energy.yearly_fixed_fee == 65.0
    inj = snap.injection
    assert inj is not None and inj.month_indexed
    assert (inj.current, inj.factor) == pytest.approx((0.1055, 0.481))
    assert luminus._green_cost_in_energy(_text("smartflex"))


def test_a_published_january_card_reads_every_figure() -> None:
    """MaxxFix in Flanders, titled "Janvier 2027". Its tax table is headed
    "Taxes et redevances" with no colon, as the line of the price legend on
    the sheet before is, over 10,6100 for a business and "-" for a home."""
    text = fixture_text("luminus_maxxfix_v_2027-01.pdf")
    assert "Taxes et redevances :" not in text
    snap = luminus.parse_snapshot("luminus_maxxfix", text, "flanders")
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert (
        energy.single,
        energy.peak,
        energy.offpeak,
        energy.exclusive_night,
        energy.yearly_fixed_fee,
        energy.yearly_fixed_fee_exclusive_night,
    ) == pytest.approx((0.2240, 0.2425, 0.1974, 0.1974, 65.0, 0.0))
    inj = snap.injection
    assert inj is not None and inj.month_indexed
    assert (inj.current, inj.factor, inj.base) == pytest.approx(
        (0.1055, 0.481, -0.006392)
    )

    taxes = snap.taxes
    assert taxes.federal_excise == pytest.approx(0.041552)
    # "0-3.000 kWh : 4,1552 c€/kWh" and the same on the two tiers above it.
    assert taxes.federal_excise_bands is None
    assert taxes.energy_contribution == 0.0
    assert taxes.energy_fund_eur_per_month == 0.0
    assert taxes.region_connection_fee == 0.0
    assert taxes.renewables_in_energy and taxes.flanders_renewables == 0.0

    antwerp = snap.dsos["fluvius_antwerpen"]
    assert (
        antwerp.data_management_per_year,
        antwerp.capacity_eur_per_kw_year,
        antwerp.distribution_single,
        antwerp.distribution_exclusive_night,
        antwerp.prosumer_eur_per_kva_year,
        antwerp.network_ceiling_eur_per_kwh,
    ) == pytest.approx((19.59, 57.10, 0.0568, 0.0540, 56.44, 0.35987))
    assert len(snap.dsos) == 8
    assert snap.publication_label == "janvier 2027"
    assert snap.valid_until is None
    assert snap.minimum_fee is None


def test_a_published_smartflex_card_reads_every_figure() -> None:
    """The Impact figures change order from one ORES row to the next, "5,53
    12,10 18,67" for Brabant Wallon and "12,10 18,67 5,53" for EST, all under
    PIC, MEDIUM, ECO: they are one operator's three rates."""
    text = fixture_text("luminus_smartflex_w_2027-01_published.pdf")
    row = "ORES (Brabant Wallon) 13,41 14,89 8,15 "
    for printed in (
        text,
        _with(text, f"{row}5,53 12,10 18,67", f"{row}12,10 18,67 5,53"),
    ):
        snap = luminus.parse_snapshot("luminus_smartflex", printed, "wallonia")
        ores = snap.dsos["ores"]
        assert (
            ores.distribution_pic,
            ores.distribution_medium,
            ores.distribution_eco,
            ores.distribution_exclusive_night,
            ores.transport,
            ores.data_management_per_year,
        ) == pytest.approx((0.1867, 0.1210, 0.0553, 0.0815, 0.0330, 14.35))
    energy = snap.energy
    assert isinstance(energy, TimeOfUseRates) and energy.month_indexed
    assert (
        energy.peak,
        energy.transition,
        energy.offpeak,
        energy.sunday,
        energy.yearly_fixed_fee,
    ) == pytest.approx((0.3781, 0.3230, 0.1576, 0.0, 65.0))
    assert (
        energy.formula_base_peak,
        energy.formula_base_transition,
        energy.formula_base_offpeak,
    ) == pytest.approx((0.053233 * 1.06, 0.052433 * 1.06, 0.052433 * 1.06))
    assert snap.taxes.federal_excise == pytest.approx(0.041552)
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    assert snap.taxes.renewables_in_energy
    assert snap.publication_label == "janvier 2027"


def test_a_transitional_price_is_never_smartflexs_own() -> None:
    text = _text("smartflex")
    for sheet in card_sheets(text)[1:]:
        assert "transitoire =" not in sheet
        assert "mono-horaire =" not in sheet
        assert "Votre tarif sera indexé tous les mois" in sheet
    # Its feed-in row emptied, the transitional one under it is not read.
    row = "Tarif de l'énergie injectée (c€/kWh)2 10,55 10,55 10,55 10,55"
    with pytest.raises(ExtractorError, match="injection"):
        _read("smartflex", _with(text, row, row[:-23] + "- - - -"))


def test_the_impact_bands_are_told_by_their_rates() -> None:
    """The headings run "PIC 17h-22h", MEDIUM, ECO over "4,56 9,82 15,08",
    where December's card prints 15,08 under PIC: the evening peak was billed
    the cheapest rate, 10,5 c/kWh under on AIEG."""
    for product in ("smartflex", "dynamic"):
        aieg = _read(product).dsos["aieg"]
        assert (
            aieg.distribution_pic,
            aieg.distribution_medium,
            aieg.distribution_eco,
        ) == pytest.approx((0.1508, 0.0982, 0.0456))


def test_a_dynamic_card_on_sheets_reads_both_formulas() -> None:
    snap = _read("dynamic")
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    assert energy.factor == pytest.approx(0.1019 * 10.0 * 1.06)
    assert energy.base == pytest.approx(0.053878 * 1.06)
    assert energy.yearly_fixed_fee == 75.0
    inj = snap.injection
    assert inj is not None
    assert (inj.factor, inj.base) == pytest.approx((1.019, -0.012737))


@pytest.mark.parametrize(
    ("product", "old", "new", "refused"),
    [
        # An emptied row leaves the "Estimation annuelle" row under it, in the
        # same label and the same columns.
        (
            "comfyflex",
            "cogénération 21,68 23,46 19,26 19,26",
            "cogénération - - - -",
            "energy block",
        ),
        (
            "comfyflex",
            "cogénération 21,68 23,46 19,26 19,26",
            "cogénération 0,00 0,00 0,00 0,00",
            "price of zero",
        ),
        (
            "comfyflex",
            "injectée (c€/kWh)2 5,68 5,68 5,68 -",
            "injectée (c€/kWh)2 - - - -",
            "injection",
        ),
        ("smartflex", "verte 38,42 32,90 16,36 0\n", "verte - - - -\n", "TOU energy"),
        ("dynamic", "verte 24,41", "verte -", "estimate"),
        ("comfyflex", "Redevance fixe (€/an) 65,00", "Redevance fixe (€/an) -", "fee"),
        ("comfyflex", "Redevance fixe (€/an) 65,00", "Redevance fixe (€/an) ", "fee"),
        ("comfyflex", "\n5,0329\n", "\n-\n", "no excise"),
        ("comfyflex", "10,0700\n-\n5,0329\n-\n", "\n", "too short"),
        ("basicflex", "\n0,0750\n", "\n-\n", "no connection fee"),
        ("comfyflex", "Fiche tarifaire : injection", "Feed-in", "no injection sheet"),
        (
            "comfyflex",
            "Fiche tarifaire : consommation",
            "Prix",
            "no consommation sheet",
        ),
        (
            "comfyflex",
            "consommation • Novembre 2026",
            "consommation • Janvier 2027",
            "janvier 2027 and novembre 2026",
        ),
    ],
)
def test_a_card_not_filled_in_is_refused(
    product: str, old: str, new: str, refused: str
) -> None:
    with pytest.raises(ExtractorError, match=refused):
        _read(product, _with(_text(product), old, new))


def test_neither_leg_is_read_off_the_other_sheet() -> None:
    """Each formula is held to the index of its own sheet: a feed-in that does
    not give its printed rate back is dropped alone."""
    text = _text("comfyflex")
    consumption, injection = text.split("Fiche tarifaire : injection")
    moved = injection.replace("131,39 €/MWh", "231,39 €/MWh")
    assert moved != injection
    snap = _read("comfyflex", f"{consumption}Fiche tarifaire : injection{moved}")
    assert isinstance(snap.energy, VariableRates) and snap.energy.quarter_indexed
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0568)
    assert snap.injection.factor is None

    moved = consumption.replace("131,39 €/MWh", "231,39 €/MWh")
    snap = _read("comfyflex", f"{moved}Fiche tarifaire : injection{injection}")
    assert isinstance(snap.energy, VariableRates) and not snap.energy.quarter_indexed
    assert snap.injection is not None and snap.injection.factor is not None


async def test_smartflex_borrows_the_prosumer_rate_its_sheets_leave_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The January SmartFlex card drops the footnote billing the tariff along
    with the column, and November's, at the same prices, billed it."""

    async def _card(session: object, url: str, **kwargs: object) -> str:
        if "documentSlug=smartflex&" in url:
            return _text("smartflex")
        assert "documentSlug=comfyflex&" in url
        return fixture_text("luminus_comfyflex_w_oct.pdf")

    monkeypatch.setattr(luminus, "fetch_pdf_text", _card)
    snap = await luminus.fetch(
        None,  # type: ignore[arg-type]
        "luminus_smartflex",
        "wallonia",
    )
    assert snap.dsos["ores"].prosumer_eur_per_kva_year == pytest.approx(85.84)


async def test_a_card_of_another_month_is_not_the_archives_answer(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Asked for January, the archive answers with the card titled November,
    whose discounts could well run to the end of January."""
    freezer.move_to("2027-02-10 12:00:00+01:00")
    card = _with(
        _text("comfyflex"),
        "valable du 01/11/2026 au 30/11/2026",
        "valable du 01/11/2026 au 31/01/2027",
    )

    async def _products(session: object, url: str, **kwargs: object) -> str:
        return json.dumps(
            [{"Product": "Luminus ComfyFlex Electricité", "ProductId": "id"}]
        )

    async def _card(session: object, url: str, **kwargs: object) -> str:
        return card

    monkeypatch.setattr(luminus, "fetch_text", _products)
    monkeypatch.setattr(luminus, "fetch_pdf_text", _card)

    async def _month(month: date) -> SupplierSnapshot | None:
        return await luminus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "luminus_comfyflex",
            "flanders",
            month,
        )

    assert await _month(date(2027, 1, 1)) is None
    november = await _month(date(2026, 11, 1))
    assert november is not None
    assert november.publication_label == "novembre 2026"


async def test_a_closed_quarter_settles_on_the_index_a_card_on_sheets_names(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A card of the old layout, settled on one of the new."""
    freezer.move_to("2027-01-10 12:00:00+01:00")

    async def _products(session: object, url: str, **kwargs: object) -> str:
        assert "signing=2026-10" in url
        return json.dumps(
            [{"Product": "Luminus ComfyFlex Electricité", "ProductId": "id"}]
        )

    async def _card(session: object, url: str, **kwargs: object) -> str:
        return _text("comfyflex")

    monkeypatch.setattr(luminus, "fetch_text", _products)
    monkeypatch.setattr(luminus, "fetch_pdf_text", _card)
    held = luminus.parse_snapshot(
        "luminus_comfyflex", fixture_text("luminus_comfyflex_v.pdf"), "flanders"
    )
    out = await luminus.settle_month(
        None,  # type: ignore[arg-type]
        "luminus_comfyflex",
        "flanders",
        date(2026, 8, 1),
        held,
    )
    assert isinstance(out.energy, VariableRates) and out.injection is not None
    assert out.energy.index_realised == pytest.approx(0.13139)
    assert out.injection.index_realised == pytest.approx(0.13139)


def test_the_social_card_on_sheets_reads_its_feed_in() -> None:
    """ "Énergie fournie + énergie verte 26,85 26,85 25,66 22,21" is the CREG's
    price of the fourth quarter, and "AIEG - - -" is no connection fee."""
    text = fixture_text("luminus_social_w_2027-01.pdf")
    quarter = social.parse_creg(fixture_text("creg_social_2026_q4.pdf"))
    rates, fee = social.parse_luminus(text, quarter)
    assert (rates.current, rates.peak, rates.offpeak) == pytest.approx(
        (0.0688, 0.0885, 0.0385)
    )
    assert fee is None
    _, fee = social.parse_luminus(
        _with(text, "AIEG - - -", "AIEG 0,0750 - 2,6539"), quarter
    )
    assert fee == pytest.approx(0.00075)

    # January's prices are not this card's, and an emptied feed-in row does
    # not leave the yearly estimate under it.
    with pytest.raises(ExtractorError, match="CREG"):
        social.parse_luminus(
            text, social.parse_creg(fixture_text("creg_social_2027_q1.pdf"))
        )
    with pytest.raises(ExtractorError, match="feed-in"):
        social.parse_luminus(_with(text, "6,88 8,85 3,85 -", "- - - -"), quarter)


_LENGTH = 100_000


@pytest.mark.parametrize(
    "crafted",
    [
        pytest.param("Fiche tarifaire : " * (_LENGTH // 18), id="titles"),
        pytest.param("Fiche" + " " * _LENGTH, id="blanks in a title"),
        pytest.param("Fiche tarifaire :" + "\n" * _LENGTH, id="blanks after one"),
        pytest.param(
            "Fiche tarifaire : consommation •" * (_LENGTH // 32),
            id="sheets of one kind",
        ),
        pytest.param(
            "Fiche tarifaire : injection • Mai 2027 consommation "
            "Fiche tarifaire : consommation • Mai 2027 " * (_LENGTH // 94),
            id="both sheets again and again",
        ),
        pytest.param("contrats conclus en" + " " * _LENGTH, id="blanks for a month"),
        pytest.param("contrats conclus en mai " * (_LENGTH // 24), id="no year"),
        pytest.param(
            "Fiche tarifaire : injection Fiche tarifaire : consommation "
            + "Informations sur le prix transitoire " * (_LENGTH // 37),
            id="transitional headings",
        ),
        pytest.param(
            "Informations sur le prix transitoire Les " * (_LENGTH // 41),
            id="transitional ends",
        ),
        pytest.param("Taxes et redevances :" * (_LENGTH // 21), id="tax headings"),
        pytest.param("Taxes et redevances" + " " * _LENGTH, id="tax blanks"),
        pytest.param(
            "Taxes et redevances Cotisation Fonds énergie " * (_LENGTH // 45),
            id="tax headings over their first row",
        ),
        pytest.param(
            "Taxes et redevances Cotisation Fonds énergie" + "\n-" * (_LENGTH // 2),
            id="tax rows with no end",
        ),
        pytest.param(
            "Taxes et redevances :" + "\n" * _LENGTH + "Information sur votre tarif",
            id="tax lines",
        ),
        pytest.param(
            "Taxes et redevances :" + "\n-" * (_LENGTH // 2), id="tax block with no end"
        ),
        pytest.param(
            "Estimation annuelle du prix de l'énergie (c€/kWh)" + "1" * _LENGTH,
            id="footnote",
        ),
        pytest.param("Tarif de" + " " * _LENGTH, id="feed-in blanks"),
        pytest.param(
            "Tarif de l'énergie injectée (c€/kWh)" + " " * _LENGTH, id="feed-in unit"
        ),
        pytest.param(
            "Tarif de l'énergie injectée (c€/kWh)2 - " * (_LENGTH // 40),
            id="feed-in rows not filled in",
        ),
        pytest.param(
            "Tarif de l'énergie injectée " + "1 " * (_LENGTH // 2),
            id="feed-in markers",
        ),
        pytest.param("Tarif de l'énergie injectée " + "1" * _LENGTH, id="one marker"),
        pytest.param(
            "Prix de l’énergie (c€/kWh)" + "\n" * _LENGTH, id="consumption blanks"
        ),
        pytest.param("Redevance fixe (€/an)" + " " * _LENGTH, id="fee blanks"),
    ],
)
def test_a_crafted_card_costs_its_length(crafted: str) -> None:
    readers: tuple[Callable[[str], object], ...] = (
        card_sheets,
        sheets_month,
        lambda text: _tax_block_values(text, "wallonia"),
        _ANNUAL_ESTIMATE_RE.search,
        _INJECTION_ROW_RE.search,
        _extract_yearly_fee,
        social._LUMINUS_CONSUMPTION_RE.search,
        social._LUMINUS_INJECTION_RE.search,
    )
    for reader in readers:
        started = time.perf_counter()
        with contextlib.suppress(ExtractorError):
            reader(crafted)
        assert time.perf_counter() - started < 2.0
