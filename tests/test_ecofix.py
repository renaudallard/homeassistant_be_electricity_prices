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

"""Ecofix PDF extractor tests against May 2026 fixtures."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.cohort import (
    _effective_snapshot_for_month,
)
from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg
from custom_components.be_electricity_prices.const import (
    FLUVIUS_CARD_LABELS,
    FLUVIUS_KEYS,
)
from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    _pdf,
    ecofix,
)
from custom_components.be_electricity_prices.providers._ecofix_formulas import (
    _MOTION_INDEX_RE,
    _dynamic_formula_match,
    _extract_injection,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import ExtractorError
from custom_components.be_electricity_prices.providers.ecofix import (
    _extract_fee_and_flanders_renewables,
    _extract_flanders_dsos,
    _extract_publication,
    _head_probe_ids,
    parse_snapshot,
)
from custom_components.be_electricity_prices.snapshot_resolve import _resolve_snapshot
from tests import FIXTURES, fixture_text, make_entry

_MOTION_ONLINE = "ecofix_motion_online.pdf"
_MOTION = "ecofix_motion.pdf"
_FLEXY = "ecofix_flexy.pdf"
_BE_MOTION_PLUS = "ecofix_be_motion_plus.pdf"


def _layout(name: str) -> str:
    return fixture_text(name, layout=True)


# ---- registry ---------------------------------------------------------------


def test_ecofix_is_registered() -> None:
    assert "ecofix" in EXTRACTORS
    extractor = EXTRACTORS["ecofix"]
    assert extractor.label == "Ecofix"
    assert {c.id for c in extractor.contracts} == {
        "ecofix_motion",
        "ecofix_motion_online",
        "ecofix_flexy",
        "ecofix_flexy_online",
        "ecofix_be_motion",
        "ecofix_be_motion_plus",
        "ecofix_be_flexy",
        "ecofix_be_flexy_plus",
    }
    # Brussels is not on any current Ecofix card; the registry must
    # advertise Flanders + Wallonia only so config-flow doesn't offer
    # Ecofix to Brussels households where every fetch would fail.
    for contract in extractor.contracts:
        assert "brussels" not in contract.regions


def test_afname_anchor_does_not_reach_injection_formula() -> None:
    # The Afname match is tempered so it can't cross the Injectie label:
    # if the consumption formula is reworded/absent, the Afname anchor
    # must fail rather than bind the injection formula to consumption.
    txt = _layout(_MOTION)
    assert _dynamic_formula_match(txt, "Afname") is not None
    broken = txt.replace("x Belpex 15M) + 1,1020", "x BelpexFOO) + 1,1020", 1)
    # Consumption formula gone -> Afname anchor returns None (clean miss),
    # NOT the injection block's formula further down the page.
    assert _dynamic_formula_match(broken, "Afname") is None


# ---- Motion Online (dynamic, low yearly fee) --------------------------------


@pytest.mark.parametrize(
    ("contract", "fixture", "printed", "restated"),
    [
        (
            "ecofix_flexy",
            _FLEXY,
            "vergoeding (€ cent/kWh)\n(€/jaar)",
            "vergoeding (€/kWh)\n(€/jaar)",
        ),
        (
            "ecofix_flexy",
            _FLEXY,
            "vergoeding (€ cent/kWh)\n(€/jaar)",
            "vergoeding (€ cent/kWh)\n(€/maand)",
        ),
        ("ecofix_flexy", _FLEXY, "vergoeding (€ cent/kWh)\n(€/jaar)", "vergoeding"),
        (
            "ecofix_motion",
            _MOTION,
            "(€ cent/kWh)\n(€/jaar) & WKK",
            "(€ cent/kWh)\n(€/maand) & WKK",
        ),
    ],
    ids=["flexy-price", "flexy-fee", "flexy-dropped", "motion-fee"],
)
def test_a_block_headed_in_another_unit_is_refused(
    contract: str, fixture: str, printed: str, restated: str
) -> None:
    """The Vlaanderen block's headings are the only statement of the units
    of its energy price and its fee: read without them, a price restated in
    €/kWh was a hundredth of itself and a fee restated a month a twelfth."""
    text = _layout(fixture)
    assert text.count(printed) == 1
    parse_snapshot(contract, text, "flanders", "test://x")
    with pytest.raises(ExtractorError, match="Vlaanderen block is headed"):
        parse_snapshot(
            contract, text.replace(printed, restated), "flanders", "test://x"
        )


def test_motion_online_energy_formula() -> None:
    snap = parse_snapshot(
        "ecofix_motion_online", _layout(_MOTION_ONLINE), "flanders", "test://mo"
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is True
    assert snap.energy.yearly_fixed_fee == pytest.approx(10.0)
    # PDF: (0.1010 x Belpex 15M) + 0,9  c€/kWh ex-VAT, 6% VAT applied.
    # factor_pdf * 1.06 * 10 = 0.1010 * 10.6 = 1.0706
    # base_pdf * 1.06 / 100  = 0.9   * 0.0106 = 0.009540
    assert snap.energy.factor == pytest.approx(1.0706, rel=1e-4)
    assert snap.energy.base == pytest.approx(0.00954, rel=1e-4)
    # At spot 100 EUR/MWh = 0.10 EUR/kWh, all-in energy ~0.11660 EUR/kWh.
    assert snap.energy.factor * 0.10 + snap.energy.base == pytest.approx(0.1166)


def test_motion_online_injection() -> None:
    snap = parse_snapshot(
        "ecofix_motion_online", _layout(_MOTION_ONLINE), "wallonia", "test://mo"
    )
    inj = snap.injection
    assert inj is not None
    # PDF: (0.0884 x Belpex 15M) - 0.5000 c€/kWh ex-VAT.
    # Injection is VAT-exempt for residential, so no VAT applied.
    assert inj.factor == pytest.approx(0.884, rel=1e-4)
    assert inj.base == pytest.approx(-0.005, rel=1e-4)
    # Indicative monthly average printed on the card.
    assert inj.current == pytest.approx(0.0483)


def test_motion_online_publication() -> None:
    snap = parse_snapshot(
        "ecofix_motion_online", _layout(_MOTION_ONLINE), "flanders", "test://mo"
    )
    assert snap.publication_label == "2026-05"
    # Last day of May 2026: Sunday 31st.
    assert snap.valid_until == date(2026, 5, 31)


def test_motion_online_taxes_flanders() -> None:
    snap = parse_snapshot(
        "ecofix_motion_online", _layout(_MOTION_ONLINE), "flanders", "test://mo"
    )
    assert snap.taxes.federal_excise == pytest.approx(0.0503288)
    assert snap.taxes.energy_contribution == pytest.approx(0.0020417)
    assert snap.taxes.flanders_renewables == pytest.approx(0.016)
    # Flanders pays no Wallonia connection fee or Wallonia renewables.
    assert snap.taxes.wallonia_renewables == 0.0
    assert snap.taxes.region_connection_fee == 0.0
    assert snap.taxes.vat_rate == 0.0


def test_motion_online_taxes_wallonia() -> None:
    snap = parse_snapshot(
        "ecofix_motion_online", _layout(_MOTION_ONLINE), "wallonia", "test://mo"
    )
    assert snap.taxes.wallonia_renewables == pytest.approx(0.0305)
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    assert snap.taxes.flanders_renewables == 0.0


def test_motion_online_flanders_dsos() -> None:
    snap = parse_snapshot(
        "ecofix_motion_online", _layout(_MOTION_ONLINE), "flanders", "test://mo"
    )
    expected_keys = set(FLUVIUS_KEYS)
    assert set(snap.dsos) == expected_keys
    # Issue reporter is on Fluvius Kempen (= fluvius_iveka in the
    # integration's DSO key namespace).
    iveka = snap.dsos["fluvius_iveka"]
    assert iveka.distribution_single == pytest.approx(0.0633708)
    assert iveka.distribution_exclusive_night == pytest.approx(0.056606)
    assert iveka.capacity_eur_per_kw_year == pytest.approx(59.5794)
    assert iveka.data_management_per_year == pytest.approx(18.92)
    # Analog-meter prosumer rate is attached to every Flanders overlay,
    # digital rows included. Nothing filters it by meter type: the only gate
    # is _compensation_kva, which bills the prosumer fee on Walloon
    # compensation entries alone, so on a Flemish overlay it is never read.
    assert iveka.prosumer_eur_per_kva_year == pytest.approx(67.79)


def test_dynamic_injection_missing_formula_is_fatal() -> None:
    # The injection Belpex 15M formula is mandatory on every dynamic card;
    # a miss must raise rather than silently zeroing the spot-indexed
    # feed-in credit (this was the only injection path that returned None).
    text = _layout(_MOTION).replace("Injectie", "XXX")
    with pytest.raises(ExtractorError, match="Belpex 15M formula missing"):
        _extract_injection(text, "dynamic")


def test_flanders_data_management_column_follows_metering_regime() -> None:
    # The Fluvius row carries two data-management columns: per-kwartier
    # (quarter-hourly, billed to dynamic contracts) and monthly/yearly
    # (billed to Flexy). They are equal on today's cards, so craft a table
    # where they diverge and assert each kind reads its own column.
    rows = "".join(
        f"{label} 52,3679 5,35329 4,81301 11,11 22,22\n"
        for label in FLUVIUS_CARD_LABELS
    )
    text = (
        "Vlaams gewest Digitale meter\n"
        + rows
        + "Vlaams gewest Analoge meter\n"
        + rows.replace("22,22", "33,33")
        + "Ecofix Gas & Power\n"
    )
    dynamic = _extract_flanders_dsos(text, "dynamic")
    variable = _extract_flanders_dsos(text, "variable")
    assert all(o.data_management_per_year == 11.11 for o in dynamic.values())
    assert all(o.data_management_per_year == 22.22 for o in variable.values())


def test_motion_online_wallonia_dsos() -> None:
    snap = parse_snapshot(
        "ecofix_motion_online", _layout(_MOTION_ONLINE), "wallonia", "test://mo"
    )
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1087)
    assert aieg.distribution_peak == pytest.approx(0.1205)
    assert aieg.distribution_offpeak == pytest.approx(0.0666)
    assert aieg.distribution_pic == pytest.approx(0.1508)
    assert aieg.distribution_medium == pytest.approx(0.0982)
    assert aieg.distribution_eco == pytest.approx(0.0456)
    assert aieg.transport == pytest.approx(0.0274)
    assert aieg.data_management_per_year == pytest.approx(19.49)
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(81.03)


# ---- Motion (dynamic, full yearly fee + Ecofix Digi) ------------------------


def test_motion_energy_formula() -> None:
    snap = parse_snapshot("ecofix_motion", _layout(_MOTION), "flanders", "test://m")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is True
    # 60,00 a year and Ecofix Digi's 5,99 a month.
    assert snap.energy.yearly_fixed_fee == pytest.approx(131.88)
    # PDF: (0.1000 x Belpex 15M) + 1.1020  c€/kWh ex-VAT.
    # factor = 0.1000 * 1.06 * 10 = 1.0600
    # base   = 1.1020 * 1.06 / 100 = 0.0116812
    assert snap.energy.factor == pytest.approx(1.06, rel=1e-4)
    assert snap.energy.base == pytest.approx(0.0116812, rel=1e-4)


def test_motion_publication_and_renewables_match_motion_online() -> None:
    """Motion and Motion Online ship the same monthly DSO + tax overlay
    even though the energy formula and yearly fee differ. Pin the
    parser so a future supplier-side divergence raises a real test
    failure rather than silently changing the bill.
    """
    snap_m = parse_snapshot("ecofix_motion", _layout(_MOTION), "flanders", "x")
    snap_mo = parse_snapshot(
        "ecofix_motion_online", _layout(_MOTION_ONLINE), "flanders", "x"
    )
    assert snap_m.taxes.flanders_renewables == snap_mo.taxes.flanders_renewables
    assert snap_m.taxes.federal_excise == snap_mo.taxes.federal_excise
    assert snap_m.taxes.energy_contribution == snap_mo.taxes.energy_contribution
    assert snap_m.publication_label == snap_mo.publication_label
    assert snap_m.dsos["fluvius_iveka"] == snap_mo.dsos["fluvius_iveka"]


# ---- Be Motion, Be Motion+ (dynamic, three years) ----------------------------


@pytest.mark.parametrize("region", ["flanders", "wallonia"])
@pytest.mark.parametrize(
    ("contract", "fee", "factor", "base"),
    [
        # 65,00 a year and Ecofix Digi's 5,99 a month, (0,1050 x Belpex 15M) + 2,2000.
        ("ecofix_be_motion", 136.88, 1.113, 0.02332),
        # No price for Digi, (0,1300 x Belpex 15M) + 3,5000.
        ("ecofix_be_motion_plus", 65.0, 1.378, 0.0371),
    ],
)
def test_be_motion_reads_off_the_archive_s_reading_of_its_card(
    contract: str, fee: float, factor: float, base: float, region: str
) -> None:
    text = (FIXTURES / f"archive_text_{contract}_2026-12.txt").read_text("utf-8")
    snap = parse_snapshot(contract, text, region)
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is True
    assert snap.energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.energy.factor == pytest.approx(factor)
    assert snap.energy.base == pytest.approx(base)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.884)
    assert snap.injection.base == pytest.approx(-0.005)
    assert snap.publication_label == "2026-12"
    assert set(snap.dsos) == set(ecofix._areas(region))
    renewables = (snap.taxes.flanders_renewables, snap.taxes.wallonia_renewables)
    assert renewables == pytest.approx(
        (0.016, 0.0) if region == "flanders" else (0.0, 0.0305)
    )


def test_be_motion_plus_prints_no_price_for_digi_in_its_own_text() -> None:
    """The May 2026 card, from before Ecofix's cards were page images (issue
    #239): the box of Ecofix Digi has neither unit nor amount there either, so
    it is no line the archive's reading left out."""
    text = _layout(_BE_MOTION_PLUS)
    assert "\nEcofix Digi Friends with benefits\n" in text
    snap = parse_snapshot("ecofix_be_motion_plus", text, "flanders")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)
    assert snap.energy.factor == pytest.approx(1.378)
    assert snap.energy.base == pytest.approx(0.0371)
    assert snap.publication_label == "2026-05"


