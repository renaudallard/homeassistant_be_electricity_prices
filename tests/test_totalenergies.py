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

"""TotalEnergies PDF extractor tests against April 2026 fixtures."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.be_electricity_prices.cohort import (
    _cohort_legs,
    _effective_snapshot_for_month,
)
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    _totalenergies_cards,
    _totalenergies_pro,
    _totalenergies_range,
    totalenergies,
)
from custom_components.be_electricity_prices.providers import (
    _totalenergies_formulas as formulas,
)
from custom_components.be_electricity_prices.providers._parse import to_float
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    InjectionRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._totalenergies_cards import (
    _consumption_month_formula,
    _extract_injection,
    formula_index_at,
    in_french,
    monthly_rates_printed,
    rlp_weighted,
)
from custom_components.be_electricity_prices.providers._totalenergies_overlays import (
    _extract_energy_fund,
)
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    ExtractorError,
)
from custom_components.be_electricity_prices.providers.totalenergies import (
    parse_injection_card,
    parse_snapshot,
)
from tests import fixture_text, make_entry


def test_totalenergies_is_registered() -> None:
    assert "totalenergies" in EXTRACTORS
    assert EXTRACTORS["totalenergies"].label == "TotalEnergies"
    contract_ids = {c.id for c in EXTRACTORS["totalenergies"].contracts}
    assert "totalenergies_mydynamic" in contract_ids
    assert "totalenergies_mycomfort" in contract_ids
    assert "totalenergies_mycomfort_fixed" in contract_ids
    assert "totalenergies_pro_procomfort" in contract_ids
    assert len(contract_ids) == 16


_KEPT = "https://totalenergies.be/static/marketing-documents/b2c/tariff-card/"


def test_a_kept_card_is_named_by_its_month_beside_the_live_one() -> None:
    """Each month's card stays beside the live one, the month not
    zero-padded, the professional range under b2b/ as its live cards are."""
    mycomfort = totalenergies._CONTRACTS_BY_ID["totalenergies_mycomfort"]
    pro = totalenergies._CONTRACTS_BY_ID["totalenergies_pro_procomfort"]
    october = date(2026, 10, 1)
    assert totalenergies._document_url(mycomfort, "wallonia") == (
        _KEPT + "latest/MYCOMFORT_ELECTRICITY_WAL_FR.pdf"
    )
    assert totalenergies._document_url(mycomfort, "wallonia", "NL", october) == (
        _KEPT + "2026_10_MYCOMFORT_ELECTRICITY_WAL_NL.pdf"
    )
    assert totalenergies._injection_url(
        pro, "brussels", dated=date(2026, 3, 1)
    ) == _KEPT.replace("/b2c/", "/b2b/") + (
        "2026_3_INJECTION_PROCOMFORT_ELECTRICITY_BXL_FR.pdf"
    )


async def test_a_closed_month_reads_the_card_kept_beside_the_live_one(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The live address serves the running month's card alone, so a contract
    signed on the January 2026 card took a later card's formulas. That card
    is kept beside it, and the month settles on the copy of February's, which
    prints its rates at January's index in decimal commas, myDrive's copy
    agreeing: 111,02 EUR/MWh, and its feed-in at a Belpex_M of 108,58."""
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
    )

    serve = _serve(
        {
            "2026_1_MYCOMFORT_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_mycomfort_v_2026-01.pdf"
            ),
            "2026_2_MYCOMFORT_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_mycomfort_v_2026-02.pdf"
            ),
            "2026_2_MYDRIVE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_mydrive_v_2026-02.pdf"
            ),
        }
    )
    read: list[str] = []

    async def counted(session: object, url: str) -> str:
        read.append(url)
        text: str = await serve(session, url)  # type: ignore[operator]
        return text

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", counted)
    freezer.move_to("2026-12-07 12:00:00+01:00")
    session: Any = None
    contract = "totalenergies_mycomfort"
    month = date(2026, 1, 1)
    card = await totalenergies.fetch_for_month(session, contract, "flanders", month)
    assert card is not None
    assert card.publication_label == "janvier 2026"
    assert card.source_url == _KEPT + "2026_1_MYCOMFORT_ELECTRICITY_VL_FR.pdf"
    assert isinstance(card.energy, VariableRates)
    assert card.energy.formula_factor_peak == pytest.approx(1.272)
    assert card.energy.formula_factor_offpeak == pytest.approx(1.06636)
    assert card.energy.formula_base_peak == pytest.approx(0.020988)
    assert card.energy.yearly_fixed_fee == 90.0
    assert card.injection is not None
    assert card.injection.factor == pytest.approx(0.2132)
    assert card.injection.base == pytest.approx(-0.00625)

    settled = await totalenergies.settle_month(
        session, contract, "flanders", month, card
    )
    assert is_settled(settled) and not settled.provisional
    assert isinstance(settled.energy, VariableRates)
    assert settled.energy.index_realised == pytest.approx(0.11102, abs=1e-5)
    assert settled.energy.formula_factor_peak == card.energy.formula_factor_peak
    assert settled.energy.peak == pytest.approx(0.16221, abs=1e-5)
    assert settled.injection is not None
    assert settled.injection.index_realised == pytest.approx(0.10858, abs=1e-5)
    # Electricité Variable kept no card before March 2026, so it is not asked,
    # and nor is a feed-in card before October 2026.
    assert [url.removeprefix(_KEPT) for url in read] == [
        "2026_1_MYCOMFORT_ELECTRICITY_VL_FR.pdf",
        "2026_2_MYCOMFORT_ELECTRICITY_VL_FR.pdf",
        "2026_2_MYDRIVE_ELECTRICITY_VL_FR.pdf",
    ]


async def test_only_a_closed_month_s_own_kept_card_is_read(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The running month is the live card's, and nothing before October 2025
    was kept: neither is asked. A card not kept, another product's or one
    titled for another month is a month with no card, and a blip raises, so
    the month is asked again."""
    serve = _serve(
        {
            # January's address serving February's card.
            "2026_1_MYCOMFORT_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_mycomfort_v_2026-02.pdf"
            ),
            # myComfort's addresses serving myDrive's card.
            "2026_2_MYCOMFORT_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_mydrive_v_2026-02.pdf"
            ),
            "2026_2_MYCOMFORT_ELECTRICITY_VL_NL.pdf": (
                "totalenergies_mydrive_v_2026-02.pdf"
            ),
        }
    )
    read: list[str] = []

    async def counted(session: object, url: str) -> str:
        read.append(url.removeprefix(_KEPT))
        if "/2026_3_" in url:
            raise ExtractorError(f"HTTP 503 fetching {url}")
        text: str = await serve(session, url)  # type: ignore[operator]
        return text

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", counted)
    freezer.move_to("2026-12-07 12:00:00+01:00")
    session: Any = None
    for contract, region, month in (
        ("totalenergies_mycomfort", "flanders", date(2026, 12, 1)),
        ("totalenergies_mycomfort", "flanders", date(2027, 1, 1)),
        ("totalenergies_mycomfort", "flanders", date(2025, 9, 1)),
        ("totalenergies_impact", "flanders", date(2026, 6, 1)),
        ("totalenergies_unknown", "flanders", date(2026, 6, 1)),
    ):
        assert (
            await totalenergies.fetch_for_month(session, contract, region, month)
            is None
        )
    assert read == []
    for month in (date(2026, 1, 1), date(2026, 2, 1), date(2026, 4, 1)):
        assert (
            await totalenergies.fetch_for_month(
                session, "totalenergies_mycomfort", "flanders", month
            )
            is None
        )
    assert read == [
        "2026_1_MYCOMFORT_ELECTRICITY_VL_FR.pdf",
        "2026_2_MYCOMFORT_ELECTRICITY_VL_FR.pdf",
        "2026_2_MYCOMFORT_ELECTRICITY_VL_NL.pdf",
        "2026_4_MYCOMFORT_ELECTRICITY_VL_FR.pdf",
    ]
    with pytest.raises(ExtractorError, match="HTTP 503"):
        await totalenergies.fetch_for_month(
            session, "totalenergies_mycomfort", "flanders", date(2026, 3, 1)
        )


def test_the_archive_covers_each_product_from_its_first_kept_month() -> None:
    """TotalEnergies keeps every product's cards from October 2025, but for
    Electricité Fixe and Variable, kept from March 2026, and Impact, from
    April 2026, and the Walloon cards before 2026 print their levies in a
    layout not read, as do myDynamic's Brussels cards before April 2026 their
    feed-in formula: a month before is neither asked of TotalEnergies nor of
    the repository's archive, and nor is a region the product is not sold
    in, or a month after a withdrawn product's last card."""
    fetcher = EXTRACTORS["totalenergies"].month_fetcher
    covered = totalenergies.fetch_for_month
    for contract, region, month, kept in (
        ("totalenergies_mycomfort", "flanders", date(2025, 10, 1), True),
        ("totalenergies_mycomfort", "flanders", date(2025, 9, 1), False),
        ("totalenergies_mycomfort", "wallonia", date(2025, 12, 1), False),
        ("totalenergies_mycomfort", "wallonia", date(2026, 1, 1), True),
        ("totalenergies_mydynamic", "brussels", date(2026, 3, 1), False),
        ("totalenergies_mydynamic", "brussels", date(2026, 4, 1), True),
        ("totalenergies_mydynamic", "flanders", date(2025, 10, 1), True),
        ("totalenergies_pro_procomfort", "brussels", date(2025, 10, 1), True),
        ("totalenergies_electricite_fixe", "brussels", date(2026, 2, 1), False),
        ("totalenergies_electricite_fixe", "brussels", date(2026, 3, 1), True),
        ("totalenergies_electricite_variable", "flanders", date(2026, 3, 1), True),
        ("totalenergies_impact", "wallonia", date(2026, 3, 1), False),
        ("totalenergies_impact", "wallonia", date(2026, 4, 1), True),
        ("totalenergies_impact", "flanders", date(2026, 6, 1), False),
        # Withdrawn from December 2026: November's card was its last.
        ("totalenergies_impact", "wallonia", date(2026, 11, 1), True),
        ("totalenergies_impact", "wallonia", date(2026, 12, 1), False),
        ("totalenergies_mydrive", "brussels", date(2026, 11, 1), True),
        ("totalenergies_mydrive", "brussels", date(2026, 12, 1), False),
        ("totalenergies_unknown", "flanders", date(2026, 6, 1), False),
    ):
        assert (fetcher(contract, region, month) is covered) is kept, contract


async def test_no_feed_in_card_is_asked_for_before_october_2026(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The feed-in offer became a card of its own in October 2026: before it
    the residential cards printed it and the professional ones did not, and
    no feed-in card is kept for those months, so none is asked for."""

    async def unread(*_a: Any) -> str:
        raise AssertionError("no card is read")

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", unread)
    pro = totalenergies._CONTRACTS_BY_ID["totalenergies_pro_procomfort"]
    session: Any = None
    assert await totalenergies._fetch_injection(
        session, pro, "flanders", "septembre 2026", dated=date(2026, 9, 1)
    ) == (None, "")


async def test_a_card_issued_again_after_its_month_settles_nothing(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Every card of January 2026 was uploaded again on 6 March 2026, the
    Flemish and Brussels ones with their block printed at January's own
    index, 110,37 EUR/MWh on myComfort in Flanders, where the card served in
    January printed December's 87,21.
    Settled on it, December 2025 would bill January's index: it keeps its
    estimate, and no card is read for it."""
    from dataclasses import replace

    january = parse_snapshot(
        "totalenergies_mycomfort",
        fixture_text("totalenergies_mycomfort_v_2026-01.pdf", layout=True),
        "flanders",
    )
    assert _totalenergies_cards._printed_energy_index(january.energy) == (
        pytest.approx(0.11037, abs=0.00001)
    )

    async def unread(*_a: Any) -> str:
        raise AssertionError("no card is read")

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", unread)
    freezer.move_to("2026-12-07 12:00:00+01:00")
    december = replace(january, publication_label="décembre 2025")
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_mycomfort",
        "flanders",
        date(2025, 12, 1),
        december,
    )
    assert out == december


async def test_a_kept_card_without_a_feed_in_block_reads_the_feed_in_card_kept(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """From October 2026 the feed-in offer is a card of its own, and it is
    kept beside the live one under the same month: Electricité Fixe in
    Flanders, read off its Dutch edition there, as the live card was."""
    monkeypatch.setattr(
        totalenergies,
        "fetch_pdf_text_layout",
        _serve(
            {
                "2026_10_ELECTRICITE-FIXE_ELECTRICITY_VL_FR.pdf": _FIXE_V,
                "2026_10_INJECTION_ELECTRICITE-FIXE_ELECTRICITY_VL_NL.pdf": (
                    "totalenergies_injection_electricite_fixe_v_2026-10_nl.pdf"
                ),
            }
        ),
    )
    freezer.move_to("2026-12-07 12:00:00+01:00")
    session: Any = None
    card = await totalenergies.fetch_for_month(
        session, "totalenergies_electricite_fixe", "flanders", date(2026, 10, 1)
    )
    assert card is not None and card.publication_label == "octobre 2026"
    assert card.injection is not None
    assert card.injection == _feed_in(
        "totalenergies_injection_electricite_fixe_v_2026-10_nl.pdf",
        "totalenergies_electricite_fixe",
        "flanders",
    )


def test_month_formula_accepts_a_whole_cent_base() -> None:
    text = (
        "90,00 1,57\n"
        "0.1101 * 0.1215 * 0.1003 * 0.1013 * Formule tarifaire\n"
        "BELPEXM_RLP + 2.1 BELPEXM_RLP + 2.1 BELPEXM_RLP + 2.1 BELPEXM_RLP + 2\n"
    )
    assert _totalenergies_cards._consumption_month_formula(text) == [
        (0.1101, 2.1),
        (0.1215, 2.1),
        (0.1003, 2.1),
        (0.1013, 2.0),
    ]


def test_a_base_below_one_is_a_base_on_the_two_line_layout() -> None:
    """myDrive's December 2025 card prints its off-peak base below 1 c€/kWh,
    "+ 0.95" between the other columns' bases on the second line. Told apart
    from the factors by size it read as a fifth factor, the formula was
    dropped and the month billed at November's index. Read by position, a
    factor being a figure followed by "*", every column solves to the 89,4
    EUR/MWh the rest of the range prints at."""
    text = fixture_text("totalenergies_mydrive_v_2025-12.pdf", layout=True)
    assert _totalenergies_cards._consumption_month_formula(text) == [
        (0.1097, 1.45),
        (0.1194, 2.55),
        (0.101, 0.95),
        (0.1019, 1.87),
    ]
    energy = parse_snapshot("totalenergies_mydrive", text, "flanders").energy
    assert isinstance(energy, VariableRates) and energy.month_indexed
    assert energy.formula_factor_offpeak == pytest.approx(0.101 * 10.6)
    assert energy.formula_base_offpeak == pytest.approx(0.95 * 1.06 / 100)
    index = _totalenergies_cards._printed_energy_index(energy)
    assert index == pytest.approx(0.08942, abs=1e-5)


def test_dynamic_wallonia_extracts_consumption_formula() -> None:
    snap = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_w.pdf", layout=True),
        "wallonia",
    )
    assert isinstance(snap.energy, DynamicRates)
    # PDF prints "0.1034 * BELPEXH + 1.75" (HTVA, 6% VAT).
    # Literal pinning so a 1.06 ⇄ 10 unit-conversion swap can't cancel.
    assert snap.energy.factor == pytest.approx(1.09604)
    assert snap.energy.base == pytest.approx(0.01855)
    assert snap.energy.yearly_fixed_fee == pytest.approx(90.0)


def test_dynamic_bills_per_clock_hour() -> None:
    """The card indexes on BELPEXH, the hourly quotation, so the contract
    stays on the hourly ENTSO-E product. Unpinned until now."""
    snap = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_w.pdf", layout=True),
        "wallonia",
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is False


def test_dynamic_brussels_pulls_base_from_split_layout() -> None:
    # Brussels Dynamic prints the formula across two lines:
    #   "0.1034 * BELPEXH + 0.1034 * BELPEXH + ... + Formule tarifaire"
    #   "3.85 3.85 3.85 3.75"
    # The Wallonia/Flanders pattern (formula and base on one line) does
    # NOT match here. The parser must fall back to picking the base from
    # the line right after "Formule tarifaire".
    snap = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_b.pdf", layout=True),
        "brussels",
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.09604)
    assert snap.energy.base == pytest.approx(0.04081)


def test_dynamic_injection_formula_uses_distinct_anchor() -> None:
    # Both consumption and injection use the BELPEX formula, but the
    # injection block prints cleanly on every card read. Anchor on the
    # "Injection**" block so the consumption formula above is never
    # picked up by mistake.
    snap = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_w.pdf", layout=True),
        "wallonia",
    )
    inj = snap.injection
    assert inj is not None
    # PDF: 0.1 * BELPEXH - 1.3 (HTVA, residential injection is VAT-exempt).
    assert inj.factor == pytest.approx(1.0)
    assert inj.base == pytest.approx(-0.013)


def test_missing_federal_excise_is_fatal() -> None:
    # The federal excise is mandatory with no fallback; a miss must raise
    # rather than silently undercount the bill by ~5 c€/kWh.
    text = fixture_text("totalenergies_dynamic_w.pdf", layout=True).replace(
        "Consommation entre 0 et 3.000 kWh", "XXX"
    )
    with pytest.raises(ExtractorError, match="federal excise"):
        parse_snapshot("totalenergies_mydynamic", text, "wallonia")


