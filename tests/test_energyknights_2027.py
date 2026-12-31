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

"""Energy Knights' January 2027 cards, whose feed-in is on a card of its own."""

from __future__ import annotations

import time
from datetime import date
from typing import Any

import pytest

from custom_components.be_electricity_prices.const import FLUVIUS_KEYS
from custom_components.be_electricity_prices.providers import (
    _energyknights_sheets,
    energyknights,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    SpotMonthlyRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.energyknights import (
    parse_snapshot,
)
from tests import fixture_text

_AGILIOR = "energyknights_agilior"
_AGILIOR_GREEN = "energyknights_agilior_green"
_AGILIS = "energyknights_agilis"
_ESSENTIA = "energyknights_essentia"
_VAT = 1.06
# "Bijdrage groene stroom + 1,1554" and "Bijdrage WKK + 0,3604" in c€/kWh.
_GREEN = 0.015158
_SITE = "https://www.energyknights.be/website"


def _texts(contract_id: str) -> tuple[str, str]:
    """The offtake card and the feed-in one, which a green twin shares."""
    return (
        fixture_text(f"{contract_id}_2027-01.pdf", layout=True),
        fixture_text(
            f"{contract_id.removesuffix('_green')}_injection_2027-01.pdf", layout=True
        ),
    )


def _read(contract_id: str) -> SupplierSnapshot:
    text, beside = _texts(contract_id)
    return parse_snapshot(contract_id, text, "test://", None, beside)


@pytest.mark.parametrize(
    ("contract_id", "quarter_hourly", "premium"),
    [(_AGILIOR, True, 0.0), (_AGILIOR_GREEN, True, 0.318), (_AGILIS, False, 0.0)],
)
def test_the_dynamic_products(
    contract_id: str, quarter_hourly: bool, premium: float
) -> None:
    """The formula is December's, "x 1,03 + 7" in EUR/MWh excluding VAT, once
    the two contributions are out of it."""
    snap = _read(contract_id)
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    assert energy.factor == pytest.approx(1.03 * _VAT)
    assert energy.base == pytest.approx(7 / 1000 * _VAT + premium / 100)
    assert energy.quarter_hourly is quarter_hourly
    assert energy.yearly_fixed_fee == pytest.approx(25.0)
    # The card prints 17,15 at the regulator's 14,461 including VAT, and 17,47
    # with the green twin's 0,3180.
    assert energy.factor * 0.14461 / _VAT + energy.base + _GREEN == pytest.approx(
        0.1715 + premium / 100, abs=6e-5
    )
    injection = snap.injection
    assert injection is not None
    assert injection.current is None
    assert not (injection.month_indexed or injection.spp_indexed)
    assert (injection.factor, injection.base) == pytest.approx((1.0, -0.012))


def test_essentia_goes_to_the_plain_monthly_mean() -> None:
    """Both legs name "Belpex", "het rekenkundig gemiddelde van de Belgische
    day-ahead marktprijzen", where December's named BelpexRLP and BelpexSPP."""
    snap = _read(_ESSENTIA)
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert not energy.rlp_indexed
    pairs = (
        (energy.factor, energy.base, 1.03, 0.742),
        (energy.factor_peak, energy.base_peak, 1.07, 0.848),
        (energy.factor_offpeak, energy.base_offpeak, 0.9, 0.848),
        (energy.factor_exclusive_night, energy.base_exclusive_night, 0.9, 0.848),
    )
    for factor, base, printed, own in pairs:
        assert factor == pytest.approx(printed * _VAT)
        assert base == pytest.approx(own / 100)
    assert energy.yearly_fixed_fee == pytest.approx(10.0)
    injection = snap.injection
    assert injection is not None
    assert injection.month_indexed and not injection.spp_indexed
    assert (injection.factor, injection.base) == pytest.approx((0.7, -0.01))
    assert injection.current == pytest.approx(0.0855)


@pytest.mark.parametrize("contract_id", [_AGILIOR, _AGILIOR_GREEN, _AGILIS, _ESSENTIA])
def test_the_regulated_costs(contract_id: str) -> None:
    snap = _read(contract_id)
    assert snap.taxes.renewables_signed is True
    assert snap.taxes.flanders_renewables == pytest.approx(_GREEN)
    assert snap.taxes.federal_excise == pytest.approx(0.041552)
    assert snap.taxes.energy_contribution == 0.0
    assert set(snap.dsos) == FLUVIUS_KEYS
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)