@pytest.mark.parametrize("region", ["flanders", "wallonia"])
@pytest.mark.parametrize(
    ("contract", "fee", "factor", "current"),
    [
        # 65,00 a year and Ecofix Digi, (BELPEX-RLP-M * 0,1150) + 3,5000.
        ("ecofix_be_flexy", 136.88, 1.219, 0.3268),
        # No price for Digi, (BELPEX-RLP-M * 0,1300) + 3,5000.
        ("ecofix_be_flexy_plus", 65.0, 1.378, 0.3646),
    ],
)
def test_be_flexy_reads_off_the_archive_s_reading_of_its_card(
    contract: str, fee: float, factor: float, current: float, region: str
) -> None:
    text = (FIXTURES / f"archive_text_{contract}_2026-12.txt").read_text("utf-8")
    snap = parse_snapshot(contract, text, region)
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.energy.current == pytest.approx(current)
    assert snap.energy.formula_factor == pytest.approx(factor)
    assert snap.energy.formula_base == pytest.approx(0.0371)
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.1989)
    assert snap.injection.factor == pytest.approx(0.884)
    assert snap.injection.base == pytest.approx(-0.005)
    assert snap.injection.spp_indexed
    assert snap.publication_label == "2026-12"
    assert set(snap.dsos) == set(ecofix._areas(region))
    renewables = (snap.taxes.flanders_renewables, snap.taxes.wallonia_renewables)
    assert renewables == pytest.approx(
        (0.016, 0.0) if region == "flanders" else (0.0, 0.0305)
    )


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("ecofix_be_motion", "Be_Motion"),
        ("ecofix_be_motion_plus", "Be_Motion+"),
        ("ecofix_be_flexy", "Be_Flexy"),
        ("ecofix_be_flexy_plus", "Be_Flexy+"),
    ],
)
async def test_a_plus_in_the_name_reaches_the_portal_as_it_is_filed(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, contract: str, name: str
) -> None:
    """Two cards are filed under a name with a plus in it, which a form or a
    query string would have read as a space."""
    # The local test server speaks plain http, on the loopback.
    monkeypatch.setattr(_pdf, "_refusal", lambda _url, _hosts=None: None)
    asked: list[str] = []

    async def answer(request: web.Request) -> web.Response:
        asked.append(request.path)
        return web.Response(headers={"ETag": '"december"'})

    app = web.Application()
    app.router.add_get("/{name:.*}", answer)
    async with TestServer(app) as server, ClientSession() as session:
        monkeypatch.setattr(ecofix, "_BASE_URL", str(server.make_url("/current")))
        key = await ecofix.probe(session, contract, "flanders")
    assert key is not None and "december" in key
    assert asked == [f"/current/EL_Ecofix_{name}_NL.pdf"]


