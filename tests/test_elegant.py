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

"""Elegant extractor tests against its cards of January 2027, October, September
and November 2026, and December and November 2025."""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

from custom_components.be_electricity_prices.const import FLUVIUS_KEYS, REGION_FLANDERS
from custom_components.be_electricity_prices.providers import EXTRACTORS, elegant
from custom_components.be_electricity_prices.providers._rates import (
    FixedRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import ExtractorError
from tests import FIXTURES, fixture_text, make_text_session

_FLEX = "elegant_flex"
_COMFORT = "elegant_comfortflex"
_VAST = "elegant_zeker_vast"
_BUDGET_FLEX = "elegant_budget_flex"
_BUDGET_FIX = "elegant_budget_fix"
_CURRENT = "https://cdn.elegant.be/Pricing/TariffCharts/Current"


def _card(name: str) -> str:
    return fixture_text(name, layout=True)


def test_elegant_sells_two_flemish_contracts_and_sold_three() -> None:
    extractor = EXTRACTORS["elegant"]
    assert extractor.label == "Elegant"
    by_id = {c.id: c for c in extractor.contracts}
    assert list(by_id) == [_BUDGET_FLEX, _BUDGET_FIX, _FLEX, _COMFORT, _VAST]
    assert [c.label for c in by_id.values()] == [
        "Budget Flex",
        "Budget Fix",
        "Flex",
        "ComfortFlex",
        "Zeker & Vast",
    ]
    for contract in by_id.values():
        assert contract.regions == frozenset({REGION_FLANDERS})
        assert contract.spot_indexed_injection
    for variable in (_BUDGET_FLEX, _FLEX, _COMFORT):
        assert by_id[variable].kind == "variable"
        assert by_id[variable].month_indexed_energy
    for fixed in (_BUDGET_FIX, _VAST):
        assert by_id[fixed].kind == "fixed"
        assert not by_id[fixed].month_indexed_energy
    # The archive offers the three up to 31 December 2026.
    assert [c.withdrawn for c in by_id.values()] == [None] * 2 + [date(2027, 1, 1)] * 3


def test_october_flex_card() -> None:
    snap = elegant.parse_snapshot(_FLEX, _card("elegant_flex_2026-10.pdf"))
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    # The monthly prices, printed at September's EPEXDAMREK.
    assert energy.current == pytest.approx(0.1987)
    assert energy.peak == pytest.approx(0.2007)
    assert energy.offpeak == pytest.approx(0.1967)
    assert energy.exclusive_night == pytest.approx(0.1967)
    assert energy.yearly_fixed_fee == pytest.approx(75.0)
    assert energy.yearly_fixed_fee_exclusive_night is None
    assert energy.month_indexed
    assert not energy.rlp_indexed
    # (1,0800 x EPEXDAMREK + 1,850) x 1,06 c€/kWh on an index in c€/kWh.
    assert energy.formula_factor == pytest.approx(1.08 * 1.06)
    assert energy.formula_base == pytest.approx(0.0185 * 1.06)
    assert energy.formula_factor_peak == pytest.approx(1.092 * 1.06)
    assert energy.formula_factor_offpeak == pytest.approx(1.068 * 1.06)
    assert energy.formula_factor_exclusive_night == pytest.approx(1.068 * 1.06)
    for base in (
        energy.formula_base_peak,
        energy.formula_base_offpeak,
        energy.formula_base_exclusive_night,
    ):
        assert base == pytest.approx(0.0185 * 1.06)
    injection = snap.injection
    assert injection is not None
    # 0,8500 x EPEXDAMSPP - 1,500 c€/kWh, VAT-exempt.
    assert injection.current == pytest.approx(0.0704)
    assert injection.factor == pytest.approx(0.85)
    assert injection.base == pytest.approx(-0.015)
    assert injection.spp_indexed
    assert not injection.month_indexed
    taxes = snap.taxes
    assert taxes.federal_excise == pytest.approx(0.04876)
    assert taxes.federal_excise_bands is None
    assert taxes.energy_contribution == 0.0
    # Green power 1,17 and WKK 0,42 c€/kWh.
    assert taxes.flanders_renewables == pytest.approx(0.0159)
    assert taxes.energy_fund_eur_per_month == 0.0
    assert taxes.vat_rate == 0.0
    assert taxes.card_vat_rate == pytest.approx(0.06)
    assert taxes.assumed_vat_rate is None
    assert snap.supplier_prosumer_eur_per_kva_year == pytest.approx(48.0)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    imewo = snap.dsos["fluvius_imewo"]
    assert imewo.distribution_single == pytest.approx(0.0554)
    assert imewo.distribution_exclusive_night == pytest.approx(0.0501)
    assert imewo.capacity_eur_per_kw_year == pytest.approx(57.45)
    assert imewo.data_management_per_year == pytest.approx(18.92)
    assert imewo.prosumer_eur_per_kva_year == pytest.approx(60.12)
    assert imewo.transport == 0.0
    # Printed as "Fluvius Midden-Vl." and "Fluvius Kempen".
    intergem = snap.dsos["fluvius_intergem"]
    assert intergem.distribution_single == pytest.approx(0.0528)
    assert intergem.capacity_eur_per_kw_year == pytest.approx(53.13)
    assert snap.dsos["fluvius_iveka"].distribution_single == pytest.approx(0.0634)
    assert snap.publication_label == "oktober 2026"
    assert snap.valid_until == date(2026, 10, 31)


def test_comfortflex_prints_the_flex_figures() -> None:
    flex = elegant.parse_snapshot(_FLEX, _card("elegant_flex_2026-10.pdf"))
    comfort = elegant.parse_snapshot(_COMFORT, _card("elegant_comfortflex_2026-10.pdf"))
    assert comfort.energy == flex.energy
    assert comfort.injection == flex.injection
    assert comfort.dsos == flex.dsos
    assert comfort.taxes == flex.taxes
    assert comfort.contract == _COMFORT


def test_october_zeker_vast_card() -> None:
    snap = elegant.parse_snapshot(_VAST, _card("elegant_zeker_vast_2026-10.pdf"))
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert energy.single == pytest.approx(0.1860)
    assert energy.peak == pytest.approx(0.1898)
    assert energy.offpeak == pytest.approx(0.1823)
    assert energy.exclusive_night == pytest.approx(0.1823)
    assert energy.yearly_fixed_fee == pytest.approx(120.0)
    injection = snap.injection
    assert injection is not None
    assert injection.current == pytest.approx(0.0704)
    assert injection.factor == pytest.approx(0.85)
    assert injection.base == pytest.approx(-0.015)
    assert injection.spp_indexed
    assert not injection.fixed_for_term
    assert snap.valid_until == date(2026, 10, 31)


def test_the_formulas_reproduce_the_rates_the_card_prints() -> None:
    """At September's 15,641 and 10,053 c€/kWh, the values the card names,
    every register comes back to its printed rate to the cent it is printed
    to, which checks the scaling and the VAT together."""
    text = _card("elegant_flex_2026-10.pdf")
    assert "Deze bedroeg 15,641 c€/kWh voor afname en 10,053 c€/kWh" in text
    snap = elegant.parse_snapshot(_FLEX, text)
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    for factor, base, printed in (
        (energy.formula_factor, energy.formula_base, energy.current),
        (energy.formula_factor_peak, energy.formula_base_peak, energy.peak),
        (energy.formula_factor_offpeak, energy.formula_base_offpeak, energy.offpeak),
        (
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
            energy.exclusive_night,
        ),
    ):
        assert factor is not None and base is not None
        assert factor * 0.15641 + base == pytest.approx(printed, abs=5e-5)
    injection = snap.injection
    assert injection is not None
    assert injection.factor is not None and injection.base is not None
    # 7,045 printed as 7,04.
    assert injection.factor * 0.10053 + injection.base == pytest.approx(
        injection.current, abs=6e-5
    )


def test_a_card_from_before_the_august_levies() -> None:
    """December 2025, as the archive serves it: the product carries its month
    ("Flex 12.25"), the excise is a table by volume and the energy
    contribution is still billed."""
    text = _card("elegant_flex_2025-12.pdf")
    assert "Flex 12.25" in text
    snap = elegant.parse_snapshot(_FLEX, text)
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.1254)
    assert energy.formula_factor == pytest.approx(1.1419 * 1.06)
    assert energy.formula_base == pytest.approx(0.01987 * 1.06)
    assert energy.formula_factor_peak == pytest.approx(1.1632 * 1.06)
    injection = snap.injection
    assert injection is not None
    assert injection.current == pytest.approx(0.0471)
    assert injection.base == pytest.approx(-0.02)
    taxes = snap.taxes
    assert taxes.federal_excise == pytest.approx(0.05033)
    bands = taxes.federal_excise_bands
    assert bands is not None
    assert [upper for upper, _rate in bands] == [3000.0, 20000.0, 50000.0]
    assert [rate for _upper, rate in bands] == pytest.approx(
        [0.05033, 0.05033, 0.04819]
    )
    assert taxes.energy_contribution == pytest.approx(0.0020417)
    imewo = snap.dsos["fluvius_imewo"]
    assert imewo.distribution_single == pytest.approx(0.0624)
    assert imewo.data_management_per_year == pytest.approx(18.56)
    assert snap.publication_label == "december 2025"
    assert snap.valid_until == date(2025, 12, 31)


