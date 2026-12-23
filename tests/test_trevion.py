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

"""Trevion PDF extractor tests against April and September 2026 fixtures."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import UTC, date
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.const import FLUVIUS_KEYS, REGION_FLANDERS
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers import trevion as trevion_mod
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    SpotMonthlyRates,
)
from custom_components.be_electricity_prices.providers.base import ExtractorError
from custom_components.be_electricity_prices.providers.trevion import (
    _BY_ID,
    _extract_validity,
    _find_card,
    fetch,
    fetch_for_month,
    parse_snapshot,
    probe,
)
from tests import fixture_text, make_text_session

_VAST = "trevion_vast_2026-09.pdf"
_VAST_APRIL = "trevion_vast_2026-04.pdf"


def _layout(name: str) -> str:
    return fixture_text(name, layout=True)


def test_trevion_is_registered_with_seven_flemish_contracts() -> None:
    extractor = EXTRACTORS["trevion"]
    assert extractor.label == "Trevion"
    assert {contract.id for contract in extractor.contracts} == {
        "groene_energie_vast",
        "groene_stroom_flex",
        "groene_energie_dynamisch",
        "groene_energie_dynamisch_plus",
        "lifepowr",
        "energreen",
        "flexio_max",
    }
    assert all(
        contract.regions == frozenset({REGION_FLANDERS})
        for contract in extractor.contracts
    )
    assert all(not contract.spot_indexed_injection for contract in extractor.contracts)


def test_lifepowr_is_withdrawn_from_october_2026() -> None:
    """FlexiO Max replaced LifePowr with the October 2026 cards. The registry
    must carry the date, or an entry on LifePowr keeps being served the
    September card as current with nothing said."""
    withdrawn = {
        contract.id: contract.withdrawn
        for contract in EXTRACTORS["trevion"].contracts
        if contract.withdrawn is not None
    }
    assert withdrawn == {"lifepowr": date(2026, 10, 1)}


@pytest.mark.parametrize("layout", [False, True])
def test_fixed_card_parses_both_pdf_text_orders(layout: bool) -> None:
    snap = parse_snapshot("groene_energie_vast", fixture_text(_VAST, layout=layout))
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.190518)
    assert snap.energy.peak == pytest.approx(0.210743)
    assert snap.energy.offpeak == pytest.approx(0.173402)
    assert snap.energy.exclusive_night == pytest.approx(0.173402)
    assert snap.energy.yearly_fixed_fee == pytest.approx(39.0)
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.057615)
    assert snap.injection.peak == pytest.approx(0.063329)
    assert snap.injection.offpeak == pytest.approx(0.043330)
    assert snap.injection.bi_hourly is True
    # The table holding both columns is headed "1 jaar vast".
    assert snap.injection.fixed_for_term is True
    assert snap.valid_until == date(2026, 9, 30)


@pytest.mark.parametrize("layout", [False, True])
def test_april_fixed_card_reads_the_residential_excise_tier(layout: bool) -> None:
    """Until July 2026 the card printed the federal excise as four degressive
    tiers. A household pays the 0-3 MWh one, which is the tier every sibling
    extractor reads; this one took the last value of the block, the 50-1000
    MWh industrial tier, and billed every pre-August month 0,29 c/kWh low. The
    two readers lay the block out differently (one value per row against the
    four labels followed by the four values), and both must land on 5,03288."""
    snap = parse_snapshot(
        "groene_energie_vast", fixture_text(_VAST_APRIL, layout=layout)
    )
    assert snap.taxes.federal_excise == pytest.approx(0.0503288)
    assert snap.taxes.energy_contribution == pytest.approx(0.0020417)
    assert snap.valid_until == date(2026, 4, 30)
    assert snap.injection is not None
    assert snap.injection.fixed_for_term is True


@pytest.mark.parametrize(
    (
        "contract_id",
        "fixture",
        "factor",
        "base",
        "fee",
        "inj_current",
        "inj_factor",
        "inj_base",
    ),
    [
        (
            "groene_stroom_flex",
            "trevion_flex_2026-09.pdf",
            1.1342,
            0.0159,
            39.0,
            0.0501545,
            0.95,
            -0.025,
        ),
        (
            "lifepowr",
            "trevion_lifepowr_2026-09.pdf",
            1.1342,
            0.0159,
            26.5,
            0.056199,
            0.90,
            -0.015,
        ),
        # "(0,107* Belpex_RLP_VL+1,5) *1,06" and "0,090 * Belpex_SPP_BE - 1,5"
        # at September's 100,53 EUR/MWh, printed 7,55 c€/kWh.
        (
            "flexio_max",
            "trevion_flexio_max_2026-10.pdf",
            1.1342,
            0.0159,
            26.5,
            0.075477,
            0.90,
            -0.015,
        ),
    ],
)
def test_monthly_contracts_parse_rlp_and_spp_formulas(
    contract_id: str,
    fixture: str,
    factor: float,
    base: float,
    fee: float,
    inj_current: float,
    inj_factor: float,
    inj_base: float,
) -> None:
    snap = parse_snapshot(contract_id, _layout(fixture))
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.factor == pytest.approx(factor)
    assert snap.energy.base == pytest.approx(base)
    assert snap.energy.rlp_indexed is True
    assert snap.energy.rlp_blend == "flanders"
    assert snap.energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(inj_current)
    assert snap.injection.factor == pytest.approx(inj_factor)
    assert snap.injection.base == pytest.approx(inj_base)
    assert snap.injection.spp_indexed is True


@pytest.mark.parametrize(
    ("contract_id", "fixture", "factor", "fee", "inj_factor", "inj_base"),
    [
        (
            "groene_energie_dynamisch",
            "trevion_dynamic_2026-09.pdf",
            1.1342,
            39.0,
            0.86,
            -0.005,
        ),
        (
            "groene_energie_dynamisch_plus",
            "trevion_dynamic_plus_2026-09.pdf",
            1.1342,
            39.0,
            0.86,
            -0.005,
        ),
        (
            "energreen",
            "trevion_energreen_2026-09.pdf",
            1.06,
            26.5,
            1.0,
            -0.013,
        ),
    ],
)
def test_dynamic_contracts_parse_quarter_hourly_formulas(
    contract_id: str,
    fixture: str,
    factor: float,
    fee: float,
    inj_factor: float,
    inj_base: float,
) -> None:
    snap = parse_snapshot(contract_id, _layout(fixture))
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(factor)
    assert snap.energy.base == pytest.approx(0.01378)
    assert snap.energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.energy.quarter_hourly is True
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(inj_factor)
    assert snap.injection.base == pytest.approx(inj_base)


def test_the_october_2026_name_of_the_quarter_hour_index_is_read() -> None:
    """The October 2026 dynamic cards call the index "EPEX Spot" where every
    card before them said "Belpex 15 MTU", with the same formulas: "(0,107*
    EPEX Spot +1,3) *1,06" and "0,086 x EPEX Spot – 0,5". Reading only the old
    name took all three dynamic contracts offline."""
    september = _layout("trevion_dynamic_2026-09.pdf")
    october = september.replace("Belpex 15 MTU", "EPEX Spot")
    assert "Belpex 15 MTU" not in october
    before = parse_snapshot("groene_energie_dynamisch", september)
    after = parse_snapshot("groene_energie_dynamisch", october)
    assert after.energy == before.energy
    assert after.injection == before.injection


# A dynamic card a host could serve instead, about 100,000 characters after
# its energy formula: the feed-in's heading with no "formule" after it, and a
# number with no formula around it, each read to the end of the card again
# from every place it could start.
@pytest.mark.parametrize(
    "tail",
    [
        pytest.param("teruglevering " * 7_150, id="headings"),
        pytest.param("teruglevering formule " + "1" * 100_000, id="digits"),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(tail: str) -> None:
    from custom_components.be_electricity_prices.providers import trevion

    crafted = f"(0,107* Belpex 15 MTU+1,3) *1,06 {tail}"
    started = time.perf_counter()
    with pytest.raises(ExtractorError, match="dynamic injection formula"):
        trevion._extract_dynamic(crafted)
    assert time.perf_counter() - started < 2.0


def test_a_meter_row_ending_in_a_run_of_blanks_is_read_in_linear_time() -> None:
    """The figures of the meter row are found once each, however many blanks
    follow the last of them."""
    from custom_components.be_electricity_prices.providers import trevion

    started = time.perf_counter()
    _, figures = trevion._meter_row("Tweevoudig 21,03" + " " * 100_000 + "x")
    assert figures == [21.03]
    assert time.perf_counter() - started < 2.0


# A monthly card the same way, and its SPP index's heading with no value after
# it (200,000 characters, since each heading costs less).
@pytest.mark.parametrize(
    ("tail", "error"),
    [
        pytest.param("teruglevering " * 7_150, "injection formula", id="headings"),
        pytest.param(
            "teruglevering formule " + "1" * 100_000, "injection formula", id="digits"
        ),
        pytest.param(
            "teruglevering formule 0,60 x Belpex_SPP_BE - 0,80 "
            + "Belpex_SPP_BE parameter " * 8_350,
            "latest SPP index",
            id="index headings",
        ),
    ],
)
def test_a_crafted_monthly_card_is_read_in_time_linear_in_its_length(
    tail: str, error: str
) -> None:
    from custom_components.be_electricity_prices.providers import trevion

    crafted = f"(0,107* Belpex_RLP_VL+1,3) *1,06 {tail}"
    started = time.perf_counter()
    with pytest.raises(ExtractorError, match=error):
        trevion._extract_monthly(crafted)
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    "fixture",
    [
        _VAST,
        "trevion_flex_2026-09.pdf",
        "trevion_dynamic_2026-09.pdf",
        "trevion_dynamic_plus_2026-09.pdf",
        "trevion_lifepowr_2026-09.pdf",
        "trevion_energreen_2026-09.pdf",
        "trevion_flexio_max_2026-10.pdf",
    ],
)
def test_every_card_parses_regulated_flemish_costs(fixture: str) -> None:
    contract_id = {
        _VAST: "groene_energie_vast",
        "trevion_flex_2026-09.pdf": "groene_stroom_flex",
        "trevion_dynamic_2026-09.pdf": "groene_energie_dynamisch",
        "trevion_dynamic_plus_2026-09.pdf": "groene_energie_dynamisch_plus",
        "trevion_lifepowr_2026-09.pdf": "lifepowr",
        "trevion_energreen_2026-09.pdf": "energreen",
        "trevion_flexio_max_2026-10.pdf": "flexio_max",
    }[fixture]
    snap = parse_snapshot(contract_id, _layout(fixture))
    assert set(snap.dsos) == FLUVIUS_KEYS
    assert all(
        overlay.distribution_single is not None
        and overlay.capacity_eur_per_kw_year is not None
        and overlay.data_management_per_year is not None
        for overlay in snap.dsos.values()
    )
    assert snap.taxes.federal_excise == pytest.approx(0.04876)
    assert snap.taxes.energy_contribution == pytest.approx(0.0)
    assert snap.taxes.flanders_renewables == pytest.approx(0.016112)
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(0.0)
    assert snap.taxes.vat_rate == pytest.approx(0.0)
    assert snap.taxes.published_vat_rate == pytest.approx(0.0)


async def test_listing_resolves_all_cards_without_confusing_dynamic_plus() -> None:
    html = "\n".join(
        f'<a href="/tariefkaarten/{name}">{name}</a>'
        for name in (
            "Trevion-tariefkaart-Groene-energie-VAST-particulier-202609.pdf",
            "Tariefkaart-Groene-Stroom-Flex-Particulier-202609.pdf",
            "Tariefkaart-Groene-Energie-Dynamisch-Particulier-202609-1.pdf",
            "Tariefkaart-Groene-Energie-Dynamisch-Plus-Particulier-202609-1.pdf",
            "Tariefkaart-LifePowrByTrevion-Particulier-202609.pdf",
            "Tariefkaart-EnergreenByTrevion-Particulier-202609.pdf",
            "Tariefkaart-FlexiO-Max-by-Trevion-Particulier-202609.pdf",
        )
    )
    session = make_text_session(html)
    resolved = {
        contract_id: await _find_card(session, contract)
        for contract_id, contract in _BY_ID.items()
    }
    assert "Dynamisch-Particulier" in resolved["groene_energie_dynamisch"][0]
    assert "Dynamisch-Plus-Particulier" in resolved["groene_energie_dynamisch_plus"][0]
    assert all(label == "2026-09" for _, label in resolved.values())


async def test_discover_names_registered_products_by_contract_id() -> None:
    """Every residential card on the October 2026 listing, the gas card and
    the professional editions left out. A product nobody registered comes
    back under the name its card is filed by, which is what live_check
    reports."""
    from custom_components.be_electricity_prices.providers.trevion import discover

    names = (
        "Trevion-tariefkaart-Groene-energie-VAST-particulier-202610.pdf",
        "Trevion-tariefkaart-Groene-energie-VAST-professioneel-202610.pdf",
        "Tariefkaart-Groene-Stroom-Flex-Particulier-202610.pdf",
        "Tariefkaart-Groene-Energie-Dynamisch-Particulier-202610.pdf",
        "Tariefkaart-Groene-Energie-Dynamisch-Plus-Particulier-202610.pdf",
        "Tariefkaart-LifePowrByTrevion-Particulier-202609.pdf",
        "Tariefkaart-EnergreenByTrevion-Particulier-202610.pdf",
        "Tariefkaart-FlexiO-Max-by-Trevion-Particulier-202610.pdf",
        "Tariefkaart-FlexiO-Max-by-Trevion-Professioneel-202610.pdf",
        "Tariefkaart-Gas-Flex-Particulier-202610.pdf",
    )
    html = "\n".join(
        f'<a href="https://trevion.be/tariefkaarten/{name}">{name}</a>'
        for name in names
    )
    assert await discover(make_text_session(html)) == set(_BY_ID)
    newer = html + '\n<a href="/x/Tariefkaart-Zon-Max-Particulier-202611.pdf">'
    assert await discover(make_text_session(newer)) == set(_BY_ID) | {"Zon-Max"}


async def test_listing_entry_that_is_not_a_month_is_skipped_not_raised() -> None:
    """The six digits are read as YYYYMM, and a file named for something else
    matches the pattern just as well. Building a date out of it raised a bare
    ValueError, which reached the user as "month must be in 1..12" on the card
    that asks them to report a layout change."""
    contract = _BY_ID["groene_energie_vast"]
    good = "Trevion-tariefkaart-Groene-energie-VAST-particulier-202609.pdf"
    junk = "Trevion-tariefkaart-Groene-energie-VAST-particulier-202699.pdf"

    def _listing(*names: str) -> Any:
        return make_text_session(
            "\n".join(f'<a href="/tariefkaarten/{n}">{n}</a>' for n in names)
        )

    # The unparseable entry is skipped and the real card still resolves.
    url, label = await _find_card(_listing(junk, good), contract)
    assert label == "2026-09"
    assert good in url
    # With nothing left, the caller gets an ExtractorError like any other miss.
    with pytest.raises(ExtractorError) as err:
        await _find_card(_listing(junk), contract)
    assert "name no month" in str(err.value)


async def test_fetch_for_month_parses_archive_and_rejects_missing_month(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.be_electricity_prices.providers import trevion

    html = (
        '<a href="/tariefkaarten/'
        'Trevion-tariefkaart-Groene-energie-VAST-particulier-202604.pdf">card</a>'
    )
    session = make_text_session(html)
    render = AsyncMock(return_value=_layout(_VAST_APRIL))
    monkeypatch.setattr(trevion, "fetch_pdf_text_layout", render)
    snap = await fetch_for_month(
        session, "groene_energie_vast", REGION_FLANDERS, date(2026, 4, 12)
    )
    assert snap is not None
    assert snap.publication_label == "2026-04"
    assert snap.valid_until == date(2026, 4, 30)
    assert (
        await fetch_for_month(
            session, "groene_energie_vast", REGION_FLANDERS, date(2026, 5, 1)
        )
        is None
    )


async def test_listing_resolves_the_newest_month_of_a_product() -> None:
    """Two months of one product on the listing: the newer one is the card.
    The listing tests used one month per product, so the resolver's max()
    could have been a min() and every test stayed green, which is the
    0.12.5 Ecopower shape: the oldest card, downloading and parsing clean."""
    contract = _BY_ID["groene_energie_vast"]
    html = "\n".join(
        f'<a href="/tariefkaarten/{n}">{n}</a>'
        for n in (
            "Trevion-tariefkaart-Groene-energie-VAST-particulier-202608.pdf",
            "Trevion-tariefkaart-Groene-energie-VAST-particulier-202609.pdf",
        )
    )
    url, label = await _find_card(make_text_session(html), contract)
    assert label == "2026-09"
    assert "202609" in url


# The cards the listing held on 30 November 2026, as the card archive read it:
# December's were up, beside November's for two products and alone for one.
_LISTING_2026_11_30 = "\n".join(
    f'<a href="https://trevion.be/tariefkaarten/{name}">x</a>'
    for name in (
        "Tariefkaart-Groene-Stroom-Flex-Particulier-202612.pdf",
        "Tariefkaart-EnergreenByTrevion-Particulier-202612.pdf",
        "Tariefkaart-EnergreenByTrevion-Particulier-202611.pdf",
        "Tariefkaart-Groene-Stroom-Flex-Particulier-202611.pdf",
        "Tariefkaart-FlexiO-Max-by-Trevion-Particulier-202612.pdf",
    )
)


@pytest.mark.parametrize(
    ("now", "month"),
    [
        pytest.param("2026-11-30 18:27:00+01:00", "202611", id="30-november"),
        # 23:30 UTC is past midnight in Brussels: December has begun there.
        pytest.param("2026-11-30 23:30:00+00:00", "202612", id="1-december"),
    ],
)
async def test_next_month_s_card_waits_for_its_month_in_belgium(
    freezer: Any, now: str, month: str
) -> None:
    """The newest card was served as soon as it was listed, so the running
    month's last hours priced on the next one's. The probe resolves the same
    card, so it moves when December begins. A product listing only next
    month's card has nothing else to serve."""
    # Home Assistant kept on UTC (the conftest restores its zone): the month
    # turns at midnight in Brussels.
    dt_util.set_default_time_zone(UTC)
    freezer.move_to(now)
    session = make_text_session(_LISTING_2026_11_30)
    for cid, name in (
        ("energreen", "EnergreenByTrevion"),
        ("groene_stroom_flex", "Groene-Stroom-Flex"),
    ):
        url, label = await _find_card(session, _BY_ID[cid])
        assert label == f"{month[:4]}-{month[4:]}"
        assert url == (
            f"https://trevion.be/tariefkaarten/Tariefkaart-{name}-Particulier-{month}.pdf"
        )
        assert await probe(session, cid, REGION_FLANDERS) == url
    _url, label = await _find_card(session, _BY_ID["flexio_max"])
    assert label == "2026-12"