# ---- Flexy (variable, RLP-M monthly) ----------------------------------------


def test_flexy_is_variable_with_indicative_monthly_rate() -> None:
    snap = parse_snapshot("ecofix_flexy", _layout(_FLEXY), "flanders", "test://f")
    assert isinstance(snap.energy, VariableRates)
    # PDF prints "Maandprijs: 11,81 11,81 11,81 11,81" - same value
    # across mono / peak / off-peak / exclusive night today.
    assert snap.energy.current == pytest.approx(0.1181)
    assert snap.energy.peak == pytest.approx(0.1181)
    assert snap.energy.offpeak == pytest.approx(0.1181)
    assert snap.energy.exclusive_night == pytest.approx(0.1181)
    assert snap.energy.yearly_fixed_fee == pytest.approx(131.88)
    assert snap.energy.formula is not None and "BELPEX-RLP-M" in snap.energy.formula


# ---- Ecofix Digi (a monthly charge beside the yearly fee) --------------------


@pytest.mark.parametrize(
    ("contract", "fixture", "fee"),
    [("ecofix_motion", _MOTION, 60.0), ("ecofix_flexy", _FLEXY, 60.0)],
)
def test_the_digi_charge_is_billed_beside_the_yearly_fee(
    contract: str, fixture: str, fee: float
) -> None:
    """Ecofix puts its app in every Motion and Flexy contract at 5,99 EUR a
    month, and the reader billed the yearly fee alone, 71,88 EUR a year
    short. A card whose box names no price, as Be Motion+'s, charges none."""
    text = _layout(fixture)
    billed = parse_snapshot(contract, text, "wallonia").energy
    assert billed.yearly_fixed_fee == pytest.approx(fee + 12 * 5.99)
    dearer = text.replace("\n5,99\n", "\n7,50\n")
    assert dearer != text
    raised = parse_snapshot(contract, dearer, "wallonia").energy
    assert raised.yearly_fixed_fee == pytest.approx(fee + 90.0)
    free = text.replace("\n5,99\n", "\n").replace("Digi (€/maand)", "Digi")
    unpriced = parse_snapshot(contract, free, "wallonia").energy
    assert unpriced.yearly_fixed_fee == pytest.approx(fee)


