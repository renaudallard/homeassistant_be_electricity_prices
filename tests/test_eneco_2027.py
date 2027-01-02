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

"""Eneco's January 2027 cards: one per region, its feed-in price on its own."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.be_electricity_prices.const import (
    FLUVIUS_KEYS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    WALLONIA_DSO_KEYS,
)
from custom_components.be_electricity_prices.providers import _eneco_index, eneco
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settle import settling_as
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from tests import FIXTURES, fixture_text

# The mean of Belpex over December 2026 and its RLP-weighted one. The first is
# the 183,41 EBEM's January card names too; the document did not list the month
# yet on 1 January, so the second is made up.
_PLAIN_DEC, _RLP_DEC = 183.41, 188.02


def _text(name: str) -> str:
    return fixture_text(f"eneco_{name}_2027-01.pdf")


def _card(contract: str, name: str, region: str) -> SupplierSnapshot:
    return eneco.parse_snapshot(
        _text(name), contract, "https://x/card.pdf", region, _text(f"{name}_inj")
    )


def test_the_walloon_variable_card() -> None:
    """(0,102 X BELPEX-AVG-M + 6,172) X 1,06, whose 32,08 c/kWh include the
    2,66 of the green cost it prints among the levies."""
    snap = _card("power_flex", "flex_w", REGION_WALLONIA)
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.3208 - 0.0266)
    assert energy.formula_factor == pytest.approx(1.0812)
    assert energy.formula_base == pytest.approx(0.06172 * 1.06 - 0.0266)
    assert energy.yearly_fixed_fee == 65.0
    assert energy.month_indexed and not energy.rlp_indexed
    assert energy.day_night_under_impact
    taxes = snap.taxes
    assert taxes.wallonia_renewables == pytest.approx(0.0266)
    assert taxes.renewables_signed and not taxes.renewables_in_energy
    assert taxes.federal_excise == pytest.approx(0.041552)
    assert taxes.region_connection_fee == pytest.approx(0.00075)
    assert set(snap.dsos) == set(WALLONIA_DSO_KEYS)
    aieg = snap.dsos["aieg"]
    assert (aieg.distribution_single, aieg.transport) == pytest.approx((0.111, 0.033))
    assert (aieg.distribution_medium, aieg.distribution_pic, aieg.distribution_eco) == (
        pytest.approx((0.1001, 0.1543, 0.046))
    )
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(82.43)
    assert snap.publication_label == "januari 2027"
    assert snap.valid_until == date(2027, 1, 31)
    # "Deze vaste vergoeding is pro rata het aantal leveringsdagen".
    assert snap.minimum_fee is None


def test_the_flemish_variable_card() -> None:
    """It prints no green cost, so its prices keep it and say so."""
    snap = _card("power_flex", "flex_v", REGION_FLANDERS)
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.3093)
    assert energy.formula_base == pytest.approx(0.05087 * 1.06)
    assert not energy.rlp_indexed
    taxes = snap.taxes
    assert taxes.renewables_in_energy and not taxes.renewables_signed
    assert taxes.flanders_renewables == taxes.region_connection_fee == 0.0
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    # The digital meter's rows, not the analog ones under them.
    west = snap.dsos["fluvius_west"]
    assert west.distribution_single == pytest.approx(0.0722)
    assert west.capacity_eur_per_kw_year == pytest.approx(66.20)


def test_the_regions_differ_by_their_green_cost() -> None:
    """What shows that the prices include it: without the 2,66 of Wallonia and
    the 1,51 December's card printed for Flanders the two are one price."""
    december = eneco.parse_snapshot(
        (FIXTURES / "eneco_flex_2026-12.pypdf74.txt").read_text(encoding="utf-8"),
        "power_flex",
        "https://x/card.pdf",
        REGION_FLANDERS,
    )
    assert december.taxes.flanders_renewables == pytest.approx(0.0151)
    flemish = _card("power_flex", "flex_v", REGION_FLANDERS).energy
    walloon = _card("power_flex", "flex_w", REGION_WALLONIA).energy
    assert isinstance(flemish, VariableRates) and isinstance(walloon, VariableRates)
    assert flemish.formula_base is not None and walloon.formula_base is not None
    assert flemish.formula_base - 0.0151 == pytest.approx(
        walloon.formula_base, abs=1.1e-5
    )
    assert flemish.current - 0.0151 == pytest.approx(walloon.current, abs=1e-9)