def test_the_cards_of_the_launch_day() -> None:
    """The cards of 8 November 2025, when the current products started, as
    the archive serves them: the product carries the day its offer started
    ("Flex 08/11/2025") and the rates are printed at October's indices,
    7,507 and 6,621 c€/kWh."""
    text = _card("elegant_flex_2025-11.pdf")
    assert "Flex 08/11/2025" in text
    snap = elegant.parse_snapshot(_FLEX, text)
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.1119)
    assert energy.peak == pytest.approx(0.1136)
    assert energy.offpeak == pytest.approx(0.1102)
    assert energy.exclusive_night == pytest.approx(0.1102)
    assert energy.formula_factor == pytest.approx(1.1419 * 1.06)
    assert energy.formula_base == pytest.approx(0.01987 * 1.06)
    assert energy.formula_factor is not None and energy.formula_base is not None
    assert energy.formula_factor * 0.07507 + energy.formula_base == pytest.approx(
        energy.current, abs=5e-5
    )
    injection = snap.injection
    assert injection is not None
    assert injection.current == pytest.approx(0.0363)
    assert injection.factor == pytest.approx(0.85)
    assert injection.base == pytest.approx(-0.02)
    assert snap.publication_label == "november 2025"
    assert snap.valid_until == date(2025, 11, 30)
    text = _card("elegant_zeker_vast_2025-11.pdf")
    assert "Zeker & Vast 08/11/2025" in text
    snap = elegant.parse_snapshot(_VAST, text)
    fixed = snap.energy
    assert isinstance(fixed, FixedRates)
    assert fixed.single == pytest.approx(0.1630)
    assert fixed.peak == pytest.approx(0.1874)
    assert fixed.offpeak == pytest.approx(0.1385)
    assert fixed.exclusive_night == pytest.approx(0.1385)
    assert fixed.yearly_fixed_fee == pytest.approx(120.0)
    injection = snap.injection
    assert injection is not None
    assert injection.current == pytest.approx(0.0363)
    assert injection.base == pytest.approx(-0.02)
    assert snap.publication_label == "november 2025"