@pytest.mark.parametrize(
    ("printed", "restated"),
    [
        # A line the archive's reading was not sure of is left out of it.
        ("\n5,99\n", "\n"),
        ("Ecofix Digi (€/maand)", "Ecofix Digi"),
        ("Ecofix Digi (€/maand)", "Ecofix Digi (€/jaar)"),
    ],
)
def test_a_digi_box_half_read_is_refused(printed: str, restated: str) -> None:
    text = _layout(_MOTION)
    assert text.count(printed) == 1
    with pytest.raises(ExtractorError, match="Ecofix Digi box"):
        parse_snapshot("ecofix_motion", text.replace(printed, restated), "flanders")


@pytest.mark.parametrize(
    "contract",
    [
        "ecofix_motion",
        "ecofix_flexy",
        "ecofix_be_motion",
        "ecofix_be_motion_plus",
        "ecofix_be_flexy",
        "ecofix_be_flexy_plus",
    ],
)
def test_a_card_whose_digi_box_is_not_found_is_refused(contract: str) -> None:
    """Every card but the Online ones has the box. With its heading left out of
    the archive's reading, or run into another line, the yearly fee was billed
    alone, 71,88 EUR a year short."""
    if contract.startswith("ecofix_be_"):
        text = (FIXTURES / f"archive_text_{contract}_2026-12.txt").read_text("utf-8")
    else:
        text = _layout(_MOTION if contract == "ecofix_motion" else _FLEXY)
    parse_snapshot(contract, text, "flanders")
    [heading] = re.findall(r"^Ecofix Digi[^\n]*\n", text, re.MULTILINE)
    for restated in (
        text.replace(heading, ""),
        text.replace(heading, heading.replace("Ecofix ", "")),
        text.replace("\n" + heading, " " + heading),
    ):
        assert restated != text
        with pytest.raises(ExtractorError, match="Ecofix Digi box is not on the card"):
            parse_snapshot(contract, restated, "flanders")


def test_an_online_card_naming_digi_charges_nothing_for_it() -> None:
    """The Online cards say they give no right to Ecofix Digi, in a sentence
    whose lines may break anywhere."""
    text = _layout(_MOTION_ONLINE)
    named = "Geen toegang tot Ecofix Digi & Ecofix"
    assert named in text
    for shown in (
        text,
        text.replace(named, "Geen toegang tot\nEcofix Digi & Ecofix"),
        text.replace("voordelen van Ecofix Digi", "voordelen van\nEcofix Digi"),
    ):
        energy = parse_snapshot("ecofix_motion_online", shown, "flanders").energy
        assert energy.yearly_fixed_fee == pytest.approx(10.0)


def test_flexy_energy_resolves_the_delivery_month_on_its_formulas() -> None:
    """The card bills "op basis van de index die van toepassing is tijdens de
    periode waarvoor je wordt gefactureerd" on (BELPEX-RLP-M * 0,1020) +
    1,2000 c/kWh excl. VAT per register, and prints its Maandprijs at an
    earlier month's index: the Mei 2026 card's 11,81 inverts to 97,47
    EUR/MWh, March's mean over every DSO column. With day-ahead prices the
    delivery month is billed on its own mean; without, the printed figure."""
    snap = parse_snapshot("ecofix_flexy", _layout(_FLEXY), "flanders", "test://f")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and energy.rlp_indexed
    assert energy.rlp_blend == "columns"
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
        assert factor is not None and base is not None and printed is not None
        # c/kWh per EUR/MWh -> x10 onto a EUR/kWh spot, /100 base, both + VAT.
        assert factor == pytest.approx(0.1020 * 10.0 * 1.06)
        assert base == pytest.approx(1.2 / 100.0 * 1.06)
        assert (printed - base) / factor == pytest.approx(0.09747, abs=5e-5)
    leg = _month_indexed_leg(snap, SimpleNamespace(data={"api_key": "k"}))  # type: ignore[arg-type]
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.rlp_indexed and leg.rlp_blend == "columns"
    noon = datetime(2026, 1, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    assert energy_eur_per_kwh(leg, noon, 0.11095, meter="mono") == pytest.approx(
        (110.95 * 0.1020 + 1.2) * 1.06 / 100.0
    )
    assert _month_indexed_leg(snap, SimpleNamespace(data={})) is None  # type: ignore[arg-type]


def test_flexy_missing_a_register_formula_keeps_the_printed_figures() -> None:
    """A card that stops printing one of the four formulas keeps the printed
    figures for every register rather than billing a register on another's
    formula; the live check reports it against the registry flag."""
    text = _layout(_FLEXY)
    cut = text.replace("Uitsluitend nachtmeter:", "Uitsluitend:", 1)
    assert cut != text
    energy = parse_snapshot("ecofix_flexy", cut, "flanders", "test://f").energy
    assert isinstance(energy, VariableRates)
    assert not energy.month_indexed
    assert energy.formula_factor is None
    assert energy.current == pytest.approx(0.1181)


_MOTION_BOX = "Energieprijs\nvergoeding Bijdrage groene energie\n(€ cent/kWh)"
_FLEXY_HEADING = "Formules voor verbruik & injectie (€cent/kWh excl BTW)"


@pytest.mark.parametrize(
    ("unit", "found"),
    [("(€/MWh)", "€/MWh"), ("(€ cent/MWh)", "€cent/MWh"), ("", "€/jaar")],
)
def test_a_motion_formula_in_another_unit_is_refused(unit: str, found: str) -> None:
    """Both Motion formulas sit in the energy price box, whose "(€ cent/kWh)"
    is the one statement of their unit; the WKK and Walloon columns' own sit
    closer to them. A box stating another unit, or none, which reads the
    fixed fee's "(€/jaar)" in its place, refuses the card for consumption and
    feed-in alike, as a formula that does not read does."""
    text = _layout(_MOTION)
    assert text.count(_MOTION_BOX) == 1
    restated = text.replace(_MOTION_BOX, _MOTION_BOX.replace("(€ cent/kWh)", unit))
    with pytest.raises(
        ExtractorError, match=f"Afname formula in {found}, expected € cent/kWh"
    ):
        parse_snapshot("ecofix_motion", restated, "flanders", "test://m")
    with pytest.raises(
        ExtractorError, match=f"Injectie formula in {found}, expected € cent/kWh"
    ):
        _extract_injection(restated, "dynamic")
    snap = parse_snapshot("ecofix_motion", text, "flanders", "test://m")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.06, rel=1e-4)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.884, rel=1e-4)