def test_the_walloon_fixed_card() -> None:
    """Its two columns are headed with the CWaPE bands they bill as well."""
    snap = _card("power_fix_one", "fix_one_w", REGION_WALLONIA)
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert (
        energy.single,
        energy.peak,
        energy.offpeak,
        energy.exclusive_night,
    ) == pytest.approx(tuple(p / 100 - 0.0266 for p in (24.40, 27.25, 21.94, 21.94)))
    assert energy.yearly_fixed_fee == 65.0


def test_the_flemish_dynamic_card() -> None:
    snap = _card("power_dynamic", "dyn_v", REGION_FLANDERS)
    energy, credit = snap.energy, snap.injection
    assert isinstance(energy, DynamicRates) and credit is not None
    assert (energy.factor, energy.base) == pytest.approx((1.0812, 0.02462 * 1.06))
    assert energy.yearly_fixed_fee == 100.0
    assert (credit.factor, credit.base) == pytest.approx((1.0, -0.0138))
    assert not credit.month_indexed


@pytest.mark.parametrize(
    ("contract", "name", "region"),
    [
        ("power_flex", "flex_w", REGION_WALLONIA),
        ("power_flex", "flex_v", REGION_FLANDERS),
        ("power_fix_one", "fix_one_w", REGION_WALLONIA),
    ],
)
def test_the_feed_in_card(contract: str, name: str, region: str) -> None:
    """0,074 X BELPEX-AVG-M -3, 14,48 at the index the card names."""
    credit = _card(contract, name, region).injection
    assert credit is not None
    assert (credit.factor, credit.base) == pytest.approx((0.74, -0.03))
    assert credit.current == pytest.approx(0.1448)
    assert credit.month_indexed and not credit.spp_indexed


def test_a_card_without_its_own_feed_in_card_is_refused() -> None:
    def parse(name: str, feed_in: str | None, region: str = REGION_WALLONIA) -> None:
        eneco.parse_snapshot(
            _text(name), "power_flex", "https://x/card.pdf", region, feed_in
        )

    with pytest.raises(ExtractorError, match="feed-in card is not linked"):
        parse("flex_w", None)
    for other in ("flex_v_inj", "flex_w"):
        with pytest.raises(ExtractorError, match="is not the feed-in card of wallonia"):
            parse("flex_w", _text(other))
    with pytest.raises(ExtractorError, match="Eneco Zon & Wind Fix One"):
        parse("flex_w", _text("fix_one_w_inj"))
    with pytest.raises(ExtractorError, match="212702"):
        parse("flex_w", _text("flex_w_inj").replace("212701I", "212702I"))
    with pytest.raises(ExtractorError, match="is not the consumption card"):
        parse("flex_v", _text("flex_v_inj"))
    # One credit is kept for every register.
    with pytest.raises(ExtractorError, match="differs by register"):
        parse(
            "flex_w",
            _text("flex_w_inj").replace(
                "0,074 X BELPEX-AVG-M -3", "0,08 X BELPEX -3", 1
            ),
        )


def test_a_walloon_card_without_its_green_cost_is_refused() -> None:
    """Read as left in the price, a contract signed before would owe it twice."""
    text = _text("flex_w")
    start = text.index("2,66")
    with pytest.raises(ExtractorError, match="prints no green cost"):
        eneco.parse_snapshot(
            text[:start] + text[start + 4 :],
            "power_flex",
            "https://x/card.pdf",
            REGION_WALLONIA,
            _text("flex_w_inj"),
        )


_CDN = "https://cdn.eneco.be/downloads/nl/general/tk"