def test_dynamic_injection_missing_formula_fails_loud() -> None:
    # A dynamic card whose injection block prints the indicative but not
    # the BELPEXH formula must not silently price feed-in at the flat
    # monthly rate every hour - it must raise.
    text = "Injection**\nIndicatif\n9.15\n"
    with pytest.raises(ExtractorError, match="BELPEXH formula not found"):
        _extract_injection(text, "dynamic")


def test_mycomfort_fixed_wallonia_extracts_bihourly_rates() -> None:
    snap = parse_snapshot(
        "totalenergies_mycomfort_fixed",
        fixture_text("totalenergies_mycomfort_fixed_w.pdf", layout=True),
        "wallonia",
    )
    assert isinstance(snap.energy, FixedRates)
    # PDF: 18.41 / 19.66 / 17.32 / 17.13 c€/kWh.
    assert snap.energy.single == pytest.approx(0.1841)
    assert snap.energy.peak == pytest.approx(0.1966)
    assert snap.energy.offpeak == pytest.approx(0.1732)
    assert snap.energy.exclusive_night == pytest.approx(0.1713)
    assert snap.energy.yearly_fixed_fee == pytest.approx(90.0)


def test_october_2026_fixed_card_folds_the_green_contribution_in() -> None:
    """The October 2026 fixed cards print the yearly fee as the first figure
    of the consumption row and say in footnote 0 that their prices include
    the green energy contribution, 1,57 c€/kWh in Flanders.

    The contribution stays in the tax leg and comes back out of the energy
    leg, so the card's 22,74 is billed once: as energy plus contribution,
    never as 22,74 plus 1,57.
    """
    text = fixture_text("totalenergies_electricite_fixe_v_2026-10.pdf", layout=True)
    assert "100,00 22,74 24,52 21,19 21,70 Tarif annuel" in text
    snap = parse_snapshot("totalenergies_electricite_fixe", text, "flanders")
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(100.0)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0157)
    for rate, printed in (
        (snap.energy.single, 0.2274),
        (snap.energy.peak, 0.2452),
        (snap.energy.offpeak, 0.2119),
        (snap.energy.exclusive_night, 0.2170),
    ):
        assert rate is not None
        assert rate + snap.taxes.flanders_renewables == pytest.approx(printed)
    assert snap.publication_label == "octobre 2026"


_HEADED_FIXE_V = (
    "totalenergies_electricite_fixe_v_2026-10.pdf",
    "totalenergies_electricite_fixe",
    "flanders",
)
_HEADED_COMFORT_B = (
    "totalenergies_mycomfort_b_2026-10.pdf",
    "totalenergies_mycomfort",
    "brussels",
)
_HEADED_COMFORT_W_NL = (
    "totalenergies_mycomfort_w_2026-10_nl.pdf",
    "totalenergies_mycomfort",
    "wallonia",
)


@pytest.mark.parametrize(
    ("card", "printed", "restated"),
    [
        (_HEADED_FIXE_V, "(c€/kWh)", "(€/MWh)"),
        (_HEADED_FIXE_V, "(€/an)", "(€/mois)"),
        (_HEADED_FIXE_V, "(€/an)", ""),
        (_HEADED_COMFORT_B, "(c€/kWh)", "(€/MWh)"),
        (_HEADED_COMFORT_B, "(€/an)", "(€/mois)"),
        (_HEADED_COMFORT_W_NL, "(c€/kWh)", "(€/MWh)"),
        (_HEADED_COMFORT_W_NL, "(€/jaar)", "(€/maand)"),
    ],
)
def test_a_rate_or_fee_under_another_heading_is_refused(
    card: tuple[str, str, str], printed: str, restated: str
) -> None:
    """The rates sit under "(c€/kWh)" and the yearly fee under "(€/an)",
    "(€/jaar)" on the Dutch cards. A card restating either per MWh or per
    month, or dropping the heading, is refused: a fee of 8,33 a month would be
    read as 8,33 a year."""
    fixture, contract, region = card
    text = fixture_text(fixture, layout=True)
    # The energy block's heading is the first the card prints.
    row = text.find("Consommation") if "Consommation" in text else text.find("Verbruik")
    assert 0 <= text.find(printed) < row
    parse_snapshot(contract, text, region)
    # A variable card's formula, under the same heading, is refused first.
    with pytest.raises(ExtractorError, match=r"heading|formula in €/MWh"):
        parse_snapshot(contract, text.replace(printed, restated, 1), region)


def test_october_2026_fixed_cards_offer_no_feed_in() -> None:
    """The injection block and the page of feed-in conditions are both gone
    from the October 2026 fixed cards: nothing to credit, so no rate is made
    up. Wallonia reads its own contribution, 3,36 c€/kWh."""
    text = fixture_text("totalenergies_myessential_fixed_w_2026-10.pdf", layout=True)
    assert "injection" not in text.lower()
    snap = parse_snapshot("totalenergies_myessential_fixed", text, "wallonia")
    assert snap.injection is None
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(35.0)
    assert snap.taxes.wallonia_renewables == pytest.approx(0.0336)
    assert snap.energy.single + snap.taxes.wallonia_renewables == pytest.approx(0.2390)


def test_october_2026_variable_card_bills_its_monthly_rate() -> None:
    """The October 2026 variable cards print their "A titre indicatif" block
    with each figure equal to a formula base, the formula at an index of
    zero: 3,87 under "Compteur Simple" beside "0.1098 * BELPEXM_RLP + 3.87".
    Read as the price it billed 2,30 c/kWh once the contribution came out,
    and the block's last figure became a feed-in credit on a card that
    offers none. The card's own monthly rate is the row before the formula.
    """
    text = fixture_text("totalenergies_electricite_variable_v_2026-10.pdf", layout=True)
    assert "Compteur Simple : 3.87" in text
    assert "94,34 22,87 24,87 21,12 21,74 Tarif mensuel" in text
    snap = parse_snapshot("totalenergies_electricite_variable", text, "flanders")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.yearly_fixed_fee == pytest.approx(94.34)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0157)
    for rate, printed in (
        (energy.current, 0.2287),
        (energy.peak, 0.2487),
        (energy.offpeak, 0.2112),
        (energy.exclusive_night, 0.2174),
    ):
        assert rate is not None
        assert rate + snap.taxes.flanders_renewables == pytest.approx(printed)
    # The formula keeps re-pricing the delivery month, its base less the
    # contribution the footnote says it holds, which carries no VAT.
    assert energy.month_indexed
    assert energy.formula_factor == pytest.approx(0.1098 * 1.06 * 10)
    assert energy.formula_base == pytest.approx((0.0387 - 0.0157) * 1.06)
    assert snap.injection is None


def test_a_block_below_its_formula_base_is_no_price() -> None:
    """The myComfort card in Brussels printed 7.01 under every meter where its
    exclusive-night formula base is 6.91, so its block is no longer exactly
    the set of bases, and it billed 4,16 c/kWh where the card means 24,83.
    Solved for the index, every figure of it is negative: the card's monthly
    row is billed instead."""
    text = fixture_text("totalenergies_mycomfort_b_2026-10.pdf", layout=True)
    assert "Compteur Excl. Nuit : 7.01" in text
    assert "+ 7.01 + 7.01 7.01 + 6.91 Formule tarifaire" in text
    assert "24,83 26,83 23,09 23,70 Tarif mensuel\n84,91" in text
    snap = parse_snapshot("totalenergies_mycomfort", text, "brussels")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    for rate, printed in (
        (energy.current, 0.2483),
        (energy.peak, 0.2683),
        (energy.offpeak, 0.2309),
        (energy.exclusive_night, 0.2370),
    ):
        assert rate is not None
        assert rate + snap.taxes.brussels_renewables == pytest.approx(printed)


def test_a_filled_block_is_billed_over_the_estimate() -> None:
    """TotalEnergies filled the block in on its afternoon republication: the
    Brussels card prints 26,43 under "Compteur Simple", the formula at 158,6
    EUR/MWh, beside the 25,34 estimate of its row. The block is the month's
    price and is billed."""
    text = fixture_text(
        "totalenergies_electricite_variable_b_2026-10_filled.pdf", layout=True
    )
    assert "Compteur Simple : 26,43" in text
    assert "25,34 27,34 23,60 24,21 Tarif mensuel" in text
    snap = parse_snapshot("totalenergies_electricite_variable", text, "brussels")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    for rate, printed in (
        (energy.current, 0.2643),
        (energy.peak, 0.2861),
        (energy.offpeak, 0.2453),
        (energy.exclusive_night, 0.2521),
    ):
        assert rate is not None
        assert rate + snap.taxes.brussels_renewables == pytest.approx(printed)


def test_a_row_no_index_can_price_is_refused() -> None:
    """When neither the block nor the row is the formula at a real index the
    card is refused rather than billed: here the row of the Brussels card is
    put below its bases, as a misprint would."""
    text = fixture_text("totalenergies_mycomfort_b_2026-10.pdf", layout=True)
    broken = text.replace(
        "24,83 26,83 23,09 23,70 Tarif mensuel", "7,01 7,01 7,01 6,91 Tarif mensuel"
    )
    assert broken != text
    with pytest.raises(ExtractorError, match="formula at any index"):
        parse_snapshot("totalenergies_mycomfort", broken, "brussels")


def test_october_2026_variable_card_with_the_fee_below_the_rates() -> None:
    """Brussels prints the four rates on the row and the yearly fee alone on
    the next line. Wallonia's Impact does the same with its three bands, one
    energy rate in each."""
    text = fixture_text("totalenergies_electricite_variable_b_2026-10.pdf", layout=True)
    assert "25,34 27,34 23,60 24,21 Tarif mensuel\n94,34" in text
    snap = parse_snapshot("totalenergies_electricite_variable", text, "brussels")
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(94.34)
    assert snap.energy.current + snap.taxes.brussels_renewables == pytest.approx(0.2534)
    assert snap.injection is None

    text = fixture_text("totalenergies_impact_w_2026-10.pdf", layout=True)
    snap = parse_snapshot("totalenergies_impact", text, "wallonia")
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(94.34)
    assert snap.energy.current + snap.taxes.wallonia_renewables == pytest.approx(0.2357)
    assert snap.energy.peak is None
    assert snap.injection is None


@pytest.mark.parametrize(
    ("fixture", "region", "base", "contribution", "printed", "indicative"),
    [
        (
            "totalenergies_mydynamic_v_2026-10.pdf",
            "flanders",
            3.41,
            0.0157,
            0.1937,
            None,
        ),
        (
            "totalenergies_mydynamic_w_2026-10.pdf",
            "wallonia",
            5.40,
            0.0336,
            0.2137,
            0.2262,
        ),
    ],
)
def test_october_2026_dynamic_card_prints_three_meter_columns(
    fixture: str,
    region: str,
    base: float,
    contribution: float,
    printed: float,
    indicative: float | None,
) -> None:
    """The October 2026 myDynamic cards drop the exclusive-night column and
    print "19,37 19,37 19,37 Tarif mensuel" with the yearly fee on the next
    line, and their formula carries the contribution like the rest of the
    range. They offer no feed-in, and do not mention injection at all.

    The contribution in the formula's base carries no VAT. The Wallonia card
    prints its formula at September's 156,41 EUR/MWh as 22,62 c/kWh, which
    only that reading gives; with VAT on the contribution it is 22,82."""
    text = fixture_text(fixture, layout=True)
    assert "injection" not in text.lower()
    snap = parse_snapshot("totalenergies_mydynamic", text, region)
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    assert energy.yearly_fixed_fee == pytest.approx(90.0)
    assert energy.factor == pytest.approx(0.1031 * 1.06 * 10)
    assert energy.base == pytest.approx((base / 100 - contribution) * 1.06)
    assert snap.injection is None
    # At a spot of 0,10 EUR/kWh the hour bills the card's formula with VAT,
    # and the contribution once, without.
    assert energy.factor * 0.1 + energy.base + contribution == pytest.approx(
        (0.1031 * 100 + base - contribution * 100) * 1.06 / 100 + contribution
    )
    assert f"{printed * 100:.2f}".replace(".", ",") in text
    if indicative is not None:
        assert f"Compteur Simple : {indicative * 100:.2f}".replace(".", ",") in text
        assert energy.factor * 0.15641 + energy.base + contribution == pytest.approx(
            indicative, abs=0.00005
        )


def test_a_formula_printed_without_the_contribution_keeps_it_out() -> None:
    """The myEssential card in Brussels says its formulas include the 2,85
    contribution and prints bases without it: its columns solve to one index,
    165 EUR/MWh, only with the contribution left out of the bases, where the
    rest of the range agrees with it in. Taking it out again billed an entry
    with a key 2,85 c/kWh short. The billed rates still lose it."""
    text = fixture_text("totalenergies_myessential_b_2026-10.pdf", layout=True)
    assert "0.11 * BELPEXM_RLP + 3.65" in text
    assert "Compteur Simple : 25,96" in text
    snap = parse_snapshot("totalenergies_myessential", text, "brussels")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    contribution = snap.taxes.brussels_renewables
    assert contribution == pytest.approx(0.0285)
    assert energy.formula_base == pytest.approx(0.0365 * 1.06)
    assert energy.current + contribution == pytest.approx(0.2596)
    columns = (
        (energy.current, energy.formula_factor, energy.formula_base),
        (energy.peak, energy.formula_factor_peak, energy.formula_base_peak),
        (energy.offpeak, energy.formula_factor_offpeak, energy.formula_base_offpeak),
        (
            energy.exclusive_night,
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
        ),
    )
    indices = []
    for rate, factor, base in columns:
        assert rate is not None and factor is not None and base is not None
        indices.append((rate - base) / factor)
    assert max(indices) - min(indices) < 0.001
    assert min(indices) == pytest.approx(0.165, abs=0.001)


def test_from_november_2026_the_formulas_tax_the_contribution() -> None:
    """From November 2026 the formulas bill VAT on the green contribution
    their bases hold, where October's left it out. The December Electricité
    Variable cards print their monthly block at November's index in all three
    regions, 237,8 EUR/MWh, only with the whole base grossed up: read as
    October's, they solve to 238,5 to 239,7, each region apart by its own
    contribution."""
    indices = []
    for letter, region in (("v", "flanders"), ("w", "wallonia"), ("b", "brussels")):
        text = fixture_text(
            f"totalenergies_electricite_variable_{letter}_2026-12.pdf", layout=True
        )
        snap = parse_snapshot("totalenergies_electricite_variable", text, region)
        index = _totalenergies_cards._printed_energy_index(snap.energy)
        assert index is not None
        indices.append(index)
    assert max(indices) - min(indices) <= 0.0002
    assert indices == pytest.approx([0.2378] * 3, abs=0.0002)


def test_from_november_2026_the_dynamic_formula_taxes_the_contribution() -> None:
    """The December myDynamic card in Flanders prints "0.1024 * BELPEXH +
    3.5" before VAT, its 28,99 block at November's 232,9 EUR/MWh and its
    21,34 row at the 162,40 it states, both with VAT on the whole formula,
    the 1,57 contribution included. Read as October's, every hour billed
    0,09 c/kWh short."""
    text = fixture_text("totalenergies_mydynamic_v_2026-12.pdf", layout=True)
    assert "Compteur Simple : 28,99" in text
    assert "21,34 21,34 21,34 Tarif mensuel" in text
    assert "162,40 €/MWh en décembre 2026" in text
    snap = parse_snapshot("totalenergies_mydynamic", text, "flanders")
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    contribution = snap.taxes.flanders_renewables
    assert contribution == pytest.approx(0.0157)
    for index, printed in ((0.2329, 0.2899), (0.1624, 0.2134)):
        assert energy.factor * index + energy.base + contribution == pytest.approx(
            printed, abs=0.0001
        )


def test_an_unfilled_card_is_refused() -> None:
    """The Impact card TotalEnergies served on the morning of 1 October 2026
    was a template repeating its 94,34 yearly fee in all three rate columns,
    and it read as 90,98 c/kWh of energy. A row printing the fee as a rate is
    refused."""
    text = fixture_text("totalenergies_impact_w_2026-10_template.pdf", layout=True)
    assert "94,34 94,34 94,34 Tarif mensuel\n94,34" in text
    with pytest.raises(ExtractorError, match="repeats the yearly fee"):
        parse_snapshot("totalenergies_impact", text, "wallonia")


def test_october_2026_card_with_no_fee_fails_loud() -> None:
    """The October 2026 myDrive card in Wallonia prints its four rates and no
    yearly fee. Four figures could read as Impact's fee and three bands, so
    the caller says how many rates it expects and the card is refused."""
    text = fixture_text("totalenergies_mydrive_w_2026-10.pdf", layout=True)
    assert "22,85 26,00 20,59 22,31 Tarif mensuel" in text
    with pytest.raises(ExtractorError, match="yearly fee"):
        parse_snapshot("totalenergies_mydrive", text, "wallonia")


def test_a_card_billing_the_contribution_apart_keeps_its_rates() -> None:
    """Without the footnote nothing is taken out of the energy leg: the
    April 2026 card prints the contribution in a column of its own."""
    text = fixture_text("totalenergies_mycomfort_fixed_w.pdf", layout=True)
    assert "comprennent la Contribution" not in text
    snap = parse_snapshot("totalenergies_mycomfort_fixed", text, "wallonia")
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1841)
    assert snap.taxes.wallonia_renewables > 0


def test_three_column_consumption_card_fails_loud() -> None:
    # A 3-column static card prints only mono / jour / nuit. The old
    # 4-value regex used \s+ between groups, so it spanned the line break
    # and grabbed the 90,00 yearly fee as the exclusive-night rate
    # (0.90 EUR/kWh) with no error. The row must now end at the line
    # break: too few columns must miss and fail loud here.
    text = fixture_text("totalenergies_mycomfort_fixed_w.pdf", layout=True).replace(
        "17,32 17,13", "17,32\n90,00"
    )
    with pytest.raises(ExtractorError, match="consumption block"):
        parse_snapshot("totalenergies_mycomfort_fixed", text, "wallonia")