@pytest.mark.parametrize(
    "restated", ["(€/MWh excl BTW)", "(€cent/kWh incl BTW)", "(€cent/kWh)", ""]
)
def test_flexy_formulas_in_another_unit_are_dropped(restated: str) -> None:
    """Flexy's formulas are read as c€/kWh before VAT, what their heading
    states on every card. Under a heading stating another unit or VAT basis,
    or none, the card keeps its printed figures and drops every formula,
    consumption and feed-in, as it drops one that does not read."""
    text = _layout(_FLEXY)
    assert text.count(_FLEXY_HEADING) == 1
    snap = parse_snapshot(
        "ecofix_flexy",
        text.replace(
            _FLEXY_HEADING, _FLEXY_HEADING.replace("(€cent/kWh excl BTW)", restated)
        ),
        "flanders",
        "test://f",
    )
    energy, injection = snap.energy, snap.injection
    assert isinstance(energy, VariableRates) and injection is not None
    assert energy.current == pytest.approx(0.1181)
    assert not energy.month_indexed
    assert energy.formula_factor is None and energy.formula is None
    assert injection.current == pytest.approx(0.0432)
    assert injection.factor is None and injection.base is None
    assert not injection.spp_indexed and injection.formula is None


_MOTION_INDEX = "(uitgedrukt in €/MWh)"


@pytest.mark.parametrize(
    ("unit", "found"), [("(uitgedrukt in c€/kWh)", "c€/kWh"), ("", "no stated unit")]
)
def test_a_motion_belpex_in_another_unit_is_refused(unit: str, found: str) -> None:
    """The formulas' factor is scaled for a Belpex 15M in EUR/MWh, the unit
    its definition states on every Motion card. A card defining it in
    c€/kWh, with the Afname factor restated tenfold to match, would bill ten
    times out under an unchanged box, so a definition stating another unit,
    or none, refuses the card for consumption and feed-in alike."""
    text = _layout(_MOTION)
    assert text.count(_MOTION_INDEX) == 1
    restated = text.replace(_MOTION_INDEX, unit).replace(
        "(0,1000 x Belpex 15M)", "(1,0000 x Belpex 15M)"
    )
    with pytest.raises(
        ExtractorError,
        match=f"Afname formula on a Belpex 15M in {found}, expected €/MWh",
    ):
        parse_snapshot("ecofix_motion", restated, "flanders", "test://m")
    with pytest.raises(
        ExtractorError,
        match=f"Injectie formula on a Belpex 15M in {found}, expected €/MWh",
    ):
        _extract_injection(restated, "dynamic")
    snap = parse_snapshot("ecofix_motion", text, "flanders", "test://m")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.06, rel=1e-4)


def test_a_motion_box_under_longer_headings_still_reads() -> None:
    """The headings of the boxes beside the energy price box sit between its
    word and its unit, 36 characters on every Motion card. Grown to 106,
    three times over, they still leave the box the card's one statement of
    the formulas' unit, so the card reads."""
    text = _layout(_MOTION)
    between = "vergoeding Bijdrage groene energie\n"
    assert text.count(_MOTION_BOX) == 1
    longer = text.replace(_MOTION_BOX, _MOTION_BOX.replace(between, between * 3))
    snap = parse_snapshot("ecofix_motion", longer, "flanders", "test://m")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.06, rel=1e-4)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.884, rel=1e-4)


@pytest.mark.parametrize(
    ("contract", "statement", "spelling"),
    [
        ("ecofix_motion", "(€ cent/kWh)", "(€cent/kWh)"),
        ("ecofix_flexy", "(€cent/kWh excl BTW)", "(€ cent/kWh excl BTW)"),
        ("ecofix_flexy", "(€cent/kWh excl BTW)", "(€cent/kWh excl. BTW)"),
    ],
)
def test_a_unit_in_the_other_spelling_ecofix_prints_still_reads(
    contract: str, statement: str, spelling: str
) -> None:
    """Every Ecofix card prints the unit both as "€ cent/kWh" and as
    "€cent/kWh", and Ecofix writes "excl BTW" over Flexy's formulas and
    "excl. BTW" beside Motion's. A statement in the spelling the card uses
    elsewhere states the same unit, so the formulas still read."""
    name = _MOTION if contract == "ecofix_motion" else _FLEXY
    heading = _MOTION_BOX if contract == "ecofix_motion" else _FLEXY_HEADING
    text = _layout(name)
    assert text.count(heading) == 1
    respelt = text.replace(heading, heading.replace(statement, spelling))
    snap = parse_snapshot(contract, respelt, "flanders", "test://e")
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.884, rel=1e-4)
    if contract == "ecofix_motion":
        assert isinstance(snap.energy, DynamicRates)
        assert snap.energy.factor == pytest.approx(1.06, rel=1e-4)
    else:
        assert isinstance(snap.energy, VariableRates)
        assert snap.energy.month_indexed
        assert snap.energy.formula_factor == pytest.approx(0.1020 * 10.0 * 1.06)
        assert snap.injection.spp_indexed


async def test_a_month_with_no_card_bills_its_own_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """No archive holds an Ecofix card for January 2026, so the current card
    stands in for it, and its printed Maandprijs is another month's price:
    19,04 c/kWh on the October card went on every month before August. An
    entry with day-ahead prices bills the stand-in on its formula at the
    month's own mean instead."""
    freezer.move_to("2026-10-23 12:00:00+02:00")
    raw = parse_snapshot("ecofix_flexy", _layout(_FLEXY), "flanders", "test://f")
    entry = make_entry(
        supplier="ecofix",
        contract="ecofix_flexy",
        region="flanders",
        dso="fluvius_antwerpen",
        api_key="k",
    )
    current = _resolve_snapshot(entry, raw)
    snap = await _effective_snapshot_for_month(
        hass,
        MagicMock(),
        EXTRACTORS["ecofix"],
        "ecofix_flexy",
        "flanders",
        date(2026, 1, 1),
        current,
        entry,
        current_raw=raw,
    )
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.factor == pytest.approx(0.1020 * 10.0 * 1.06)
    assert snap.energy.rlp_indexed and snap.energy.index_realised is None


