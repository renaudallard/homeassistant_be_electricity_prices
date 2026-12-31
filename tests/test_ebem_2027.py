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

"""EBEM's January 2027 cards: one per product, and the feed-in on its own."""

from __future__ import annotations

import asyncio
import time
from datetime import date
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.be_electricity_prices.const import FLUVIUS_KEYS
from custom_components.be_electricity_prices.providers import _ebem_sheets, ebem
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.ebem import (
    fetch,
    fetch_for_month,
    parse_snapshot,
    probe,
)
from tests import fixture_text, make_text_session

_CARDS = {
    "ebem_variable": ("groen_variabel", "injectie"),
    "ebem_basic_plus": ("groen_basic", "injectie"),
    "ebem_dynamic": ("groen_dynamic", "injectie_dynamic"),
}
_FETCH = "custom_components.be_electricity_prices.providers.ebem.fetch_pdf_text_layout"
# (1,10 + 0,42) c€/kWh and 6% VAT, "de kost van de GSC en WKK-verplichting".
_GREEN = 0.016112


def _texts(contract_id: str) -> tuple[str, str]:
    """The card and its feed-in card."""
    card, feed_in = _CARDS[contract_id]
    return (
        fixture_text(f"ebem_{card}_2027-01.pdf", layout=True),
        fixture_text(f"ebem_{feed_in}_2027-01.pdf", layout=True),
    )


def _parse(contract_id: str, card: str, feed_in: str | None) -> SupplierSnapshot:
    return parse_snapshot(contract_id, card, "test://", "2027-01", feed_in)


@pytest.mark.parametrize(
    ("contract_id", "base", "fee"),
    [("ebem_variable", 2.2, 85.0), ("ebem_basic_plus", 2.0, 70.0)],
)
def test_the_monthly_products_read_as_before_without_the_green_cost(
    contract_id: str, base: float, fee: float
) -> None:
    """1,100 x the index in c€/kWh is December's 0,110 x the index in EUR/MWh,
    and the base December's plus the 1,52 of green certificates and WKK."""
    snap = _parse(contract_id, *_texts(contract_id))
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.formula_factor == pytest.approx(1.1 * 1.06)
    assert energy.formula_base == pytest.approx(base * 1.06 / 100)
    assert energy.month_indexed and energy.rlp_indexed
    assert energy.rlp_blend == "flanders"
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert energy.yearly_fixed_fee_exclusive_night == pytest.approx(35.04, abs=2e-3)
    assert snap.taxes.renewables_signed is True
    assert snap.taxes.flanders_renewables == pytest.approx(_GREEN)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)


def test_the_price_and_the_green_cost_add_up_to_the_printed_one() -> None:
    """Every register of Groen Variabel, "25,3286" for a single meter, and the
    formula at last month's 18,3408 c€/kWh gives the same."""
    energy = _parse("ebem_variable", *_texts("ebem_variable")).energy
    assert isinstance(energy, VariableRates)
    index = 0.183408
    for price, factor, base, printed in (
        (energy.current, energy.formula_factor, energy.formula_base, 0.253286),
        (energy.peak, energy.formula_factor_peak, energy.formula_base_peak, 0.272727),
        (
            energy.offpeak,
            energy.formula_factor_offpeak,
            energy.formula_base_offpeak,
            0.2319,
        ),
        (
            energy.exclusive_night,
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
            0.2319,
        ),
    ):
        assert price is not None and factor is not None and base is not None
        assert price + _GREEN == pytest.approx(printed, abs=1e-6)
        assert factor * index + base == pytest.approx(price, abs=1e-6)


def test_the_dynamic_product() -> None:
    snap = _parse("ebem_dynamic", *_texts("ebem_dynamic"))
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    assert energy.quarter_hourly
    assert energy.factor == pytest.approx(1.08 * 1.06)
    assert energy.base == pytest.approx(1.625 * 1.06 / 100)
    # The card prints 18,9512 at the regulator's 13,642103 c€/kWh.
    assert energy.factor * 0.13642103 + energy.base + _GREEN == pytest.approx(
        0.189512, abs=1e-6
    )
    # "0,00" for a night circuit, and 84,80 for sharing energy.
    assert energy.yearly_fixed_fee == pytest.approx(70.0)
    assert snap.taxes.renewables_signed is True
    injection = snap.injection
    assert injection is not None
    assert injection.current is None
    assert not injection.spp_indexed
    assert (injection.factor, injection.base) == pytest.approx((0.925, -0.011))