def test_mycomfort_variable_uses_realized_monthly_indicative() -> None:
    # Variable cards index monthly: the "Consommation" table row is the
    # Vlaamse-Nutsregulator annual ESTIMATE, while the price actually
    # billed is the realized monthly indicative ("prix mensuels ...
    # BELPEX_M_RLP"). Use the realized block (13,53 / 14,65 / 12,55 /
    # 12,39), not the estimate (15,62 / 16,96 / 14,47 / 14,29).
    snap = parse_snapshot(
        "totalenergies_mycomfort",
        fixture_text("totalenergies_mycomfort_v.pdf", layout=True),
        "flanders",
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1353)
    assert snap.energy.peak == pytest.approx(0.1465)
    assert snap.energy.offpeak == pytest.approx(0.1255)
    assert snap.energy.exclusive_night == pytest.approx(0.1239)
    # Flanders also wraps the cotisation header; the value lives only in
    # the 8th Fluvius column and must still reach the all-in price.
    assert snap.taxes.energy_contribution == pytest.approx(0.002)


def test_non_dynamic_injection_carries_the_belpexm_formula() -> None:
    """The printed 1,12 c€/kWh is the FALLBACK; the formula is the contract.

    The card says which: "Les prix mensuels de l'injection calcules sur base
    de la derniere valeur connue du Belpex_M", and the Impact sibling adds
    "La valeur exacte de l'indice repris dans votre formule n'est connue qu'a
    la fin du mois en cours." So the figure is last month's index.

    This test used to assert factor and base stay None, and its comment
    called that "monthly-indexed" - which is the shape that must carry
    coefficients. It pinned the defect.
    """
    for cid, fixture, region in (
        ("totalenergies_mycomfort", "totalenergies_mycomfort_v.pdf", "flanders"),
        (
            "totalenergies_mycomfort_fixed",
            "totalenergies_mycomfort_fixed_w.pdf",
            "wallonia",
        ),
    ):
        snap = parse_snapshot(cid, fixture_text(fixture, layout=True), region)
        inj = snap.injection
        assert inj is not None, cid
        assert inj.current == pytest.approx(0.0112), cid
        # "0.01881 * BELPEXM - 0.625", c/kWh per EUR/MWh, HTVA and VAT-exempt.
        assert inj.factor == pytest.approx(0.1881), cid
        assert inj.base == pytest.approx(-0.00625), cid
        assert inj.month_indexed is True, cid
        assert inj.spp_indexed is False, cid


def test_the_consumption_index_is_not_mistaken_for_the_injection_one() -> None:
    """The same page prints "0.1099 * BELPEXM_RLP + 2.03" for CONSUMPTION.
    That is a load-profile-weighted index, not the injection one, and the
    only thing keeping them apart is a lookahead. Without it the credit is
    parsed at roughly six times the right coefficient."""
    from custom_components.be_electricity_prices.providers._totalenergies_cards import (
        _MONTH_FORMULA_RE,
    )

    assert _MONTH_FORMULA_RE.search("0.1099 * BELPEXM_RLP + 2.03") is None
    match = _MONTH_FORMULA_RE.search("0.01881 * BELPEXM -0.625")
    assert match is not None
    assert match.group(1) == "0.01881"


def test_impact_parses_as_flat_supplier_energy_with_impact_dso_bands() -> None:
    # TE Impact is a 3-band CWaPE tariff: the supplier energy is flat
    # (Heures PIC/MEDIUM/ECO all equal), the band variation is DSO-side
    # (Tarif IMPACT distribution). It used to fail to parse as a standard
    # variable card; it must now parse with a flat supplier energy and the
    # CWaPE Impact distribution bands (used under dso_tariff_mode=impact).
    snap = parse_snapshot(
        "totalenergies_impact",
        fixture_text("totalenergies_impact_w.pdf", layout=True),
        "wallonia",
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.139)
    # Flat supplier energy: the band split is DSO-side, not supplier-side.
    assert snap.energy.peak is None
    assert snap.energy.offpeak is None
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0147)
    # Impact is the only fixture with a different injection coefficient
    # (0,0228 against 0,01881) and the only one whose formula prints on a
    # single line, so it is where both are pinned.
    assert snap.injection.factor == pytest.approx(0.228)
    assert snap.injection.base == pytest.approx(-0.00625)
    assert snap.injection.month_indexed is True
    dso = next(iter(snap.dsos.values()))
    assert dso.distribution_pic is not None
    assert dso.distribution_medium is not None
    assert dso.distribution_eco is not None


def test_brussels_extracts_sibelga_row() -> None:
    snap = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_b.pdf", layout=True),
        "brussels",
    )
    sibelga = snap.dsos["sibelga"]
    assert sibelga.distribution_single == pytest.approx(0.0996)
    assert sibelga.distribution_offpeak == pytest.approx(0.0753)
    assert sibelga.transport == pytest.approx(0.0227)
    # Metering fee 14.73 + Sibelga <=13kVA power term 50.07 (printed on a
    # separate "Terme de puissance" line; both billed to a residential
    # Brussels connection, no separate capacity charge).
    assert sibelga.data_management_per_year == pytest.approx(14.73 + 50.07)
    # The Brussels card wraps the "Cotisation sur l'énergie" header, so
    # the federal contribution only appears as the 7th SIBELGA column;
    # it must still reach the all-in price (was silently dropped to 0).
    assert snap.taxes.energy_contribution == pytest.approx(0.002)


def test_zero_energy_contribution_is_accepted() -> None:
    # The federal levy fell to zero on 2026-08-01. A card that prints the
    # row with a zero value is reporting a real rate, so it must parse
    # rather than trip the "not found" drift guard.
    text = fixture_text("totalenergies_dynamic_w.pdf", layout=True).replace(
        "Cotisation sur l’énergie 0,20", "Cotisation sur l’énergie 0,00"
    )
    snap = parse_snapshot("totalenergies_mydynamic", text, "wallonia")
    assert snap.taxes.energy_contribution == 0.0


def test_missing_energy_contribution_is_fatal() -> None:
    # A row that is absent altogether is still drift: neither the labelled
    # line nor (in Wallonia) any table fallback exposes the value, so the
    # fetch must fail loud instead of billing a silent zero.
    text = fixture_text("totalenergies_dynamic_w.pdf", layout=True).replace(
        "Cotisation sur l’énergie", "XXX"
    )
    with pytest.raises(ExtractorError, match="energy contribution not found"):
        parse_snapshot("totalenergies_mydynamic", text, "wallonia")


def test_wallonia_dso_carries_full_row() -> None:
    # TotalEnergies's Wallonia rows have 12 numbers; the parser pulls
    # mono / jour / nuit (cols 0-2), data_mgmt (col 7), transport (col 8)
    # and prosumer (col 9) - the IMPACT triplet (cols 4-6) and capacity
    # cols 10-11 aren't surfaced.
    snap = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_w.pdf", layout=True),
        "wallonia",
    )
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1087)
    assert aieg.distribution_peak == pytest.approx(0.1205)
    assert aieg.distribution_offpeak == pytest.approx(0.0666)
    assert aieg.transport == pytest.approx(0.0274)
    assert aieg.data_management_per_year == pytest.approx(19.49)
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(81.03)


@pytest.mark.parametrize(
    ("contract", "may", "month", "other", "row", "night"),
    [
        pytest.param(
            "totalenergies_mycomfort",
            "totalenergies_mycomfort_w_2026-05.pdf",
            "mai 2026",
            ("totalenergies_mycomfort_fixed", "totalenergies_mycomfort_fixed_w.pdf"),
            "10,87 12,05 {} 6,66",
            0.0666,
            id="household",
        ),
        pytest.param(
            "totalenergies_pro_procomfort",
            "totalenergies_pro_procomfort_w_2026-05_nl.pdf",
            "mei 2026",
            (
                "totalenergies_pro_procomfort_fixed",
                "totalenergies_pro_procomfort_fixed_w_2026-06_nl.pdf",
            ),
            "10,25 11,37 {} 6,29",
            0.0629,
            id="professional, in Dutch",
        ),
    ],
)
def test_the_night_rate_of_aieg_misprinted_in_may_2026_is_put_right(
    contract: str, may: str, month: str, other: tuple[str, str], row: str, night: float
) -> None:
    """Every Walloon card of May 2026 prints AIEG's day rate again as its
    night one. The regulator set 6,28576 c/kWh excluding VAT for the night and
    the night circuit alike, which the same row prints for the circuit, and
    the cards of April and June print for both: the row is theirs then.
    Another month, another figure and another area are read as they print."""

    def network(contract_id: str, text: str) -> dict[str, DsoOverlay]:
        return dict(parse_snapshot(contract_id, text, "wallonia").dsos)

    text = fixture_text(may, layout=True)
    day = row.split()[1]
    printed = row.format(day)
    assert f"AIEG {printed}" in text and month in text
    read = network(contract, text)
    assert read["aieg"].distribution_offpeak == pytest.approx(night)
    beside = network(other[0], fixture_text(other[1], layout=True))
    assert read["aieg"] == beside["aieg"]

    ex_vat = 1.0 if contract.startswith("totalenergies_pro") else 1.06
    assert night == pytest.approx(0.0628576 * ex_vat, abs=5e-5)

    as_printed = to_float(day) / 100.0
    for changed, rate in (
        (text.replace(month, month.replace("2026", "2027")), as_printed),
        (text.replace(printed, row.format("6,40")), 0.064),
        (text.replace(printed, row.format("12,06")), 0.1206),
    ):
        assert changed != text
        assert network(contract, changed)["aieg"].distribution_offpeak == (
            pytest.approx(rate)
        )
    # AIESH's row under AIEG's figures.
    swapped = text.replace("AIEG ", "XXXX ").replace("AIESH ", "AIEG ")
    swapped = swapped.replace("XXXX ", "AIESH ")
    assert network(contract, swapped)["aiesh"].distribution_offpeak == (
        pytest.approx(as_printed)
    )


def test_flanders_dso_includes_transport_in_distribution() -> None:
    # Flanders rows print distribution that already include transport
    # (same convention as Engie/Luminus/Mega Flanders), so transport=0
    # and the c€/kWh value lands in distribution_single.
    snap = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_v.pdf", layout=True),
        "flanders",
    )
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.transport == 0.0
    assert antwerpen.distribution_single == pytest.approx(0.0535)
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(52.37)
    assert antwerpen.data_management_per_year == pytest.approx(18.92)


def test_taxes_split_correctly_per_region() -> None:
    w = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_w.pdf", layout=True),
        "wallonia",
    )
    v = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_v.pdf", layout=True),
        "flanders",
    )
    b = parse_snapshot(
        "totalenergies_mydynamic",
        fixture_text("totalenergies_dynamic_b.pdf", layout=True),
        "brussels",
    )
    # Federal excise (rounded to 2 decimals on TotalEnergies cards).
    assert w.taxes.federal_excise == pytest.approx(0.0503)
    assert v.taxes.federal_excise == pytest.approx(0.0503)
    assert b.taxes.federal_excise == pytest.approx(0.0503)
    # Wallonia: green energy + connection fee.
    assert w.taxes.wallonia_renewables == pytest.approx(0.032)
    assert w.taxes.region_connection_fee == pytest.approx(0.0007)
    # Flanders: green + cogen merged on one line.
    assert v.taxes.flanders_renewables == pytest.approx(0.0157)
    assert v.taxes.region_connection_fee == 0.0
    # Brussels: brussels_renewables only.
    assert b.taxes.brussels_renewables == pytest.approx(0.0285)
    assert b.taxes.flanders_renewables == 0.0
    assert b.taxes.wallonia_renewables == 0.0


def test_unknown_contract_raises() -> None:
    async def _run() -> None:
        with pytest.raises(ExtractorError, match="unknown TotalEnergies contract"):
            await EXTRACTORS["totalenergies"].fetch(None, "bogus", "wallonia")  # type: ignore[arg-type]

    asyncio.run(_run())


def test_unknown_region_raises() -> None:
    async def _run() -> None:
        with pytest.raises(ExtractorError, match="unknown region"):
            await EXTRACTORS["totalenergies"].fetch(
                None,  # type: ignore[arg-type]
                "totalenergies_mydynamic",
                "atlantis",
            )

    asyncio.run(_run())


def test_impact_preselects_the_incitative_network_mode() -> None:
    """TE Impact prints ONLY the CWaPE PIC/MEDIUM/ECO columns for supplier
    energy, and its footnote describes the incitative tariff outright. Mega
    and OCTA+ register their Impact products as tou_impact and are
    auto-selected on that; TE registers its as "variable", so the gate never
    fired and the user was offered bi_horaire pre-selected.

    Accepting that costs a 3500 kWh ORES household about EUR 29/yr on a bi
    meter and EUR 113 on a mono one, partly because the incitative
    configuration also exempts the Walloon terme fixe.

    Pre-selected, not forced: unlike the Mega and OCTA+ cards, the TE one
    states only that a communicating digital meter is required, so a holder on
    the standard configuration exists and forcing would under-bill them by the
    same amount the other way.
    """
    from custom_components.be_electricity_prices.flow_schemas import (
        _dso_tariff_mode_schema,
    )

    assert (
        _dso_tariff_mode_schema({"contract": "totalenergies_impact"})({})[
            "dso_tariff_mode"
        ]
        == "impact"
    )
    # A sibling product is unaffected.
    assert (
        _dso_tariff_mode_schema({"contract": "totalenergies_mycomfort"})({})[
            "dso_tariff_mode"
        ]
        == "bi_horaire"
    )
    # And a stored answer still wins, so the question is a question.
    assert (
        _dso_tariff_mode_schema(
            {"contract": "totalenergies_impact", "dso_tariff_mode": "bi_horaire"}
        )({})["dso_tariff_mode"]
        == "bi_horaire"
    )


def test_variable_cards_carry_the_delivery_month_formula() -> None:
    """The printed row is an indicative at LAST month's index.

    The card says so beside it: "les prix mensuels calcules sur base de la
    derniere valeur connue du BELPEX_M_RLP (du mois precedent)". The formula
    in the table above indexes on the DELIVERY month, which is what an entry
    with an ENTSO-E key should be billed on; the printed row stays as the
    keyless fallback.

    The table flattens into two lines, four factors on the first and four
    bases on the second, one column per meter reading. Verified by inverting
    each column against its own printed rate: all four solve to the same
    index to within 0,3 EUR/MWh, which four independent columns only do when
    the pairing is right.
    """
    block = (
        "Consommation**\nTarif mensuel\n18,00 19,61 16,60 17,29\n100,00 1,57\n"
        "0.1099 * 0.1212 * 0.1 * BELPEXM_RLP + 0.1056 * Formule tarifaire\n"
        "BELPEXM_RLP + 2.26 BELPEXM_RLP + 2.26 2.26 BELPEXM_RLP + 2.16\n"
    )
    pairs = _consumption_month_formula(block)
    assert pairs == [(0.1099, 2.26), (0.1212, 2.26), (0.1, 2.26), (0.1056, 2.16)]

    # Each column solves to the same index against its own printed rate.
    printed = (0.1800, 0.1961, 0.1660, 0.1729)
    implied = [
        (printed[i] * 100 - base) / factor for i, (factor, base) in enumerate(pairs)
    ]
    assert max(implied) - min(implied) < 1.0

    # Impact prints the one formula its energy leg has once per CWaPE band,
    # and means it once.
    impact = (
        "Heures PIC Heures MEDIUM Heures ECO\nConsommation**\nTarif mensuel\n"
        "14,77 14,77 14,77\n100,00 3,26\n"
        "0.1099 * BELPEXM_RLP + 2.33 0.1099 * BELPEXM_RLP + 2.33 "
        "0.1099 * BELPEXM_RLP + 2.33 Formule tarifaire\n"
    )
    assert _consumption_month_formula(impact) == [(0.1099, 2.33)]

    # A layout this cannot read leaves the card on its printed row rather
    # than billing a half-read formula. One pair is the four-column card with
    # one column read, not Impact, so it stays refused.
    assert _consumption_month_formula("no formula here") is None
    assert _consumption_month_formula("0.1099 * BELPEXM_RLP + 2.26") is None
    assert (
        _consumption_month_formula(
            "0.1099 * BELPEXM_RLP + 2.26 0.1212 * BELPEXM_RLP + 2.26"
        )
        is None
    )


def test_the_month_formula_resolves_to_what_the_card_prints() -> None:
    """The formula has to land on the card's own printed rate, not near it.

    The PDF yields c EUR/kWh excluding VAT from an index in EUR/MWh, while
    the engine holds spots in EUR/kWh, so the factor carries a thousand and a
    hundred and the VAT: exactly what the dynamic branch of the same file
    already states. Dividing both halves by 100 instead left the factor a
    thousand times too small and dropped the VAT, resolving the mono column to
    0,02275 EUR/kWh against a printed 0,18140. That is about 555 EUR a year
    at 3500 kWh, and it reached any variable entry carrying an ENTSO-E key.

    Parsing the pair correctly is not enough to catch that, which is why this
    asserts the RESOLVED rate. The card's own printed row is the ground truth:
    it is that formula evaluated at the last known index, so resolving the
    formula at the index the row implies must return the row.
    """
    text = fixture_text("totalenergies_mycomfort_v.pdf", layout=True)
    energy = parse_snapshot("totalenergies_mycomfort", text, "flanders", "t://").energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True

    # The index the printed mono rate implies, in EUR/kWh as the engine holds
    # spots. Everything else on the card must resolve at that same index.
    assert energy.formula_factor is not None and energy.formula_base is not None
    index = (energy.current - energy.formula_base) / energy.formula_factor

    for printed, factor, base in (
        (energy.current, energy.formula_factor, energy.formula_base),
        (energy.peak, energy.formula_factor_peak, energy.formula_base_peak),
        (energy.offpeak, energy.formula_factor_offpeak, energy.formula_base_offpeak),
        (
            energy.exclusive_night,
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
        ),
    ):
        assert printed is not None and factor is not None and base is not None
        assert factor * index + base == pytest.approx(printed, abs=2e-4)

    # And the resolved rate is a plausible Belgian energy leg. A unit slip of
    # the kind this test exists for lands three orders of magnitude out, so
    # the bound is sized on that and leaves every real tariff alone.
    resolved = energy.formula_factor * index + energy.formula_base
    assert 0.05 <= resolved <= 0.60