async def test_fetch_for_month_takes_the_requested_month_not_the_newest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The archive lookup hands the month to the resolver; without it the
    resolver answers the newest card, which parses and passes for April's."""
    from custom_components.be_electricity_prices.providers import trevion

    html = "\n".join(
        f'<a href="/tariefkaarten/{n}">{n}</a>'
        for n in (
            "Trevion-tariefkaart-Groene-energie-VAST-particulier-202604.pdf",
            "Trevion-tariefkaart-Groene-energie-VAST-particulier-202609.pdf",
        )
    )
    render = AsyncMock(return_value=_layout(_VAST_APRIL))
    monkeypatch.setattr(trevion, "fetch_pdf_text_layout", render)
    snap = await fetch_for_month(
        make_text_session(html),
        "groene_energie_vast",
        REGION_FLANDERS,
        date(2026, 4, 12),
    )
    assert snap is not None and snap.publication_label == "2026-04"
    assert "202604" in render.call_args.args[1]


async def test_fetch_for_month_rejects_a_card_that_names_another_month(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CDN serving the current card under an archived name must not bill
    April at September's rates: the validity cross-check answers None."""
    from custom_components.be_electricity_prices.providers import trevion

    html = (
        '<a href="/tariefkaarten/'
        'Trevion-tariefkaart-Groene-energie-VAST-particulier-202604.pdf">card</a>'
    )
    monkeypatch.setattr(
        trevion,
        "fetch_pdf_text_layout",
        AsyncMock(return_value=_layout("trevion_vast_2026-09.pdf")),
    )
    assert (
        await fetch_for_month(
            make_text_session(html),
            "groene_energie_vast",
            REGION_FLANDERS,
            date(2026, 4, 12),
        )
        is None
    )


async def test_unsupported_contracts_and_regions_do_not_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.be_electricity_prices.providers import trevion

    listing = AsyncMock(return_value="")
    monkeypatch.setattr(trevion, "fetch_text", listing)
    with pytest.raises(ExtractorError, match="unknown or unsupported Trevion contract"):
        await fetch(None, "groene_energie_vast", "wallonia")  # type: ignore[arg-type]
    assert (
        await fetch_for_month(
            None,  # type: ignore[arg-type]
            "unknown",
            REGION_FLANDERS,
            date(2026, 9, 1),
        )
        is None
    )
    assert await probe(None, "groene_energie_vast", "wallonia") is None  # type: ignore[arg-type]
    listing.assert_not_awaited()


async def test_probe_keys_on_the_card_the_fetcher_resolves() -> None:
    """The listing sends neither Last-Modified nor ETag, so a header probe
    always answered None and a new card waited on the 24 h TTL. The key is
    the card URL the fetcher picks: the newest month, a re-upload's suffix
    included, and None when nothing resolves."""
    session = make_text_session(_flex_listing("202608", "202609"))
    url = await probe(session, "groene_stroom_flex", REGION_FLANDERS)
    assert url == (
        "https://trevion.be/tariefkaarten/"
        "Trevion-tariefkaart-Groene-Stroom-Flex-particulier-202609.pdf"
    )
    assert await probe(session, "groene_stroom_flex", REGION_FLANDERS) == url
    republished = make_text_session(_flex_listing("202608", "202609-1"))
    assert await probe(republished, "groene_stroom_flex", REGION_FLANDERS) == (
        url.replace("202609.pdf", "202609-1.pdf")
    )
    empty = make_text_session("")
    assert await probe(empty, "groene_stroom_flex", REGION_FLANDERS) is None


def test_may_flex_card_writes_its_feed_in_formula_with_an_x() -> None:
    """The March to May 2026 Flex cards print the feed-in formula as
    "0,095 x Belpex_SPP_BE", the later ones with an asterisk; the backfill
    left those months absent until both signs were read."""
    snap = parse_snapshot("groene_stroom_flex", _layout("trevion_flex_2026-05.pdf"))
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.factor == pytest.approx(1.1342)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.95)
    assert snap.injection.base == pytest.approx(-0.025)
    # 0,095 x 29,17 EUR/MWh - 2,5 c/kWh, the April index the card names.
    assert snap.injection.current == pytest.approx(0.95 * 0.02917 - 0.025)
    assert snap.valid_until == date(2026, 5, 31)


