"""Elegant's cards of January 2027 (``providers/_elegant_2027.py``): one file
with a consumption card and a feed-in card. Every figure is read off the
PDFs."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest

from custom_components.be_electricity_prices.const import FLUVIUS_KEYS, REGION_FLANDERS
from custom_components.be_electricity_prices.providers import _elegant_2027, elegant
from custom_components.be_electricity_prices.providers._rates import (
    FixedRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import ExtractorError
from tests import fixture_text, make_text_session

_FLEX = "elegant_budget_flex"
_FIX = "elegant_budget_fix"


def _card(name: str) -> str:
    return fixture_text(f"{name}_2027-01.pdf", layout=True)


def _archived() -> str:
    """Budget Flex as the archive served it on 1 January 2027, from before the
    live card was reissued."""
    return fixture_text("elegant_budget_flex_2027-01_archive.pdf", layout=True)


def test_budget_flex() -> None:
    snap = elegant.parse_snapshot(_FLEX, _card(_FLEX))
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert [
        energy.current,
        energy.peak,
        energy.offpeak,
        energy.exclusive_night,
    ] == pytest.approx([0.2396, 0.2420, 0.2373, 0.2373])
    assert energy.yearly_fixed_fee == pytest.approx(75.0)
    assert energy.month_indexed
    assert not energy.rlp_indexed
    # December's EPEXDAMREK, which the card names, gives each printed rate.
    index = 0.18341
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
        assert base == pytest.approx(0.028 * 1.06)
        assert factor * index + base == pytest.approx(printed, abs=5.1e-5)
    injection = snap.injection
    assert injection is not None
    assert injection.current == pytest.approx(0.0725)
    assert (injection.factor, injection.base) == pytest.approx((0.45, -0.01))
    assert injection.month_indexed and not injection.spp_indexed
    assert 0.45 * index - 0.01 == pytest.approx(injection.current, abs=5.1e-5)


def test_budget_fix() -> None:
    snap = elegant.parse_snapshot(_FIX, _card(_FIX))
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert [
        energy.single,
        energy.peak,
        energy.offpeak,
        energy.exclusive_night,
    ] == pytest.approx([0.2067, 0.2108, 0.2026, 0.2026])
    assert energy.yearly_fixed_fee == pytest.approx(120.0)
    injection = snap.injection
    assert injection is not None
    assert injection.current == pytest.approx(0.0725)
    assert (injection.factor, injection.base) == pytest.approx((0.45, -0.01))
    assert injection.month_indexed and not injection.spp_indexed


@pytest.mark.parametrize("contract", [_FLEX, _FIX])
def test_what_both_cards_share(contract: str) -> None:
    snap = elegant.parse_snapshot(contract, _card(contract))
    assert snap.publication_label == "januari 2027"
    assert snap.valid_until == date(2027, 1, 31)
    taxes = snap.taxes
    # The prices include green power and WKK, and no row prints them apart.
    assert taxes.renewables_in_energy
    assert taxes.flanders_renewables == 0.0
    assert taxes.federal_excise == pytest.approx(0.04155)
    assert taxes.federal_excise_bands is None
    # The card prints the fund's non-residential rate alone.
    assert taxes.energy_fund_eur_per_month == 0.0
    assert taxes.card_vat_rate == pytest.approx(0.06)
    # It states no fee for a contract left early.
    assert snap.minimum_fee is None
    assert snap.supplier_prosumer_eur_per_kva_year == pytest.approx(48.0)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    west = snap.dsos["fluvius_west"]
    assert west.distribution_single == pytest.approx(0.0722)
    assert west.distribution_exclusive_night == pytest.approx(0.0684)
    assert west.capacity_eur_per_kw_year == pytest.approx(66.20)
    assert west.data_management_per_year == pytest.approx(19.59)
    assert west.prosumer_eur_per_kva_year == pytest.approx(71.27)
    assert snap.dsos["fluvius_intergem"].distribution_single == pytest.approx(0.0601)


def test_the_archive_copy_credits_on_the_solar_index() -> None:
    """The copy of Budget Flex the archive serves for 1 January 2027 prices
    the feed-in on EPEXDAMSPP, at December's 20,190."""
    live = elegant.parse_snapshot(_FLEX, _card(_FLEX))
    snap = elegant.parse_snapshot(_FLEX, _archived())
    assert snap.energy == live.energy
    injection = snap.injection
    assert injection is not None
    assert injection.current == pytest.approx(0.0809)
    assert (injection.factor, injection.base) == pytest.approx((0.45, -0.01))
    assert injection.spp_indexed and not injection.month_indexed
    assert elegant.published_indices(_archived()) == (
        date(2026, 12, 1),
        pytest.approx(0.18341),
        pytest.approx(0.2019),
    )