_ROW = "+ 2,2578 17,15"


@pytest.mark.parametrize(
    ("side", "old", "new", "says"),
    [
        pytest.param(0, _ROW, "+ 22,578 17,15", "gives", id="base"),
        pytest.param(0, "× 1,03 + 2,2578", "× 10,3 + 2,2578", "gives", id="factor"),
        pytest.param(0, "Belpex_15 × 1,03 + 2", "Belpex × 1,03 + 2", "index", id="idx"),
        pytest.param(0, "incl. 6% btw (2027", "excl. btw (2027", "worked", id="ref"),
        pytest.param(0, "incl. 6% btw (2027", "incl. 21% btw (2027", "21%", id="vat"),
        pytest.param(0, "WKK + 0,3604", "WKK + 0,4604", "add up", id="part"),
        pytest.param(0, "Vaste energiecomponent", "Marge", "not read", id="name"),
        pytest.param(0, "Agilior Online van", "Agilis Online van", "for", id="card"),
        pytest.param(1, "× 1 − 1,2000", "× 1 − 12,000", "gives", id="credit"),
        pytest.param(1, "Belpex_15 × 1 −", "Belpex_h × 1 −", "index", id="credit idx"),
        pytest.param(1, "voor Agilior Online of", "voor Agilis of", "sold", id="sold"),
        pytest.param(1, "€ 0,00/jaar", "€ 5,00/jaar", "no fee", id="credit fee"),
        pytest.param(1, "31/01/2027", "15/01/2027", "until 2027-01-15", id="days"),
        pytest.param(1, "2027-01\n", "2027-02\n", "for 2027-02", id="month"),
        pytest.param(1, "teruglevering 2027", "2027", "for no month", id="title"),
    ],
)
def test_a_card_reading_another_way_is_refused(
    side: int, old: str, new: str, says: str
) -> None:
    texts = list(_texts(_AGILIOR))
    assert old in texts[side], "the fixture stopped printing it"
    texts[side] = texts[side].replace(old, new, 1)
    with pytest.raises(ExtractorError, match=says):
        parse_snapshot(_AGILIOR, texts[0], "test://", None, texts[1])


def test_the_columns_of_essentia_are_held_to_their_own_rows() -> None:
    """The night rows read the third and fourth figures of the breakdown, and
    no row of the four may be missing."""
    text, beside = _texts(_ESSENTIA)
    for old, new, says in (
        ("+ 0,7420 + 0,8480 + 0,8480 + 0,8480", "+ 0,7420 + 0,8480 + 0,8480", "read"),
        (
            "+ 0,7420 + 0,8480 + 0,8480 + 0,8480",
            "+ 0,7420 + 0,8480 + 0,8480 + 0,9480",
            "exclusief nacht row adds",
        ),
        (
            "+ 1,1554 + 1,1554 + 1,1554 + 1,1554",
            "+ 1,1554 + 1,1554 + 1,1554 + 1,2554",
            "exclusief nacht row adds",
        ),
        ("Verbruik dag", "Verbruik overdag", "dag row was not found"),
    ):
        assert old in text
        with pytest.raises(ExtractorError, match=says):
            parse_snapshot(_ESSENTIA, text.replace(old, new), "u", None, beside)


def test_the_green_twin_needs_its_premium() -> None:
    text, beside = _texts(_AGILIOR_GREEN)
    row = "Groene stroom (100% Belgisch) + 0,3180"
    assert row in text
    with pytest.raises(ExtractorError, match="100% Belgisch"):
        parse_snapshot(_AGILIOR_GREEN, text.replace(row, ""), "u", None, beside)