@pytest.mark.parametrize(
    ("fixture", "contract", "region"),
    [
        ("totalenergies_mycomfort_v.pdf", "totalenergies_mycomfort", "flanders"),
        ("totalenergies_impact_w.pdf", "totalenergies_impact", "wallonia"),
    ],
)
def test_the_month_formula_resolves_on_the_columns_blend(
    fixture: str, contract: str, region: str
) -> None:
    """The card's BELPEXM_RLP weights by "la moyenne arithmétique des profils
    de consommations RLP ... de tous les gestionnaires de réseau", every DSO
    column alike. This myComfort card's monthly rates solve to a March 2026
    index of 97,64 EUR/MWh: the columns blend gives 97,41 hourly and 97,64 by
    quarter hour, the distinct one 96,85. Both shapes of the formula, four
    meter columns and Impact's one pair, carry it."""
    text = fixture_text(fixture, layout=True)
    energy = parse_snapshot(contract, text, region, "t://").energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and energy.rlp_indexed
    assert energy.rlp_blend == "columns"


def test_a_dutch_card_reads_as_its_french_edition() -> None:
    """The October 2026 myComfort card for Wallonia was served in Dutch at its
    French address. Every figure below is the card's own: the realised prices
    and the formula base less the 3,36 green contribution they include."""
    text = fixture_text("totalenergies_mycomfort_w_2026-10_nl.pdf", layout=True)
    snap = parse_snapshot("totalenergies_mycomfort", text, "wallonia", "t://")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert snap.publication_label == "octobre 2026"
    assert energy.yearly_fixed_fee == pytest.approx(90.0)
    assert energy.current == pytest.approx(0.2181)
    assert energy.peak == pytest.approx(0.2397)
    assert energy.offpeak == pytest.approx(0.1992)
    assert energy.exclusive_night == pytest.approx(0.2062)
    assert energy.formula_factor == pytest.approx(0.1096 * 10.6)
    assert energy.formula_base == pytest.approx((5.88 - 3.36) * 1.06 / 100)
    # The contribution carries no VAT, so every column solves to September's
    # index, 164,7 EUR/MWh. With VAT on it they spread from 162,8 to 163,1.
    columns = (
        (energy.current, energy.formula_factor, energy.formula_base),
        (energy.peak, energy.formula_factor_peak, energy.formula_base_peak),
        (energy.offpeak, energy.formula_factor_offpeak, energy.formula_base_offpeak),
        (
            energy.exclusive_night,
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
        ),
    )
    for rate, factor, base in columns:
        assert rate is not None and factor is not None and base is not None
        assert (rate - base) / factor == pytest.approx(0.1647, abs=0.0001)
    assert snap.taxes.wallonia_renewables == pytest.approx(0.0336)
    assert snap.taxes.federal_excise == pytest.approx(0.0488)
    assert snap.taxes.energy_contribution == pytest.approx(0.002)
    assert snap.taxes.region_connection_fee == pytest.approx(0.0007)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    assert snap.dsos["ores"].distribution_single == pytest.approx(0.1198)
    assert snap.dsos["ores"].data_management_per_year == pytest.approx(14.10)


def test_a_dutch_card_reads_the_flemish_energy_fund() -> None:
    """The Dutch myEssential card stands in for the French one in Flanders
    since October 2026 and prints the energy fund under its own label. The
    card says 0,00 today, so the figure below is not the card's: it is there
    to show a non-zero amount is read rather than dropped."""
    text = in_french(
        "Bijdragen energiefonds (Vlaamse Gewest)* €/maand\n"
        "Hoofdverblijfplaats met sociaal tarief 0,00\n"
        "Hoofdverblijfplaats zonder sociaal tarief 1,23\n"
        "Tweede verblijfplaats 10,07\n"
    )
    assert _extract_energy_fund(text) == pytest.approx(1.23)


@pytest.mark.parametrize(
    ("contract", "region", "error"),
    [
        ("totalenergies_myessential", "wallonia", "is not myEssential Variabel"),
        ("totalenergies_mycomfort_fixed", "wallonia", "is not myComfort Vast"),
        ("totalenergies_mycomfort", "flanders", "is not the flanders"),
    ],
)
def test_a_dutch_card_for_another_product_or_region_is_refused(
    contract: str, region: str, error: str
) -> None:
    """TotalEnergies' October 2026 uploads put cards at the wrong address, and
    a card sharing the layout would parse. Its title and region line decide."""
    text = fixture_text("totalenergies_mycomfort_w_2026-10_nl.pdf", layout=True)
    with pytest.raises(ExtractorError, match=error):
        parse_snapshot(contract, text, region, "t://")


@pytest.mark.parametrize(
    ("fixture", "contract", "region", "error"),
    [
        (
            "totalenergies_myessential_b_2026-10.pdf",
            "totalenergies_electricite_variable",
            "brussels",
            "is not Electricité Variable",
        ),
        (
            "totalenergies_mycomfort_fixed_w.pdf",
            "totalenergies_mycomfort",
            "wallonia",
            "is not myComfort Variable",
        ),
        (
            "totalenergies_mycomfort_v.pdf",
            "totalenergies_mycomfort_fixed",
            "flanders",
            "is not myComfort Fixe",
        ),
        (
            "totalenergies_mycomfort_v.pdf",
            "totalenergies_mycomfort",
            "brussels",
            "is not the brussels",
        ),
    ],
)
def test_a_french_card_for_another_product_or_region_is_refused(
    fixture: str, contract: str, region: str, error: str
) -> None:
    """The French addresses get the Dutch ones' check. myEssential's card at
    the Electricité Variable address parsed and billed its 35 EUR fee where
    the product charges 100, and the label "myComfort" alone would let the
    myComfort Fixe card through."""
    text = fixture_text(fixture, layout=True)
    with pytest.raises(ExtractorError, match=error):
        parse_snapshot(contract, text, region, "t://")


def test_the_dutch_card_stands_in_for_a_french_one_that_does_not_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In October 2026 the French address of myComfort Fixe in Brussels served
    the injection card while the Dutch one served the right card. Here the
    French address serves a page nothing reads and the Dutch one the October
    myComfort card for Wallonia."""
    from custom_components.be_electricity_prices.providers import totalenergies

    dutch = fixture_text("totalenergies_mycomfort_w_2026-10_nl.pdf", layout=True)
    asked: list[str] = []

    async def text(_session: object, url: str) -> str:
        asked.append(url)
        if "INJECTION_" in url:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return dutch if url.endswith("_NL.pdf") else "Carte tarifaire Injection"

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", text)
    snap = asyncio.run(
        totalenergies.fetch(None, "totalenergies_mycomfort", "wallonia")  # type: ignore[arg-type]
    )
    assert [url.rsplit("/", 1)[1] for url in asked] == [
        "MYCOMFORT_ELECTRICITY_WAL_FR.pdf",
        "MYCOMFORT_ELECTRICITY_WAL_NL.pdf",
        "INJECTION_MYCOMFORT_ELECTRICITY_WAL_FR.pdf",
        "INJECTION_MYCOMFORT_ELECTRICITY_WAL_NL.pdf",
    ]
    assert snap.source_url.endswith("MYCOMFORT_ELECTRICITY_WAL_NL.pdf")
    assert snap.energy.yearly_fixed_fee == pytest.approx(90.0)


def test_the_french_error_stands_when_the_dutch_card_fails_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Dutch Flemish address of myComfort served myComfort Vast in October
    2026. A Dutch card for another product is refused, and the error reported
    is the French card's."""
    from custom_components.be_electricity_prices.providers import totalenergies

    dutch = fixture_text("totalenergies_mycomfort_w_2026-10_nl.pdf", layout=True)

    async def text(_session: object, url: str) -> str:
        return dutch if url.endswith("_NL.pdf") else "Carte tarifaire Injection"

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", text)
    with pytest.raises(ExtractorError, match="is not myEssential Variable"):
        asyncio.run(
            totalenergies.fetch(None, "totalenergies_myessential", "wallonia")  # type: ignore[arg-type]
        )


def test_a_dutch_card_that_did_not_arrive_is_reported_as_such(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout at the Dutch address says nothing about the French card's
    layout. Reporting the French parse error raised the extractor_failed card
    on the first blip; the network error lets the coordinator wait it out."""
    from custom_components.be_electricity_prices.providers import totalenergies
    from custom_components.be_electricity_prices.providers._pdf import (
        is_transient_fetch_error,
    )

    async def text(_session: object, url: str) -> str:
        if url.endswith("_NL.pdf"):
            raise ExtractorError(f"network error fetching {url}: TimeoutError")
        return "Carte tarifaire Injection"

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", text)
    with pytest.raises(ExtractorError) as caught:
        asyncio.run(
            totalenergies.fetch(None, "totalenergies_mycomfort_fixed", "brussels")  # type: ignore[arg-type]
        )
    assert is_transient_fetch_error(str(caught.value))
    assert "MYCOMFORT-FIXED_ELECTRICITY_BXL_NL.pdf" in str(caught.value)


def _feed_in(fixture: str, contract: str, region: str) -> InjectionRates | None:
    from custom_components.be_electricity_prices.providers.totalenergies import (
        parse_injection_card,
    )

    leg, _month = parse_injection_card(
        contract, fixture_text(fixture, layout=True), region
    )
    return leg


def test_the_feed_in_card_carries_the_october_2026_credit() -> None:
    """Since October 2026 the product cards print no feed-in block, and the
    offer is on a card of its own beside each: "0.02151 * BELPEXM -0.625" with
    2,74 c/kWh as the month's figure on myComfort in Flanders. The fixed
    products take the same "Injection Variable" offer their cards printed
    until September."""
    leg = _feed_in(
        "totalenergies_injection_mycomfort_v_2026-10.pdf",
        "totalenergies_mycomfort",
        "flanders",
    )
    assert leg is not None
    assert leg.current == pytest.approx(0.0274)
    assert leg.factor == pytest.approx(0.2151)
    assert leg.base == pytest.approx(-0.00625)
    assert leg.month_indexed
    assert leg == _feed_in(
        "totalenergies_injection_mycomfort_v_2026-10.pdf",
        "totalenergies_mycomfort_fixed",
        "flanders",
    )


def test_the_dynamic_feed_in_card_keeps_the_hourly_formula() -> None:
    """myDynamic's feed-in card prints 10,92 as its estimate and 14,34 as the
    month's figure; the hour's BELPEXH formula is what is billed."""
    leg = _feed_in(
        "totalenergies_injection_mydynamic_w_2026-10.pdf",
        "totalenergies_mydynamic",
        "wallonia",
    )
    assert leg is not None
    assert (leg.factor, leg.base) == pytest.approx((1.0, -0.013))
    assert not leg.month_indexed
    # The variable offer is not the dynamic one, nor another region's.
    with pytest.raises(ExtractorError, match="is not Injection Variable"):
        _feed_in(
            "totalenergies_injection_mydynamic_w_2026-10.pdf",
            "totalenergies_mycomfort",
            "wallonia",
        )
    with pytest.raises(ExtractorError, match="is not the brussels"):
        _feed_in(
            "totalenergies_injection_mydynamic_w_2026-10.pdf",
            "totalenergies_mydynamic",
            "brussels",
        )


def test_a_dutch_feed_in_card_reads_as_its_french_edition() -> None:
    from custom_components.be_electricity_prices.providers.totalenergies import (
        parse_injection_card,
    )

    french = parse_injection_card(
        "totalenergies_electricite_fixe",
        fixture_text(
            "totalenergies_injection_electricite_fixe_v_2026-09.pdf", layout=True
        ),
        "flanders",
    )
    dutch = parse_injection_card(
        "totalenergies_electricite_fixe",
        fixture_text(
            "totalenergies_injection_electricite_fixe_v_2026-10_nl.pdf", layout=True
        ),
        "flanders",
    )
    assert french[1] == "septembre 2026"
    assert dutch[1] == "octobre 2026"
    assert dutch[0] == french[0]
    leg = _feed_in(
        "totalenergies_injection_mydynamic_v_2026-10_nl.pdf",
        "totalenergies_mydynamic",
        "flanders",
    )
    assert leg is not None
    assert (leg.factor, leg.base) == pytest.approx((1.0, -0.013))


def _serve(cards: dict[str, str]) -> object:
    async def text(_session: object, url: str) -> str:
        name = url.rsplit("/", 1)[1]
        if name not in cards:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return fixture_text(cards[name], layout=True)

    return text


_FIXE_V = "totalenergies_electricite_fixe_v_2026-10.pdf"


@pytest.mark.parametrize(
    ("cards", "label"),
    [
        (
            {
                "INJECTION_ELECTRICITE-FIXE_ELECTRICITY_VL_FR.pdf": (
                    "totalenergies_injection_electricite_fixe_v_2026-09.pdf"
                ),
                "INJECTION_ELECTRICITE-FIXE_ELECTRICITY_VL_NL.pdf": (
                    "totalenergies_injection_electricite_fixe_v_2026-10_nl.pdf"
                ),
            },
            "NL",
        ),
        (
            {
                "INJECTION_ELECTRICITE-FIXE_ELECTRICITY_VL_FR.pdf": (
                    "totalenergies_injection_electricite_fixe_v_2026-09.pdf"
                ),
            },
            "FR",
        ),
    ],
    ids=["the-month-s-dutch-edition", "an-older-card-over-none"],
)
def test_fetch_reads_the_feed_in_card_beside_the_tariff_card(
    monkeypatch: pytest.MonkeyPatch, cards: dict[str, str], label: str
) -> None:
    """The October 2026 cards credited no export at all. On 5 October the
    French feed-in card of Electricité Fixe in Flanders still said September
    and its Dutch edition October: the edition of the tariff card's month is
    read, and the older card rather than none when it is all there is."""
    from custom_components.be_electricity_prices.providers import totalenergies

    asked: list[str] = []
    serve = _serve({"ELECTRICITE-FIXE_ELECTRICITY_VL_FR.pdf": _FIXE_V, **cards})

    async def text(session: object, url: str) -> str:
        asked.append(url.rsplit("_", 1)[1])
        return await serve(session, url)  # type: ignore[operator, no-any-return]

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", text)
    snap = asyncio.run(
        totalenergies.fetch(None, "totalenergies_electricite_fixe", "flanders")  # type: ignore[arg-type]
    )
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0274)
    assert snap.injection.factor == pytest.approx(0.2151)
    assert snap.injection.month_indexed
    assert asked == ["FR.pdf", "FR.pdf", "NL.pdf"]


def test_no_feed_in_card_leaves_no_feed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.be_electricity_prices.providers import totalenergies

    monkeypatch.setattr(
        totalenergies,
        "fetch_pdf_text_layout",
        _serve({"ELECTRICITE-FIXE_ELECTRICITY_VL_FR.pdf": _FIXE_V}),
    )
    snap = asyncio.run(
        totalenergies.fetch(None, "totalenergies_electricite_fixe", "flanders")  # type: ignore[arg-type]
    )
    assert snap.injection is None


def test_a_feed_in_card_that_did_not_arrive_fails_the_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout on the feed-in card keeps the snapshot already held rather
    than storing one that credits nothing."""
    from custom_components.be_electricity_prices.providers import totalenergies

    card = fixture_text(_FIXE_V, layout=True)

    async def text(_session: object, url: str) -> str:
        if "INJECTION_" in url:
            raise ExtractorError(f"network error fetching {url}: TimeoutError")
        return card

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", text)
    with pytest.raises(ExtractorError, match="network error"):
        asyncio.run(
            totalenergies.fetch(None, "totalenergies_electricite_fixe", "flanders")  # type: ignore[arg-type]
        )


def test_the_probe_covers_the_feed_in_card(monkeypatch: pytest.MonkeyPatch) -> None:
    """The feed-in card is uploaded on its own; a key off the tariff card alone
    kept a snapshot without its new feed-in until the tariff card next moved."""
    from custom_components.be_electricity_prices.providers import totalenergies

    keys = {
        "MYCOMFORT_ELECTRICITY_VL_FR.pdf": "a",
        "INJECTION_MYCOMFORT_ELECTRICITY_VL_FR.pdf": "b",
    }

    async def head(_session: object, url: str) -> str | None:
        return keys.get(url.rsplit("/", 1)[1])

    def probe() -> str | None:
        return asyncio.run(
            totalenergies.probe(None, "totalenergies_mycomfort", "flanders")  # type: ignore[arg-type]
        )

    monkeypatch.setattr(totalenergies, "head_freshness_key", head)
    first = probe()
    keys["INJECTION_MYCOMFORT_ELECTRICITY_VL_FR.pdf"] = "c"
    assert first is not None
    assert probe() not in (None, first)


def test_a_withdrawn_product_is_read_off_its_last_month_s_kept_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """myDrive was last published for November 2026 (issue #204), and on 15
    December its live address still served that card. The copies kept of
    November are read, never the live address, which could be given any
    other card. A copy gone is a missing card, on which the coordinator keeps
    the last card it read, and the probe asks nothing."""
    from custom_components.be_electricity_prices.providers import totalenergies
    from custom_components.be_electricity_prices.providers._pdf import (
        is_missing_card_error,
    )

    asked: list[str] = []
    serve = _serve(
        {
            "2026_11_MYDRIVE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_mydrive_v_2026-11.pdf"
            ),
            "2026_11_INJECTION_MYDRIVE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_injection_mydrive_v_2026-11.pdf"
            ),
        }
    )

    async def text(session: object, url: str) -> str:
        asked.append(url.removeprefix(_KEPT))
        return await serve(session, url)  # type: ignore[operator, no-any-return]

    async def head(_session: object, url: str) -> str | None:
        raise AssertionError(f"{url} is asked")

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", text)
    monkeypatch.setattr(totalenergies, "head_freshness_key", head)
    contract = "totalenergies_mydrive"
    snap = asyncio.run(totalenergies.fetch(None, contract, "flanders"))  # type: ignore[arg-type]
    assert snap.publication_label == "novembre 2026"
    assert snap.source_url == _KEPT + "2026_11_MYDRIVE_ELECTRICITY_VL_FR.pdf"
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.3187)
    assert snap.injection.base == pytest.approx(-0.00502)
    assert asked == [
        "2026_11_MYDRIVE_ELECTRICITY_VL_FR.pdf",
        "2026_11_INJECTION_MYDRIVE_ELECTRICITY_VL_FR.pdf",
    ]
    with pytest.raises(ExtractorError) as gone:
        asyncio.run(totalenergies.fetch(None, contract, "brussels"))  # type: ignore[arg-type]
    assert is_missing_card_error(str(gone.value))
    assert not any(url.startswith("latest/") for url in asked)
    probe = totalenergies.probe(None, contract, "flanders")  # type: ignore[arg-type]
    assert asyncio.run(probe) == "withdrawn 2026-12-01"
    withdrawn = {
        c.id: c.withdrawn
        for c in EXTRACTORS["totalenergies"].contracts
        if c.withdrawn is not None
    }
    assert withdrawn == {
        "totalenergies_impact": date(2026, 12, 1),
        "totalenergies_mydrive": date(2026, 12, 1),
    }