def test_the_archive_is_asked_for_the_may_2026_cards() -> None:
    """Ecofix keeps no archive of its own and overwrites its cards in place,
    so the repository's archive is the only copy of a past month. It holds
    the May 2026 cards, filed by hand from the copies these tests read, and
    the month cache has to ask for them or May bills on the current card."""
    from custom_components.be_electricity_prices.snapshot_months import (
        _card_archive_may_hold,
    )

    ecofix_ex = EXTRACTORS["ecofix"]
    today = date(2026, 10, 5)
    assert _card_archive_may_hold(
        ecofix_ex, "ecofix_flexy", "flanders", date(2026, 5, 1), today, None
    )
    assert not _card_archive_may_hold(
        ecofix_ex, "ecofix_flexy", "flanders", date(2026, 4, 1), today, None
    )


def test_publication_scan_skips_colliding_version_token() -> None:
    # The product name prints on the line above the month; a future
    # "Versie 2026" header token must not shadow the real month line.
    label, valid = _extract_publication("Ecofix Motion Online Versie 2026\nMei 2026\n")
    assert label == "2026-05"
    assert valid == date(2026, 5, 31)


def test_missing_wallonia_connection_fee_is_fatal() -> None:
    # The Walloon connection fee is mandatory; a miss must raise rather
    # than silently zero it.
    text = _layout(_FLEXY).replace("Aansluitingsvergoeding", "XXX")
    with pytest.raises(ExtractorError, match="connection fee"):
        parse_snapshot("ecofix_flexy", text, "wallonia", "test://f")


@pytest.mark.parametrize("region", ["flanders", "wallonia"])
def test_a_card_without_the_abolished_contribution_row_parses(region: str) -> None:
    """The levy was abolished on 2026-08-01 and the suppliers that switched
    deleted the row; every other Flemish parser reads its absence as zero,
    while this one refused the card and took all four contracts offline."""
    text = _layout(_MOTION)
    dropped = text.replace("Energiebijdrage 0,20417 ", "", 1)
    assert dropped != text
    snap = parse_snapshot("ecofix_motion", dropped, region, "x")
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.federal_excise == pytest.approx(0.0503288)


def test_a_flat_excise_row_wins_over_the_degressive_table() -> None:
    """The August 2026 measure flattened the household excise into one
    "Bijzondere accijns" rate; a card printing it in place of the table, or
    beside it, bills that rate with no bands."""
    text = _layout(_MOTION)
    flat = text.replace(
        "Verbruik tussen 0 & 3.000 kWh 5,03288", "Bijzondere accijns 4,876", 1
    )
    assert flat != text
    snap = parse_snapshot("ecofix_motion", flat, "flanders", "x")
    assert snap.taxes.federal_excise == pytest.approx(0.04876)
    assert snap.taxes.federal_excise_bands is None
    both = text.replace(
        "Federale toeslagen en heffingen",
        "Federale toeslagen en heffingen\nBijzondere accijns 4,876",
        1,
    )
    assert both != text
    snap = parse_snapshot("ecofix_motion", both, "flanders", "x")
    assert snap.taxes.federal_excise == pytest.approx(0.04876)
    assert snap.taxes.federal_excise_bands is None


def test_an_excise_table_from_0_to_20000_kwh_is_read() -> None:
    """The law of 25 October 2026 set the household excise as one rate over
    tranches from 0 to 20.000 kWh, a table Ecopower's November card prints
    where every earlier one started at 0 to 3.000 kWh. The card rewritten
    on that table reads its first row's rate."""
    text = _layout(_MOTION)
    new = text.replace("Verbruik tussen 0 & 3.000 kWh 5,03288\n", "", 1).replace(
        "Verbruik tussen 3.000 & 20.000 kWh", "Verbruik tussen 0 & 20.000 kWh", 1
    )
    assert "0 & 3.000" not in new and "0 & 20.000 kWh 5,03288" in new
    snap = parse_snapshot("ecofix_motion", new, "flanders", "x")
    assert snap.taxes.federal_excise == pytest.approx(0.0503288)


def test_the_degressive_table_is_still_read_into_bands() -> None:
    snap = parse_snapshot("ecofix_motion", _layout(_MOTION), "flanders", "x")
    assert snap.taxes.federal_excise_bands is not None
    assert snap.taxes.federal_excise_bands[0][1] == pytest.approx(0.0503288)


def test_flexy_injection_carries_the_spp_formula() -> None:
    """The card states "Injectie: (BELPEX-SPP-M * 0,0884) - 0,5000" and says
    the settlement uses "de index die van toepassing is tijdens de periode
    waarvoor je wordt gefactureerd". spp_indexed routes the coefficients to
    the delivery month's weighted mean and keeps them off the hourly spot;
    the printed Maandprijs stays as the keyless fallback."""
    snap = parse_snapshot("ecofix_flexy", _layout(_FLEXY), "wallonia", "test://f")
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0432)
    # c/kWh per EUR/MWh of index -> a x10 factor onto a EUR/kWh spot, /100 base.
    assert inj.factor == pytest.approx(0.884)
    assert inj.base == pytest.approx(-0.005)
    assert inj.spp_indexed is True
    assert inj.formula is not None and "BELPEX-SPP-M" in inj.formula


def test_flexy_printed_figure_is_two_months_stale() -> None:
    """Why the formula is worth parsing. Invert the Mei 2026 card's printed
    4,32 c/kWh through its own coefficients and the index comes out at 54,52
    EUR/MWh, which is MARCH's SPP-weighted mean, not May's."""
    snap = parse_snapshot("ecofix_flexy", _layout(_FLEXY), "wallonia", "test://f")
    inj = snap.injection
    assert inj is not None and inj.factor is not None and inj.base is not None
    assert inj.current is not None
    implied_index = (inj.current - inj.base) / inj.factor
    assert implied_index == pytest.approx(0.05452, abs=1e-5)
    # April's own index credits less than half of what the card printed.
    assert inj.factor * 0.029166 + inj.base == pytest.approx(0.02078, abs=1e-5)


def test_flexy_injection_is_never_priced_per_hour() -> None:
    """Month coefficients on a variable card. The old comment refused to emit
    them at all for fear of exactly this, and was right to: without the flag
    the engine would credit whatever the current slot costs."""
    from custom_components.be_electricity_prices.injection import (
        _injection_is_spot_formula,
    )

    snap = parse_snapshot("ecofix_flexy", _layout(_FLEXY), "wallonia", "test://f")
    assert snap.injection is not None
    assert _injection_is_spot_formula(snap.injection, snap.energy) is False