def test_a_card_for_another_product_is_refused() -> None:
    """Flex and ComfortFlex print the same figures, so only the heading tells
    the two cards apart, and the professional edition prints the same
    layout."""
    text = _card("elegant_flex_2026-10.pdf")
    with pytest.raises(ExtractorError, match="card is for Flex Particulier"):
        elegant.parse_snapshot(_COMFORT, text)
    assert "Particulier Prijzen" in text
    with pytest.raises(ExtractorError, match="card is for Flex Professioneel"):
        elegant.parse_snapshot(
            _FLEX, text.replace("Particulier Prijzen", "Professioneel Prijzen")
        )


@pytest.mark.parametrize(
    ("old", "new", "area"),
    [
        ("Fluvius Midden-Vl. ", "Fluvius Gent ", "fluvius_intergem"),
        ("Fluvius West 60,53", "Fluvius West 0,00 60,53", "fluvius_west"),
    ],
)
async def test_a_live_network_table_that_does_not_read_is_refused(
    monkeypatch: pytest.MonkeyPatch, old: str, new: str, area: str
) -> None:
    """A partial table would be adopted as the card and an entry on the
    missing area would fail every tick until the next good one. The reader
    itself leaves the area out, which a past month's card keeps."""
    text = _card("elegant_flex_2026-10.pdf")
    assert old in text
    short = text.replace(old, new)
    snap = elegant.parse_snapshot(_FLEX, short)
    assert set(snap.dsos) == set(FLUVIUS_KEYS) - {area}
    monkeypatch.setattr(elegant, "fetch_pdf_text_layout", AsyncMock(return_value=short))
    with pytest.raises(ExtractorError, match=rf"DSO rows not found for \['{area}'\]"):
        await elegant.fetch(make_text_session(""), _FLEX, REGION_FLANDERS)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Dal 0,8500 x EPEXDAMSPP", "Dal 0,8000 x EPEXDAMSPP"),
        ("Injectie(2) 7,04 7,04 7,04", "Injectie(2) 7,04 7,24 6,94"),
        ("Injectie(2) 7,04 7,04 7,04", "Injectie(2) 7,04 -7,04 7,04"),
    ],
)
def test_a_feed_in_credit_per_register_is_refused(old: str, new: str) -> None:
    text = _card("elegant_flex_2026-10.pdf")
    assert old in text
    with pytest.raises(ExtractorError, match="differs per register"):
        elegant.parse_snapshot(_FLEX, text.replace(old, new))


@pytest.mark.parametrize("minus", ["-", "\u2212"])
@pytest.mark.parametrize(
    ("contract", "card"),
    [
        (_FLEX, "elegant_flex_2026-10.pdf"),
        (_COMFORT, "elegant_comfortflex_2026-10.pdf"),
        (_VAST, "elegant_zeker_vast_2026-10.pdf"),
    ],
)
def test_a_feed_in_below_zero_is_read_with_its_sign(
    contract: str, card: str, minus: str
) -> None:
    """October 2026's cards restated at an index of 1,508 c€/kWh, where their
    formula gives -0,2182. None on file has gone under zero yet. The cards
    state no floor, so the credit is read as a charge."""
    text = _card(card)
    printed = "Injectie(2) 7,04 7,04 7,04 -"
    assert printed in text
    assert "10,053 c€/kWh" in text
    negative = " ".join([f"{minus}0,22"] * 3)
    snap = elegant.parse_snapshot(
        contract,
        text.replace(printed, f"Injectie(2) {negative} -").replace(
            "10,053 c€/kWh", "1,508 c€/kWh"
        ),
    )
    injection = snap.injection
    assert injection is not None
    assert injection.current == pytest.approx(-0.0022)
    assert injection.factor is not None and injection.base is not None
    assert injection.factor * 0.01508 + injection.base == pytest.approx(
        injection.current, abs=6e-5
    )
    assert not injection.floor_at_zero
    assert snap.energy == elegant.parse_snapshot(contract, text).energy