async def test_a_withdrawn_product_s_last_month_settles_on_mycomfort_s_next_cards(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """myDrive's last card is of November 2026 and no December card of its
    own will come, so November settles on myComfort's December cards, printed
    at the same BELPEX_M_RLP as the rest of the range, 237,8 EUR/MWh
    ((31,18 / 1,06 - 3,97) / 0,107), and with its feed-in at the same Belpex_M,
    232,7 ((6,80 + 0,5) / 0,03137). myDrive's own formulas are kept."""
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
    )

    serve = _serve(
        {
            "2026_11_MYDRIVE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_mydrive_v_2026-11.pdf"
            ),
            "2026_11_INJECTION_MYDRIVE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_injection_mydrive_v_2026-11.pdf"
            ),
            "MYCOMFORT_ELECTRICITY_VL_FR.pdf": "totalenergies_mycomfort_v_2026-12.pdf",
            "INJECTION_MYCOMFORT_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_injection_mycomfort_v_2026-12.pdf"
            ),
            "ELECTRICITE-VARIABLE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_electricite_variable_v_2026-12.pdf"
            ),
        }
    )
    asked: list[str] = []

    async def text(session: object, url: str) -> str:
        asked.append(url.removeprefix(_KEPT))
        return await serve(session, url)  # type: ignore[operator, no-any-return]

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", text)
    freezer.move_to("2026-12-15 12:00:00+01:00")
    session: Any = None
    contract, november = "totalenergies_mydrive", date(2026, 11, 1)
    held = await totalenergies.fetch_for_month(session, contract, "flanders", november)
    assert held is not None and held.publication_label == "novembre 2026"
    assert isinstance(held.energy, VariableRates) and held.injection is not None
    settled = await totalenergies.settle_month(
        session, contract, "flanders", november, held
    )
    assert is_settled(settled) and not settled.provisional
    assert isinstance(settled.energy, VariableRates)
    assert settled.energy.index_realised == pytest.approx(0.2378, abs=1e-4)
    assert settled.energy.formula_factor == held.energy.formula_factor
    assert settled.energy.formula_base == held.energy.formula_base
    assert settled.injection is not None
    assert settled.injection.index_realised == pytest.approx(0.2327, abs=1e-4)
    assert settled.injection.factor == held.injection.factor
    assert not any("MYDRIVE" in url for url in asked if not url.startswith("2026_11_"))


async def test_a_withdrawn_product_s_last_month_settles_while_its_card_is_held(
    hass: Any, monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """In December 2026 the card held for a myDrive entry is November's, its
    last, which ends before the month after it. That held November back as
    the estimate it printed until January, though myComfort's December cards
    it settles on were out: it settles now."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.snapshot_months import (
        ArchivedCard,
        month_card,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_snapshots,
        _SharedSnapshot,
    )

    serve = _serve(
        {
            "2026_11_MYDRIVE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_mydrive_v_2026-11.pdf"
            ),
            "2026_11_INJECTION_MYDRIVE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_injection_mydrive_v_2026-11.pdf"
            ),
            "MYCOMFORT_ELECTRICITY_VL_FR.pdf": "totalenergies_mycomfort_v_2026-12.pdf",
            "INJECTION_MYCOMFORT_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_injection_mycomfort_v_2026-12.pdf"
            ),
            "ELECTRICITE-VARIABLE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_electricite_variable_v_2026-12.pdf"
            ),
        }
    )
    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", serve)
    freezer.move_to("2026-12-15 12:00:00+01:00")
    contract = "totalenergies_mydrive"
    held = await totalenergies.fetch(None, contract, "flanders")  # type: ignore[arg-type]
    github = AsyncMock(
        return_value=ArchivedCard(snapshot=held, read_by_ocr=False, captured_live=True)
    )
    shared = _shared_snapshots(hass)
    shared["totalenergies", contract, "flanders"] = _SharedSnapshot(
        snapshot=held, fetched_at=dt_util.utcnow()
    )
    try:
        with patch.object(snapshot_months, "_archived_card_from_github", github):
            out = await month_card(
                hass,
                MagicMock(),
                EXTRACTORS["totalenergies"],
                contract,
                "flanders",
                date(2026, 11, 1),
            )
    finally:
        shared.clear()
    assert out is not None and not out.provisional
    assert isinstance(out.energy, VariableRates)
    assert out.energy.index_realised == pytest.approx(0.2378, abs=1e-4)


def test_discover_counts_a_feed_in_card_as_its_product(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing links a feed-in card per product since October 2026. The
    prefix is not a product, and a product listed only through its feed-in
    card is still one."""
    from custom_components.be_electricity_prices.providers import totalenergies

    listing = (
        '<a href="/tariff-card/latest/MYCOMFORT_ELECTRICITY_VL_FR.pdf">a</a>'
        '<a href="/tariff-card/latest/INJECTION_MYCOMFORT_ELECTRICITY_VL_FR.pdf">b</a>'
        '<a href="/tariff-card/latest/INJECTION_NEWPRODUCT_ELECTRICITY_WAL_FR.pdf">c</a>'
    )

    async def fetch_text(_session: object, _url: str) -> str:
        return listing

    monkeypatch.setattr(totalenergies, "fetch_text", fetch_text)
    found = asyncio.run(totalenergies.discover(None))  # type: ignore[arg-type]
    assert found == {"MYCOMFORT", "NEWPRODUCT"}


def test_the_pre_august_excise_tiers_are_read_into_bands() -> None:
    """The card prints four excise tiers until July 2026 (5,03 / 5,03 / 4,82 /
    4,75) and only the first was read, so a household above 20.000 kWh was
    billed the 0-3.000 rate on every kWh."""
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_excise_band,
    )

    snap = parse_snapshot(
        "totalenergies_mycomfort",
        fixture_text("totalenergies_mycomfort_v.pdf", layout=True),
        "flanders",
    )
    bands = snap.taxes.federal_excise_bands
    assert bands is not None
    assert [x for band in bands for x in band] == pytest.approx(
        [3000.0, 0.0503, 20000.0, 0.0503, 50000.0, 0.0482, 1000000.0, 0.0475]
    )
    blended = resolve_excise_band(snap, 50000.0).taxes.federal_excise
    assert blended == pytest.approx((20000 * 0.0503 + 30000 * 0.0482) / 50000)


def test_a_flat_excise_table_is_one_rate() -> None:
    """The October 2026 card prints the same 4,88 in every tier: one rate, so
    the card is not banded and the law's 4,876 still replaces its rounding."""
    snap = parse_snapshot(
        "totalenergies_electricite_variable",
        fixture_text("totalenergies_electricite_variable_v_2026-10.pdf", layout=True),
        "flanders",
    )
    assert snap.taxes.federal_excise_bands is None


def test_an_excise_table_from_0_to_20000_kwh_is_read() -> None:
    """The law of 25 October 2026 set the household excise as one rate over
    tranches from 0 to 20.000 kWh, a table Ecopower's November card prints
    where every earlier one started at 0 to 3.000 kWh. The October card
    rewritten on that table reads the same rate, one rate and no bands."""
    text = fixture_text("totalenergies_electricite_variable_v_2026-10.pdf", layout=True)
    new = text.replace("Consommation entre 0 et 3.000 kWh 4,88\n", "", 1).replace(
        "Consommation entre 3.000 et 20.000 kWh",
        "Consommation entre 0 et 20.000 kWh",
        1,
    )
    assert "0 et 3.000" not in new and "0 et 20.000 kWh 4,88" in new
    snap = parse_snapshot("totalenergies_electricite_variable", new, "flanders")
    assert snap.taxes.federal_excise == pytest.approx(0.0488)
    assert snap.taxes.federal_excise_bands is None


def test_the_walloon_cards_say_their_day_night_split_is_off_under_impact() -> None:
    """Both editions of the Walloon cards print it, and nothing else does:
    "Le tarif bihoraire n'est pas compatible avec la structure tarifaire
    incitative (Tarif IMPACT)", "Het tweevoudig tarief is niet compatibel met
    de incitatieve tariefstructuur"."""
    for name, contract, region, expected in (
        (
            "totalenergies_mycomfort_fixed_w.pdf",
            "totalenergies_mycomfort_fixed",
            "wallonia",
            True,
        ),
        (
            "totalenergies_myessential_fixed_w_2026-10.pdf",
            "totalenergies_myessential_fixed",
            "wallonia",
            True,
        ),
        (
            "totalenergies_mycomfort_w_2026-10_nl.pdf",
            "totalenergies_mycomfort",
            "wallonia",
            True,
        ),
        (
            "totalenergies_electricite_fixe_v_2026-10.pdf",
            "totalenergies_electricite_fixe",
            "flanders",
            False,
        ),
        (
            "totalenergies_mycomfort_b_2026-10.pdf",
            "totalenergies_mycomfort",
            "brussels",
            False,
        ),
        (
            "totalenergies_impact_w_2026-10.pdf",
            "totalenergies_impact",
            "wallonia",
            False,
        ),
    ):
        snap = parse_snapshot(contract, fixture_text(name, layout=True), region)
        assert isinstance(snap.energy, (FixedRates, VariableRates)), name
        assert snap.energy.single_under_impact is expected, name


def test_an_impact_connection_pays_the_single_rate_in_every_band() -> None:
    """A Walloon TotalEnergies entry on Tarif Impact with a day/night meter
    is billed the "Compteur simple" price around the clock, as the card says,
    where every other supplier bills its night rate in ECO and its day rate
    in PIC and MEDIUM. Off Impact the meter keeps its day/night split."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh

    snap = parse_snapshot(
        "totalenergies_mycomfort_fixed",
        fixture_text("totalenergies_mycomfort_fixed_w.pdf", layout=True),
        "wallonia",
    )
    assert isinstance(snap.energy, FixedRates)
    brussels = ZoneInfo("Europe/Brussels")
    eco = datetime(2026, 10, 14, 12, tzinfo=brussels)
    pic = datetime(2026, 10, 14, 18, tzinfo=brussels)
    for when in (eco, pic):
        assert energy_eur_per_kwh(
            snap.energy, when, None, "bi", "wallonia", "impact"
        ) == pytest.approx(0.1841)
    # 08:00 is a day hour on the Walloon schedule; midday is a night one.
    morning = datetime(2026, 10, 14, 8, tzinfo=brussels)
    assert energy_eur_per_kwh(
        snap.energy, morning, None, "bi", "wallonia", "bi_horaire"
    ) == pytest.approx(0.1966)
    # The same card without the statement is banded as before.
    from dataclasses import replace

    banded = replace(snap.energy, single_under_impact=False)
    assert energy_eur_per_kwh(
        banded, eco, None, "bi", "wallonia", "impact"
    ) == pytest.approx(0.1732)


def test_the_month_leg_keeps_the_single_rate_under_impact() -> None:
    """An entry holding a key bills a variable card on the delivery month's
    index through the monthly leg, which has to carry the same rule."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    snap = parse_snapshot(
        "totalenergies_mycomfort",
        fixture_text("totalenergies_mycomfort_w_2026-10_nl.pdf", layout=True),
        "wallonia",
    )
    leg = _cohort_energy_from_archived(snap)
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.single_under_impact
    assert leg.factor_peak is not None and leg.factor_offpeak is not None
    mean = 0.12
    eco = datetime(2026, 10, 14, 12, tzinfo=ZoneInfo("Europe/Brussels"))
    mono = leg.factor * mean + leg.base
    assert energy_eur_per_kwh(
        leg, eco, mean, "bi", "wallonia", "impact"
    ) == pytest.approx(mono)
    morning = datetime(2026, 10, 14, 8, tzinfo=ZoneInfo("Europe/Brussels"))
    assert energy_eur_per_kwh(
        leg, morning, mean, "bi", "wallonia", "bi_horaire"
    ) == pytest.approx(leg.factor_peak * mean + (leg.base_peak or 0.0))


def test_the_impact_statement_is_left_out_of_rows_that_do_not_carry_it() -> None:
    """Only the Walloon cards set it, so every other row keeps the shape an
    earlier version wrote, and a set flag round-trips."""
    from datetime import UTC, datetime

    from custom_components.be_electricity_prices.snapshot_codec import (
        _snapshot_from_dict,
        _snapshot_to_dict,
    )

    now = datetime(2026, 10, 10, tzinfo=UTC)
    flanders = parse_snapshot(
        "totalenergies_electricite_fixe",
        fixture_text("totalenergies_electricite_fixe_v_2026-10.pdf", layout=True),
        "flanders",
    )
    assert "single_under_impact" not in _snapshot_to_dict(flanders, now)["energy"]
    wallonia = parse_snapshot(
        "totalenergies_mycomfort_fixed",
        fixture_text("totalenergies_mycomfort_fixed_w.pdf", layout=True),
        "wallonia",
    )
    row = _snapshot_to_dict(wallonia, now)
    assert row["energy"]["single_under_impact"] is True
    assert _snapshot_from_dict(row).energy == wallonia.energy


