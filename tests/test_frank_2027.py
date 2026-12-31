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

"""Frank Energie's January 2027 cards, whose formulas include the green costs."""

from __future__ import annotations

import contextlib
import re
import time
from datetime import date
from typing import Any

import pytest

from custom_components.be_electricity_prices.const import (
    FLUVIUS_KEYS,
)
from custom_components.be_electricity_prices.providers import (
    _frank_green,
    frank,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    SpotMonthlyRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.frank import parse_snapshot
from tests import fixture_text

# A Frank card laid out with no text cached took up to 55 s on a loaded
# Raspberry Pi 4, too close to the suite's 60 s.
pytestmark = pytest.mark.timeout(180)

# (contract, factor and base the energy formula prints, the feed-in base, the
# prices the card expects of its two formulas), in c/kWh.
_JANUARY = (
    ("frank_dynamic", 0.1068, 2.950, -1.150, 19.1199, 6.8158),
    ("frank_dynamic_jn", 0.1050, 2.650, -2.000, 18.5323, 5.9658),
    ("frank_variable_jn", 0.1050, 2.650, -2.000, 18.5323, 5.9658),
)
# "GSC (EURct/kWh, excl. btw) 1,100" and "WKK (EURct/kWh, excl. btw) 0,350".
_GREEN = (1.100 + 0.350) * 1.06 / 100.0


def _text(contract: str) -> str:
    return fixture_text(f"{contract}_2027-01.pdf", layout=True)


def _snap(contract: str) -> SupplierSnapshot:
    return parse_snapshot(_text(contract), "test://", contract, "januari 2027")


@pytest.mark.parametrize(
    ("contract", "factor", "base", "feed_in", "expected", "expected_feed_in"), _JANUARY
)
def test_a_january_card_bills_its_formula_and_no_green_cost_beside(
    contract: str,
    factor: float,
    base: float,
    feed_in: float,
    expected: float,
    expected_feed_in: float,
) -> None:
    """ "Deze kosten zijn al meegerekend in de formule voor de stroomprijs":
    the rate and the green cost add up to the formula as printed. Its expected
    price and the feed-in's sit on 141,27 and 79,66 EUR/MWh on every card."""
    snap = _snap(contract)
    energy, inj, taxes = snap.energy, snap.injection, snap.taxes
    assert isinstance(energy, DynamicRates | SpotMonthlyRates)
    assert taxes.flanders_renewables == pytest.approx(_GREEN)
    assert taxes.renewables_signed and not taxes.renewables_in_energy
    assert energy.factor == pytest.approx(factor * 1.06 * 10.0)
    assert energy.base + taxes.flanders_renewables == pytest.approx(base * 1.06 / 100)
    index = (expected / 100.0 - base * 1.06 / 100.0) / energy.factor
    assert index * 1000.0 == pytest.approx(141.27, abs=0.01)

    assert inj is not None and inj.factor is not None and inj.base is not None
    assert (inj.factor, inj.base) == pytest.approx((1.0, feed_in / 100.0))
    assert (expected_feed_in / 100.0 - inj.base) * 1000.0 == pytest.approx(
        79.66, abs=0.01
    )
    monthly = isinstance(energy, SpotMonthlyRates)
    assert inj.spp_indexed is monthly
    assert inj.current == (pytest.approx(expected_feed_in / 100.0) if monthly else None)
    if isinstance(energy, SpotMonthlyRates):
        assert energy.rlp_indexed and energy.rlp_blend == "columns"

    assert taxes.federal_excise == pytest.approx(0.041552)
    assert taxes.energy_contribution == taxes.energy_fund_eur_per_month == 0.0
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    west = snap.dsos["fluvius_west"]
    assert (
        west.data_management_per_year,
        west.capacity_eur_per_kw_year,
        west.distribution_single,
        west.distribution_exclusive_night,
        west.network_ceiling_eur_per_kwh,
    ) == pytest.approx((19.59, 66.20, 0.0722, 0.0684, 0.3599))
    assert snap.valid_until == date(2027, 1, 31)
    assert snap.minimum_fee is None
    assert taxes.card_vat_rate == 0.06


def test_january_s_formula_is_december_s_with_the_green_costs_in_it() -> None:
    """The standard tier went from 1,500 beside 1,166 and 0,371 VAT included
    to 2,950 with them inside, so both bill the same energy."""
    before = parse_snapshot(
        fixture_text("frank_dynamic_aug.pdf", layout=True), "test://", "frank_dynamic"
    )
    after = _snap("frank_dynamic")
    assert isinstance(before.energy, DynamicRates)
    assert isinstance(after.energy, DynamicRates)
    assert after.energy.base == pytest.approx(before.energy.base)
    assert after.taxes.flanders_renewables == pytest.approx(
        before.taxes.flanders_renewables
    )
    assert not before.taxes.renewables_signed


def test_a_green_cost_the_card_does_not_place_is_refused() -> None:
    """The mark after 2,950 points at the footnote saying where the costs are.
    Reworded, they would be billed beside a formula that holds them."""
    text = _text("frank_dynamic")
    moved = text.replace("al meegerekend", "opgenomen")
    assert moved != text
    with pytest.raises(ExtractorError, match="footnote not read"):
        parse_snapshot(moved, "test://", "frank_dynamic")


@pytest.mark.parametrize("profile", ["RLP_BE", "SPP_BE"])
def test_an_index_named_without_its_profile_is_refused(profile: str) -> None:
    """ "M EPEX Spot Belgium" names the month's index and not its weighting,
    which the card explains further on."""
    text = _text("frank_variable_jn")
    unnamed = text.replace(profile, "profiel")
    assert unnamed != text
    with pytest.raises(ExtractorError, match=f"names no {profile} profile"):
        parse_snapshot(unnamed, "test://", "frank_variable_jn")


# The uploads of January 2027's cards, the names and stamps verbatim, over the
# standard cards of December 2026 and of January 2024.
_UPLOADS = [
    ("2026-12-30T13:46:26Z", "Dynamisch HV Januari 2027"),
    ("2026-12-30T13:45:52Z", "Dynamisch Januari"),
    ("2026-12-30T13:45:29Z", "Dynamisch JN Januari 2027"),
    ("2026-11-30T12:40:35Z", "Dynamisch December 2026"),
    ("2024-01-02T15:39:00Z", "Dynamisch Januari"),
]


@pytest.fixture
def queries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    async def query(_session: object, groq: str) -> list[dict[str, str]]:
        asked.append(groq)
        return [
            {
                "_createdAt": stamp,
                "originalFilename": f"Frank Energie Tariefkaart Elektriciteit {name}.pdf",
                "url": f"https://cdn.sanity.io/files/{stamp[:10]}.pdf",
            }
            for stamp, name in _UPLOADS
        ]

    monkeypatch.setattr(frank, "_sanity_query", query)
    return asked


@pytest.mark.parametrize(
    ("now", "upload", "month"),
    [
        ("2026-12-31 18:00:00+01:00", "2026-11-30", "december 2026"),
        ("2027-01-01 00:30:00+01:00", "2026-12-30", "januari 2027"),
    ],
)
async def test_a_card_named_without_its_year_waits_for_its_month(
    queries: list[str], freezer: Any, now: str, upload: str, month: str
) -> None:
    """January 2027's standard card is "Dynamisch Januari.pdf", which no
    lookup took for a card at all: the tier would have stayed on December's."""
    freezer.move_to(now)
    url, label = await frank._resolve_pdf_url(None, "frank_dynamic")  # type: ignore[arg-type]
    assert (url, label) == (f"https://cdn.sanity.io/files/{upload}.pdf", month)


async def test_a_card_named_without_its_year_is_found_for_its_month_alone(
    queries: list[str],
) -> None:
    url, label = await frank._resolve_pdf_url(
        None,  # type: ignore[arg-type]
        "frank_dynamic",
        target_month=date(2027, 1, 1),
    )
    assert (url, label) == (
        "https://cdn.sanity.io/files/2026-12-30.pdf",
        "januari 2027",
    )
    # The cards of 2024 bear no year either and stay out of the answer.
    assert '_createdAt > "2026-12-01"' in queries[-1]
    with pytest.raises(ExtractorError, match="no Frank Energie tariff card"):
        await frank._resolve_pdf_url(
            None,  # type: ignore[arg-type]
            "frank_dynamic",
            target_month=date(2028, 1, 1),
        )


async def test_an_older_month_is_asked_for_by_the_same_query(
    queries: list[str],
) -> None:
    """The card archive replays a row on the answers it names by their query,
    so a month before the cards without a year keeps the one it was read by."""
    with contextlib.suppress(ExtractorError):
        await frank._resolve_pdf_url(
            None,  # type: ignore[arg-type]
            "frank_dynamic",
            target_month=date(2026, 12, 1),
        )
    assert queries == [
        frank._card_select(frank._PRODUCT["frank_dynamic"])
        + ' && originalFilename match "*December*" && originalFilename match "*2026*"'
        + "]{originalFilename,url,_createdAt}"
    ]


def test_the_analog_meter_s_card_prices_no_feed_in() -> None:
    """ "Heb je zonnepanelen en geen digitale meter? Dan word je door ons
    automatisch overgezet op de tariefkaart Frank Energie Variabel Analoog
    Injectie": the standard tier's formula at 36,67 EUR a month."""
    snap = _snap("frank_variable_analoog_injectie")
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.yearly_fixed_fee == pytest.approx(36.67 * 12)
    assert energy.factor == pytest.approx(0.1068 * 1.06 * 10.0)
    assert energy.base + snap.taxes.flanders_renewables == pytest.approx(
        2.950 * 1.06 / 100
    )
    assert energy.rlp_indexed and energy.rlp_blend == "columns"
    assert snap.injection is None
    assert snap.taxes == _snap("frank_variable_jn").taxes
    assert snap.dsos == _snap("frank_variable_jn").dsos
    assert snap.valid_until == date(2027, 1, 31)


def test_only_the_analog_meter_s_card_may_leave_the_feed_in_out() -> None:
    """A card of another tier without the row has changed its layout, and the
    analog one naming a price it is not read at would credit nothing."""
    text = _text("frank_variable_analoog_injectie")
    with pytest.raises(ExtractorError, match="injection formula row not found"):
        parse_snapshot(text, "test://", "frank_variable")
    with pytest.raises(ExtractorError, match="injection formula row not found"):
        parse_snapshot(
            f"{text}\nTerugleveringsvergoeding: 5,00 EURct/kWh",
            "test://",
            "frank_variable_analoog_injectie",
        )


@pytest.mark.parametrize("named", ["Analoog", "Analoog Injectie"])
async def test_the_analog_card_is_told_from_the_standard_one(
    monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """ "Variabel Analoog Januari 2027" went up a minute after "Variabel
    Januari 2027". Its title and the terms page say "Analoog Injectie", which
    a later file may too."""

    async def query(_session: object, _groq: str) -> list[dict[str, str]]:
        return [
            {
                "_createdAt": f"2026-12-30T13:4{minute}:00Z",
                "originalFilename": f"Frank Energie Tariefkaart Elektriciteit {name}.pdf",
                "url": f"https://cdn.sanity.io/files/{minute}.pdf",
            }
            for minute, name in (
                (3, f"Variabel {named} Januari 2027"),
                (2, "Variabel Januari 2027"),
            )
        ]

    monkeypatch.setattr(frank, "_sanity_query", query)
    for contract, minute in (
        ("frank_variable", 2),
        ("frank_variable_analoog_injectie", 3),
    ):
        for month in (None, date(2027, 1, 1)):
            assert await frank._resolve_pdf_url(
                None,  # type: ignore[arg-type]
                contract,
                target_month=month,
            ) == (f"https://cdn.sanity.io/files/{minute}.pdf", "januari 2027")


def test_the_business_analog_card_is_not_the_household_s() -> None:
    for name in ("Analoog Pro Januari 2027", "Analoog Injectie Pro Januari 2027"):
        assert not frank._matches_suffix(f"Variabel {name}.pdf", "Analoog", "Variabel")


_PATTERNS = {
    "green rows": (_frank_green._GSC_RE, "GSC (EURct/kWh"),
    "green sentence": (_frank_green._GREEN_INCLUDED_RE, "kosten zijn al meegerekend "),
    "price formula": (_frank_green._PRICE_FORMULA_RE, "Formule Stroomprijs: (1"),
    "hour formula": (frank._FORMULA_RE, "(1 x EPEX Spot Belgium"),
    "hour feed-in": (frank._INJECTION_RE, "terugleveringsvergoeding: (1 x EPEX"),
}


@pytest.mark.timeout(60)
@pytest.mark.parametrize("name", _PATTERNS)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(name: str) -> None:
    pattern, start = _PATTERNS[name]
    assert isinstance(pattern, re.Pattern)
    started = time.perf_counter()
    for run in (" ", "1", "*", " *", start):
        pattern.search(start + run * (100_000 // len(run)))
    assert time.perf_counter() - started < 2.0