def test_flexy_renewables_survives_number_before_verbruik_layout() -> None:
    # The July 2026 Flexy card moved the Vlaanderen renewable onto its own
    # line ABOVE the "Verbruik" label ("1,60\nVerbruik" instead of
    # "Verbruik 1,60"), which raised "Vlaanderen renewables not found" and
    # took the whole card offline. Both orders must yield 0.016 EUR/kWh.
    base = _layout(_FLEXY)
    assert "Verbruik 1,60" in base
    snap_same = parse_snapshot("ecofix_flexy", base, "flanders", "test://f")
    assert snap_same.taxes.flanders_renewables == pytest.approx(0.016)

    reflowed = base.replace("Verbruik 1,60", "1,60\nVerbruik", 1)
    snap_reflow = parse_snapshot("ecofix_flexy", reflowed, "flanders", "test://f")
    assert snap_reflow.taxes.flanders_renewables == pytest.approx(0.016)


def test_wallonia_renewable_shares_a_line_with_the_maandprijs_row() -> None:
    # The Wallonia figure can land on the line straight after a Maandprijs
    # row that ends in an empty-column slash, which is what this card does:
    # "Maandprijs: 4,32 4,32 4,32 /" and then "3,05". The scan skips
    # Maandprijs rows, so that pair took the 3,05 with it and the next line
    # accepted was the injection row, billing a feed-in price as the levy:
    # 5,81 c€/kWh against the card's 3,05, about 97 EUR a year on 3500 kWh.
    base = _layout(_FLEXY)
    assert "Maandprijs: 4,32 4,32 4,32 /\n3,05" in base
    assert parse_snapshot(
        "ecofix_flexy", base, "wallonia", "test://f"
    ).taxes.wallonia_renewables == pytest.approx(0.0305)

    joined = base.replace(
        "Maandprijs: 4,32 4,32 4,32 /\n3,05",
        "Maandprijs: 4,32 4,32 4,32 / 3,05",
        1,
    )
    assert joined != base, "the reflow did not change the card"
    assert parse_snapshot(
        "ecofix_flexy_online", joined, "wallonia", "test://fo"
    ).taxes.wallonia_renewables == pytest.approx(0.0305)


# ---- ORES sub-area drift detection -----------------------------------------


def test_ores_subarea_drift_is_rejected() -> None:
    """The Wallonia card lists 9 ORES sub-areas with identical numbers;
    the parser collapses them to one ``ores`` overlay. If a future card
    splits sub-areas (different numbers per row), the parser must raise
    rather than silently bill at the first sub-area's rate.
    """
    text = _layout(_MOTION_ONLINE)
    # Tweak one ORES row so its monohoraire rate diverges from the rest.
    bumped = text.replace(
        "ORES (Namur) 11,98 13,27 7,39",
        "ORES (Namur) 99,99 13,27 7,39",
        1,
    )
    with pytest.raises(ExtractorError, match=r"ORES sub-area .* diverged"):
        parse_snapshot("ecofix_motion_online", bumped, "wallonia", "x")


# ---- partial network tables -------------------------------------------------


def _without_rows(text: str, *prefixes: str) -> str:
    kept = [line for line in text.splitlines() if not line.strip().startswith(prefixes)]
    assert len(kept) < len(text.splitlines())
    return "\n".join(kept)


@pytest.mark.parametrize(
    ("region", "prefixes", "missing"),
    [
        ("flanders", ("Fluvius Limburg",), "fluvius_limburg"),
        ("wallonia", ("AIESH",), "aiesh"),
        ("wallonia", ("ORES",), "ores"),
    ],
)
async def test_a_live_card_missing_an_area_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    region: str,
    prefixes: tuple[str, ...],
    missing: str,
) -> None:
    """A row that stops reading leaves its area out of the card, which a
    card read for its own month keeps. The live card is refused for it: an
    entry on that area would fail every tick with no overlay to price from.
    ORES counts as one of the Walloon areas, so losing all nine of its rows
    is refused too."""
    text = _without_rows(_layout(_MOTION), *prefixes)
    snap = parse_snapshot("ecofix_motion", text, region, "x")
    assert missing not in snap.dsos and snap.dsos
    monkeypatch.setattr(ecofix, "fetch_pdf_text_layout", AsyncMock(return_value=text))
    with pytest.raises(
        ExtractorError, match=rf"DSO rows not found for \['{missing}'\]"
    ):
        await ecofix.fetch(MagicMock(), "ecofix_motion", region)


@pytest.mark.parametrize("region", ["flanders", "wallonia"])
def test_a_network_table_with_no_row_read_is_refused(region: str) -> None:
    """Every row relabelled: nothing reads at all, which is a layout change
    rather than a row gone missing."""
    text = _layout(_MOTION).replace("Fluvius ", "Netgebied ")
    text = text.replace("ORES (", "Netgebied (")
    for label in ("AIEG", "AIESH", "WAVRE", "TECTEO - RESA"):
        text = text.replace(label, "Netgebied")
    with pytest.raises(ExtractorError, match="no DSO row read"):
        parse_snapshot("ecofix_motion", text, region, "x")


def test_unknown_contract_raises() -> None:
    with pytest.raises(ExtractorError, match="unknown Ecofix contract"):
        parse_snapshot("bogus", _layout(_MOTION_ONLINE), "wallonia", "x")


def test_flexy_swapped_fee_and_renewable_columns_are_rejected() -> None:
    """The variable branch reads the fee and the Flemish renewable from two
    SEPARATE positional anchors, so a reflowed card silently swaps them. The
    dynamic branch below cannot: it takes max/min of one slice. Measured on
    this fixture the swap bills a 1,60 EUR/jaar fee with 0,6000 EUR/kWh of
    renewables, which is +1.985,60 EUR a year at 3.500 kWh, so it has to
    fail loudly instead."""
    text = _layout(_FLEXY)
    fee, renewable = _extract_fee_and_flanders_renewables(text, "variable")
    assert fee == pytest.approx(60.0)
    assert renewable == pytest.approx(0.016)

    swapped = text.replace("60,00 meter Piekuren", "1,60 meter Piekuren", 1)
    if "Verbruik 1,60" in swapped:
        swapped = swapped.replace("Verbruik 1,60", "Verbruik 60,00", 1)
    else:
        swapped = swapped.replace("1,60\nVerbruik", "60,00\nVerbruik", 1)
    assert swapped != text, "the swap did not change the card"
    with pytest.raises(ExtractorError, match="columns swapped"):
        _extract_fee_and_flanders_renewables(swapped, "variable")