async def test_a_closed_month_settles_on_the_rates_the_next_card_prints(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A variable card prints its rates at the previous month's index and
    never names it, so the next card's rates are its formulas at the month's
    own: the October 2026 myComfort card in Wallonia solves to 164,7 EUR/MWh,
    and the feed-in card beside it prints 2,74 c/kWh, the formula at a
    Belpex_M of 156,4. The engine's hourly reading of the index runs about
    0,3 EUR/MWh low. The month held is re-priced on its own formulas at those
    indices, and keeps every other field."""
    from dataclasses import replace
    from datetime import date

    from custom_components.be_electricity_prices.providers import totalenergies
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
    )

    held = parse_snapshot(
        "totalenergies_mycomfort",
        fixture_text("totalenergies_mycomfort_v.pdf", layout=True),
        "flanders",
    )
    energy0, inj0 = held.energy, held.injection
    assert isinstance(energy0, VariableRates) and inj0 is not None
    assert energy0.month_indexed and inj0.month_indexed
    text = fixture_text("totalenergies_mycomfort_w_2026-10_nl.pdf", layout=True)
    october = parse_snapshot("totalenergies_mycomfort", text, "wallonia")
    assert october.injection is None
    # Belpex_M is one figure for the whole country.
    feed_in_text = fixture_text(
        "totalenergies_injection_mycomfort_v_2026-10.pdf", layout=True
    )
    feed_in: Any = _feed_in(
        "totalenergies_injection_mycomfort_v_2026-10.pdf",
        "totalenergies_mycomfort",
        "flanders",
    )
    asked: list[tuple[str, date | None]] = []

    async def live(
        _session: object, contract: Any, region: str, *, dated: date | None = None
    ) -> Any:
        asked.append((contract.contract_id, dated))
        return october, text

    async def beside(
        *_a: Any, of_month: bool = False, dated: date | None = None
    ) -> Any:
        assert of_month
        return (feed_in, feed_in_text) if feed_in is not None else (None, "")

    monkeypatch.setattr(totalenergies, "_fetch_card", live)
    monkeypatch.setattr(totalenergies, "_fetch_injection", beside)
    freezer.move_to("2026-10-10 12:00:00+02:00")
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_mycomfort",
        "flanders",
        date(2026, 9, 1),
        held,
    )
    energy, inj = out.energy, out.injection
    assert isinstance(energy, VariableRates) and inj is not None
    index, belpex = energy.index_realised, inj.index_realised
    assert index is not None and belpex is not None
    assert index == pytest.approx(0.1647, abs=0.0001)
    assert belpex == pytest.approx(0.1564, abs=0.0001)
    assert energy0.formula_factor is not None and energy0.formula_base is not None
    assert energy.current == pytest.approx(
        energy0.formula_factor * index + energy0.formula_base
    )
    assert inj0.factor is not None and inj0.base is not None
    assert inj.current == pytest.approx(inj0.factor * belpex + inj0.base)
    assert is_settled(out) and not out.provisional
    assert replace(out, energy=energy0, injection=inj0) == held

    # No feed-in card of October beside it: the energy settles, the feed-in
    # waits and the month stays provisional.
    feed_in = None
    half = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_mycomfort",
        "flanders",
        date(2026, 9, 1),
        held,
    )
    assert half.energy == out.energy and half.injection == inj0
    assert half.provisional and not is_settled(half)

    # While October runs a card still titled September is not the next one.
    monkeypatch.setattr(
        totalenergies,
        "_fetch_card",
        lambda *_a, **_k: _ready(
            (replace(october, publication_label="septembre 2026"), text)
        ),
    )
    freezer.move_to("2026-10-01 08:00:00+02:00")
    waiting = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_mycomfort",
        "flanders",
        date(2026, 9, 1),
        held,
    )
    assert waiting == replace(held, provisional=True)

    # The running month has no next card yet, and once the live card has
    # moved past the next one the copy of it kept beside the live one
    # settles the month.
    asked.clear()
    monkeypatch.setattr(totalenergies, "_fetch_card", live)
    freezer.move_to("2026-10-20 12:00:00+02:00")
    kept = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_mycomfort",
        "flanders",
        date(2026, 10, 1),
        held,
    )
    assert kept == replace(held, provisional=True)
    assert asked == []
    feed_in = _feed_in(
        "totalenergies_injection_mycomfort_v_2026-10.pdf",
        "totalenergies_mycomfort",
        "flanders",
    )
    freezer.move_to("2026-11-20 12:00:00+01:00")
    later = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_mycomfort",
        "flanders",
        date(2026, 9, 1),
        held,
    )
    assert later == out
    assert asked[0] == ("totalenergies_mycomfort", date(2026, 10, 1))
    assert {dated for _contract, dated in asked} == {date(2026, 10, 1)}
    assert EXTRACTORS["totalenergies"].settle_month is totalenergies.settle_month


@pytest.mark.parametrize(
    ("name", "region", "factor", "base"),
    [
        ("totalenergies_mycomfort_v_2027-01.pdf", "flanders", 0.1099, 4.08),
        ("totalenergies_mycomfort_b_2027-01_nl.pdf", "brussels", 0.1099, 6.92),
    ],
)
def test_a_variable_card_of_january_2027_is_on_the_plain_mean(
    name: str, region: str, factor: float, base: float
) -> None:
    """Its formulas name BELPEXM, "la moyenne arithmétique de tous les prix
    Epex Spot DA par quart d'heure du mois", and its rates are December's:
    183,4 EUR/MWh, where the mean weighted by the load profile is 187,4."""
    text = fixture_text(name, layout=True)
    snap = parse_snapshot("totalenergies_mycomfort", text, region)
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and not energy.rlp_indexed
    assert energy.formula_factor == pytest.approx(factor * 1.06 * 10)
    assert energy.formula_base is not None and energy.formula_factor is not None
    index = (energy.current - energy.formula_base) / energy.formula_factor
    assert index == pytest.approx(0.1834, abs=0.0002)
    assert monthly_rates_printed(text)[0]


@pytest.mark.parametrize(
    ("spelt", "columns"),
    [
        ("BELPEXM_RLP", 1),
        ("BELPEXM_RLP", 3),
        ("BELPEXH", 1),
        ("BELPEXH", 4),
        ("BELPEXM_SPP", 1),
        ("BELPEXM_SPP", 4),
        ("BELPEXM-SPP", 4),
        ("BELPEXM SPP", 4),
        ("BELPEXM__RLP", 1),
        ("BELPEXM__RLP", 4),
        ("BELPEXM_ RLP", 4),
        ("BELPEXM_\nRLP", 1),
        ("BELPEXM_rlp", 4),
        ("BELPEX_M_RLP", 1),
        ("BELPEXM1", 4),
        ("BELPEXM-Q", 1),
        ("BELPEXM-Q", 4),
        ("BELPEXM Q", 4),
        ("BELPEXM-SPP0", 4),
        ("BELPEXM-RLP2", 4),
        ("BELPEXM\N{EN DASH}RLP", 4),
        ("BELPEXM/RLP", 4),
        ("BELPEXQ", 4),
    ],
)
def test_columns_on_another_index_or_on_two_are_refused(
    spelt: str, columns: int
) -> None:
    text = fixture_text("totalenergies_mycomfort_v_2027-01.pdf", layout=True)
    with pytest.raises(ExtractorError, match="variable formula not found"):
        parse_snapshot(
            "totalenergies_mycomfort",
            text.replace("BELPEXM", spelt, columns),
            "flanders",
        )


@pytest.mark.parametrize(
    "spelt", ["BELPEXM-RLP", "BELPEXM RLP", "BELPEXM  RLP", "BELPEXMRLP"]
)
@pytest.mark.parametrize("columns", [1, 4])
def test_the_weighted_index_is_known_however_it_is_spelt(
    spelt: str, columns: int
) -> None:
    """The October 2026 myComfort card in Wallonia prints BELPEXM-RLP in one
    column and BELPEXM_RLP in the others."""
    text = fixture_text("totalenergies_mycomfort_v_2026-12.pdf", layout=True)
    card = parse_snapshot("totalenergies_mycomfort", text, "flanders")
    other = parse_snapshot(
        "totalenergies_mycomfort",
        text.replace("BELPEXM_RLP", spelt, columns),
        "flanders",
    )
    assert isinstance(other.energy, VariableRates) and other.energy.rlp_indexed
    assert other.energy == card.energy


def test_the_row_s_label_may_follow_the_sign() -> None:
    """myEssential's July 2026 cards: "* BELPEXM_RLP + Formule tarifaire"."""
    text = (
        "0.1103 * 0.1229 * 0.0992 * 0.1 * BELPEXM_RLP + Formule tarifaire\n"
        "BELPEXM_RLP + 3.66 BELPEXM_RLP + 3.66 BELPEXM_RLP + 3.66 3.57\n"
    )
    assert _consumption_month_formula(text) == [
        (0.1103, 3.66),
        (0.1229, 3.66),
        (0.0992, 3.66),
        (0.1, 3.57),
    ]


async def test_a_card_on_the_other_index_has_no_say_in_the_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two cards at the same figure on different indices do not agree."""
    titled = date(2027, 1, 31)
    asked = totalenergies._CONTRACTS_BY_ID["totalenergies_mycomfort"]
    session: Any = None
    for weighted, index in ((True, None), (False, 0.1834)):
        monkeypatch.setattr(
            totalenergies,
            "_heard_lately",
            lambda *_a, _w=weighted, **_k: (titled, 0.1834, _w),
        )
        found = await totalenergies._range_index(
            session, asked, "flanders", titled, 0.1834, False
        )
        assert found == index


def test_the_feed_in_formula_is_not_taken_for_the_consumption_one() -> None:
    """Both are on BELPEXM once the consumption one lost its suffix. On a card
    printing the feed-in block too, a consumption formula gone missing is
    refused, never replaced by the feed-in's."""
    text = fixture_text("totalenergies_mycomfort_v.pdf", layout=True)
    assert rlp_weighted(text)
    lost = text.replace("BELPEXM_RLP", "")
    assert "BELPEXM" in lost
    assert formula_index_at(lost) == -1 and not rlp_weighted(lost)


async def test_a_next_card_on_the_other_index_settles_no_energy(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """December 2026's card is on the weighted index and January's prints the
    plain mean. The feed-in, on the plain mean all along, settles; the energy
    keeps its estimate and the month is asked again, the rest of the range
    left unread. A card of January's kind settles on it."""
    from custom_components.be_electricity_prices.providers import totalenergies

    january = "totalenergies_mycomfort_v_2027-01.pdf"
    asked: list[str] = []

    async def serve(_session: object, url: str) -> str:
        name = url.rsplit("/", 1)[1].removeprefix("2027_1_")
        asked.append(name)
        if name == "INJECTION_MYCOMFORT_ELECTRICITY_VL_FR.pdf":
            feed_in = "totalenergies_injection_mycomfort_v_2026-12.pdf"
            return fixture_text(feed_in, layout=True).replace(
                "décembre 2026", "janvier 2027"
            )
        if name == "MYCOMFORT_ELECTRICITY_VL_FR.pdf":
            return fixture_text(january, layout=True)
        if name == "MYCOMFORT_ELECTRICITY_BXL_FR.pdf":
            return fixture_text("totalenergies_mycomfort_b_2027-01_nl.pdf", layout=True)
        raise ExtractorError(f"HTTP 404 fetching {url}")

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", serve)
    freezer.move_to("2027-01-20 12:00:00+01:00")
    december = parse_snapshot(
        "totalenergies_mycomfort",
        fixture_text("totalenergies_mycomfort_v_2026-12.pdf", layout=True),
        "flanders",
    )
    december = replace(
        december,
        injection=_feed_in(
            "totalenergies_injection_mycomfort_v_2026-12.pdf",
            "totalenergies_mycomfort",
            "flanders",
        ),
    )
    session: Any = None
    month = date(2026, 12, 1)
    settled = await totalenergies.settle_month(
        session, "totalenergies_mycomfort", "flanders", month, december
    )
    assert settled.energy == december.energy
    assert settled.injection is not None
    assert settled.injection.index_realised is not None
    assert settled.provisional
    assert set(asked) == {
        "MYCOMFORT_ELECTRICITY_VL_FR.pdf",
        "INJECTION_MYCOMFORT_ELECTRICITY_VL_FR.pdf",
    }

    plain = parse_snapshot(
        "totalenergies_mycomfort", fixture_text(january, layout=True), "flanders"
    )
    settled = await totalenergies.settle_month(
        session, "totalenergies_mycomfort", "flanders", month, plain
    )
    assert isinstance(settled.energy, VariableRates)
    assert settled.energy.index_realised == pytest.approx(0.1834, abs=0.0002)
    assert not settled.provisional


async def test_a_month_past_its_next_card_settles_on_the_copy_kept(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A month settled only while the next card was the live one, so a month
    the daily run did not settle then stayed at its estimate for good. The
    next card is kept beside the live one, and September 2026 still settles
    in December on October's copies, the range read off the same copies even
    where the live cards of the same products were heard within the hour.
    With no copy kept, the month waits, as it does for a next card not out."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
        settled_energy,
    )

    cards = {
        "2026_10_MYESSENTIAL_ELECTRICITY_BXL_FR.pdf": (
            "totalenergies_myessential_b_2026-10.pdf"
        ),
        # The morning's card, its block unread.
        "2026_10_MYCOMFORT_ELECTRICITY_BXL_FR.pdf": (
            "totalenergies_mycomfort_b_2026-10.pdf"
        ),
        "2026_10_MYCOMFORT_ELECTRICITY_WAL_FR.pdf": (
            "totalenergies_mycomfort_w_2026-10_nl.pdf"
        ),
    }
    serve = _serve(cards)
    read: list[str] = []

    async def counted(session: object, url: str) -> str:
        read.append(url)
        text: str = await serve(session, url)  # type: ignore[operator]
        return text

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", counted)
    freezer.move_to("2026-12-07 12:00:00+01:00")
    held = parse_snapshot(
        "totalenergies_myessential",
        fixture_text(cards["2026_10_MYESSENTIAL_ELECTRICITY_BXL_FR.pdf"], layout=True),
        "brussels",
    )
    index = _totalenergies_cards._printed_energy_index(held.energy)
    assert index is not None
    # December's live cards, heard for the same products within the hour.
    live = fixture_text("totalenergies_electricite_variable_w_2026-12.pdf", layout=True)
    december = parse_snapshot("totalenergies_electricite_variable", live, "wallonia")
    for region in ("brussels", "wallonia"):
        _totalenergies_range._heard("totalenergies_mycomfort", region, december, live)
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_myessential",
        "brussels",
        date(2026, 9, 1),
        held,
    )
    assert out == replace(held, energy=settled_energy(held.energy, index))
    assert is_settled(out) and not out.provisional
    assert read and all("/tariff-card/2026_10_" in url for url in read)

    cards.clear()
    _totalenergies_range._RANGE_HEARD.clear()
    waiting = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_myessential",
        "brussels",
        date(2026, 9, 1),
        held,
    )
    assert waiting == replace(held, provisional=True)


@pytest.mark.parametrize(
    ("feed_in_cards", "settles"),
    [
        (
            {
                "INJECTION_ELECTRICITE-FIXE_ELECTRICITY_VL_FR.pdf": (
                    "totalenergies_injection_electricite_fixe_v_2026-09.pdf"
                ),
            },
            False,
        ),
        (
            {
                "INJECTION_ELECTRICITE-FIXE_ELECTRICITY_VL_FR.pdf": (
                    "totalenergies_injection_electricite_fixe_v_2026-09.pdf"
                ),
                "INJECTION_ELECTRICITE-FIXE_ELECTRICITY_VL_NL.pdf": (
                    "totalenergies_injection_electricite_fixe_v_2026-10_nl.pdf"
                ),
            },
            True,
        ),
    ],
    ids=["september-s-card-alone", "october-s-dutch-edition"],
)
async def test_a_lagging_feed_in_card_does_not_settle_the_month(
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    feed_in_cards: dict[str, str],
    settles: bool,
) -> None:
    """On 5 and 14 October 2026 the feed-in card of Electricité Fixe in
    Flanders still said September beside an October tariff card. It prints
    its rate at August's Belpex_M, so settling September on it settles the
    month a month behind, for good. The live fetch reads it all the same; a
    month settles only on the feed-in card of the tariff card's month."""
    from dataclasses import replace
    from datetime import date

    from custom_components.be_electricity_prices.providers import totalenergies
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
    )

    held = parse_snapshot(
        "totalenergies_electricite_fixe",
        fixture_text(_FIXE_V, layout=True),
        "flanders",
    )
    held = replace(
        held,
        injection=_feed_in(
            "totalenergies_injection_electricite_fixe_v_2026-09.pdf",
            "totalenergies_electricite_fixe",
            "flanders",
        ),
    )
    assert held.injection is not None and held.injection.month_indexed
    monkeypatch.setattr(
        totalenergies,
        "fetch_pdf_text_layout",
        _serve({"ELECTRICITE-FIXE_ELECTRICITY_VL_FR.pdf": _FIXE_V, **feed_in_cards}),
    )
    freezer.move_to("2026-10-14 12:00:00+02:00")
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_electricite_fixe",
        "flanders",
        date(2026, 9, 1),
        held,
    )
    assert out.injection is not None
    if settles:
        assert is_settled(out) and not out.provisional
        assert out.injection.index_realised is not None
    else:
        assert out == replace(held, provisional=True)


async def test_a_card_billing_its_table_row_does_not_settle_the_energy(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """An October 2026 edition of the Electricité Variable card in Flanders
    printed its monthly block as the formula's bases, 3,87 c/kWh, so the
    parser bills the table row, the regulator's annual estimate. It solves to
    161,9 EUR/MWh where September closed at about 164,7 (the Walloon card's
    row to about 151), and settled on it the month would keep that for good.
    The feed-in card beside it settles; the energy waits for a card printing
    its block."""
    from dataclasses import replace
    from datetime import date

    from custom_components.be_electricity_prices.providers import totalenergies
    from custom_components.be_electricity_prices.providers._totalenergies_cards import (
        monthly_rates_printed,
    )

    card = "totalenergies_electricite_variable_v_2026-10.pdf"
    assert "Compteur Simple : 3.87" in fixture_text(card, layout=True)
    assert monthly_rates_printed(fixture_text(card, layout=True)) == (False, False)
    held = parse_snapshot(
        "totalenergies_mycomfort",
        fixture_text("totalenergies_mycomfort_v.pdf", layout=True),
        "flanders",
    )
    monkeypatch.setattr(
        totalenergies,
        "fetch_pdf_text_layout",
        _serve(
            {
                "ELECTRICITE-VARIABLE_ELECTRICITY_VL_FR.pdf": card,
                "INJECTION_ELECTRICITE-VARIABLE_ELECTRICITY_VL_FR.pdf": (
                    "totalenergies_injection_mycomfort_v_2026-10.pdf"
                ),
            }
        ),
    )
    freezer.move_to("2026-10-14 12:00:00+02:00")
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_electricite_variable",
        "flanders",
        date(2026, 9, 1),
        held,
    )
    assert out.energy == held.energy and out.provisional
    assert out.injection is not None and out.injection.index_realised is not None
    assert replace(out, injection=held.injection, provisional=False) == held

    # The same of a feed-in card whose block is not read: its rate is then
    # the table's estimate.
    serve = _serve(
        {
            "ELECTRICITE-VARIABLE_ELECTRICITY_VL_FR.pdf": card,
            "INJECTION_ELECTRICITE-VARIABLE_ELECTRICITY_VL_FR.pdf": (
                "totalenergies_injection_mycomfort_v_2026-10.pdf"
            ),
        }
    )

    async def unread(session: object, url: str) -> str:
        text: str = await serve(session, url)  # type: ignore[operator]
        return text.replace("prix mensuels", "prix  mensuels")

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", unread)
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_electricite_variable",
        "flanders",
        date(2026, 9, 1),
        held,
    )
    assert out == replace(held, provisional=True)