def test_the_indices_each_card_names() -> None:
    december = date(2026, 12, 1)
    rek = pytest.approx(0.18341)
    assert elegant.published_indices(_card(_FLEX)) == (december, rek, rek)
    assert elegant.published_indices(_card(_FIX)) == (december, None, rek)
    first, rest = _card(_FLEX).split("van december 2026", 1)
    apart = f"{first}van november 2026{rest}"
    assert elegant.published_indices(apart) is None


@pytest.mark.parametrize(
    ("contract", "old", "new", "message"),
    [
        (_FLEX, "Afname Elektriciteit\nBudget Flex", "Afname Elektriciteit\nFlex", "card is for Flex"),
        (_FLEX, "\nBudget Flex Injectie\n", "\nBudget Fix Injectie\n", "card is for Budget Fix Inj"),
        (_FLEX, "2027 Vlaanderen", "2027 Brussel", "not Budget Flex Injectie Vlaand"),
        (_FLEX, "januari 2027 Vlaanderen", "februari 2027 Vlaanderen", "of another month"),
        (_FLEX, "c€/kWh, incl. groene stroom en WKK", "c€/kWh", "consumption rates not found"),
        (_FIX, "(c€/kWh, incl.", "(€/MWh, incl.", "consumption rates not found"),
        (_FIX, "20,67 21,08 20,26 20,26", "20,67 21,08 20,26", "consumption rates not found"),
        (_FLEX, "Dal (1,0680", "Nacht (1,0680", "offpeak consumption formula"),
        (_FLEX, "Afnameformules(3) c€/kWh", "Afnameformules(3) €/MWh", "formulas not stated"),
        (_FLEX, "Dal (0,4500", "Dal (0,4000", "differs per register"),
        (_FLEX, "7,25 7,25 7,25", "7,25 -7,25 7,25", "differs per register"),
        (_FIX, "Piek (0,4500 x EPEXDAMREK", "Piek (0,4500 x EPEXDAMRLP", "feed-in formula not"),
        (_FIX, "18,341 c€/kWh", "183,41 €/MWh", "feed-in index not stated"),
        (_FIX, "Maandprijs (c€/kWh) 7,25", "Maandprijs (€/MWh) 72,5", "feed-in rate not found"),
    ],
)  # fmt: skip
def test_a_card_that_reads_otherwise_is_refused(
    contract: str, old: str, new: str, message: str
) -> None:
    text = _card(contract)
    assert text.count(old) == 1
    with pytest.raises(ExtractorError, match=message):
        elegant.parse_snapshot(contract, text.replace(old, new))


def test_a_consumption_index_in_another_unit_is_refused() -> None:
    text = _card(_FLEX).replace("18,341 c€/kWh", "183,41 €/MWh", 1)
    with pytest.raises(ExtractorError, match="consumption index not stated"):
        elegant.parse_snapshot(_FLEX, text)


def test_a_feed_in_below_zero_is_read_with_its_sign() -> None:
    text = _card(_FIX).replace("7,25 7,25 7,25", "-0,42 -0,42 -0,42")
    injection = elegant.parse_snapshot(_FIX, text).injection
    assert injection is not None
    assert injection.current == pytest.approx(-0.0042)