def test_lifepowr_cards_before_june_are_the_dynamic_product() -> None:
    """LifePowr billed per quarter-hour on Belpex 15 MTU until May 2026 and
    became a monthly Belpex_RLP_VL product in June. The May card is read as
    the dynamic product it was, under the contract's monthly kind, so the
    year-to-date walk bills those months on the grid they were billed on."""
    snap = parse_snapshot("lifepowr", _layout("trevion_lifepowr_2026-05.pdf"))
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is True
    assert snap.energy.factor == pytest.approx(1.06)
    assert snap.energy.base == pytest.approx(0.01378)
    assert snap.energy.yearly_fixed_fee == pytest.approx(26.5)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)
    assert snap.injection.base == pytest.approx(-0.013)
    assert snap.valid_until == date(2026, 5, 31)


@pytest.mark.parametrize(
    "row",
    [
        "Bijdrage op de energie (c€/kWh) 0",
        "Bijdrage energiefonds met domicilie (€/maand) (2) 0",
    ],
)
def test_a_zero_tax_row_the_card_drops_is_read_as_zero(row: str) -> None:
    """Both rows print 0 since August 2026. The other Flemish extractors made
    them optional when the levy was abolished, because suppliers answered by
    deleting the row; this parser still required them, so Trevion doing the
    same would have taken all six contracts offline with no figure to read."""
    text = fixture_text("trevion_vast_2026-09.pdf", layout=True)
    assert row in text
    snap = parse_snapshot("groene_energie_vast", text.replace(row + "\n", ""))
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.energy_fund_eur_per_month == 0.0
    assert snap.taxes.federal_excise == pytest.approx(0.04876)