def _listing() -> str:
    return (FIXTURES / "discover" / "eneco_2027-01.html").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("region", "digit"), [(REGION_FLANDERS, "1"), (REGION_WALLONIA, "2")]
)
def test_the_listing_gives_each_region_its_cards(region: str, digit: str) -> None:
    for contract, slug in eneco._CONTRACT_SLUGS.items():
        url = eneco._resolve_url(_listing(), contract, region)
        feed_in = eneco._resolve_url(_listing(), contract, region, feed_in=True)
        if contract in eneco._WITHDRAWN:
            assert url is feed_in is None
            continue
        issue = f"{_CDN}/BC_032_{digit}12701"
        assert url == f"{issue}_NL_ENECO_POWER_{slug}.pdf"
        assert feed_in == f"{issue}i_NL_ENECO_POWER_{slug}.pdf"


class _Site:
    """Eneco's listing and CDN, asked for nothing it was not given."""

    def __init__(self, files: dict[str, str | ExtractorError]) -> None:
        self.files = files
        self.asked: list[str] = []

    async def head(self, _session: Any, url: str) -> None:
        if url not in self.files:
            raise ExtractorError(f"HTTP 404 fetching {url}")

    async def get(self, _session: Any, url: str, **_kw: Any) -> str:
        self.asked.append(url)
        await self.head(_session, url)
        found = self.files[url]
        if isinstance(found, ExtractorError):
            raise found
        return found

    def run(self, call: Any, today: date = date(2027, 2, 3)) -> Any:
        with (
            patch.object(eneco, "head_or_raise", self.head),
            patch.object(eneco, "fetch_pdf_text", self.get),
            patch.object(eneco, "fetch_text", self.get),
            patch.object(_eneco_index, "fetch_pdf_text", self.get),
            patch.object(_eneco_index.dt_util, "now") as now,
        ):
            now.return_value.date.return_value = today
            return asyncio.run(call)


def _flex(issue: str) -> dict[str, str | ExtractorError]:
    return {
        f"{_CDN}/BC_032_{issue}_NL_ENECO_POWER_FLEX.pdf": _text("flex_w"),
        f"{_CDN}/BC_032_{issue}i_NL_ENECO_POWER_FLEX.pdf": _text("flex_w_inj"),
    }


def test_fetch_and_probe_take_both_cards() -> None:
    cards = _flex("212701")
    site = _Site({eneco._LISTING_URL: _listing(), **cards})
    snap = site.run(eneco.fetch(None, "power_flex", REGION_WALLONIA))  # type: ignore[arg-type]
    assert snap.injection.factor == pytest.approx(0.74)
    assert site.asked == [eneco._LISTING_URL, *cards]
    probe = site.run(eneco.probe(None, "power_flex", REGION_WALLONIA))  # type: ignore[arg-type]
    assert probe == " ".join(cards)


_DOCUMENT = _eneco_index._DOCUMENTS[0]


def _document(*rows: str) -> str:
    listed = fixture_text("eneco_indexatieparameters_elek_2026-11.pdf")
    return "\n".join((listed.rstrip(), *rows))


def _month(
    site: _Site, month: date, today: date = date(2027, 2, 3)
) -> SupplierSnapshot | None:
    found: SupplierSnapshot | None = site.run(
        eneco.fetch_for_month(None, "power_flex", REGION_WALLONIA, month),  # type: ignore[arg-type]
        today,
    )
    return found


def _december() -> dict[str, str | ExtractorError]:
    text = (FIXTURES / "eneco_flex_2026-12.pypdf74.txt").read_text(encoding="utf-8")
    return {f"{_CDN}/BC_032_012612_NL_ENECO_POWER_FLEX.pdf": text, **_flex("212701")}


def test_december_settles_on_the_document() -> None:
    """Its price is on Belpex-RLP-M, which January's card names no more, and
    that card's 236,21 for December is the mean of the month's first 18 days."""
    rows = (
        "Oktober 2026 200,00 181,21 174,19",
        "November 2026 200,00 238,10 232,86",
        "December 2026 200,00 188,02 183,41",
    )
    site = _Site({**_december(), _DOCUMENT: _document(*rows)})
    snap = _month(site, date(2026, 12, 1))
    assert snap is not None and not snap.provisional
    energy, credit = snap.energy, snap.injection
    assert isinstance(energy, VariableRates) and credit is not None
    assert energy.index_realised == pytest.approx(_RLP_DEC / 1000)
    assert energy.current == pytest.approx((0.102 * _RLP_DEC + 3.055) * 1.06 / 100)
    assert credit.index_realised == pytest.approx(_PLAIN_DEC / 1000)
    assert credit.current == pytest.approx((0.076 * _PLAIN_DEC - 3) / 100)