def test_a_missing_register_formula_is_refused() -> None:
    """Each register bills its own pair, so one gone is a re-price of that
    register rather than a card to adopt."""
    text = _card("elegant_flex_2026-10.pdf")
    assert "Piek (1,0920 x EPEXDAMREK" in text
    with pytest.raises(ExtractorError, match="peak consumption formula"):
        elegant.parse_snapshot(
            _FLEX, text.replace("Piek (1,0920 x EPEXDAMREK", "Piek (1,0920 x INDEX")
        )


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        # The consumption heading alone: the feed-in one beside it ends
        # nearer the first consumption factor and still says c€/kWh.
        (
            "Afname (c€/kWh) Injectie(2)",
            "Afname (€/MWh) Injectie(2)",
            "single consumption formula stated in €/MWh",
        ),
        (
            "Afname (c€/kWh) Injectie(2)",
            "Afname Injectie(2)",
            "single consumption formula stated in no unit",
        ),
        (
            "Injectie(2) (c€/kWh)",
            "Injectie(2) (€/kWh)",
            "feed-in formula stated in €/kWh",
        ),
        (
            "15,641 c€/kWh voor afname",
            "156,41 €/MWh voor afname",
            "EPEXDAMREK stated in €/MWh",
        ),
        (
            "10,053 c€/kWh voor injectie",
            "100,53 €/MWh voor injectie",
            "EPEXDAMSPP stated in €/MWh",
        ),
        # The yearly estimate's "en 7,946 c€/kWh voor injectie" further on
        # is out of reach and no stand-in for the index's own statement.
        (
            "10,053 c€/kWh voor injectie",
            "10,053 voor injectie",
            "EPEXDAMSPP stated in no unit",
        ),
    ],
    ids=[
        "consumption heading",
        "no consumption unit",
        "feed-in heading",
        "EPEXDAMREK",
        "EPEXDAMSPP",
        "no EPEXDAMSPP unit",
    ],
)
def test_a_variable_card_stating_another_unit_is_refused(
    old: str, new: str, error: str
) -> None:
    """Every card since November 2025 states its formulas and their indices
    in c€/kWh. Read on that scale, a consumption formula restated in EUR/MWh
    would bill a base ten times its value, and one on an index restated in
    EUR/MWh a factor a tenth of it, so any other unit, or none, is refused."""
    text = _card("elegant_flex_2026-10.pdf")
    assert text.count(old) == 1
    snap = elegant.parse_snapshot(_FLEX, text)
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.formula_factor == pytest.approx(1.08 * 1.06)
    assert snap.energy.formula_base == pytest.approx(0.0185 * 1.06)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.85)
    assert snap.injection.base == pytest.approx(-0.015)
    with pytest.raises(ExtractorError, match=error):
        elegant.parse_snapshot(_FLEX, text.replace(old, new))


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (
            "Injectie(2) (c€/kWh)",
            "Injectie(2) (€/MWh)",
            "feed-in formula stated in €/MWh",
        ),
        (
            "Deze bedroeg 10,053 c€/kWh.",
            "Deze bedroeg 100,53 €/MWh.",
            "EPEXDAMSPP stated in €/MWh",
        ),
    ],
    ids=["feed-in heading", "EPEXDAMSPP"],
)
def test_a_zeker_vast_card_stating_another_unit_is_refused(
    old: str, new: str, error: str
) -> None:
    """Zeker & Vast indexes its credit alone, under the same heading, and
    names the one index it is printed at."""
    text = _card("elegant_zeker_vast_2026-10.pdf")
    assert text.count(old) == 1
    injection = elegant.parse_snapshot(_VAST, text).injection
    assert injection is not None
    assert injection.factor == pytest.approx(0.85)
    assert injection.base == pytest.approx(-0.015)
    with pytest.raises(ExtractorError, match=error):
        elegant.parse_snapshot(_VAST, text.replace(old, new))


async def test_fetch_reads_the_product_card(monkeypatch: pytest.MonkeyPatch) -> None:
    render = AsyncMock(return_value=_card("elegant_zeker_vast_2026-10.pdf"))
    monkeypatch.setattr(elegant, "fetch_pdf_text_layout", render)
    snap = await elegant.fetch(make_text_session(""), _VAST, REGION_FLANDERS)
    url = f"{_CURRENT}/Zeker%20%26%20Vast%20Electricity_Residential.pdf"
    assert render.call_args.args[1] == url
    assert snap.source_url == url
    with pytest.raises(ExtractorError, match="not sold in region"):
        await elegant.fetch(make_text_session(""), _VAST, "wallonia")
    with pytest.raises(ExtractorError, match="unknown Elegant contract"):
        await elegant.fetch(make_text_session(""), "elegant_other", REGION_FLANDERS)


async def test_probe_asks_the_product_card(monkeypatch: pytest.MonkeyPatch) -> None:
    freshness = AsyncMock(return_value="Thu, 01 Oct 2026 04:22:19 GMT")
    monkeypatch.setattr(elegant, "head_freshness_key", freshness)
    session = make_text_session("")
    assert await elegant.probe(session, _FLEX, REGION_FLANDERS) == (
        "Thu, 01 Oct 2026 04:22:19 GMT"
    )
    assert (
        freshness.call_args.args[1] == f"{_CURRENT}/Flex%20Electricity_Residential.pdf"
    )
    assert await elegant.probe(session, _FLEX, "brussels") is None
    assert await elegant.probe(session, "elegant_other", REGION_FLANDERS) is None


async def test_discover_names_the_residential_electricity_cards() -> None:
    """The listing links gas and professional cards beside them, which are
    not products here. It names the products with spaces, in its JSON with
    "&" as "\\u0026", since 2 November 2026, and ran them together before:
    both give the archive's key, which also names a product not known."""
    html = (FIXTURES / "discover" / "elegant.html").read_text(encoding="utf-8")
    assert "Zeker \\u0026 Vast Electricity_Residential" in html
    assert await elegant.discover(make_text_session(html)) == {_FLEX, _COMFORT, _VAST}
    new = html + f'href=\\"{_CURRENT}/Groen Flex Electricity_Residential.pdf\\"'
    assert "GroenFlexElectricity" in await elegant.discover(make_text_session(new))
    before = f'<a href="{_CURRENT}/ZekerVastElectricity_Residential.pdf">x</a>'
    assert await elegant.discover(make_text_session(before)) == {_VAST}
    markup = f'<a href="{_CURRENT}/Zeker &amp; Vast Electricity_Residential.pdf">x</a>'
    assert await elegant.discover(make_text_session(markup)) == {_VAST}
    january = (FIXTURES / "discover" / "elegant_2027-01.html").read_text("utf-8")
    assert "Budget%20Flex%20Electricity_Residential" in january
    assert await elegant.discover(make_text_session(january)) == {
        _BUDGET_FLEX,
        _BUDGET_FIX,
    }


# ---- the tariff archive ------------------------------------------------------

_KEYS = {
    _FLEX: "FlexElectricity",
    _COMFORT: "ComfortFlexElectricity",
    _VAST: "ZekerVastElectricity",
}
_CHART = "https://www.elegant.be/api/tarief-archief/tariff-chart?tariffChartPath="