def test_validity_parses_dutch_month_name() -> None:
    assert _extract_validity("geldig in september 2026") == date(2026, 9, 30)
    assert _extract_validity("geen periode") is None


def test_a_january_card_parses_and_a_february_card_settles_january() -> None:
    """The month table once lost the first letter of "januari", so a January
    card, and a February card naming January's settled index, raised
    KeyError instead of parsing."""
    from custom_components.be_electricity_prices.providers.trevion import (
        published_rlp_index,
        published_spp_index,
    )

    may = _layout("trevion_flex_2026-05.pdf")
    january = may.replace("mei 2026", "januari 2027")
    snap = parse_snapshot("groene_stroom_flex", january)
    assert snap.valid_until == date(2027, 1, 31)

    february = may.replace("april 2026", "januari 2027").replace(
        "mei 2026", "februari 2027"
    )
    assert published_rlp_index(february) == (date(2027, 1, 1), pytest.approx(0.0856))
    assert published_spp_index(february) == (
        date(2027, 1, 1),
        pytest.approx(0.02917),
    )


@pytest.mark.parametrize(
    ("old", "message"),
    [
        ("Piekuren", "fixed energy table not found"),
        ("Bijzondere accijns", "tax block not found"),
        ("Tweevoudig", "shared meter costs not found"),
    ],
)
def test_missing_fixed_card_sections_fail_loudly(old: str, message: str) -> None:
    with pytest.raises(ExtractorError, match=message):
        parse_snapshot("groene_energie_vast", _layout(_VAST).replace(old, "missing"))