@pytest.mark.parametrize("contract_id", ["ebem_variable", "ebem_basic_plus"])
def test_the_monthly_feed_in(contract_id: str) -> None:
    """The figure standing in without a day-ahead price is the year's estimate
    on the regulator's feed-in index: last month's 15,7152 is worked out on the
    plain mean the consumption cards print too."""
    injection = _parse(contract_id, *_texts(contract_id)).injection
    assert injection is not None
    assert (injection.factor, injection.base) == pytest.approx((0.925, -0.0125))
    assert injection.spp_indexed
    assert injection.current == pytest.approx(0.10342)
    assert injection.index_realised is None


@pytest.mark.parametrize("contract_id", list(_CARDS))
def test_the_regulated_costs(contract_id: str) -> None:
    """The energy contribution is gone and the excise is still the one printed
    in December, which the law overrides where it was read."""
    snap = _parse(contract_id, *_texts(contract_id))
    assert snap.taxes.federal_excise == pytest.approx(0.044732)
    assert snap.taxes.energy_contribution == 0.0
    assert set(snap.dsos) == FLUVIUS_KEYS
    west = snap.dsos["fluvius_west"]
    assert west.capacity_eur_per_kw_year == pytest.approx(66.20)
    assert west.distribution_single == pytest.approx(0.0722)
    assert west.distribution_exclusive_night == pytest.approx(0.0684)
    assert west.data_management_per_year == pytest.approx(19.59)
    # Only a digital meter takes the dynamic product.
    assert west.prosumer_eur_per_kva_year == (
        None if contract_id == "ebem_dynamic" else pytest.approx(71.27)
    )


@pytest.mark.parametrize(
    ("side", "old", "new", "says"),
    [
        pytest.param(0, "particulieren", "kleine zakelijke", "titled", id="business"),
        pytest.param(0, "Groen Variabel 27", "Groen Vast 27", "titled", id="product"),
        pytest.param(1, "Injectie 27", "Injectie Dyn@mic 27", "titled", id="feed-in"),
        pytest.param(0, "+ 3,720 23,8949", "+ 37,20 23,8949", "gives", id="base"),
        pytest.param(0, "1,100 * Index", "11,00 * Index", "gives", id="factor"),
        pytest.param(1, "0,925 * Index", "9,250 * Index", "gives", id="feed-in unit"),
        pytest.param(0, "18,3408 c€/kWh", "183,408 €/MWh", "not printed", id="unit"),
        pytest.param(0, "23,8949 25,3286", "25,3286", "do not read", id="columns"),
        pytest.param(0, "GSC en", "certificaten en", "not printed", id="green cost"),
        pytest.param(1, "Wanneer niet in", "Wanneer in", "who owes", id="feed-in fee"),
        pytest.param(1, "januari 2027", "februari 2027", "no feed-in", id="month"),
    ],
)
def test_a_card_reading_another_way_is_refused(
    side: int, old: str, new: str, says: str
) -> None:
    texts = list(_texts("ebem_variable"))
    assert old in texts[side], "the fixture stopped printing it"
    texts[side] = texts[side].replace(old, new)
    with pytest.raises(ExtractorError, match=says):
        _parse("ebem_variable", *texts)


@pytest.mark.parametrize("contract_id", list(_CARDS))
def test_a_card_without_its_feed_in_card_is_refused(contract_id: str) -> None:
    """December's card stands until both are up."""
    with pytest.raises(ExtractorError, match="no feed-in card"):
        _parse(contract_id, _texts(contract_id)[0], None)


def _link(kind: str, media: str = "new", month: str = "2027-01") -> str:
    name = f"ebem_tariefkaart-{kind}-27_01-hh-{month}.pdf"
    return f'<a href="/media/{media}/{name}">x</a>'


_JANUARY = (
    "".join(
        _link(kind) + _link(kind).replace("-hh-", "-kz-").replace("/new/", "/business/")
        for kind in (
            "groen-variabel",
            "groen-basic",
            "groen-dynamic",
            "injectie",
            "injectie-dynamic",
            "aardgas-variabel",
            "gas",
        )
    )
    + '<a href="/media/old/ebem_tariefkaart-elek-12-2026.pdf">x</a>'
    + '<a href="/media/old/ebem_tariefkaart-dynamic-12-2026.pdf">x</a>'
    + '<a href="/media/old/ebem_tariefkaart-elek-11-2026.pdf">x</a>'
)


async def _served(_session: object, url: str, *_a: object, **_k: object) -> str:
    """The January fixtures by their file names, and May's card relabelled for
    the months before."""
    name = url.rsplit("/", 1)[-1]
    if "2027" in name:
        assert "/new/" in url and "-hh-" in name, url
        stem = name.removeprefix("ebem_tariefkaart-").split("-27_01")[0]
        return fixture_text(f"ebem_{stem.replace('-', '_')}_2027-01.pdf", layout=True)
    text = fixture_text("ebem_variable_2026-05.pdf", layout=True)
    month = "december" if "-12-" in name else "november"
    return text.replace("mei 2026", f"{month} 2026")