def _path(key: str, month: str, day: str = "01") -> str:
    return f"/api/v1/tariff-charts?productOfferKey={key}_{month}{day}&archive=true"


def _offers(month: str, *keys: str, day: str = "01") -> str:
    """An archive search answer offering ``keys`` from ``day`` of ``month``
    ("202609")."""
    offers = [
        {
            "productOfferKey": f"{key}_{month}{day}",
            "name": key,
            "tariffChartUrl": _path(key, month, day),
        }
        for key in keys
    ]
    return json.dumps([{"result": {"data": {"productOffers": offers}}}])


_SEARCH = "https://www.elegant.be/api/trpc/tariefArchief.search"
_INDEX_LIST = "https://www.elegant.be/api/trpc/energyExchanges.listIndexes"
_INDEX_RATES = "https://www.elegant.be/api/trpc/energyExchanges.getRates"
# The ids the index list gave EPEXDAMREK and EPEXDAMSPP on 2026-12-02.
_REK, _SPP = "7", "13"


def _published() -> dict[str, str | ExtractorError]:
    """The index list and the EPEXDAMREK and EPEXDAMSPP series as Elegant
    served them on 2026-12-02, November 2026 the last month, by request."""
    return {
        "list": (FIXTURES / "elegant_index_list_2026-12-02.json").read_text(),
        _REK: (FIXTURES / "elegant_index_rates_epexdamrek_2026-12-02.json").read_text(),
        _SPP: (FIXTURES / "elegant_index_rates_epexdamspp_2026-12-02.json").read_text(),
    }


def _archive(
    monkeypatch: pytest.MonkeyPatch,
    answers: Mapping[str, str | ExtractorError],
    cards: dict[str, str],
) -> list[str]:
    """Serve ``answers`` (search answer by date, the index list as "list"
    and a series by its id, or the error the request raises) and ``cards``
    (card text by chart URL) to the archive reader; returns what was asked
    for."""
    asked: list[str] = []

    async def search(_session: Any, url: str, *, params: dict[str, str]) -> str:
        query = json.loads(params["input"])["0"]
        if url == _INDEX_LIST:
            assert query == {"energyType": "Electricity"}
            key = "list"
        elif url == _INDEX_RATES:
            assert set(query) == {"exchangeId"}
            key = str(query["exchangeId"])
        else:
            assert url == _SEARCH
            assert query["energyType"] == "Electricity"
            assert query["customerType"] == "Residential"
            key = query["date"]
        asked.append(key)
        answer = answers[key]
        if isinstance(answer, ExtractorError):
            raise answer
        return answer

    async def render(_session: Any, url: str) -> str:
        return cards[url]

    monkeypatch.setattr(elegant, "fetch_text", search)
    monkeypatch.setattr(elegant, "fetch_pdf_text_layout", render)
    return asked


def _chart(contract_id: str, month: str, day: str = "01") -> str:
    return _CHART + quote(_path(_KEYS[contract_id], month, day), safe="")


async def test_a_closed_month_settles_on_the_published_indices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """September's card prints August's indices and names them, 12,932 and
    7,911 c€/kWh, which the series hold; every register and the credit are
    rebuilt on September's, 156,41 and 100,53 EUR/MWh."""
    asked = _archive(
        monkeypatch,
        {**_published(), "2026-09-01": _offers("202609", *_KEYS.values())},
        {_chart(_FLEX, "202609"): _card("elegant_flex_2026-09.pdf")},
    )
    snap = await elegant.fetch_for_month(
        make_text_session(""), _FLEX, REGION_FLANDERS, date(2026, 9, 14)
    )
    assert asked == ["2026-09-01", "list", _REK, _SPP]
    assert snap is not None
    assert not snap.provisional
    assert snap.source_url == _chart(_FLEX, "202609")
    assert snap.publication_label == "september 2026"
    index, spp = 0.1564058333, 0.1005259007
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised == pytest.approx(index)
    assert energy.current == pytest.approx(1.1448 * index + 0.01961)
    assert energy.peak == pytest.approx(1.092 * 1.06 * index + 0.01961)
    assert energy.offpeak == pytest.approx(1.068 * 1.06 * index + 0.01961)
    assert energy.exclusive_night == energy.offpeak
    injection = snap.injection
    assert injection is not None
    assert injection.index_realised == pytest.approx(spp)
    assert injection.current == pytest.approx(0.85 * spp - 0.015)