def _serve(
    monkeypatch: pytest.MonkeyPatch, offtake: str, injection: str | None
) -> list[str]:
    """Serve both texts at their addresses, and return the addresses asked."""
    asked: list[str] = []

    async def read(_session: Any, url: str) -> str:
        asked.append(url.removeprefix(_SITE))
        text = injection if "/injection/" in url else offtake
        if text is None:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return text

    monkeypatch.setattr(energyknights, "fetch_pdf_text_layout", read)
    return asked


@pytest.mark.parametrize("month", [None, date(2027, 1, 1)], ids=["current", "past"])
async def test_both_cards_are_read(
    monkeypatch: pytest.MonkeyPatch, month: date | None
) -> None:
    asked = _serve(monkeypatch, *_texts(_ESSENTIA))
    session: Any = None
    if month is None:
        path = "/getCurrentTariffchart/par/essentiaonline/{}/nl"
        snap = await energyknights.fetch(session, _ESSENTIA, "flanders")
    else:
        path = "/getHistoricalTariffchart/par/2027-01/essentiaonline/{}/nl"
        found = await energyknights.fetch_for_month(
            session, _ESSENTIA, "flanders", month
        )
        assert found is not None
        snap = found
    assert asked == [path.format("offtake"), path.format("injection")]
    expected = _read(_ESSENTIA)
    assert (snap.energy, snap.injection, snap.taxes) == (
        expected.energy,
        expected.injection,
        expected.taxes,
    )


async def test_the_cards_before_are_read_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = fixture_text("energyknights_essentia_aug.pdf", layout=True)
    asked = _serve(monkeypatch, text, None)
    session: Any = None
    snap = await energyknights.fetch(session, _ESSENTIA, "flanders")
    assert asked == ["/getCurrentTariffchart/par/essentiaonline/offtake/nl"]
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.rlp_indexed
    assert snap.injection is not None and snap.injection.spp_indexed
    assert snap.taxes.renewables_signed is False


async def test_a_feed_in_card_not_up_yet_refuses_the_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """December's pair of addresses gave one card, so a feed-in address still
    answering with December's is refused as well as one answering nothing."""
    text, _beside = _texts(_ESSENTIA)
    december = fixture_text("energyknights_essentia_aug.pdf", layout=True)
    session: Any = None
    for beside, says in ((None, "HTTP 404"), (december, "for no month")):
        _serve(monkeypatch, text, beside)
        with pytest.raises(ExtractorError, match=says):
            await energyknights.fetch(session, _ESSENTIA, "flanders")


# A card a host could serve instead, about 100,000 characters each.
@pytest.mark.parametrize(
    "piece",
    [
        "Opbouw van de energieprijs ",
        "Vaste energiecomponent + 0,1 ",
        "Vaste energiecomponent" + " + 0,1" * 50 + "\n",
        "Dynamisch kwartier Belpex_15 × 1,03 ",
        "Belpex_15 × 1,03 + 2 ",
        "in combinatie met een afnamecontract voor ",
        "14,461 c€/kWh incl. ",
        " ",
        "1",
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(piece: str) -> None:
    text = "Tariefkaart 2027-01\n" + piece * (100_000 // len(piece))
    started = time.perf_counter()
    _energyknights_sheets.is_sheet(text)
    for monthly in (False, True):
        with pytest.raises(ExtractorError):
            _energyknights_sheets._rows(
                text,
                "x",
                "Belpex_15",
                monthly=monthly,
                premium=False,
                vat=_VAT,
                green_cost=_GREEN,
            )
        with pytest.raises(ExtractorError):
            _energyknights_sheets._injection(
                text, "x", "x", "Belpex_15", monthly=monthly
            )
    for pattern in (
        _energyknights_sheets._OFFTAKE_REFERENCE_RE,
        _energyknights_sheets._FEED_IN_REFERENCE_RE,
        _energyknights_sheets._FEED_IN_RE,
        _energyknights_sheets._SOLD_WITH_RE,
    ):
        pattern.search(text)
    assert time.perf_counter() - started < 2.0