async def test_a_card_billing_its_table_row_settles_on_the_ranges_index(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The same Electricité Variable card in Flanders, its block printed as
    the formula's bases, says nothing of September's index, but every
    variable card of a month is printed at one: myEssential in Brussels and
    myComfort in Wallonia solve to 164,7, and the energy settles there
    rather than keep its estimate for good once November's card is served."""
    from datetime import date

    from custom_components.be_electricity_prices.providers import totalenergies

    held = parse_snapshot(
        "totalenergies_mycomfort",
        fixture_text("totalenergies_mycomfort_v.pdf", layout=True),
        "flanders",
    )
    monkeypatch.setattr(
        totalenergies,
        "fetch_pdf_text_layout",
        _serve(
            {
                "ELECTRICITE-VARIABLE_ELECTRICITY_VL_FR.pdf": (
                    "totalenergies_electricite_variable_v_2026-10.pdf"
                ),
                "INJECTION_ELECTRICITE-VARIABLE_ELECTRICITY_VL_FR.pdf": (
                    "totalenergies_injection_mycomfort_v_2026-10.pdf"
                ),
                "MYESSENTIAL_ELECTRICITY_BXL_FR.pdf": (
                    "totalenergies_myessential_b_2026-10.pdf"
                ),
                "MYCOMFORT_ELECTRICITY_WAL_FR.pdf": (
                    "totalenergies_mycomfort_w_2026-10_nl.pdf"
                ),
            }
        ),
    )
    freezer.move_to("2026-10-14 12:00:00+02:00")
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_electricite_variable",
        "flanders",
        date(2026, 9, 1),
        held,
    )
    assert isinstance(out.energy, VariableRates)
    assert out.energy.index_realised == pytest.approx(0.16472, abs=0.00002)
    assert out.injection is not None and out.injection.index_realised is not None
    assert not out.provisional


async def test_a_card_the_range_is_not_printed_like_settles_on_the_ranges_index(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The Electricité Variable card in Brussels of the afternoon of 1
    October 2026 printed myComfort's block under its own bases, and solves to
    159,9 EUR/MWh where myEssential beside it and myComfort in Wallonia solve
    to 164,7. Settled on it, September kept 159,9 for good; left to wait for
    a corrected card, it kept its estimate for good once November's card was
    served. It settles at the index the two others agree on. myEssential, a
    good card heard after that one, still settles on its own index, as it did
    before. The myComfort card in Brussels was still the morning's, its block
    unread, and says nothing either way."""
    from dataclasses import replace
    from datetime import date

    from custom_components.be_electricity_prices.providers import totalenergies
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
        settled_energy,
    )

    cards = {
        "ELECTRICITE-VARIABLE_ELECTRICITY_BXL_FR.pdf": (
            "totalenergies_electricite_variable_b_2026-10_filled.pdf"
        ),
        "MYCOMFORT_ELECTRICITY_BXL_FR.pdf": "totalenergies_mycomfort_b_2026-10.pdf",
        "MYESSENTIAL_ELECTRICITY_BXL_FR.pdf": (
            "totalenergies_myessential_b_2026-10.pdf"
        ),
        # The French address served the Dutch card that October.
        "MYCOMFORT_ELECTRICITY_WAL_FR.pdf": "totalenergies_mycomfort_w_2026-10_nl.pdf",
    }
    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", _serve(cards))
    freezer.move_to("2026-10-01 16:00:00+02:00")
    held = parse_snapshot(
        "totalenergies_electricite_variable",
        fixture_text("totalenergies_electricite_variable_b_2026-10.pdf", layout=True),
        "brussels",
    )
    misprinted = parse_snapshot(
        "totalenergies_electricite_variable",
        fixture_text(cards["ELECTRICITE-VARIABLE_ELECTRICITY_BXL_FR.pdf"], layout=True),
        "brussels",
    )
    index = _totalenergies_cards._printed_energy_index(misprinted.energy)
    assert index == pytest.approx(0.15994, abs=0.00001)
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_electricite_variable",
        "brussels",
        date(2026, 9, 1),
        held,
    )
    assert is_settled(out)
    assert isinstance(out.energy, VariableRates)
    assert out.energy.index_realised == pytest.approx(0.16472, abs=0.00002)
    assert replace(out, energy=held.energy, injection=held.injection) == replace(
        held, provisional=out.provisional
    )

    held = parse_snapshot(
        "totalenergies_myessential",
        fixture_text(cards["MYESSENTIAL_ELECTRICITY_BXL_FR.pdf"], layout=True),
        "brussels",
    )
    index = _totalenergies_cards._printed_energy_index(held.energy)
    assert index is not None
    assert index == pytest.approx(0.16471, abs=0.00001)
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_myessential",
        "brussels",
        date(2026, 9, 1),
        held,
    )
    assert out == replace(held, energy=settled_energy(held.energy, index))
    assert is_settled(out) and not out.provisional


async def test_a_card_the_range_cannot_check_yet_does_not_settle_the_energy(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The next card can be out before the rest of the range carries its
    month: here myComfort in Flanders still carries an older card and the
    one in Brussels its block unread. Nothing then disagrees with the
    misprinted Electricité Variable card in Brussels, and nothing agrees
    either, so September waits rather than keep its 159,9 EUR/MWh."""
    from dataclasses import replace
    from datetime import date

    from custom_components.be_electricity_prices.providers import totalenergies

    filled = "totalenergies_electricite_variable_b_2026-10_filled.pdf"
    cards = {
        "ELECTRICITE-VARIABLE_ELECTRICITY_BXL_FR.pdf": filled,
        "MYCOMFORT_ELECTRICITY_BXL_FR.pdf": "totalenergies_mycomfort_b_2026-10.pdf",
        "MYCOMFORT_ELECTRICITY_VL_FR.pdf": "totalenergies_mycomfort_v.pdf",
    }
    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", _serve(cards))
    freezer.move_to("2026-10-01 16:00:00+02:00")
    held = parse_snapshot(
        "totalenergies_electricite_variable",
        fixture_text("totalenergies_electricite_variable_b_2026-10.pdf", layout=True),
        "brussels",
    )
    out = await totalenergies.settle_month(
        None,  # type: ignore[arg-type]
        "totalenergies_electricite_variable",
        "brussels",
        date(2026, 9, 1),
        held,
    )
    assert out == replace(held, provisional=True)


async def test_a_refresh_reads_each_card_of_the_range_once(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Checking a next card against the range reads up to 12 more cards, 10
    to 13 s of CPU each on a Raspberry Pi, and every contract and region
    settling in a refresh asks the same ones. What a card said is kept for
    an hour: the second settlement reads only its own card, and finds the
    agreeing one among those heard without reading the rest of the range."""
    from datetime import date, timedelta

    from custom_components.be_electricity_prices.providers import totalenergies
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
    )

    serve = _serve(
        {
            "ELECTRICITE-VARIABLE_ELECTRICITY_BXL_FR.pdf": (
                "totalenergies_electricite_variable_b_2026-10_filled.pdf"
            ),
            "MYCOMFORT_ELECTRICITY_BXL_FR.pdf": "totalenergies_mycomfort_b_2026-10.pdf",
            "MYESSENTIAL_ELECTRICITY_BXL_FR.pdf": (
                "totalenergies_myessential_b_2026-10.pdf"
            ),
            "MYCOMFORT_ELECTRICITY_WAL_FR.pdf": (
                "totalenergies_mycomfort_w_2026-10_nl.pdf"
            ),
        }
    )
    read: list[str] = []

    async def counted(session: object, url: str) -> str:
        if "/INJECTION_" not in url:
            read.append(url.rsplit("/", 1)[1])
        text: str = await serve(session, url)  # type: ignore[operator]
        return text

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", counted)
    freezer.move_to("2026-10-01 16:00:00+02:00")

    async def settle(contract_id: str, fixture: str) -> Any:
        held = parse_snapshot(
            contract_id, fixture_text(fixture, layout=True), "brussels"
        )
        return await totalenergies.settle_month(
            None,  # type: ignore[arg-type]
            contract_id,
            "brussels",
            date(2026, 9, 1),
            held,
        )

    misprinted = await settle(
        "totalenergies_electricite_variable",
        "totalenergies_electricite_variable_b_2026-10.pdf",
    )
    assert is_settled(misprinted)
    assert "MYCOMFORT_ELECTRICITY_WAL_FR.pdf" in read
    read.clear()
    good = await settle(
        "totalenergies_myessential", "totalenergies_myessential_b_2026-10.pdf"
    )
    assert is_settled(good) and not good.provisional
    assert read == ["MYESSENTIAL_ELECTRICITY_BXL_FR.pdf"]

    # An hour on, the range is read again.
    read.clear()
    freezer.tick(timedelta(hours=1))
    again = await settle(
        "totalenergies_myessential", "totalenergies_myessential_b_2026-10.pdf"
    )
    assert again == good
    assert "MYCOMFORT_ELECTRICITY_WAL_FR.pdf" in read


def test_the_printed_index_is_the_median_of_the_columns() -> None:
    """Each printed figure is rounded to a hundredth of a cent, and on the
    October 2026 myDrive card in Wallonia the mono column alone solves to
    164,36 EUR/MWh where the four spread from 164,33 to 164,72. The index is
    the median of the columns, and a leg with one formula (Impact) solves on
    that one."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers._totalenergies_cards import (
        _printed_energy_index,
    )

    # The card's figures as parsed: 22,85 26,00 20,59 22,31 less the 3,36
    # c/kWh contribution, on "0.1098 * BELPEXM_RLP + 5.20" and its siblings.
    leg = VariableRates(
        current=0.2108,
        peak=0.2442,
        offpeak=0.1867,
        exclusive_night=0.2046,
        month_indexed=True,
        formula_factor=0.1098 * 10.6,
        formula_base=(5.20 - 3.36) * 1.06 / 100,
        formula_factor_peak=0.1223 * 10.6,
        formula_base_peak=(6.30 - 3.36) * 1.06 / 100,
        formula_factor_offpeak=0.0989 * 10.6,
        formula_base_offpeak=(4.70 - 3.36) * 1.06 / 100,
        formula_factor_exclusive_night=0.1034 * 10.6,
        formula_base_exclusive_night=(5.63 - 3.36) * 1.06 / 100,
    )
    mono = (0.2108 - (5.20 - 3.36) * 1.06 / 100) / (0.1098 * 10.6)
    offpeak = (0.1867 - (4.70 - 3.36) * 1.06 / 100) / (0.0989 * 10.6)
    assert mono == pytest.approx(0.16436, abs=0.00001)
    assert _printed_energy_index(leg) == pytest.approx((mono + offpeak) / 2)
    assert _printed_energy_index(leg) == pytest.approx(0.16445, abs=0.00001)
    one = replace(leg, peak=None, offpeak=None, exclusive_night=None)
    assert _printed_energy_index(one) == pytest.approx(mono)


async def _ready(value: Any) -> Any:
    return value


def _quietly(read: Callable[[str], object]) -> Callable[[str], None]:
    """``read``, whatever it makes of the text: these cards print nothing."""

    def call(text: str) -> None:
        with contextlib.suppress(ExtractorError, ValueError):
            read(text)

    return call


_FLEMISH_FEED_IN = "Injection pour l'électricité en Région flamande\n"


# Card text a host could serve instead, about 100,000 characters each or more
# where one piece costs little, on which a pattern was tried again from every
# place it could start or split: a long word and a line of titles in the
# heading, digits before the factor, blank lines after the formula label and
# after the exclusive-night header, digits on the index line, feed-in
# headings over and over on one line, digits and blanks in the feed-in
# formula, and blank lines under a feed-in card's title.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("read", "crafted"),
    [
        pytest.param(
            _totalenergies_cards._extract_publication_month,
            "TotalEnergies Electricite" + "a" * 100_000,
            id="title word",
        ),
        pytest.param(
            _totalenergies_cards._extract_publication_month,
            "TotalEnergies myX " * 30_000,
            id="titles",
        ),
        pytest.param(
            _totalenergies_cards._resolve_consumption_formula,
            "," * 100_000,
            id="factor",
        ),
        pytest.param(
            _totalenergies_cards._resolve_consumption_formula,
            "1 * BELPEXH + x Formule tarifaire" + "\n" * 100_000,
            id="split base",
        ),
        pytest.param(
            _totalenergies_cards._consumption_month_formula,
            "BELPEXM_RLP " + "0" * 100_000,
            id="index line",
        ),
        pytest.param(
            _totalenergies_cards._consumption_month_formula,
            "BELPEXM_RLP\n" + ("0.1" + " " * 96 + "*") * 1_000,
            id="blanks before a factor's star",
        ),
        pytest.param(
            totalenergies._EXCL_NIGHT_HEADER_RE.search,
            "Heures creuses excl. nuit" + "\n" * 100_000,
            id="meter header",
        ),
        pytest.param(
            _quietly(lambda text: _extract_injection(text, "fixed")),
            "Injection*" * 12_000,
            id="feed-in headings",
        ),
        pytest.param(
            _quietly(lambda text: _extract_injection(text, "dynamic")),
            "Injection*" * 12_000,
            id="dynamic headings",
        ),
        pytest.param(
            _quietly(lambda text: _extract_injection(text, "fixed")),
            "Injection* (Compensation x " * 20_000,
            id="formula headings",
        ),
        pytest.param(
            _quietly(lambda text: _extract_injection(text, "fixed")),
            "Injection* (Compensation)\nx\n" + "," * 100_000,
            id="formula digits",
        ),
        pytest.param(
            _quietly(lambda text: _extract_injection(text, "fixed")),
            "Injection* (Compensation)\n1*" + " " * 100_000,
            id="formula blanks",
        ),
        pytest.param(
            _quietly(
                lambda text: totalenergies.parse_injection_card(
                    "totalenergies_electricite_variable", text, "flanders"
                )
            ),
            _FLEMISH_FEED_IN + "TotalEnergies Injection Variable" + "\n" * 100_000,
            id="feed-in card",
        ),
        pytest.param(
            _totalenergies_pro._ROW_FORMULA_RE.search,
            "1" * 100_000,
            id="professional row digits",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[str], object], crafted: str
) -> None:
    started = time.perf_counter()
    read(crafted)
    assert time.perf_counter() - started < 2.0


# A real fixed card with a crafted consumption row before it, blank lines the
# old pattern read again from every line break: the card's own rates are still
# the ones read.
@pytest.mark.timeout(60)
def test_a_crafted_row_before_a_real_card_leaves_its_reading_alone() -> None:
    real = fixture_text("totalenergies_mycomfort_fixed_w.pdf", layout=True)
    crafted = "Consommation*" + "\n" * 60_000 + "x\n"
    started = time.perf_counter()
    read = _totalenergies_cards._extract_energy(crafted + real, "fixed")
    assert time.perf_counter() - started < 2.0
    assert read == _totalenergies_cards._extract_energy(real, "fixed")


def _dynamic(text: str) -> DynamicRates:
    energy = parse_snapshot("totalenergies_mydynamic", text, "wallonia").energy
    assert isinstance(energy, DynamicRates)
    return energy


@pytest.mark.parametrize(
    ("fixture", "heading", "index", "restated", "factor"),
    [
        # Up to September 2026 the green contribution's own "(c€/kWh)" is
        # printed between the heading and the formula.
        (
            "totalenergies_dynamic_w.pdf",
            "fixe 0 (c€/kWh)",
            "est de 110,75016 €/MWh",
            "est de 11,075016 c€/kWh",
            1.09604,
        ),
        # From October 2026 the fee's "(€/an)" is.
        (
            "totalenergies_mydynamic_w_2026-10.pdf",
            "fixe 1 (c€/kWh)",
            "est de 145,02 €/MWh",
            "est de 14,502 c€/kWh",
            1.09286,
        ),
    ],
)
def test_a_dynamic_formula_in_another_unit_is_refused(
    fixture: str, heading: str, index: str, restated: str, factor: float
) -> None:
    """The row "0.1031 * BELPEXH + 5,40" is c€/kWh on a Belpex H in EUR/MWh
    because its column is headed "Prix de l'énergie (c€/kWh)" and the
    sentence under the table says the index "est de 145,02 €/MWh". Read on
    that scale whatever the card says, a formula restated in EUR/MWh would
    bill ten times its price, as OCTA+'s did in November 2026, so either unit
    restated fails the card."""
    text = fixture_text(fixture, layout=True)
    assert _dynamic(text).factor == pytest.approx(factor)
    assert text.count(heading) == 1
    assert text.count(index) == 1
    with pytest.raises(ExtractorError, match="formula in €/MWh, not c€/kWh"):
        _dynamic(text.replace(heading, heading.replace("c€/kWh", "€/MWh")))
    with pytest.raises(ExtractorError, match="index in c€/kWh, not €/MWh"):
        _dynamic(text.replace(index, restated))


@pytest.mark.parametrize(
    "spaced",
    [
        "est de 145,02 € /MWh",
        "est de 145,02 €/ MWh",
        "est de 145,02€/MWh",
        "est de € 145,02 /MWh",
    ],
)
def test_the_belpex_estimate_is_read_however_it_is_spaced(spaced: str) -> None:
    """The cards space the unit three ways, "est de 173,23 €/MWh", "est de
    145,61€/MWh" and the Dutch "is € 173,23 /MWh", and a respacing is the same
    unit: compared as printed, "€ /MWh" and "€/ MWh" failed a card that would
    otherwise read."""
    text = fixture_text("totalenergies_mydynamic_w_2026-10.pdf", layout=True)
    kept = _dynamic(text)
    assert text.count("est de 145,02 €/MWh") == 1
    assert _dynamic(text.replace("est de 145,02 €/MWh", spaced)) == kept


def test_a_dutch_feed_in_estimate_is_read_with_its_unit() -> None:
    """The Dutch feed-in card says "bedraagt 122,20€/MWh"; stated in c€/kWh it
    is refused like the French one."""
    text = fixture_text(
        "totalenergies_injection_mydynamic_v_2026-10_nl.pdf", layout=True
    )
    leg, _month = parse_injection_card("totalenergies_mydynamic", text, "flanders")
    assert leg is not None
    assert (leg.factor, leg.base) == pytest.approx((1.0, -0.013))
    assert text.count("bedraagt 122,20€/MWh") == 1
    with pytest.raises(ExtractorError, match="index in c€/kWh, not €/MWh"):
        parse_injection_card(
            "totalenergies_mydynamic",
            text.replace("bedraagt 122,20€/MWh", "bedraagt 12,220 c€/kWh"),
            "flanders",
        )


@pytest.mark.parametrize(
    "restated",
    [
        # Restated in EUR/MWh with the heading left as it was.
        "1.031 * BELPEXH + 34.1",
        "1.031 * BELPEXH + 3.41",
        "0.1031 * BELPEXH + 34.1",
        "0.01031 * BELPEXH + 3.41",
    ],
)
def test_a_dynamic_formula_restated_under_its_heading_is_refused(restated: str) -> None:
    """The row prints the price the formula gives at the estimate the card
    states: 19,37 c/kWh on the October 2026 Flemish card, (0,1031 x 145,02 +
    3,41) x 1,06 to within 0,5%. A formula restated tenfold under its old
    heading, which no unit check can see, misses that price by a fifth or
    more, and fails the card."""
    text = fixture_text("totalenergies_mydynamic_v_2026-10.pdf", layout=True)
    energy = parse_snapshot("totalenergies_mydynamic", text, "flanders").energy
    assert isinstance(energy, DynamicRates)
    assert energy.factor == pytest.approx(0.1031 * 1.06 * 10)
    assert text.count("0.1031 * BELPEXH + 3.41") == 3
    with pytest.raises(
        ExtractorError, match=r"formula gives .* not the 19\.37 printed"
    ):
        parse_snapshot(
            "totalenergies_mydynamic",
            text.replace("0.1031 * BELPEXH + 3.41", restated),
            "flanders",
        )


def test_the_farthest_printed_price_still_reads() -> None:
    """The October 2026 Walloon card prints 21,37 c/kWh where its formula at
    the stated 145,02 EUR/MWh gives 21,57, 0,95% off, the widest gap of any
    card from April to November 2026. The fixture misspells the month
    ("ocotbre"), which leaves it unchecked; put right, as the archived copy of
    the same card prints it, it is checked and still reads."""
    text = fixture_text("totalenergies_mydynamic_w_2026-10.pdf", layout=True)
    assert text.count("en ocotbre 2026") == 1
    checked = text.replace("en ocotbre 2026", "en octobre 2026")
    assert _dynamic(checked) == _dynamic(text)
    with pytest.raises(ExtractorError, match="formula gives"):
        _dynamic(checked.replace("0.1031 * BELPEXH + 5,40", "1.031 * BELPEXH + 54,0"))


def test_an_estimate_of_another_month_checks_nothing() -> None:
    """The Brussels card of April 2026 states March's estimate, "est de
    79,14243 €/MWh en mars 2026", under prices worked out at April's: its
    16,22 c/kWh is the formula at 110,75, the Walloon card's April figure. A
    price recomputed at a month the card is not of fails a card that is right,
    so it is not recomputed; the units are still read."""
    text = fixture_text("totalenergies_dynamic_b.pdf", layout=True)
    energy = parse_snapshot("totalenergies_mydynamic", text, "brussels").energy
    assert isinstance(energy, DynamicRates)
    assert energy.factor == pytest.approx(0.1034 * 1.06 * 10)
    with pytest.raises(ExtractorError, match="index in c€/kWh"):
        parse_snapshot(
            "totalenergies_mydynamic",
            text.replace("est de 79,14243 €/MWh", "est de 7,914243 c€/kWh"),
            "brussels",
        )


def test_an_estimate_month_spelled_without_its_accent_is_still_checked() -> None:
    """The Flemish and Walloon feed-in cards of December 2026 state "est de
    135,13€/MWh en decembre 2026" under a title reading "décembre 2026". It
    is the card's month all the same, so a formula restated tenfold under it
    is refused, as it is where both spell it alike."""
    text = fixture_text("totalenergies_injection_mydynamic_w_2026-10.pdf", layout=True)
    assert text.count("octobre 2026") == 3
    assert text.count("en octobre 2026") == 1
    december = text.replace("octobre 2026", "décembre 2026").replace(
        "en décembre 2026", "en decembre 2026"
    )
    leg, _month = parse_injection_card("totalenergies_mydynamic", december, "wallonia")
    assert leg is not None
    assert (leg.factor, leg.base) == pytest.approx((1.0, -0.013))
    with pytest.raises(ExtractorError, match=r"formula gives 109\.20"):
        parse_injection_card(
            "totalenergies_mydynamic",
            december.replace("0.1 * BELPEXH -1.3", "1 * BELPEXH -13"),
            "wallonia",
        )


def test_a_card_stating_no_estimate_reads_but_an_unreadable_one_does_not() -> None:
    """The November 2026 card for Brussels, printed on myDrive's layout,
    states no estimate at all, so a card without the sentence reads on its
    heading alone. One that keeps the sentence but states the figure in a way
    this does not read is refused rather than taken as that card."""
    text = fixture_text("totalenergies_mydynamic_w_2026-10.pdf", layout=True)
    kept = _dynamic(text)
    start = text.index("La valeur estimée de l'indice Belpex H")
    end = text.index("Toutefois", start)
    assert _dynamic(text[:start] + text[end:]) == kept
    with pytest.raises(ExtractorError, match="index in no stated unit"):
        _dynamic(text.replace("est de 145,02 €/MWh", "est de 145,02 € par MWh"))


def test_a_dynamic_feed_in_formula_in_another_unit_or_price_is_refused() -> None:
    """The feed-in card's "0.1 * BELPEXH -1.3" is a row under "Prix de
    l'énergie injection (c€/kWh)", on a Belpex H stated "est de 122,20€/MWh",
    and prints 10,92 c/kWh, the formula at it. Either unit restated, or the
    formula restated tenfold under them, fails the card as a missing formula
    does."""
    text = fixture_text("totalenergies_injection_mydynamic_w_2026-10.pdf", layout=True)
    leg, _month = parse_injection_card("totalenergies_mydynamic", text, "wallonia")
    assert leg is not None
    assert (leg.factor, leg.base) == pytest.approx((1.0, -0.013))
    for stated, restated, message in (
        ("injection\n(c€/kWh)", "injection\n(€/MWh)", "formula in €/MWh"),
        ("est de 122,20€/MWh", "est de 12,220c€/kWh", "index in c€/kWh"),
        ("0.1 * BELPEXH -1.3", "1 * BELPEXH -13", r"formula gives 109\.20"),
    ):
        assert stated in text
        with pytest.raises(ExtractorError, match=message):
            parse_injection_card(
                "totalenergies_mydynamic", text.replace(stated, restated), "wallonia"
            )

    # Up to September 2026 the product card printed both sentences, the
    # feed-in one second, and only its own unit counts for the feed-in.
    text = fixture_text("totalenergies_dynamic_w.pdf", layout=True)
    with pytest.raises(ExtractorError, match="index in c€/kWh"):
        _extract_injection(
            text.replace("est de 104,4958 €/MWh", "est de 10,44958 c€/kWh"), "dynamic"
        )
    other = _extract_injection(
        text.replace("est de 110,75016 €/MWh", "est de 11,075016 c€/kWh"), "dynamic"
    )
    assert other == _extract_injection(text, "dynamic")


def test_a_variable_formula_in_another_unit_is_refused() -> None:
    """The month formulas are read in c€/kWh off the same column heading. A
    card whose footnote states the green contribution always prints them, so
    one stated in another unit fails it the way a missing formula does. Any
    other card is refused too: the heading is its printed rates' as well."""
    text = fixture_text("totalenergies_electricite_variable_v_2026-10.pdf", layout=True)
    energy = parse_snapshot(
        "totalenergies_electricite_variable", text, "flanders"
    ).energy
    assert isinstance(energy, VariableRates)
    assert energy.formula_factor == pytest.approx(1.16388)
    assert text.count("fixe 1 (c€/kWh)") == 1
    with pytest.raises(ExtractorError, match="variable formula in €/MWh, not c€/kWh"):
        parse_snapshot(
            "totalenergies_electricite_variable",
            text.replace("fixe 1 (c€/kWh)", "fixe 1 (€/MWh)"),
            "flanders",
        )

    text = fixture_text("totalenergies_mycomfort_v.pdf", layout=True)
    kept = parse_snapshot("totalenergies_mycomfort", text, "flanders").energy
    assert isinstance(kept, VariableRates)
    assert kept.month_indexed
    assert text.count("fixe 0 (c€/kWh)") == 1
    with pytest.raises(ExtractorError, match="energy block headings"):
        parse_snapshot(
            "totalenergies_mycomfort",
            text.replace("fixe 0 (c€/kWh)", "fixe 0 (€/MWh)"),
            "flanders",
        )


@pytest.mark.parametrize(
    ("fixture", "heading"),
    [
        ("totalenergies_pro_procomfort_v_2026-11.pdf", "fixe 0 (c€/kWh)"),
        ("totalenergies_pro_procomfort_v_2026-11_nl.pdf", "vergoeding 0 (c€/kWh)"),
    ],
)
def test_a_professional_card_under_another_unit_is_refused(
    fixture: str, heading: str
) -> None:
    """The professional cards print the same table, "Prix de l'énergie" and
    "Energieprijs" over "(c€/kWh)", and no footnote stating the contribution.
    The heading is the printed rates' as well as the formula's, so a card
    heading them in another unit is refused rather than billed."""
    text = fixture_text(fixture, layout=True)
    kept = parse_snapshot("totalenergies_pro_procomfort", text, "flanders").energy
    assert isinstance(kept, VariableRates)
    assert kept.month_indexed
    assert text.count(heading) == 1
    with pytest.raises(ExtractorError, match="energy block headings"):
        parse_snapshot(
            "totalenergies_pro_procomfort",
            text.replace(heading, heading.replace("c€/kWh", "€/MWh")),
            "flanders",
        )


@pytest.mark.parametrize(
    ("fixture", "contract"),
    [
        ("totalenergies_injection_mycomfort_v_2026-10.pdf", "totalenergies_mycomfort"),
        (
            "totalenergies_injection_pro_procomfort_v_2026-11.pdf",
            "totalenergies_pro_procomfort",
        ),
    ],
)
def test_a_monthly_feed_in_formula_in_another_unit_is_dropped(
    fixture: str, contract: str
) -> None:
    """The monthly feed-in formula "0.02151 * BELPEXM -0.625" is read in
    c€/kWh off its heading. Stated in another unit it is dropped, as a formula
    the card does not print would be, and the month's printed figure is
    credited as it stands."""
    text = fixture_text(fixture, layout=True)
    kept, _month = parse_injection_card(contract, text, "flanders")
    assert kept is not None
    assert kept.month_indexed
    assert text.count("injection\n(c€/kWh)") == 1
    leg, _month = parse_injection_card(
        contract, text.replace("injection\n(c€/kWh)", "injection\n(€/MWh)"), "flanders"
    )
    assert leg is not None
    assert leg.current == kept.current
    assert leg.factor is None
    assert leg.base is None
    assert leg.formula is None
    assert not leg.month_indexed


# Each statement pattern on crafted text that a backtracking one would read
# again from every position: heading words over and over, a heading and a run
# of blanks, estimate words with digits or signs and no unit, titles with no
# month under them.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "crafted",
    [
        "Prix de l’énergie " * 20_000,
        "Prix de l’énergie" + " " * 100_000,
        "énergie prélevée " * 20_000,
        "énergie prélevée est de " + "1" * 100_000,
        "énergie injectée est de 1 " + "€" * 100_000,
        "énergie injectée est de 1 €/MWh en " * 10_000,
        "TotalEnergies " * 20_000,
        "TotalEnergies x" + " " * 100_000,
    ],
)
def test_a_crafted_statement_is_read_in_time(crafted: str) -> None:
    started = time.perf_counter()
    for pattern in (
        formulas._PRICE_UNIT_RE,
        formulas._CONSUMPTION_ESTIMATE_RE,
        formulas._INJECTION_ESTIMATE_RE,
        formulas._CARD_MONTH_RE,
    ):
        pattern.search(crafted)
    formulas.unit_refused(crafted, (len(crafted), len(crafted)))
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    ("typed", "signed_on", "prices", "contribution"),
    [
        # The prices the card prints, less its 1,57 of contribution.
        ({}, "2026-10-05", (0.2117, 0.2295, 0.1962), 0.0157),
        # A typed price is the contract's, which includes it too.
        (
            {"manual_energy_single": 0.22},
            "2026-10-05",
            (0.2043, 0.2295, 0.1962),
            0.0157,
        ),
        # One of a day and night pair, the other off the card.
        ({"manual_energy_peak": 0.24}, "2026-10-05", (0.2117, 0.2243, 0.1962), 0.0157),
        # As Edit settings showed the card's own up to 2026.12.40.
        (
            {"manual_energy_single": 0.2117},
            "2026-10-05",
            (0.2117, 0.2295, 0.1962),
            0.0157,
        ),
        ({"manual_yearly_fee": 10.0}, "2026-10-05", (0.2117, 0.2295, 0.1962), 0.0157),
        # Typed for a contract signed on today's card.
        ({"manual_energy_single": 0.22}, "2026-12-05", (0.2, 0.2295, 0.1962), 0.02),
    ],
)
async def test_a_contract_keeps_the_green_contribution_in_its_price(
    hass: Any,
    freezer: Any,
    typed: dict[str, Any],
    signed_on: str,
    prices: tuple[float, float, float],
    contribution: float,
) -> None:
    """ "Le prix de l'énergie consommée est fixé pendant la période
    contractuelle", contribution included. It followed each later card: in
    Brussels an October contract was billed 25,39 where its card prints
    25,62."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    contract = "totalenergies_electricite_fixe"
    signed = parse_snapshot(
        contract,
        fixture_text("totalenergies_electricite_fixe_v_2026-10.pdf", layout=True),
        "flanders",
    )
    assert signed.taxes.renewables_signed is True
    assert isinstance(signed.energy, FixedRates)
    today = replace(
        signed,
        energy=replace(signed.energy, single=0.3),
        taxes=replace(signed.taxes, flanders_renewables=0.02),
    )
    entry = make_entry(
        supplier="totalenergies",
        contract=contract,
        region="flanders",
        dso="fluvius_antwerpen",
        contract_start_date=signed_on,
        **typed,
    )
    args = (hass, MagicMock(), EXTRACTORS["totalenergies"], contract, "flanders")
    with (
        patch(
            "custom_components.be_electricity_prices.cohort.month_card",
            AsyncMock(return_value=signed),
        ),
        patch(
            "custom_components.be_electricity_prices.cohort._snapshot_for_month",
            AsyncMock(return_value=today),
        ),
    ):
        live = (await _cohort_legs(*args, entry, today)).splice(today)
        month = await _effective_snapshot_for_month(
            *args, date(2026, 12, 1), today, entry
        )
    for billed in (live, month):
        energy = billed.energy
        assert isinstance(energy, FixedRates)
        assert (energy.single, energy.peak, energy.offpeak) == pytest.approx(prices)
        assert billed.taxes.flanders_renewables == pytest.approx(contribution)
        assert billed.taxes.federal_excise == today.taxes.federal_excise


def test_a_card_billing_the_contribution_apart_signs_none() -> None:
    """Up to September 2026 the row prints it beside the price, and a contract
    follows the month's figure."""
    snap = parse_snapshot(
        "totalenergies_mycomfort_fixed",
        fixture_text("totalenergies_mycomfort_fixed_w.pdf", layout=True),
        "wallonia",
    )
    assert snap.taxes.wallonia_renewables > 0
    assert snap.taxes.renewables_signed is False