def _listing(*names: str) -> Any:
    return make_text_session(
        "\n".join(f'<a href="/tariefkaarten/{n}">{n}</a>' for n in names)
    )


async def test_a_live_card_missing_an_area_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One relabelled row leaves seven areas. The reader leaves the area out,
    and the live card is refused for it: adopted, an entry on the eighth
    failed every tick with no overlay to price from, while the last good
    card was gone from the cache."""
    from custom_components.be_electricity_prices.providers import trevion

    text = _layout("trevion_flex_2026-09.pdf")
    relabelled = text.replace("Fluvius West 60,53", "Fluvius-West 60,53", 1)
    assert relabelled != text
    snap = parse_snapshot("groene_stroom_flex", relabelled)
    assert set(snap.dsos) == FLUVIUS_KEYS - {"fluvius_west"}
    monkeypatch.setattr(
        trevion, "fetch_pdf_text_layout", AsyncMock(return_value=relabelled)
    )
    session = _listing("Trevion-tariefkaart-Groene-stroom-FLEX-particulier-202609.pdf")
    with pytest.raises(
        ExtractorError, match=r"DSO rows not found for \['fluvius_west'\]"
    ):
        await trevion.fetch(session, "groene_stroom_flex", REGION_FLANDERS)


async def test_a_past_month_keeps_a_short_network_table(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A past month's card is what the month is billed on, so a table short
    of an area keeps the card; the month cache bills the missing area on the
    nearest card printing it. The reader refused it, and the month fell back
    to today's card for every area. As the running month's card it is
    refused, as ``fetch`` refuses it."""
    from custom_components.be_electricity_prices.providers import trevion

    text = _layout(_VAST_APRIL)
    short = text.replace("Fluvius West 60,53", "Fluvius-West 60,53", 1)
    assert short != text
    monkeypatch.setattr(trevion, "fetch_pdf_text_layout", AsyncMock(return_value=short))
    session = _listing("Trevion-tariefkaart-Groene-energie-VAST-particulier-202604.pdf")
    freezer.move_to("2026-10-16 12:00:00+02:00")
    snap = await fetch_for_month(
        session, "groene_energie_vast", REGION_FLANDERS, date(2026, 4, 1)
    )
    assert snap is not None
    assert set(snap.dsos) == FLUVIUS_KEYS - {"fluvius_west"}
    freezer.move_to("2026-04-20 12:00:00+02:00")
    assert (
        await fetch_for_month(
            session, "groene_energie_vast", REGION_FLANDERS, date(2026, 4, 1)
        )
        is None
    )