@pytest.mark.parametrize("contract_id", list(_CARDS))
def test_the_january_card_is_the_newest(contract_id: str) -> None:
    session: Any = make_text_session(_JANUARY)
    read = _parse(contract_id, *_texts(contract_id))
    with patch(_FETCH, _served):
        live = asyncio.run(fetch(session, contract_id, "flanders"))
        january = asyncio.run(
            fetch_for_month(session, contract_id, "flanders", date(2027, 1, 1))
        )
    assert january is not None
    for card in (live, january):
        assert (card.energy, card.injection, card.taxes) == (
            read.energy,
            read.injection,
            read.taxes,
        )
    kind = _CARDS[contract_id][0].replace("_", "-")
    assert live.source_url == (
        f"https://www.ebem.be/media/new/ebem_tariefkaart-{kind}-27_01-hh-2027-01.pdf"
    )
    assert live.publication_label == "2027-01"
    assert not live.provisional


def test_a_new_upload_of_either_card_is_noticed() -> None:
    """``probe`` names both cards, whose folder changes with every upload."""
    session: Any = make_text_session(_JANUARY)
    key = asyncio.run(probe(session, "ebem_variable", "flanders"))
    assert key is not None and key.count("https://") == 2
    for kind in ("groen-variabel", "injectie"):
        again: Any = make_text_session(
            _JANUARY.replace(_link(kind), _link(kind, media="newer"))
        )
        assert asyncio.run(probe(again, "ebem_variable", "flanders")) != key


def test_the_later_edition_of_a_month_is_read() -> None:
    """The edition in the name is above the listing's order."""
    later = _link("groen-variabel", "newer").replace("27_01", "27_02")
    contract = ebem._CONTRACTS_BY_ID["ebem_variable"]
    for html in (later + _JANUARY, _JANUARY + later):
        card = ebem._linked_cards(html, contract)[-1]
        assert "/newer/" in card.url
        assert card.feed_in is not None and "/new/" in card.feed_in


def test_december_is_not_settled_on_january_s_plain_mean() -> None:
    """The index January's cards print is one plain mean for the consumption
    and the feed-in, where December's gave one weighted by each profile. So
    December stays on its formula, and asks for no card again; November still
    settles on December's card."""
    session: Any = make_text_session(_JANUARY)
    with patch(_FETCH, _served):
        months = [
            asyncio.run(
                fetch_for_month(session, "ebem_variable", "flanders", date(2026, m, 1))
            )
            for m in (11, 12)
        ]
    november, december = months
    assert november is not None and december is not None
    assert isinstance(november.energy, VariableRates)
    assert november.energy.index_realised == pytest.approx(0.0858)
    assert isinstance(december.energy, VariableRates)
    assert december.energy.index_realised is None
    assert december.injection is not None
    assert december.injection.index_realised is None
    assert not december.provisional


# A page or a card a host could serve instead, about 100,000 characters each.
@pytest.mark.parametrize(
    "text",
    [
        "Tariefkaart EBEM " * 6_000,
        "Tariefkaart EBEM Groen Variabel 27_01 particulieren\n"
        "Enkelvoudige teller 1,1 * Index + 3,7 " + "1" * 100_000,
        "Tariefkaart EBEM Groen Variabel 27_01 particulieren\n"
        "Enkelvoudige teller " + " " * 100_000,
        "VASTE VERGOEDING (€/jaar) VASTE VERGOEDING Ex. NACHT (€/jaar)\n"
        + "excl. BTW incl. 6% BTW " * 4_500,
    ],
    ids=["titles", "digits", "blanks", "fees"],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(text: str) -> None:
    started = time.perf_counter()
    _ebem_sheets.is_sheet(text)
    for read in (
        lambda: _ebem_sheets._row(text, "x", "Enkelvoudige teller"),
        lambda: _ebem_sheets._fees(text),
        lambda: _ebem_sheets.sheet_federal_taxes(text),
        lambda: _ebem_sheets.sheet_energy(text, "ebem_variable"),
    ):
        with pytest.raises((ExtractorError, ValueError)):
            read()
    assert time.perf_counter() - started < 2.0


def test_a_crafted_listing_is_read_in_time_linear_in_its_length() -> None:
    contract = ebem._CONTRACTS_BY_ID["ebem_variable"]
    started = time.perf_counter()
    for piece in ("/media/a/ebem_tariefkaart-", "ebem_tariefkaart-a-", 'href="/media/'):
        html = 'href="/media/' + piece * (100_000 // len(piece))
        assert ebem._linked_cards(html, contract) == []
    assert time.perf_counter() - started < 2.0