def _rates(**months: float) -> str:
    """A series answer as the site gives it, in EUR/MWh by month."""
    ends = {"2026-12": ("2026-12-01T00:00:00+01:00", "2027-01-01T00:00:00+01:00")}
    ends["2027-01"] = ("2027-01-01T00:00:00+01:00", "2027-02-01T00:00:00+01:00")
    rates = [
        {"startDate": ends[month][0], "endDate": ends[month][1], "price": price}
        for month, price in ((k[1:].replace("_", "-"), v) for k, v in months.items())
    ]
    return json.dumps([{"result": {"data": {"rates": rates}}}])


# The series' December, as published on 1 January 2027, and a January.
_REK = _rates(m2026_12=183.408172, m2027_01=100.0)
_SPP = _rates(m2026_12=201.9015237, m2027_01=80.0)


@pytest.mark.parametrize(
    ("contract", "text", "credited", "asked_for"),
    [
        (_FLEX, lambda: _card(_FLEX), 0.1, [7, 7]),
        (_FIX, lambda: _card(_FIX), 0.1, [7]),
        (_FLEX, _archived, 0.08, [7, 13]),
    ],
)
async def test_a_closed_month_settles_each_leg_on_its_index(
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    contract: str,
    text: Callable[[], str],
    credited: float,
    asked_for: list[int],
) -> None:
    freezer.move_to("2027-02-02 12:00:00+01:00")
    key = elegant._CONTRACTS_BY_ID[contract].key
    asked: list[int] = []

    async def answer(_session: Any, url: str, *, params: dict[str, str]) -> str:
        query = json.loads(params["input"])["0"]
        if url.endswith("tariefArchief.search"):
            offer = {"productOfferKey": f"{key}_20270101", "tariffChartUrl": "/x"}
            return json.dumps([{"result": {"data": {"productOffers": [offer]}}}])
        if url.endswith("listIndexes"):
            names = [{"name": "EPEXDAMREK", "id": 7}, {"name": "EPEXDAMSPP", "id": 13}]
            return json.dumps([{"result": {"data": {"indexes": names}}}])
        asked.append(query["exchangeId"])
        return {7: _REK, 13: _SPP}[query["exchangeId"]]

    async def render(_session: Any, _url: str) -> str:
        return text()

    monkeypatch.setattr(elegant, "fetch_text", answer)
    monkeypatch.setattr(elegant, "fetch_pdf_text_layout", render)
    snap = await elegant.fetch_for_month(
        make_text_session(""), contract, REGION_FLANDERS, date(2027, 1, 1)
    )
    assert snap is not None and not snap.provisional
    assert asked == asked_for
    if isinstance(snap.energy, VariableRates):
        assert snap.energy.index_realised == pytest.approx(0.1)
        assert snap.energy.current == pytest.approx((1.08 * 0.1 + 0.028) * 1.06)
    injection = snap.injection
    assert injection is not None
    assert injection.index_realised == pytest.approx(credited)
    assert injection.current == pytest.approx(0.45 * credited - 0.01)


@pytest.mark.parametrize(
    "card",
    [
        "Energieprijs (c€/kWh, incl. groene stroom en WKK)" + " " * 100_000,
        "Energieprijs " * 10_000,
        "Injectie 24u Piek Dal Maandprijs (c€/kWh) " + "7" * 100_000,
        "Injectie " * 10_000,
        "24u (" + "4" * 100_000,
        "\n24u (0,4500 x " * 10_000,
        "namelijk de waarde van december 2026. Deze bedroeg " + "1" * 100_000,
        "namelijk de waarde van " * 5_000,
    ],
    ids=range(8),
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(card: str) -> None:
    start = time.perf_counter()
    for reader in (
        _elegant_2027.budget_rates,
        _elegant_2027.require_formula_unit,
        _elegant_2027.budget_feed_in,
    ):
        with pytest.raises(ExtractorError):
            reader(card)
    assert _elegant_2027.named_indices(card, card) is None
    assert time.perf_counter() - start < 1.0