@pytest.mark.parametrize(
    ("contract_id", "fixture"),
    [
        ("groene_energie_dynamisch", "trevion_dynamic_2026-09.pdf"),
        ("groene_energie_dynamisch_plus", "trevion_dynamic_plus_2026-09.pdf"),
        ("energreen", "trevion_energreen_2026-09.pdf"),
    ],
)
def test_the_formula_reproduces_the_price_the_card_prints(
    contract_id: str, fixture: str
) -> None:
    """Price the card's own formula at the card's own index and meet its own
    figure.

    A constant like ``factor == 0.11342`` says only that the parser still does
    what it did yesterday. It cannot notice a missing unit conversion, which is
    how every Trevion dynamic and monthly contract came to bill its commodity
    leg at a tenth of the card: 1,5958 c€/kWh where the card, three lines from
    the formula, prints 15,96. The daily live check caught it on a bound the
    unit tests could not.

    So this reads both figures off the card and checks they agree. The card
    quotes the index its own simulation used ("de laatst gekende waarde is deze
    van augustus 2026 (128,55 EUR/MWh)") and prints the resulting price in the
    SMR3 row, so nothing here is hardcoded but the tolerance, and a future card
    carries its own numbers with it.
    """
    text = _layout(fixture)
    quoted = re.search(
        r"laatst gekende waarde is deze van \w+ \d{4} \(([\d,]+)\s*€/MWh\)", text
    )
    printed = re.search(r"SMR3\s+([\d,]+)\s", text)
    assert quoted and printed, "the card no longer quotes its own index or price"
    spot = float(quoted.group(1).replace(",", ".")) / 1000.0
    want = float(printed.group(1).replace(",", "."))

    snap = parse_snapshot(contract_id, text)
    # Narrowed rather than guarded: energy is a union of six rate kinds and
    # only the spot-indexed pair carries a factor at all.
    assert isinstance(snap.energy, (DynamicRates, SpotMonthlyRates))
    got = (snap.energy.factor * spot + snap.energy.base) * 100.0
    # A centime: the card rounds its own printed figure to two decimals.
    assert got == pytest.approx(want, abs=0.01)


@pytest.mark.parametrize(
    ("contract_id", "fixture", "old", "new", "feed_in", "message"),
    [
        # A monthly card's energy formula, "(0,107* Belpex_RLP_VL+1,5) *1,06",
        # the printed 17,00 c€/kWh at August's 135,84 EUR/MWh.
        (
            "groene_stroom_flex",
            "trevion_flex_2026-09.pdf",
            "(0,107* Belpex_RLP_VL",
            "(1,07* Belpex_RLP_VL",
            0.95,
            "monthly energy formula",
        ),
        # Its feed-in, "0,095 * Belpex_SPP_BE - 2,5", 5,02 at 79,11.
        (
            "groene_stroom_flex",
            "trevion_flex_2026-09.pdf",
            "0,095 * Belpex_SPP_BE",
            "0,95 * Belpex_SPP_BE",
            0.95,
            "monthly injection formula",
        ),
        # A dynamic card's, "(0,107* Belpex 15 MTU+1,3) *1,06", 15,96 at the
        # 128,55 it quotes, and "0,086 x Belpex 15 MTU - 0,5", 8,91 at 109,46.
        (
            "groene_energie_dynamisch",
            "trevion_dynamic_2026-09.pdf",
            "(0,107* Belpex 15 MTU",
            "(1,07* Belpex 15 MTU",
            0.86,
            "dynamic energy formula",
        ),
        (
            "groene_energie_dynamisch",
            "trevion_dynamic_2026-09.pdf",
            "0,086 x Belpex 15 MTU",
            "0,86 x Belpex 15 MTU",
            0.86,
            "dynamic injection formula",
        ),
    ],
    ids=["monthly-energy", "monthly-feed-in", "dynamic-energy", "dynamic-feed-in"],
)
def test_a_formula_that_misses_its_printed_price_is_refused(
    contract_id: str, fixture: str, old: str, new: str, feed_in: float, message: str
) -> None:
    """The formulas state no unit of their own, so one restated on another
    scale would read clean. Each must give back the price the meter row prints
    for it at the index the sentence before it quotes; read ten times over,
    the card is refused, as one whose formula does not read is."""
    text = _layout(fixture)
    snap = parse_snapshot(contract_id, text)
    assert isinstance(snap.energy, (DynamicRates, SpotMonthlyRates))
    assert snap.energy.factor == pytest.approx(1.1342)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(feed_in)
    restated = text.replace(old, new)
    assert restated != text
    with pytest.raises(ExtractorError, match=f"{message}.*does not give"):
        parse_snapshot(contract_id, restated)


@pytest.mark.parametrize(
    ("spp", "printed", "credit"),
    [
        # 0,095 x 27,00 - 2,5 is 0,065 c€/kWh exactly, printed 0,07.
        ("27,00", "0,07", 0.00065),
        # 0,095 x 16,49 - 2,5 is -0,93345, printed -0,93 in each dash.
        ("16,49", "-0,93", -0.0093345),
        ("16,49", "–0,93", -0.0093345),
        ("16,49", "−0,93", -0.0093345),
    ],
    ids=["near-zero", "below-zero-hyphen", "below-zero-en-dash", "below-zero-minus"],
)
def test_a_feed_in_near_or_under_zero_reads_and_a_slip_on_it_is_refused(
    spp: str, printed: str, credit: float
) -> None:
    """Flex credits "0,095 * Belpex_SPP_BE - 2,5" at the SPP its sentence
    quotes, which crosses zero at 26,3 EUR/MWh: the May 2026 card printed 0,27
    at April's 29,17. A month of low solar prices prints the figure near zero
    or under it, with its sign, and the card reads, crediting the formula at
    that SPP. A factor read ten times over on it is still refused, and so is a
    figure under zero printed as a positive one."""
    text = _layout("trevion_flex_2026-09.pdf")
    low = text.replace("(79,11 €/MWh)", f"({spp} €/MWh)").replace(
        "Tweevoudig 17,00 5,02", f"Tweevoudig 17,00 {printed}"
    )
    assert low != text
    inj = parse_snapshot("groene_stroom_flex", low).injection
    assert inj is not None
    assert inj.factor == pytest.approx(0.95)
    assert inj.current == pytest.approx(credit)
    slipped = low.replace("0,095 * Belpex_SPP_BE", "0,95 * Belpex_SPP_BE")
    unsigned = low.replace(f"17,00 {printed}", f"17,00 {printed[-4:]}")
    for card in (slipped, unsigned) if credit < 0 else (slipped,):
        with pytest.raises(
            ExtractorError, match=r"monthly injection formula.*does not give"
        ):
            parse_snapshot("groene_stroom_flex", card)