async def test_a_signed_feed_in_formula_is_credited_without_a_day_ahead_source(
    hass: Any, freezer: Any
) -> None:
    """Issue #233: February's card credits 0,02132 x Belpex_M - 0,625 and
    December's 0,03137 x Belpex_M - 0,5, printed as 6,80 at November's 232,7
    EUR/MWh. A February contract with no ENTSO-E key and no keyless setting was
    credited December's 6,80, where its own formula gives 4,34."""
    from custom_components.be_electricity_prices.injection import (
        _compute_injection_price,
    )

    contract, region = "totalenergies_mycomfort", "flanders"

    def card(fixture: str) -> Any:
        return parse_snapshot(contract, fixture_text(fixture, layout=True), region)

    freezer.move_to("2026-12-15 12:00:00+01:00")
    signed = card("totalenergies_mycomfort_v_2026-02.pdf")
    feed_in, _month = parse_injection_card(
        contract,
        fixture_text("totalenergies_injection_mycomfort_v_2026-12.pdf", layout=True),
        region,
    )
    today = replace(card("totalenergies_mycomfort_v_2026-12.pdf"), injection=feed_in)
    assert feed_in is not None and feed_in.current == pytest.approx(0.068)
    entry = make_entry(
        supplier="totalenergies",
        contract=contract,
        region=region,
        dso="fluvius_antwerpen",
        meter="mono",
        solar_regime="injection",
        contract_start_date="2026-02-15",
    )
    with (
        patch(
            "custom_components.be_electricity_prices.cohort.signing_day_card",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_electricity_prices.cohort.month_card",
            AsyncMock(return_value=signed),
        ),
    ):
        legs = await _cohort_legs(
            hass,
            MagicMock(),
            EXTRACTORS["totalenergies"],
            contract,
            region,
            entry,
            today,
        )
    index = (0.068 + 0.005) / 0.3137
    assert index == pytest.approx(0.2327, abs=5e-5)
    credited = _compute_injection_price(legs.splice(today), entry, {})
    assert credited == pytest.approx(0.2132 * index - 0.00625)
    assert credited == pytest.approx(0.0434, abs=5e-5)