async def test_october_settles_though_the_next_copy_names_september(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The archive's copy of 1 November 2026 names September's indices, as
    October's does, while the live November card named October's, 17,419
    and 14,152 c€/kWh: October settles on the series all the same."""
    october = _card("elegant_flex_2026-10.pdf")
    november = october.replace("Versie oktober 2026", "Versie november 2026")
    assert november != october
    assert elegant.published_indices(november) == elegant.published_indices(october)
    keys = tuple(_KEYS.values())
    _archive(
        monkeypatch,
        {
            **_published(),
            "2026-10-01": _offers("202610", *keys),
            "2026-11-01": _offers("202611", *keys),
        },
        {_chart(_FLEX, "202610"): october, _chart(_FLEX, "202611"): november},
    )
    snap = await elegant.fetch_for_month(
        make_text_session(""), _FLEX, REGION_FLANDERS, date(2026, 10, 1)
    )
    assert snap is not None
    assert not snap.provisional
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised == pytest.approx(0.17419, abs=5e-6)
    assert energy.current == pytest.approx(1.1448 * 0.1741931376 + 0.01961)
    injection = snap.injection
    assert injection is not None
    assert injection.index_realised == pytest.approx(0.14152, abs=5e-6)
    assert injection.current == pytest.approx(0.85 * 0.1415208112 - 0.015)


async def test_zeker_vast_settles_its_credit_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its card names the feed-in index alone, and its energy is fixed."""
    asked = _archive(
        monkeypatch,
        {**_published(), "2026-09-01": _offers("202609", _KEYS[_VAST])},
        {_chart(_VAST, "202609"): _card("elegant_zeker_vast_2026-09.pdf")},
    )
    snap = await elegant.fetch_for_month(
        make_text_session(""), _VAST, REGION_FLANDERS, date(2026, 9, 1)
    )
    assert asked == ["2026-09-01", "list", _SPP]
    assert snap is not None
    assert not snap.provisional
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert energy.single == pytest.approx(0.1688)
    injection = snap.injection
    assert injection is not None
    assert injection.index_realised == pytest.approx(0.1005259007)
    assert injection.current == pytest.approx(0.85 * 0.1005259007 - 0.015)


async def test_the_running_month_stays_provisional(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A month still running keeps its printed rates and is asked again,
    without asking for a series that cannot hold it yet. Asked for a month
    that has not started, the archive offers nothing, as it answered for
    1 November on 2026-10-16, so November has no card."""
    freezer.move_to("2026-10-16 12:00:00+02:00")
    nothing = _offers("202611")
    asked = _archive(
        monkeypatch,
        {
            **_published(),
            "2026-10-01": _offers("202610", _KEYS[_FLEX]),
            "2026-11-01": nothing,
            "2026-11-30": nothing,
        },
        {_chart(_FLEX, "202610"): _card("elegant_flex_2026-10.pdf")},
    )
    session = make_text_session("")
    snap = await elegant.fetch_for_month(
        session, _FLEX, REGION_FLANDERS, date(2026, 10, 1)
    )
    assert snap is not None and snap.provisional
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.1987)
    assert energy.index_realised is None
    assert snap.injection is not None and snap.injection.index_realised is None
    assert (
        await elegant.fetch_for_month(
            session, _FLEX, REGION_FLANDERS, date(2026, 11, 1)
        )
        is None
    )
    assert asked == ["2026-10-01", "2026-11-01", "2026-11-30"]


def _series_without(series: str, month: str) -> str:
    """A series answer short of the row starting with ``month``."""
    answer = json.loads(series)
    rates = answer[0]["result"]["data"]["rates"]
    answer[0]["result"]["data"]["rates"] = [
        rate for rate in rates if not rate["startDate"].startswith(month)
    ]
    return json.dumps(answer)


def _series_scaled(series: str, scale: float) -> str:
    """A series answer with every value multiplied by ``scale``."""
    answer = json.loads(series)
    for rate in answer[0]["result"]["data"]["rates"]:
        rate["price"] *= scale
    return json.dumps(answer)


async def test_a_month_not_published_yet_stays_provisional(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Closed, but not in the series yet, as on the morning of its next
    month's first day: the month is asked again."""
    freezer.move_to("2026-10-01 08:00:00+02:00")
    published = _published()
    published[_REK] = _series_without(str(published[_REK]), "2026-09")
    _archive(
        monkeypatch,
        {**published, "2026-09-01": _offers("202609", _KEYS[_FLEX])},
        {_chart(_FLEX, "202609"): _card("elegant_flex_2026-09.pdf")},
    )
    snap = await elegant.fetch_for_month(
        make_text_session(""), _FLEX, REGION_FLANDERS, date(2026, 9, 1)
    )
    assert snap is not None and snap.provisional
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised is None
    assert energy.current == pytest.approx(0.1677)
    # The credit's series has the month, so the credit is settled.
    assert snap.injection is not None
    assert snap.injection.index_realised == pytest.approx(0.1005259007)


@pytest.mark.parametrize(
    ("change", "settles_credit"),
    [
        # The series in c€/kWh rather than EUR/MWh, read a tenth of its value.
        (lambda p, card: p.update({_REK: _series_scaled(p[_REK], 0.1)}), True),
        # The ids renumbered, EPEXDAMREK's answering EPEXDAMSPP's values.
        (lambda p, card: p.update({_REK: p[_SPP]}), True),
        # The card naming August's figures as July's.
        (
            lambda p, card: card.replace(
                "de waarde van augustus 2026", "de waarde van juli 2026"
            ),
            False,
        ),
    ],
    ids=["scale", "ids", "another month"],
)
async def test_a_series_not_holding_the_card_figure_settles_nothing(
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[dict[str, Any], str], str | None],
    settles_credit: bool,
) -> None:
    """A series is used only where it holds the figure the card names for
    the card's month, which tells a series on another scale or the other
    index from the one the card names. A card naming no figure, or one on
    a variable card, is refused before it gets here."""
    published: dict[str, Any] = _published()
    card = _card("elegant_flex_2026-09.pdf")
    card = change(published, card) or card
    _archive(
        monkeypatch,
        {**published, "2026-09-01": _offers("202609", _KEYS[_FLEX])},
        {_chart(_FLEX, "202609"): card},
    )
    snap = await elegant.fetch_for_month(
        make_text_session(""), _FLEX, REGION_FLANDERS, date(2026, 9, 1)
    )
    assert snap is not None and snap.provisional
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised is None
    assert energy.current == pytest.approx(0.1677)
    assert snap.injection is not None
    assert (snap.injection.index_realised is not None) == settles_credit


async def test_an_unreadable_archive_answer_is_no_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused rather than raised: the month falls back to the proxy, and a
    month whose index list does not read is asked again."""
    _archive(
        monkeypatch,
        {
            "2026-08-01": "<html>maintenance</html>",
            "2026-09-01": _offers("202609", _KEYS[_FLEX]),
            "list": "[]",
        },
        {_chart(_FLEX, "202609"): _card("elegant_flex_2026-09.pdf")},
    )
    session = make_text_session("")
    assert (
        await elegant.fetch_for_month(session, _FLEX, REGION_FLANDERS, date(2026, 8, 1))
        is None
    )
    snap = await elegant.fetch_for_month(
        session, _FLEX, REGION_FLANDERS, date(2026, 9, 1)
    )
    assert snap is not None and snap.provisional


async def test_a_past_month_keeps_a_short_network_table(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A past month's card is still what a contract signed then is billed on,
    so a table short of an area keeps the card and settles it; the month
    cache bills the missing area on the nearest card printing it. As the
    running month's card it is refused, so the live card stands in, as
    ``fetch`` refuses it."""
    september = _card("elegant_flex_2026-09.pdf")
    short = september.replace("Fluvius Midden-Vl.", "Fluvius Gent")
    assert short != september
    answers = {**_published(), "2026-09-01": _offers("202609", _KEYS[_FLEX])}
    session = make_text_session("")
    _archive(monkeypatch, answers, {_chart(_FLEX, "202609"): short})
    freezer.move_to("2026-10-16 12:00:00+02:00")
    snap = await elegant.fetch_for_month(
        session, _FLEX, REGION_FLANDERS, date(2026, 9, 1)
    )
    assert snap is not None and not snap.provisional
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.index_realised == pytest.approx(0.1564058333)
    assert "fluvius_intergem" not in snap.dsos
    freezer.move_to("2026-09-20 12:00:00+02:00")
    assert (
        await elegant.fetch_for_month(session, _FLEX, REGION_FLANDERS, date(2026, 9, 1))
        is None
    )


@pytest.mark.parametrize(
    ("failing", "url"),
    [
        ("2026-09-01", _SEARCH),
        ("list", _INDEX_LIST),
        (_REK, _INDEX_RATES),
        (_SPP, _INDEX_RATES),
    ],
)
@pytest.mark.parametrize(
    "error", ["network error fetching {}: timeout", "HTTP 503 fetching {}"]
)
async def test_a_transient_archive_failure_is_raised(
    monkeypatch: pytest.MonkeyPatch, error: str, failing: str, url: str
) -> None:
    """A timeout or a 5xx on the month's own search or on the series it
    settles on says nothing about the month, so it is raised for the month
    cache to retry instead of filing the month as absent or as an
    estimate."""
    answers: dict[str, str | ExtractorError] = {
        **_published(),
        "2026-09-01": _offers("202609", _KEYS[_FLEX]),
    }
    failure = answers[failing] = ExtractorError(error.format(url))
    _archive(
        monkeypatch,
        answers,
        {_chart(_FLEX, "202609"): _card("elegant_flex_2026-09.pdf")},
    )
    with pytest.raises(ExtractorError) as caught:
        await elegant.fetch_for_month(
            make_text_session(""), _FLEX, REGION_FLANDERS, date(2026, 9, 1)
        )
    assert caught.value is failure


@pytest.mark.parametrize(
    ("failing", "url"),
    [("2026-09-01", _SEARCH), ("list", _INDEX_LIST), (_SPP, _INDEX_RATES)],
)
async def test_a_missing_archive_answer_is_not_raised(
    monkeypatch: pytest.MonkeyPatch, failing: str, url: str
) -> None:
    """A 404 is no blip: the month's own search failing is no card, the
    series' leaves the month provisional."""
    answers: dict[str, str | ExtractorError] = {
        **_published(),
        "2026-09-01": _offers("202609", _KEYS[_FLEX]),
    }
    answers[failing] = ExtractorError(f"HTTP 404 fetching {url}")
    _archive(
        monkeypatch,
        answers,
        {_chart(_FLEX, "202609"): _card("elegant_flex_2026-09.pdf")},
    )
    snap = await elegant.fetch_for_month(
        make_text_session(""), _FLEX, REGION_FLANDERS, date(2026, 9, 1)
    )
    if failing == "2026-09-01":
        assert snap is None
    else:
        assert snap is not None and snap.provisional


def test_published_indices_read_both_forms() -> None:
    flex = elegant.published_indices(_card("elegant_flex_2026-10.pdf"))
    assert flex is not None
    month, consumption, feed_in = flex
    assert month == date(2026, 9, 1)
    assert consumption == pytest.approx(0.15641)
    assert feed_in == pytest.approx(0.10053)
    vast = elegant.published_indices(_card("elegant_zeker_vast_2026-10.pdf"))
    assert vast is not None
    assert vast[0] == date(2026, 9, 1)
    assert vast[1] is None
    assert vast[2] == pytest.approx(0.10053)


def test_the_series_keep_one_row_per_month() -> None:
    """Asked for one month, the same call answers a row per day, each with
    the month's value; only a row spanning a calendar month is a month's."""
    day = {"endDate": "2026-10-02T00:00:00+02:00", "price": 174.1931376}
    stray = {"startDate": "2026-10-01T00:00:00+02:00", **day}
    month = {
        "startDate": "2026-09-01T00:00:00+02:00",
        "endDate": "2026-10-01T00:00:00+02:00",
        "price": 156.4058333,
    }
    odd = [
        {**month, "price": "156,4"},
        {**month, "price": True},
        {**month, "endDate": None},
        "2026-09",
    ]
    # The month's row first, so a stray or odd row read would replace it.
    body = json.dumps([{"result": {"data": {"rates": [month, stray, *odd]}}}])
    assert elegant._monthly_values(body) == {
        date(2026, 9, 1): pytest.approx(0.1564058333)
    }


async def test_a_month_without_the_product_is_not_archived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before November 2025 the archive offers the products Elegant sold
    then, under other keys, from the first of the month to its last."""
    old = _offers("202111", "BEGreenFlexStroom", "BEComfortFlexStroom")
    asked = _archive(monkeypatch, {"2025-10-01": old, "2025-10-31": old}, {})
    session = make_text_session("")
    assert (
        await elegant.fetch_for_month(
            session, _FLEX, REGION_FLANDERS, date(2025, 10, 1)
        )
        is None
    )
    assert asked == ["2025-10-01", "2025-10-31"]
    assert (
        await elegant.fetch_for_month(session, _FLEX, "brussels", date(2025, 10, 1))
        is None
    )
    assert asked == ["2025-10-01", "2025-10-31"]


async def test_the_launch_month_reads_the_first_day_with_the_product(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The current products start on 8 November 2025, when the 1st still
    offers the old ones. A contract signed later that month is billed on
    the card of the 8th, settled on November's 86,19 and 78,89 EUR/MWh, the
    8,619 and 7,889 c€/kWh December's card names."""
    old = _offers("202111", "BEGreenFlexStroom", "BEComfortFlexStroom")
    new = _offers("202511", *_KEYS.values(), day="08")
    answers: dict[str, str | ExtractorError] = {
        f"2025-11-{day:02d}": old if day < 8 else new for day in range(1, 31)
    }
    asked = _archive(
        monkeypatch,
        {**answers, **_published()},
        {_chart(_FLEX, "202511", "08"): _card("elegant_flex_2025-11.pdf")},
    )
    snap = await elegant.fetch_for_month(
        make_text_session(""), _FLEX, REGION_FLANDERS, date(2025, 11, 20)
    )
    # The 1st, the last day, then halving the days between down to the 8th.
    assert asked == [
        "2025-11-01",
        "2025-11-30",
        "2025-11-15",
        "2025-11-08",
        "2025-11-04",
        "2025-11-06",
        "2025-11-07",
        "list",
        _REK,
        _SPP,
    ]
    assert snap is not None
    assert not snap.provisional
    assert snap.source_url == _chart(_FLEX, "202511", "08")
    assert snap.publication_label == "november 2025"
    index, spp = 0.0861891493, 0.0788927716
    assert index == pytest.approx(0.08619, abs=5e-6)
    assert spp == pytest.approx(0.07889, abs=5e-6)
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised == pytest.approx(index)
    assert energy.current == pytest.approx(1.1419 * 1.06 * index + 0.01987 * 1.06)
    injection = snap.injection
    assert injection is not None
    assert injection.index_realised == pytest.approx(spp)
    assert injection.current == pytest.approx(0.85 * spp - 0.02)


def _heading_of(text: str) -> None:
    """The heading reader on ``text``, whatever it makes of it."""
    with contextlib.suppress(ExtractorError):
        elegant._card_month(text, "Flex", "particulier")


# Card text a host could serve instead, on which a pattern was tried again
# from every place it could start: a run of blanks after the product name or
# after a row's unit, and labels of a row with no closing bracket. The levy
# rows' labels are a million characters, each of them costing less.
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(
            lambda: _heading_of(
                "Tariefkaart Elektriciteit\nFlex 00." + "\xa0" * 100_000
            ),
            id="heading",
        ),
        pytest.param(
            lambda: elegant._FEE_RE.search(
                "Vaste vergoeding (€/jaar) " + "\xa0" * 100_000
            ),
            id="fee blanks",
        ),
        pytest.param(
            lambda: elegant._FEE_RE.search("Vaste vergoeding (" * 11_000),
            id="fee labels",
        ),
        pytest.param(
            lambda: elegant._PV_FORFAIT_RE.search(
                "Forfait zonnepanelen (€/kVA/maand) " + "\xa0" * 100_000
            ),
            id="forfait blanks",
        ),
        pytest.param(
            lambda: elegant._PV_FORFAIT_RE.search("Forfait zonnepanelen (m" * 9_000),
            id="forfait labels",
        ),
        pytest.param(
            lambda: elegant._GSC_RE.search("Bijdrage groene stroom (c" * 40_000),
            id="green levy labels",
        ),
        pytest.param(
            lambda: elegant._WKK_RE.search(
                "Bijdrage warmtekrachtkoppeling (c" * 30_000
            ),
            id="cogeneration levy labels",
        ),
        pytest.param(
            lambda: elegant._ENERGY_UNIT_RE.search("Afname (" + "/" * 100_000),
            id="consumption heading slashes",
        ),
        pytest.param(
            lambda: elegant._INJECTION_UNIT_RE.search("Injectie(2) (" + "/" * 100_000),
            id="feed-in heading slashes",
        ),
        pytest.param(
            lambda: elegant._REK_UNIT_RE.search("Deze bedroeg " + "1" * 100_000),
            id="EPEXDAMREK figure",
        ),
        pytest.param(
            lambda: elegant._SPP_UNIT_RE.search("Deze bedroeg " + "1" * 100_000),
            id="EPEXDAMSPP figure",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[], object],
) -> None:
    started = time.perf_counter()
    read()
    assert time.perf_counter() - started < 2.0


def test_an_index_month_named_by_unicode_folding_alone_is_not_read() -> None:
    """A long s matches "augustus" under IGNORECASE but is no month."""
    from custom_components.be_electricity_prices.providers import elegant

    text = "namelijk de waarde van augu\u017ftu\u017f 2026. Deze bedroeg 8,1 c€/kWh"
    assert elegant.published_indices(text) is None