@pytest.mark.parametrize(
    ("contract_id", "fixture", "layout", "edits"),
    [
        # The September 2026 Flex card's feed-in restated in EUR/MWh, formula,
        # printed price and heading alike: the formula gives the price back,
        # and only the heading says the scale moved.
        (
            "groene_stroom_flex",
            "trevion_flex_2026-09.pdf",
            True,
            (
                ("Tweevoudig 17,00 5,02", "Tweevoudig 17,00 50,2"),
                ("0,095 * Belpex_SPP_BE – 2,5", "0,95 * Belpex_SPP_BE – 25"),
                ("Injectie (c€/kWh)", "Injectie (€/MWh)"),
            ),
        ),
        # The energy leg of a dynamic card the same way.
        (
            "groene_energie_dynamisch",
            "trevion_dynamic_2026-09.pdf",
            True,
            (
                ("SMR3 15,96", "SMR3 159,6"),
                ("(0,107* Belpex 15 MTU+1,3)", "(1,07* Belpex 15 MTU+13)"),
                ("Afname (c€/kWh)", "Afname (€/MWh)"),
            ),
        ),
        # Vast prints its prices and no formula, in both text orders.
        (
            "groene_energie_vast",
            _VAST,
            True,
            (("Afname (c€/kWh)", "Afname (€/MWh)"),),
        ),
        (
            "groene_energie_vast",
            _VAST,
            False,
            (("Injectie (c€/kWh)", "Injectie (EUR/kWh)"),),
        ),
        # A heading that no longer states its unit.
        (
            "groene_energie_vast",
            _VAST,
            True,
            (("Injectie (c€/kWh)", "Injectie"),),
        ),
    ],
    ids=["flex-feed-in", "dynamic-energy", "vast-energy", "vast-plain", "vast-none"],
)
def test_a_price_column_headed_in_another_unit_is_refused(
    contract_id: str,
    fixture: str,
    layout: bool,
    edits: tuple[tuple[str, str], ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The meter table heads its price columns "Afname (c€/kWh) Injectie
    (c€/kWh)" on every card on file. A leg restated in another unit together
    with its printed price passes the formula check, and Vast has no formula
    to check, so a card heading either column otherwise is refused."""
    text = fixture_text(fixture, layout=layout)
    assert parse_snapshot(contract_id, text).injection is not None
    restated = text
    for old, new in edits:
        assert old in restated, old
        restated = restated.replace(old, new)
    with pytest.raises(ExtractorError, match=r"column is stated in .*not c€/kWh"):
        parse_snapshot(contract_id, restated)
    if len(edits) > 1:
        # The leg restated whole gives its printed price back: only the
        # heading tells it apart.
        monkeypatch.setattr(trevion_mod, "_require_column_units", lambda *_: None)
        parse_snapshot(contract_id, restated)


def _flex_listing(*stamps: str) -> str:
    return "\n".join(
        '<a href="/tariefkaarten/'
        f'Trevion-tariefkaart-Groene-Stroom-Flex-particulier-{stamp}.pdf">card</a>'
        for stamp in stamps
    )


async def test_fetch_for_month_settles_both_legs_on_the_next_cards_indices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The monthly card prices both legs on a Belpex mean of the delivery
    month, which is not known while that month runs, so what it prints is the
    last value published. The following card names this month's, with the month
    spelled out: "De laatst gekende waarde is deze van april 2026 (85,60
    EUR/MWh)" for consumption and 29,17 for the feed-in credit.

    Both were left to a mean computed here from the spot cache. That mean is a
    near miss rather than the same number, because the card defines each index
    on "de Belgische kwartierprijzen" and the cache is hourly: over the 2026
    months the credit's index came out about 0,9 EUR/MWh high and the energy
    leg's 0,19 low.
    """
    from custom_components.be_electricity_prices.providers import trevion

    may_text = _layout("trevion_flex_2026-05.pdf")
    april_text = may_text.replace("mei 2026", "april 2026")

    async def _render(_session: object, url: str, *a: object, **k: object) -> str:
        return april_text if "202604" in url else may_text

    monkeypatch.setattr(trevion, "fetch_pdf_text_layout", _render)
    april = await fetch_for_month(
        make_text_session(_flex_listing("202604", "202605")),
        "groene_stroom_flex",
        REGION_FLANDERS,
        date(2026, 4, 1),
    )
    assert april is not None
    energy = april.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.index_realised == pytest.approx(0.0856)
    inj = april.injection
    assert inj is not None
    assert inj.index_realised == pytest.approx(0.02917)
    assert inj.factor is not None and inj.base is not None
    assert inj.current == pytest.approx(inj.factor * 0.02917 + inj.base)
    # A month with a settling card behind it is a fact, not an estimate.
    assert april.provisional is False


async def test_settling_a_month_reads_the_listing_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both months are listed on the same page, so it is fetched once and both
    are resolved out of it. Asking twice is a round trip that buys nothing, on
    the walk that already costs one extra PDF per month."""
    from custom_components.be_electricity_prices.providers import trevion

    may_text = _layout("trevion_flex_2026-05.pdf")
    april_text = may_text.replace("mei 2026", "april 2026")
    listing = AsyncMock(return_value=_flex_listing("202604", "202605"))
    monkeypatch.setattr(trevion, "fetch_text", listing)

    async def _render(_session: object, url: str, *a: object, **k: object) -> str:
        return april_text if "202604" in url else may_text

    monkeypatch.setattr(trevion, "fetch_pdf_text_layout", _render)
    april = await fetch_for_month(
        object(),  # type: ignore[arg-type]
        "groene_stroom_flex",
        REGION_FLANDERS,
        date(2026, 4, 1),
    )
    assert april is not None
    assert april.injection is not None
    assert april.injection.index_realised == pytest.approx(0.02917)
    assert listing.await_count == 1


async def test_fetch_for_month_flags_a_month_the_next_card_cannot_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no following card the printed estimate stands, and the row says so:
    the month cache re-asks after its TTL and the archive walk leaves it absent
    rather than filing last month's index as this month's fact."""
    from custom_components.be_electricity_prices.providers import trevion

    monkeypatch.setattr(
        trevion,
        "fetch_pdf_text_layout",
        AsyncMock(return_value=_layout("trevion_flex_2026-05.pdf")),
    )
    may = await fetch_for_month(
        make_text_session(_flex_listing("202605")),
        "groene_stroom_flex",
        REGION_FLANDERS,
        date(2026, 5, 1),
    )
    assert may is not None
    assert may.provisional is True
    assert may.injection is not None
    assert may.injection.index_realised is None


async def test_a_next_card_naming_another_month_leaves_the_month_provisional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A card filed as the next one can still name the month before, as a
    first upload made before this month's indices are known would. Kept as
    settled, the printed estimate was filed for good; Engie's settle path
    flags the same case provisional."""
    from custom_components.be_electricity_prices.providers import trevion

    monkeypatch.setattr(
        trevion,
        "fetch_pdf_text_layout",
        AsyncMock(return_value=_layout("trevion_flex_2026-05.pdf")),
    )
    may = await fetch_for_month(
        make_text_session(_flex_listing("202605", "202606")),
        "groene_stroom_flex",
        REGION_FLANDERS,
        date(2026, 5, 1),
    )
    assert may is not None
    assert may.provisional is True
    energy = may.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.index_realised is None
    assert may.injection is not None
    assert may.injection.index_realised is None


async def test_lifepowr_last_month_settles_on_the_flexio_max_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LifePowr's last card is September 2026, so no LifePowr card ever names
    September's indices and the month stayed provisional for good. The
    October FlexiO Max card that replaced it names both, the market indices
    every monthly Trevion card prints."""
    from custom_components.be_electricity_prices.providers import trevion

    async def _render(_session: object, url: str, *a: object, **k: object) -> str:
        if "FlexiO-Max" in url:
            return _layout("trevion_flexio_max_2026-10.pdf")
        return _layout("trevion_lifepowr_2026-09.pdf")

    monkeypatch.setattr(trevion, "fetch_pdf_text_layout", _render)
    september = await fetch_for_month(
        make_text_session(
            '<a href="/tariefkaarten/'
            'Tariefkaart-LifePowrByTrevion-Particulier-202609.pdf">c</a>'
            '<a href="/tariefkaarten/'
            'Tariefkaart-FlexiO-Max-by-Trevion-Particulier-202610.pdf">c</a>'
        ),
        "lifepowr",
        REGION_FLANDERS,
        date(2026, 9, 1),
    )
    assert september is not None
    assert september.provisional is False
    energy = september.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.index_realised == pytest.approx(0.16547)
    assert september.injection is not None
    assert september.injection.index_realised == pytest.approx(0.10053)


async def test_a_card_indexed_on_neither_asks_for_no_second_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fixed contract is settled by neither index, so it must not pay for
    the following month's download, and must never come back provisional
    because that month is not out yet."""
    from custom_components.be_electricity_prices.providers import trevion

    render = AsyncMock(return_value=_layout(_VAST_APRIL))
    monkeypatch.setattr(trevion, "fetch_pdf_text_layout", render)
    snap = await fetch_for_month(
        make_text_session(
            '<a href="/tariefkaarten/'
            'Trevion-tariefkaart-Groene-energie-VAST-particulier-202604.pdf">c</a>'
        ),
        "groene_energie_vast",
        REGION_FLANDERS,
        date(2026, 4, 1),
    )
    assert snap is not None
    assert snap.provisional is False
    assert render.await_count == 1


# A listing a host could serve instead, one link of about 100,000 characters
# naming the product and "particulier" over and over with no stamp, which was
# read again for every place each of three open runs could end; and a card of
# energy fund headings with no figure after them, each read to its end.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(
            lambda: trevion_mod._resolve_card(
                'href="/' + "VAST-particulier-" * 6_000 + '"',
                trevion_mod._BY_ID["groene_energie_vast"],
            ),
            id="listing",
        ),
        pytest.param(
            lambda: trevion_mod._extract_taxes(
                "Bijdrage energiefonds met domicilie " * 2_800
            ),
            id="fund headings",
        ),
    ],
)
def test_a_crafted_listing_or_card_is_read_in_time_linear_in_its_length(
    read: Callable[[], object],
) -> None:
    started = time.perf_counter()
    with pytest.raises(ExtractorError):
        read()
    assert time.perf_counter() - started < 2.0


def test_a_month_named_by_unicode_folding_alone_is_not_read() -> None:
    """A long s matches "augustus" under IGNORECASE but is no month."""
    from custom_components.be_electricity_prices.providers import trevion

    assert trevion._extract_validity("augu\u017ftu\u017f 2026") is None
    assert (
        trevion.published_rlp_index(
            "Belpex_RLP_VL laatst gekende waarde is deze van "
            "augu\u017ftu\u017f 2026 (80,1 €/MWh"
        )
        is None
    )


def test_a_withdrawn_product_off_the_listing_is_a_card_gone() -> None:
    """The listing links seven months: LifePowr, sold to September 2026, has
    none left in April 2027. Its entry stays on the last card as intended,
    and was told the layout had changed."""
    from custom_components.be_electricity_prices.providers._pdf import (
        is_missing_card_error,
    )

    other = '<a href="/x/Tariefkaart-VAST-Particulier-202704.pdf">'
    for html, contract_id, gone in (
        (other, "lifepowr", True),
        (other, "energreen", False),
        ("<p>in onderhoud</p>", "lifepowr", False),
    ):
        with pytest.raises(ExtractorError) as caught:
            trevion_mod._resolve_card(html, trevion_mod._BY_ID[contract_id])
        assert is_missing_card_error(str(caught.value)) is gone, contract_id