def test_flexy_online_reads_the_flexy_card_unchanged() -> None:
    """Fed ONE card's text, both ids read it the same way: what this pins is
    the dispatch, not the product. It does not say the two cards are laid out
    alike, and they are not. Flexy Online keeps the Wallonia renewable on the
    Maandprijs line where Flexy breaks the line before it, which is a real
    difference this test cannot see and
    ``test_wallonia_renewable_shares_a_line_with_the_maandprijs_row`` covers.
    The products also price differently, each card carrying its own
    coefficients and fee."""
    text = _layout(_FLEXY)
    as_flexy = parse_snapshot("ecofix_flexy", text, "flanders")
    as_online = parse_snapshot("ecofix_flexy_online", text, "flanders")
    assert as_online.energy == as_flexy.energy
    assert as_online.taxes == as_flexy.taxes
    assert as_online.contract == "ecofix_flexy_online"


# ---- discover() fallback -----------------------------------------------------


class _HeadResponse:
    history = ()

    def __init__(self, status: int) -> None:
        self.status = status
        self.headers: dict[str, str] = {}

    async def __aenter__(self) -> _HeadResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _StubHeadSession:
    """Minimal session: returns 200 for the URLs in ``ok``, else 404."""

    def __init__(self, ok: set[str]) -> None:
        self._ok = ok

    def head(self, url: str, *_args: Any, **_kwargs: Any) -> _HeadResponse:
        return _HeadResponse(200 if url in self._ok else 404)


def test_head_probe_fallback_returns_every_contract_whose_url_200s() -> None:
    """The listing is the discovery surface now; this is what runs when the
    listing itself is unreachable, so it still has to hold."""
    base = "https://portal.ecofixgp.be/docs/prices/current"
    session = _StubHeadSession(
        ok={
            f"{base}/EL_Ecofix_Motion_NL.pdf",
            f"{base}/EL_Ecofix_Motion_Online_NL.pdf",
            f"{base}/EL_Ecofix_Flexy_NL.pdf",
        }
    )
    discovered = asyncio.run(_head_probe_ids(session))  # type: ignore[arg-type]
    assert discovered == {"ecofix_motion", "ecofix_motion_online", "ecofix_flexy"}


def test_head_probe_fallback_drops_a_retired_product() -> None:
    base = "https://portal.ecofixgp.be/docs/prices/current"
    # Simulate Ecofix retiring "Motion" while keeping the other two.
    session = _StubHeadSession(
        ok={
            f"{base}/EL_Ecofix_Motion_Online_NL.pdf",
            f"{base}/EL_Ecofix_Flexy_NL.pdf",
        }
    )
    discovered = asyncio.run(_head_probe_ids(session))  # type: ignore[arg-type]
    assert discovered == {"ecofix_motion_online", "ecofix_flexy"}


def _quietly(read: Callable[[], object]) -> Callable[[], None]:
    """``read``, whatever it makes of a card it cannot parse."""

    def call() -> None:
        with contextlib.suppress(ExtractorError):
            read()

    return call


# Card text a host could serve instead, about 100,000 characters each, on
# which a pattern was tried again from every place it could start: block
# headings with no closing heading after them, a long number before the
# Flexy fee and renewables labels, WKK headers with no unit after them, Walloon
# headings with no levy unit, ORES labels with no closing bracket, and unit
# statements whose bracket never closes after a formula.
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(
            _quietly(lambda: ecofix._flanders_energy_block("Vlaanderen " * 9_000)),
            id="energy block",
        ),
        pytest.param(
            _quietly(
                lambda: _extract_fee_and_flanders_renewables(
                    "Vlaanderen " + "1" * 100_000 + " Wallonië", "variable"
                )
            ),
            id="flexy renewables",
        ),
        pytest.param(
            _quietly(
                lambda: _extract_fee_and_flanders_renewables(
                    "Vaste Energieprijs Vlaanderen " * 10 + "1" * 100_000, "variable"
                )
            ),
            id="flexy fee",
        ),
        pytest.param(
            _quietly(
                lambda: _extract_fee_and_flanders_renewables(
                    "Vlaanderen\n" + "& WKK (€ cent\n" * 7_000 + "Wallonië", "dynamic"
                )
            ),
            id="wkk unit",
        ),
        pytest.param(
            _quietly(
                lambda: _extract_flanders_dsos(
                    "Vlaams gewest Digitale meter " * 3_400, "dynamic"
                )
            ),
            id="digital table",
        ),
        pytest.param(
            _quietly(
                lambda: _extract_flanders_dsos(
                    "Vlaams gewest Analoge meter " * 3_600, "dynamic"
                )
            ),
            id="analog table",
        ),
        pytest.param(
            _quietly(
                lambda: ecofix._extract_wallonia_renewables(
                    "Wallonië Bijdrage groene energie (€ " * 2_800
                )
            ),
            id="walloon renewables",
        ),
        pytest.param(lambda: ecofix._extract_ores("ORES (\n" * 14_000), id="ores rows"),
        pytest.param(
            _quietly(
                lambda: _extract_injection(
                    "Injectie (0,1 x Belpex 15M) + 1 " + "Energieprijs (" * 7_000,
                    "dynamic",
                )
            ),
            id="motion unit",
        ),
        pytest.param(
            lambda: _MOTION_INDEX_RE.search("(uitgedrukt in" + " " * 40_000),
            id="motion index unit",
        ),
        pytest.param(
            _quietly(
                lambda: _extract_injection(
                    "Injectie: (BELPEX-SPP-M * 0,1) + 1\nMaandprijs 1,0\n"
                    + "Formules voor verbruik & injectie (" * 4_000,
                    "variable",
                )
            ),
            id="flexy unit",
        ),
        pytest.param(
            _quietly(
                lambda: ecofix._digi_per_year(
                    "Ecofix" + " " * 50_000 + "\nEcofix\n" * 7, boxed=True
                )
            ),
            id="digi name",
        ),
        pytest.param(
            _quietly(
                lambda: ecofix._digi_per_year(
                    "Ecofix Digi\n" + " \n" * 50_000 + "1", boxed=True
                )
            ),
            id="digi amount",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[], object],
) -> None:
    started = time.perf_counter()
    read()
    assert time.perf_counter() - started < 2.0