def test_a_month_not_listed_yet_waits() -> None:
    printed = 0.2898
    missing = ExtractorError(f"HTTP 404 fetching {_DOCUMENT}")
    renamed = _document().replace("Belpex-RLP-M", "Belpex-X")
    for document in (_document(), missing, renamed):
        snap = _month(_Site({**_december(), _DOCUMENT: document}), date(2026, 12, 1))
        assert snap is not None and snap.provisional
        assert isinstance(snap.energy, VariableRates)
        assert snap.energy.current == pytest.approx(printed)
        assert snap.energy.index_realised is None
    # A timeout says nothing about the month.
    slow = ExtractorError(f"network error fetching {_DOCUMENT}: timeout")
    with pytest.raises(ExtractorError):
        _month(_Site({**_december(), _DOCUMENT: slow}), date(2026, 12, 1))


def test_january_settles_on_the_plain_mean() -> None:
    """The quarter's Belpex-RLP is not listed before it is over, so the row of
    a month in it is one figure short."""
    rows = ("December 2026 200,00 188,02 183,41", "Januari 2027 104,50 100,00")
    cards = {**_flex("212701"), _DOCUMENT: _document(*rows)}
    snap = _month(_Site(cards), date(2027, 1, 1))
    assert snap is not None and not snap.provisional
    energy, credit = snap.energy, snap.injection
    assert isinstance(energy, VariableRates) and credit is not None
    assert energy.index_realised == pytest.approx(0.1)
    assert energy.current == pytest.approx((10.2 + 6.172) * 1.06 / 100 - 0.0266)
    assert credit.current == pytest.approx(0.044)
    # A replay of the archive puts the same back and asks for no document.
    replay = _Site(_flex("212701"))
    with settling_as(snap):
        again = _month(replay, date(2027, 1, 1))
    assert again == snap
    assert _DOCUMENT not in replay.asked


def test_a_running_month_asks_for_no_document() -> None:
    site = _Site(_flex("212701"))
    snap = _month(site, date(2027, 1, 1), today=date(2027, 1, 31))
    assert snap is not None and snap.provisional
    assert _DOCUMENT not in site.asked


def test_rows_that_cannot_be_told_apart_settle_nothing() -> None:
    """A row short of another figure, two months of one quarter listed the
    other way round, or a mean nowhere near the other."""
    full = "December 2026 200,00 188,02 183,41"
    for rows in (
        (full, "Januari 2027 100,00"),
        (full, "Januari 2027 140,00 100,00"),
        ("Januari 2027 104,50 100,00", "Februari 2027 90,00 91,00 90,00"),
    ):
        site = _Site({**_flex("212701"), _DOCUMENT: _document(*rows)})
        snap = _month(site, date(2027, 1, 1))
        assert snap is not None and snap.provisional


def test_an_older_row_lacking_a_gained_column_settles_nothing() -> None:
    """Were the plain mean listed in a column of its own, the older rows would
    be as short as a running month's. Read as one, this settled December at
    the quarter's 190,10 for its own 188,02."""
    text = (
        "Maand Belpex-RLP Belpex-RLP-M Belpex - Injectie Belpex-AVG-M\n"
        "November 2026 190,10 238,10 232,86\n"
        "December 2026 190,10 188,02 183,41\n"
    )
    assert _eneco_index._rows(text)[0][-1] == _eneco_index._AVG
    assert list(_eneco_index._month_means(text)) == []


def test_a_card_issued_again_is_read() -> None:
    """Issue 22 2701 is the second of Wallonia's for January."""
    site = _Site({**_flex("222701"), _DOCUMENT: _document()})
    snap = _month(site, date(2027, 1, 1))
    assert snap is not None
    assert "222701_NL" in snap.source_url
    # Without its feed-in card it is no card of the month.
    alone = dict(list(_flex("212701").items())[:1])
    assert _month(_Site({**alone, _DOCUMENT: _document()}), date(2027, 1, 1)) is None
