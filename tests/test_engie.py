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

"""Engie PDF extractor tests against April 2026 fixtures."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest

from custom_components.be_electricity_prices.const import (
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    TimeOfUseRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import ExtractorError
from custom_components.be_electricity_prices.providers.engie import parse_snapshot
from tests import FIXTURES, fixture_text


def _dynamic_three_regions() -> dict[str, str]:
    return {
        REGION_FLANDERS: fixture_text("engie_dynamic_v.pdf"),
        REGION_WALLONIA: fixture_text("engie_dynamic_w.pdf"),
        REGION_BRUSSELS: fixture_text("engie_dynamic_b.pdf"),
    }


def test_engie_is_registered() -> None:
    assert "engie" in EXTRACTORS
    assert EXTRACTORS["engie"].label == "Engie"
    contract_ids = {c.id for c in EXTRACTORS["engie"].contracts}
    assert "engie_dynamic" in contract_ids
    assert "engie_empower_variable" in contract_ids
    assert "engie_empower_flextime" in contract_ids
    assert "engie_easy_fixed" in contract_ids
    assert "engie_easy_variable" in contract_ids


@pytest.mark.parametrize(
    ("contract", "name", "data"),
    [
        ("engie_easy_fixed", "engie_easy_fixed_v_2024-06", 13.95),
        ("engie_dynamic", "engie_dynamic_v_2024-06", 15.14),
    ],
)
def test_2024_flemish_data_fee_follows_the_meter_reading(
    contract: str, name: str, data: float
) -> None:
    """The 2024 cards print the Fluvius data-management fee twice, "regime de
    mesure : quart-horaire 15,14" and "mensuel/annuel 13,95". A household is
    read monthly or yearly unless a dynamic contract needs the quarter-hour
    reading, so only the dynamic cards bill 15,14."""
    text = (FIXTURES / f"{name}.pypdf72.txt").read_text(encoding="utf-8")
    snap = parse_snapshot(contract, {REGION_FLANDERS: text})
    assert snap.dsos["fluvius_antwerpen"].data_management_per_year == (
        pytest.approx(data)
    )


def test_empower_flextime_extracts_tou_triplet() -> None:
    # Empower Flextime shares the Empower Variable PDF; the Consommation
    # row carries the bi-horaire pair AND the Flextime triplet at indices
    # 4/5/6 (peak / transition / offpeak in c€/kWh).
    snap = parse_snapshot(
        "engie_empower_flextime",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    assert isinstance(snap.energy, TimeOfUseRates)
    # Pinned literals from April 2026 card; they re-index monthly so
    # this fixture is a frozen snapshot, not a forever-fact.
    assert snap.energy.peak == pytest.approx(0.16738)
    assert snap.energy.transition == pytest.approx(0.13072)
    assert snap.energy.offpeak == pytest.approx(0.09796)
    # Engie weekend rule differs from SmartFlex's: weekend keeps the
    # transition/offpeak split rather than collapsing to all-offpeak.
    assert snap.energy.weekend_rule == "weekend_no_peak"
    # Empower's yearly subscription fee lives on the "Prix mensuels" row
    # (not the standard "Type d'usage" anchor); the parser's fallback
    # regex captures it as 90,00 EUR.
    assert snap.energy.yearly_fixed_fee == pytest.approx(90.0)


def test_empower_flextime_injection_varies_by_slot() -> None:
    # Issue #34: the Flextime feed-in tariff has three per-slot rates
    # (Injection(3) columns 4/5/6), not the single non-flextime rate. The
    # extractor must surface the triplet so injection tracks the slot the
    # way consumption does.
    snap = parse_snapshot(
        "engie_empower_flextime",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    inj = snap.injection
    assert inj is not None
    assert inj.peak == pytest.approx(0.08417)
    assert inj.transition == pytest.approx(0.04834)
    assert inj.offpeak == pytest.approx(0.01465)


def test_empower_variable_injection_is_single_band_but_month_indexed() -> None:
    """The non-Flextime Empower variants credit ONE band, not a per-slot
    triplet, and index that band on the delivery month's EPEXDAM.

    This test used to assert only the two things that stayed true while the
    whole month-indexing was missing - peak is None, current is 4,918 - so it
    sat green through the defect it exists to catch. The coefficients are what
    make it a real assertion.
    """
    snap = parse_snapshot(
        "engie_empower_variable",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    inj = snap.injection
    assert inj is not None
    assert inj.peak is None
    assert inj.current == pytest.approx(0.04918)
    # "- Normal = 0,0300 + (0,0528 x EPEXDAM)", c/kWh per EUR/MWh, and NOT
    # grossed: the formula reproduces the printed figure with no 1,06, while
    # the energy leg's needs one.
    assert inj.factor == pytest.approx(0.0528 * 10.0)
    assert inj.base == pytest.approx(0.0300 / 100.0)
    assert inj.month_indexed is True
    assert inj.factor is not None and inj.base is not None
    assert inj.factor * 0.09257 + inj.base == pytest.approx(0.04918, abs=1e-5)


def test_the_walloon_column_head_bands_the_pair_whatever_the_meter() -> None:
    """The Walloon cards head the day/night pair "Bihoraire / IMPACT (19)
    Heures pleines / PIC-MEDIUM | Heures creuses / ECO" beside "Normal", and
    the Empower card "Bihoraire(17) / Impact(19)" over the same two: an Impact
    connection pays the pair by band, whatever meter the entry answered. The
    mono answer was billed "Normal" in every band, 8 to 11 EUR a year short on
    the October 2026 cards at an evening-weighted 3500 kWh. A Flemish or
    Brussels card says nothing about Impact."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    for name, contract, region, stated in (
        (
            "engie_empower_flextime_w.pdf",
            "engie_empower_variable",
            REGION_WALLONIA,
            True,
        ),
        (
            "engie_pro_easy_indexed_w.pdf",
            "engie_pro_easy_variable",
            REGION_WALLONIA,
            True,
        ),
        ("engie_easy_fixed_v.pdf", "engie_easy_fixed", REGION_FLANDERS, False),
        (
            "engie_pro_easy_indexed_b.pdf",
            "engie_pro_easy_variable",
            REGION_BRUSSELS,
            False,
        ),
    ):
        snap = parse_snapshot(contract, {region: fixture_text(name)})
        assert isinstance(snap.energy, (FixedRates, VariableRates)), name
        assert snap.energy.day_night_under_impact is stated, name

    snap = parse_snapshot(
        "engie_empower_variable",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    brussels = ZoneInfo("Europe/Brussels")
    eco = datetime(2026, 4, 15, 13, tzinfo=brussels)
    pic = datetime(2026, 4, 15, 19, tzinfo=brussels)
    for when, rate in ((eco, 0.11625), (pic, 0.15058)):
        assert energy_eur_per_kwh(
            snap.energy, when, None, "mono", REGION_WALLONIA, "impact"
        ) == pytest.approx(rate), when
    assert energy_eur_per_kwh(
        snap.energy, eco, None, "mono", REGION_WALLONIA, "bi_horaire"
    ) == pytest.approx(0.13775)
    # An entry holding a key bills the card on the delivery month's index
    # through the monthly leg, which carries the same statement.
    # At the index the card printed on (March 2026, 92,57 EUR/MWh) the leg
    # gives back the printed night rate in ECO.
    leg = _cohort_energy_from_archived(snap)
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.day_night_under_impact
    assert energy_eur_per_kwh(
        leg, eco, 0.09257, "mono", REGION_WALLONIA, "impact"
    ) == pytest.approx(0.11625, abs=1e-5)


def test_the_walloon_footnote_bands_the_pair_before_the_head() -> None:
    """Before the April 2026 head the Walloon cards state the same rule in a
    footnote, from November 2024: "Si vous optez pour la structure tarifaire
    incitative ... est égal à celui du tarif bihoraire heures pleines. Et ...
    la plage horaire la moins chère ... heures creuses." Read without it, a
    mono entry on Impact was billed "Normal" in every band from January to
    March 2026, and so was a contract signed on one of those cards. Empty
    House prints the footnote over its one price, with no pair to band, and
    the Brussels cards print it for their "structure tarifaire évoluée" of
    2028, which is not Impact. The footnote names consumption only, so the
    feed-in pair of the cards up to February 2025 keeps its registers."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    for name, contract, region, stated in (
        ("engie_flow_w_2024-12.pdf", "engie_flow", REGION_WALLONIA, True),
        ("engie_flow_w_2025-01.pdf", "engie_flow", REGION_WALLONIA, True),
        ("engie_easy_fixed_w_2025-11.pdf", "engie_easy_fixed", REGION_WALLONIA, True),
        ("engie_pro_flow_w_2024-11.pdf", "engie_pro_flow", REGION_WALLONIA, True),
        (
            "engie_pro_easy_variable_w_2024-12.pdf",
            "engie_pro_easy_variable",
            REGION_WALLONIA,
            True,
        ),
        (
            "engie_empty_house_w_2026-10.pdf",
            "engie_empty_house",
            REGION_WALLONIA,
            False,
        ),
        (
            "engie_pro_easy_indexed_b.pdf",
            "engie_pro_easy_variable",
            REGION_BRUSSELS,
            False,
        ),
    ):
        snap = parse_snapshot(contract, {region: fixture_text(name)})
        assert isinstance(snap.energy, (FixedRates, VariableRates)), name
        assert snap.energy.day_night_under_impact is stated, name
        assert snap.injection is not None, name
        assert not snap.injection.day_night_under_impact, name

    snap = parse_snapshot(
        "engie_easy_fixed",
        {REGION_WALLONIA: fixture_text("engie_easy_fixed_w_2025-11.pdf")},
    )
    brussels = ZoneInfo("Europe/Brussels")
    eco = datetime(2026, 2, 11, 13, tzinfo=brussels)
    medium = datetime(2026, 2, 11, 8, tzinfo=brussels)
    pic = datetime(2026, 2, 11, 19, tzinfo=brussels)
    for when, rate in ((eco, 0.13208), (medium, 0.16317), (pic, 0.16317)):
        assert energy_eur_per_kwh(
            snap.energy, when, None, "mono", REGION_WALLONIA, "impact"
        ) == pytest.approx(rate), when
    assert energy_eur_per_kwh(
        snap.energy, pic, None, "mono", REGION_WALLONIA, "bi_horaire"
    ) == pytest.approx(0.15207)
    # Flow's January 2025 card, printed at December's EPEXDAM (105,22), on
    # the monthly leg a signing cohort is billed through.
    flow = parse_snapshot(
        "engie_flow", {REGION_WALLONIA: fixture_text("engie_flow_w_2025-01.pdf")}
    )
    leg = _cohort_energy_from_archived(flow)
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.day_night_under_impact
    for when, rate in ((eco, 0.14027), (pic, 0.17279)):
        assert energy_eur_per_kwh(
            leg, when, 0.10522, "mono", REGION_WALLONIA, "impact"
        ) == pytest.approx(rate, abs=1e-5), when


def test_flextime_injection_is_a_month_indexed_triplet() -> None:
    """Flextime's card carries the same EPEXDAM sentence and prints THREE
    injection coefficient pairs, one per slot: "Flextime Heures pleines =
    0,0300 + (0,0906 x EPEXDAM)" and its two siblings. They travel on the
    per-slot fields, each reproducing its printed figure at the card's own
    index (March 2026: 92,57), and the single ``factor`` / ``base`` stay
    empty: the Normal pair would be a fourth formula nothing reads."""
    snap = parse_snapshot(
        "engie_empower_flextime",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    inj = snap.injection
    assert inj is not None
    assert inj.peak == pytest.approx(0.08417)
    assert inj.factor is None
    assert inj.base is None
    assert inj.month_indexed is True
    assert inj.factor_peak == pytest.approx(0.0906 * 10.0)
    assert inj.factor_transition == pytest.approx(0.0519 * 10.0)
    assert inj.factor_offpeak == pytest.approx(0.0155 * 10.0)
    for base in (inj.base_peak, inj.base_transition, inj.base_offpeak):
        assert base == pytest.approx(0.0300 / 100.0)
    assert inj.factor_peak is not None and inj.base_peak is not None
    assert inj.factor_peak * 0.09257 + inj.base_peak == pytest.approx(
        inj.peak, abs=1e-5
    )
    assert inj.formula is not None and "Flextime" in inj.formula


def test_flextime_energy_is_month_indexed_per_band() -> None:
    """The Flextime bands are formulas on the DELIVERY month's EPEXDAM like
    the bi-hourly ones beside them, and the printed triplet is last month's:
    "Flextime Heures pleines = 2,9422 + (0,1388 x EPEXDAM)" reproduces the
    printed 16,738 only at March's 92,57. The card was billing that figure
    for the whole of April while Empower Variable on the same PDF re-priced."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    snap = parse_snapshot(
        "engie_empower_flextime",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    energy = snap.energy
    assert isinstance(energy, TimeOfUseRates)
    assert energy.month_indexed is True
    assert energy.formula_factor_peak == pytest.approx(0.1388 * 10.0 * 1.06)
    assert energy.formula_base_peak == pytest.approx(2.9422 / 100.0 * 1.06)
    assert energy.formula_factor_transition == pytest.approx(0.1084 * 10.0 * 1.06)
    assert energy.formula_factor_offpeak == pytest.approx(0.0856 * 10.0 * 1.06)
    assert energy.formula_factor_peak is not None
    assert energy.formula_base_peak is not None
    assert energy.formula_factor_peak * 0.09257 + energy.formula_base_peak == (
        pytest.approx(energy.peak, abs=1e-5)
    )

    from types import SimpleNamespace

    entry = SimpleNamespace(data={"contract": "engie_empower_flextime", "api_key": "k"})
    leg = _month_indexed_leg(snap, entry)  # type: ignore[arg-type]
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.weekend_rule == "weekend_no_peak"
    mean = 0.07893  # April 2026 arithmetic mean, EUR/kWh

    def at(day: int, hour: int) -> float:
        when = datetime(2026, 4, day, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        return energy_eur_per_kwh(leg, when, mean, meter="dynamic", region="wallonia")

    # Wednesday 15 April: peak, transition and offpeak on their own pairs.
    assert at(15, 19) == pytest.approx(0.1388 * 10 * 1.06 * mean + 2.9422 / 100 * 1.06)
    assert at(15, 13) == pytest.approx(0.1084 * 10 * 1.06 * mean + 2.2972 / 100 * 1.06)
    assert at(15, 3) == pytest.approx(0.0856 * 10 * 1.06 * mean + 1.3172 / 100 * 1.06)
    # Saturday 18 April 19:00 is never peak on Flextime: the transition pair.
    assert at(18, 19) == pytest.approx(at(15, 13))
    # April's index sat under March's, so every band prices below the card.
    assert at(15, 19) < energy.peak
    # Without a key the printed triplet stands.
    assert (
        _month_indexed_leg(
            snap,
            SimpleNamespace(data={"contract": "engie_empower_flextime"}),  # type: ignore[arg-type]
        )
        is None
    )


def test_pro_flextime_binds_its_formulas_on_the_ex_vat_basis() -> None:
    """The professional card prints everything HTVA, so both legs bind with
    no 1,06 and the coefficients stay ex-VAT for apply_vat to resolve."""
    snap = parse_snapshot(
        "engie_pro_empower_flextime",
        {REGION_FLANDERS: fixture_text("engie_pro_empower_variable_v.pdf")},
    )
    energy = snap.energy
    assert isinstance(energy, TimeOfUseRates)
    assert energy.month_indexed is True
    inj = snap.injection
    assert inj is not None
    assert inj.month_indexed is True
    assert inj.factor_peak is not None and inj.base_peak is not None
    assert inj.vat_applies is True


def test_endex_injection_keeps_its_printed_rate() -> None:
    """Easy Variable prints a structurally identical injection formula on
    ENDEX101, and it must not be swept in as a month or spot formula: that
    index is a futures average over the month BEFORE delivery and the card
    states its value outright, so the printed figure is the billed rate with
    no lag to correct. ENTSO-E cannot produce it either. The pair is kept,
    flagged, for a signing cohort alone."""
    from custom_components.be_electricity_prices.injection import (
        _injection_is_spot_formula,
    )

    snap = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v.pdf")},
    )
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.04446)
    assert inj.month_indexed is False and inj.spp_indexed is False
    assert inj.forward_indexed is True
    assert not _injection_is_spot_formula(inj, snap.energy)


@pytest.mark.parametrize(
    ("fixture", "contract", "region", "fixed"),
    [
        ("engie_easy_fixed_w_2026-08.pdf", "engie_easy_fixed", REGION_WALLONIA, True),
        ("engie_easy_fixed_w_2026-11.pdf", "engie_easy_fixed", REGION_WALLONIA, True),
        ("engie_easy_fixed_w_2025-11.pdf", "engie_easy_fixed", REGION_WALLONIA, True),
        ("engie_easy_fixed_v.pdf", "engie_easy_fixed", REGION_FLANDERS, True),
        (
            "engie_empower_fixed_w_2026-11.pdf",
            "engie_empower_fixed",
            REGION_WALLONIA,
            True,
        ),
        (
            "engie_pro_easy_fixed_w_2026-11.pdf",
            "engie_pro_easy_fixed",
            REGION_WALLONIA,
            True,
        ),
        ("engie_easy_indexed_v.pdf", "engie_easy_variable", REGION_FLANDERS, False),
        (
            "engie_pro_empower_variable_v.pdf",
            "engie_pro_empower_variable",
            REGION_FLANDERS,
            False,
        ),
        (
            "engie_empower_flextime_w.pdf",
            "engie_empower_flextime",
            REGION_WALLONIA,
            False,
        ),
    ],
)
def test_a_fixed_card_fixes_its_feed_in_price_for_the_term(
    fixture: str, contract: str, region: str, fixed: bool
) -> None:
    """Engie's injection conditions make the feed-in price "toujours du meme
    type (variable ou fixe) que le prix d'electricite", so every fixed card,
    and no other, keeps its printed figure for the term (issue #177)."""
    snap = parse_snapshot(contract, {region: fixture_text(fixture)})
    assert snap.injection is not None
    assert snap.injection.fixed_for_term is fixed


def test_a_fixed_card_without_its_heading_tracks_each_month() -> None:
    """The flag is read off the heading, so a redesign that drops it falls
    back to a figure that follows each month's card."""
    text = re.sub(
        r"Prix\s+fixes\s+électricité",
        "Prix électricité",
        fixture_text("engie_easy_fixed_w_2026-08.pdf"),
    )
    snap = parse_snapshot("engie_easy_fixed", {REGION_WALLONIA: text})
    assert snap.injection is not None
    assert snap.injection.fixed_for_term is False


def test_a_fixed_cohort_keeps_its_signing_cards_feed_in_price() -> None:
    """Issue #177: an Easy Fixed contract signed on the August 2026 card is
    credited that card's 3,190 c/kWh for the term, not the 4,635 November's
    card prints."""
    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_injection_from_archived,
    )

    august = parse_snapshot(
        "engie_easy_fixed",
        {REGION_WALLONIA: fixture_text("engie_easy_fixed_w_2026-08.pdf")},
    )
    november = parse_snapshot(
        "engie_easy_fixed",
        {REGION_WALLONIA: fixture_text("engie_easy_fixed_w_2026-11.pdf")},
    )
    assert november.injection is not None
    assert november.injection.current == pytest.approx(0.04635)
    frozen = _cohort_injection_from_archived(august, november)
    assert frozen is not None
    assert frozen.current == pytest.approx(0.0319)


def test_empower_flextime_dsos_match_wallonia_set() -> None:
    snap = parse_snapshot(
        "engie_empower_flextime",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    assert {"aieg", "aiesh", "ores", "resa", "rew"} <= set(snap.dsos)


def test_dynamic_extracts_consumption_formula() -> None:
    snap = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    assert isinstance(snap.energy, DynamicRates)
    # PDF prints "hors TVA  0,8702 + (0,1039 x eSpot_15)" at 6% VAT.
    # Pinned literal so a unit-conversion bug that swaps 1.06 ⇄ 10
    # (visually identical: 0.1039 * 10.6 == 0.1039 * 1.06 * 10) can't
    # cancel out and pass the assertion.
    assert snap.energy.factor == pytest.approx(1.10134)
    assert snap.energy.base == pytest.approx(0.00922412)
    assert snap.energy.yearly_fixed_fee == pytest.approx(100.7)


def test_wallonia_ores_subarea_divergence_is_fatal() -> None:
    # The ~7 ORES sub-areas are numerically identical today and collapse
    # to one ORES key. If a future card diverges a sub-area, the parser
    # must raise rather than silently bill every ORES customer the first
    # sub-area's rates.
    wal = fixture_text("engie_dynamic_w.pdf").replace(
        "ORES (Est) 11,98", "ORES (Est) 99,98"
    )
    with pytest.raises(ExtractorError, match="ORES sub-area"):
        parse_snapshot("engie_dynamic", {REGION_WALLONIA: wal})


def test_wallonia_card_before_the_impact_bands_reads_seven_columns() -> None:
    """The cards up to December 2025 print the Walloon table in seven columns,
    without the three Impact bands, and no row of it read: a Walloon month
    before 2026 was left out of the bill whole."""
    snap = parse_snapshot(
        "engie_easy_fixed",
        {REGION_WALLONIA: fixture_text("engie_easy_fixed_w_2025-11.pdf")},
    )
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    # AIEG 9,46 9,56 7,65 7,00 19,08 78,99 2,98, Eneco's row of the month.
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.0946)
    assert aieg.distribution_peak == pytest.approx(0.0956)
    assert aieg.distribution_offpeak == pytest.approx(0.0765)
    assert aieg.distribution_exclusive_night == pytest.approx(0.0700)
    assert aieg.data_management_per_year == pytest.approx(19.08)
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(78.99)
    assert aieg.transport == pytest.approx(0.0298)
    assert aieg.distribution_pic is None


def test_dynamic_wallonia_card_before_the_impact_bands_reads_six_columns() -> None:
    """The dynamic cards print the same table without the prosumer tariff,
    which their header does not name either, so the transport is the sixth
    figure and nothing is read as a prosumer tariff."""
    snap = parse_snapshot(
        "engie_dynamic",
        {REGION_WALLONIA: fixture_text("engie_dynamic_w_2025-12.pdf")},
    )
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    rew = snap.dsos["rew"]
    # REGIE DE WAVRE 11,48 11,65 7,21 6,17 28,09 2,98
    assert rew.distribution_single == pytest.approx(0.1148)
    assert rew.distribution_exclusive_night == pytest.approx(0.0617)
    assert rew.data_management_per_year == pytest.approx(28.09)
    assert rew.transport == pytest.approx(0.0298)
    assert rew.prosumer_eur_per_kva_year is None


def test_wallonia_card_with_split_ores_sub_areas_leaves_ores_out() -> None:
    """The cards of November and December 2023 print each ORES sub-area on a
    distribution tariff of its own, which one ``ores`` area cannot tell
    apart. Such a card leaves ORES out rather than bill every sub-area on
    the Brabant Wallon row, and keeps the other areas and its energy: it is
    what a contract signed then is billed on."""
    text = fixture_text("engie_easy_fixed_w_2025-11.pdf")
    split = text.replace("ORES (Est) 10,79 11,46", "ORES (Est) 11,46 12,24")
    assert split != text, "the fixture stopped printing ORES (Est)"
    snap = parse_snapshot("engie_easy_fixed", {REGION_WALLONIA: split})
    assert set(snap.dsos) == {"aieg", "aiesh", "resa", "rew"}


def test_dynamic_bills_per_quarter_hour() -> None:
    """The card indexes on eSpot_15, the price of that precise quarter hour,
    so it settles on 96 slots a day. Engie is the only supplier that SETS
    ``quarter_hourly`` without pinning it, so flipping it to False would have
    moved the contract onto the hourly product with this file still green."""
    snap = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is True


def test_dynamic_card_before_october_2025_reads_hourly_espot() -> None:
    """The cards up to September 2025 index on the hourly eSpot, and the
    regex only knew eSpot_15, so every one of them failed to parse and a
    contract signed then was billed on the current card."""
    snap = parse_snapshot(
        "engie_dynamic",
        {REGION_FLANDERS: fixture_text("engie_dynamic_v_2025-09.pdf")},
    )
    assert snap.publication_label == "Septembre 2025"
    assert isinstance(snap.energy, DynamicRates)
    # "hors TVA 1,3163 + (0,1019 x eSpot)" at 6% VAT.
    assert snap.energy.factor == pytest.approx(1.08014)
    assert snap.energy.base == pytest.approx(0.01395278)
    assert snap.energy.quarter_hourly is False
    # Injection "-1,3050 + (0,1000 x eSpot)", VAT-exempt.
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)
    assert snap.injection.base == pytest.approx(-0.01305)


def test_dynamic_missing_vat_phrase_is_fatal() -> None:
    # The Dynamic formula is printed pre-VAT and scaled by the parsed VAT
    # multiplier; a reworded VAT header must raise rather than silently
    # fall back to 6%.
    texts = {
        region: text.replace("de tva comprise", "XXX")
        for region, text in _dynamic_three_regions().items()
    }
    with pytest.raises(ExtractorError, match="VAT multiplier"):
        parse_snapshot("engie_dynamic", texts)


def test_dynamic_extracts_injection_formula() -> None:
    snap = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    inj = snap.injection
    assert inj is not None
    # PDF injection: hors TVA  -1,3135 + (0,1000 x eSpot_15)
    # Residential injection is VAT-exempt so factor stays at 0.1000 * 10.
    assert inj.factor == pytest.approx(1.0)
    assert inj.base == pytest.approx(-0.013135)
    # Indicative monthly rate also surfaced (from the Injection(3) row).
    assert inj.current == pytest.approx(0.09136)


def _restate(text: str, old: str, new: str, nth: int = 0) -> str:
    """``text`` with the ``nth`` place it prints ``old``, counted from 0,
    printing ``new`` instead."""
    at = -1
    for _ in range(nth + 1):
        at = text.index(old, at + 1)
    return f"{text[:at]}{new}{text[at + len(old) :]}"


@pytest.mark.parametrize(
    ("statement", "restated", "message"),
    [
        (
            "Prix par kWh (c€/kWh)",
            "Prix par kWh (€/MWh)",
            "priced in €/MWh, expected c€/kWh or €cent/kWh",
        ),
        (
            "Prix par kWh (c€/kWh)",
            "Prix par kWh",
            "priced in no stated unit, expected c€/kWh or €cent/kWh",
        ),
        (
            "montant exprimé en c€/kWh",
            "montant exprimé en €/MWh",
            "stated to give €/MWh, expected c€/kWh",
        ),
        (
            "\nLe résultat de cette formule est un montant exprimé en c€/kWh.",
            "",
            "stated to give no stated unit, expected c€/kWh",
        ),
        (
            "Le résultat de cette formule est un montant exprimé en",
            "Le résultat de cette formule s'exprime en",
            "stated to give no stated unit, expected c€/kWh",
        ),
        (
            "sont exprimées en €/MWh",
            "sont exprimées en c€/kWh",
            "on eSpot in c€/kWh, expected €/MWh",
        ),
    ],
    ids=[
        "heading",
        "heading-dropped",
        "result",
        "result-dropped",
        "result-reworded",
        "index",
    ],
)
def test_dynamic_formula_in_another_unit_is_refused(
    statement: str, restated: str, message: str
) -> None:
    """The Dynamic formula is read in c€/kWh on eSpot in €/MWh, and the card
    says so three times: its column is headed "Prix par kWh (c€/kWh)", the
    footnote restating it ends "Le résultat de cette formule est un montant
    exprimé en c€/kWh", and "Les cotations eSpot_15 sont exprimées en €/MWh".
    A card stating another unit in any of them, no longer heading the column
    with one, or for April 2026 printing no result sentence, is refused
    rather than billed ten times out."""
    text = fixture_text("engie_dynamic_v.pdf")
    assert text.count(statement) >= 1
    snap = parse_snapshot("engie_dynamic", {REGION_FLANDERS: text})
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.10134)
    with pytest.raises(ExtractorError, match=f"consumption formula {message}"):
        parse_snapshot(
            "engie_dynamic", {REGION_FLANDERS: _restate(text, statement, restated)}
        )


@pytest.mark.parametrize(
    ("statement", "restated"),
    [
        ("montant exprimé en c€/kWh", "montant exprimé en €/MWh"),
        ("\nLe résultat de cette formule est un montant exprimé en c€/kWh.", ""),
    ],
    ids=["result", "result-dropped"],
)
def test_dynamic_injection_formula_in_another_unit_is_dropped(
    statement: str, restated: str
) -> None:
    """The feed-in formula is held to the same statements, the sentence under
    its own footnote's copy of it included. One it fails, or whose sentence
    is gone, is left out, as a missing one is, and the printed Injection(3)
    rate credited; the consumption formula, whose own sentence still says
    c€/kWh, stands."""
    text = fixture_text("engie_dynamic_v.pdf")
    inj = parse_snapshot("engie_dynamic", {REGION_FLANDERS: text}).injection
    assert inj is not None
    assert (inj.factor, inj.base) == pytest.approx((1.0, -0.013135))
    assert text.count(statement) == 2
    restated = _restate(text, statement, restated, nth=1)
    snap = parse_snapshot("engie_dynamic", {REGION_FLANDERS: restated})
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.10134)
    inj = snap.injection
    assert inj is not None
    assert (inj.factor, inj.base, inj.formula) == (None, None, None)
    assert inj.current == pytest.approx(0.09136)


def test_dynamic_formula_restated_tenfold_without_its_sentence_is_refused() -> None:
    """The column heading gives the printed prices' unit, which stays true of
    a formula restated in €/MWh, table and footnote alike: with its result
    sentence dropped as well, only the card's month tells the sentence is
    missing, and the card is refused rather than billed ten times out."""
    text = fixture_text("engie_dynamic_v.pdf")
    formula, tenfold = "0,8702 + (0,1039 x eSpot_15)", "8,702 + (1,039 x eSpot_15)"
    assert text.count(formula) == 2
    restated = _restate(
        text.replace(formula, tenfold),
        "\nLe résultat de cette formule est un montant exprimé en c€/kWh.",
        "",
    )
    with pytest.raises(
        ExtractorError, match="stated to give no stated unit, expected c€/kWh"
    ):
        parse_snapshot("engie_dynamic", {REGION_FLANDERS: restated})


def test_dynamic_card_before_october_2025_needs_no_result_sentence() -> None:
    """The cards for months before October 2025 print no result sentence and
    read as they always did. One naming no month at all is held to the
    sentence, as the current cards are."""
    text = fixture_text("engie_dynamic_v_2025-09.pdf")
    assert "Le résultat" not in text
    snap = parse_snapshot("engie_dynamic", {REGION_FLANDERS: text})
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.08014)
    unnamed = text.replace("contrats conclus en Septembre 2025", "contrats conclus")
    with pytest.raises(
        ExtractorError, match="stated to give no stated unit, expected c€/kWh"
    ):
        parse_snapshot("engie_dynamic", {REGION_FLANDERS: unnamed})


@pytest.mark.parametrize("leg", ["energy", "injection"])
@pytest.mark.parametrize(
    ("statement", "restated"),
    [
        ("montant exprimé en c€/kWh", "montant exprimé en €/MWh"),
        ("\nLe résultat de ces formules est un montant exprimé en c€/kWh.", ""),
    ],
    ids=["result", "result-dropped"],
)
def test_epexdam_formulas_in_another_unit_are_not_bound(
    leg: str, statement: str, restated: str
) -> None:
    """Under each block of EPEXDAM formulas the card says what they give,
    "Le résultat de ces formules est un montant exprimé en c€/kWh", the
    consumption block first. A block whose sentence names another unit, or is
    gone from this April 2026 card, is not bound, as one that does not
    reproduce its printed price is not: that leg keeps the figure its card
    prints, and the other leg its formula."""
    text = fixture_text("engie_empower_variable_v.pdf")
    snap = parse_snapshot("engie_empower_variable", {REGION_FLANDERS: text})
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.month_indexed
    assert snap.energy.formula_factor == pytest.approx(0.1171 * 10.0 * 1.06)
    assert snap.injection is not None
    assert snap.injection.month_indexed
    assert snap.injection.factor == pytest.approx(0.0528 * 10.0)
    assert text.count(statement) == 2
    restated = _restate(text, statement, restated, nth=0 if leg == "energy" else 1)
    snap = parse_snapshot("engie_empower_variable", {REGION_FLANDERS: restated})
    energy, inj = snap.energy, snap.injection
    assert isinstance(energy, VariableRates)
    assert inj is not None
    assert energy.current == pytest.approx(0.13775)
    assert inj.current == pytest.approx(0.04918)
    assert energy.month_indexed is (leg != "energy")
    assert (energy.formula_factor is None) is (leg == "energy")
    assert inj.month_indexed is (leg != "injection")
    assert (inj.factor is None) is (leg == "injection")


@pytest.mark.parametrize("leg", ["energy", "injection"])
def test_endex101_formulas_in_another_unit_are_not_bound(leg: str) -> None:
    """Easy Variable's ENDEX101 blocks end in the same sentence and are held
    to it the same way: the block restated is not bound and its leg keeps
    the printed price, while the other leg keeps its formula."""
    text = fixture_text("engie_easy_indexed_v.pdf")
    snap = parse_snapshot("engie_easy_variable", {REGION_FLANDERS: text})
    energy, inj = snap.energy, snap.injection
    assert isinstance(energy, VariableRates)
    assert inj is not None
    assert energy.forward_indexed and inj.forward_indexed
    assert energy.formula_factor == pytest.approx(0.1169 * 10.0 * 1.06)
    assert inj.factor is not None
    assert text.count("montant exprimé en c€/kWh") == 2
    restated = _restate(
        text,
        "montant exprimé en c€/kWh",
        "montant exprimé en €/MWh",
        nth=0 if leg == "energy" else 1,
    )
    snap = parse_snapshot("engie_easy_variable", {REGION_FLANDERS: restated})
    re_energy, re_inj = snap.energy, snap.injection
    assert isinstance(re_energy, VariableRates)
    assert re_inj is not None
    assert re_energy.current == pytest.approx(energy.current)
    assert re_inj.current == pytest.approx(inj.current)
    assert re_energy.forward_indexed is (leg != "energy")
    assert (re_energy.formula_factor is None) is (leg == "energy")
    assert re_inj.forward_indexed is (leg != "injection")
    assert (re_inj.factor is None) is (leg == "injection")


def test_dynamic_merges_dsos_from_every_region() -> None:
    snap = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    keys = set(snap.dsos)
    # 8 Fluvius sub-areas + 5 Wallonia + 1 Brussels = 14.
    assert {"fluvius_antwerpen", "fluvius_west", "fluvius_zenne_dijle"} <= keys
    assert {"aieg", "aiesh", "ores", "resa", "rew"} <= keys
    assert "sibelga" in keys


def test_dynamic_flanders_dso_includes_transport_in_distribution() -> None:
    snap = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    antwerpen = snap.dsos["fluvius_antwerpen"]
    # Engie's V table prints distribution rates that already include the
    # Elia transport - "incluant déjà les coûts de transport". So the
    # parser sets transport=0 and rolls everything into distribution_single.
    assert antwerpen.transport == 0.0
    assert antwerpen.distribution_single == pytest.approx(0.0535329)
    # "tarif-kWh exclusif nuit" column, lower than the single rate.
    excl = antwerpen.distribution_exclusive_night
    assert excl == pytest.approx(0.0481301)
    assert excl is not None and excl < antwerpen.distribution_single
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(52.3679)


def test_dynamic_wallonia_dso_has_separate_transport_no_prosumer() -> None:
    snap = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1087)
    assert aieg.distribution_peak == pytest.approx(0.1205)
    assert aieg.distribution_offpeak == pytest.approx(0.0666)
    assert aieg.transport == pytest.approx(0.0274)
    # Dynamic SMR3 contracts have no compensation regime - the prosumer
    # column is replaced by IMPACT (PIC/MEDIUM/ECO) on the Wallonia card.
    assert aieg.prosumer_eur_per_kva_year is None


def test_dynamic_brussels_extracts_sibelga() -> None:
    snap = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    sibelga = snap.dsos["sibelga"]
    assert sibelga.distribution_single == pytest.approx(0.0996)
    assert sibelga.distribution_peak == pytest.approx(0.0996)
    assert sibelga.distribution_offpeak == pytest.approx(0.0753)
    assert sibelga.transport == pytest.approx(0.0227)
    # Metering fee 14.73 + Sibelga <=13kVA power term 50.07 (both billed to
    # a residential Brussels connection; no separate capacity charge).
    assert sibelga.data_management_per_year == pytest.approx(14.73 + 50.07)


def test_dynamic_extracts_taxes_for_every_region() -> None:
    snap = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    # Federal: same value across regions, so any one PDF is canonical.
    assert snap.taxes.federal_excise == pytest.approx(0.0503288)
    assert snap.taxes.energy_contribution == pytest.approx(0.0020417)
    # Regional renewables: each pulled from its own region's PDF.
    assert snap.taxes.flanders_renewables == pytest.approx(0.01582)
    assert snap.taxes.wallonia_renewables == pytest.approx(0.03095)
    assert snap.taxes.brussels_renewables == pytest.approx(0.02652)
    # Wallonia connection fee + Flanders energy fund (with-domicile = 0).
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    assert snap.taxes.energy_fund_eur_per_month == 0.0
    # Engie's PDF prints 6% VAT inclusive, so the snapshot is post-VAT.
    assert snap.taxes.vat_rate == 0.0


@pytest.mark.parametrize(
    ("contract", "fixture", "statement", "restated", "message"),
    [
        (
            "engie_easy_fixed",
            "engie_easy_fixed_v.pdf",
            "fixe(1) Prix par kWh (c€/kWh)",
            "fixe(1) Prix par kWh (€/kWh)",
            "fixed prices headed '€/kWh'",
        ),
        (
            "engie_easy_fixed",
            "engie_easy_fixed_v.pdf",
            "fixe(1) Prix par kWh (c€/kWh)",
            "fixe(1)",
            "fixed prices headed None",
        ),
        (
            "engie_empower_flextime",
            "engie_empower_flextime_w.pdf",
            "Prix de consommation par kWh (c€/kWh)",
            "Prix de consommation par kWh (€/MWh)",
            "tou prices headed '€/MWh'",
        ),
        (
            "engie_empower_flextime",
            "engie_empower_flextime_w.pdf",
            "fixe(1)\n€/an",
            "fixe(1)\n€/mois",
            "yearly fee headed '€/mois'",
        ),
    ],
    ids=["price", "price-dropped", "flextime-price", "flextime-fee"],
)
def test_a_price_or_fee_headed_in_another_unit_is_refused(
    contract: str, fixture: str, statement: str, restated: str, message: str
) -> None:
    """The heading over the "Consommation(2)" row is the only statement of
    its prices' unit, and on Empower Flextime of the fee's: read without it,
    a price restated in €/kWh was a hundredth of itself and a fee restated a
    month a twelfth."""
    region = REGION_WALLONIA if fixture.endswith("_w.pdf") else REGION_FLANDERS
    text = fixture_text(fixture)
    assert statement in text
    parse_snapshot(contract, {region: text})
    with pytest.raises(ExtractorError, match=re.escape(message)):
        parse_snapshot(contract, {region: _restate(text, statement, restated)})


def test_easy_fixed_extracts_bihourly_rates() -> None:
    snap = parse_snapshot(
        "engie_easy_fixed",
        {REGION_FLANDERS: fixture_text("engie_easy_fixed_v.pdf")},
    )
    assert isinstance(snap.energy, FixedRates)
    # PDF: 18,938  20,197  17,176  17,176  (mono / day / night / excl_night).
    assert snap.energy.single == pytest.approx(0.18938)
    assert snap.energy.peak == pytest.approx(0.20197)
    assert snap.energy.offpeak == pytest.approx(0.17176)
    assert snap.energy.exclusive_night == pytest.approx(0.17176)
    assert snap.energy.yearly_fixed_fee == pytest.approx(69.0)
    # Fixed contracts have an indicative monthly injection price but no
    # formula.
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.03217)
    assert snap.injection.factor is None and snap.injection.base is None


def test_empower_variable_skips_flextime_tiers() -> None:
    # Empower Variable's Consommation row has 7 price columns: standard
    # mono / bi-pleines / bi-creuses, then three Flextime variants
    # (heures pleines / creuses / super-creuses), then exclusive-night.
    # The integration's pricing model only carries mono + bi + excl_night,
    # so the Flextime middle three are skipped on purpose.
    snap = parse_snapshot(
        "engie_empower_variable",
        {REGION_FLANDERS: fixture_text("engie_empower_variable_v.pdf")},
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.13775)
    assert snap.energy.peak == pytest.approx(0.15058)
    assert snap.energy.offpeak == pytest.approx(0.11625)
    # Last price column on the 8-number row is exclusive-night, NOT the
    # Flextime super-creuses (9,796) which is the cheapest visible value.
    assert snap.energy.exclusive_night == pytest.approx(0.12460)


def test_empower_energy_carries_the_epexdam_formula() -> None:
    """The card indexes consumption on the DELIVERY month's EPEXDAM and says
    the printed price is only informative: "La valeur du EPEXDAM du mois en
    cours ne sera connue qu'en fin de mois. A titre informatif, les prix
    indiques sont bases sur la derniere valeur du EPEXDAM connue (Mars 2026:
    92,57 EUR/MWh)." So the printed 13,775 is March's rate on an April card.
    """
    from custom_components.be_electricity_prices.providers._rates import VariableRates

    snap = parse_snapshot(
        "engie_empower_variable",
        {REGION_FLANDERS: fixture_text("engie_empower_variable_v.pdf")},
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True
    assert energy.current == pytest.approx(0.13775)
    # "Normal = 2,1552 + (0,1171 x EPEXDAM)", c/kWh per EUR/MWh and printed
    # hors TVA, so a x10 onto a EUR/kWh spot, a /100 base, both x 1,06.
    assert energy.formula_factor == pytest.approx(0.1171 * 10.0 * 1.06)
    assert energy.formula_base == pytest.approx(2.1552 / 100.0 * 1.06)
    assert energy.formula_factor_peak == pytest.approx(0.1264 * 10.0 * 1.06)
    assert energy.formula_factor_offpeak == pytest.approx(0.0988 * 10.0 * 1.06)
    # "Exclusif nuit = 2,4510 + (0,1005 x EPEXDAM)": its own formula, between
    # the mono and the off-peak, not either of them.
    assert energy.formula_factor_exclusive_night == pytest.approx(0.1005 * 10.0 * 1.06)
    # And the Flextime rows on the same card are NOT swept in: "Flextime
    # Heures pleines = 2,9422 + (0,1388 x EPEXDAM)" contains "heures
    # pleines", so a substring match binds it to the bi-hourly meter ~10%
    # high. Labels are matched exactly.
    assert energy.formula_factor_peak != pytest.approx(0.1388 * 10.0 * 1.06)
    # The coefficients reproduce the card's own printed price at its own index.
    assert energy.formula_factor is not None and energy.formula_base is not None
    assert energy.formula_factor * 0.09257 + energy.formula_base == pytest.approx(
        0.13775, abs=1e-5
    )


def test_empty_house_energy_carries_its_bare_epexdam_formula() -> None:
    """Empty House states one formula with no band label at all,
    "3,2150 + (0,2150 x EPEXDAM)", so the parser cannot key on the row
    heading the Empower card uses."""
    from custom_components.be_electricity_prices.providers._rates import VariableRates

    snap = parse_snapshot(
        "engie_empty_house",
        {REGION_FLANDERS: fixture_text("engie_empty_house_v.pdf")},
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True
    assert energy.formula_factor == pytest.approx(0.2150 * 10.0 * 1.06)
    assert energy.formula_base == pytest.approx(3.2150 / 100.0 * 1.06)
    # Mono-only card: no band pair to bind.
    assert energy.formula_factor_peak is None


def test_the_january_2024_card_spells_the_index_epex_dam() -> None:
    """The January 2024 Empty House card writes "Normal = -0,1000 + (0,0500 x
    EPEX DAM)" and "derniere valeur du EPEX DAM connue (Decembre 2023 : 69,40
    EUR/MWh)", with a space. Read as EPEXDAM only, both legs lost their
    formula and the month was billed on December's index for good."""
    from custom_components.be_electricity_prices.providers import _engie_cards
    from custom_components.be_electricity_prices.providers._rates import VariableRates
    from custom_components.be_electricity_prices.providers._settle import (
        settled_energy,
        settled_injection,
    )

    text = fixture_text("engie_empty_house_v_2024-01.pdf")
    assert "x EPEX DAM)" in text and "EPEXDAM" not in text
    assert _engie_cards.published_index(text) == (
        date(2023, 12, 1),
        pytest.approx(0.0694),
    )
    snap = parse_snapshot("engie_empty_house", {REGION_FLANDERS: text})
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True
    assert energy.formula_factor == pytest.approx(0.2150 * 10.0 * 1.06)
    assert energy.formula_base == pytest.approx(3.2150 / 100.0 * 1.06)
    injection = snap.injection
    assert injection is not None
    assert injection.month_indexed is True
    assert injection.factor == pytest.approx(0.5)
    assert injection.base == pytest.approx(-0.001)
    # The February 2024 card names January at 78,56 EUR/MWh and prints 21,312
    # and 3,828 for it, the same formulas at that index.
    settled = settled_energy(energy, 0.07856)
    assert isinstance(settled, VariableRates)
    assert settled.current == pytest.approx(0.21312, abs=1e-5)
    assert settled_injection(injection, 0.07856).current == pytest.approx(
        0.03828, abs=1e-5
    )


def test_endex_indexed_card_keeps_its_printed_rate() -> None:
    """Easy Variable indexes on ENDEX101, which is published in ADVANCE, so
    its printed rate is the month's price and must not be swept into the
    EPEXDAM fix: an entry naming no signing month bills it as printed, key
    or no key. Its formulas are kept for a signing cohort, flagged as the
    forward index they are."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.cohort_legs import (
        _month_indexed_leg,
    )
    from custom_components.be_electricity_prices.providers._rates import VariableRates

    snap = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v.pdf")},
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is False
    assert energy.forward_indexed is True
    keyed = SimpleNamespace(data={"api_key": "k"})
    assert _month_indexed_leg(snap, keyed) is None  # type: ignore[arg-type]


def test_epexdam_bands_are_not_lifted_from_the_other_leg() -> None:
    """Both legs print an EPEXDAM block on the same card and the two-column
    PDF interleaves them. Binding by document order paired the energy leg's
    Normal row with the INJECTION block's Heures pleines, which is a factor
    of two out. Each block is grouped from its own Normal row instead."""
    from custom_components.be_electricity_prices.providers._engie_cards import (
        _index_formulas,
    )

    text = fixture_text("engie_empower_variable_v.pdf")
    energy = _index_formulas(text, 0.13775, 1.06)
    injection = _index_formulas(text, 0.04918, 1.0)
    # Each leg's bands belong to its own block.
    assert energy["peak"][0] == pytest.approx(0.1264 * 10.0 * 1.06)
    assert injection["peak"][0] == pytest.approx(0.0528 * 10.0)
    # And a price no block reproduces binds nothing at all.
    assert _index_formulas(text, 0.999, 1.06) == {}


# Card text a host could serve instead, about 100,000 characters each: runs
# of blanks and of digits, and a run of blanks after a row's dash or its "=",
# on which every place was tried as the start of a formula or of the VAT rate
# and read the rest of the run again.
@pytest.mark.parametrize(
    ("name", "crafted"),
    [
        pytest.param("formula", "\n " * 50_000, id="formula blanks"),
        pytest.param("formula", "0" * 100_000, id="formula digits"),
        pytest.param("formula", "-" + " " * 100_000 + "x", id="label blanks"),
        pytest.param("formula", "- a =" + " " * 100_000 + "x", id="value blanks"),
        pytest.param("vat", "0" * 100_000, id="vat digits"),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    name: str, crafted: str
) -> None:
    from custom_components.be_electricity_prices.providers import _engie_cards

    patterns = {
        "formula": _engie_cards._INDEX_FORMULA_RES["EPEXDAM"],
        "vat": _engie_cards._VAT_RE,
    }
    started = time.perf_counter()
    assert patterns[name].findall(crafted) == []
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    "crafted",
    [
        pytest.param("0" * 100_000, id="digits"),
        pytest.param("1,1€/an" + " " * 100_000, id="blanks"),
        pytest.param("Prix mensuels" + "\n" * 100_000, id="line breaks"),
        pytest.param("Redevance fixe(1)" + " " * 100_000, id="heading blanks"),
        pytest.param("Redevance fixe(1) " + "0" * 100_000, id="heading digits"),
    ],
)
def test_a_crafted_fee_row_is_read_in_time_linear_in_its_length(crafted: str) -> None:
    from custom_components.be_electricity_prices.providers import _engie_cards

    started = time.perf_counter()
    with pytest.raises(ExtractorError, match="yearly fee"):
        _engie_cards._extract_energy(crafted, "dynamic")
    assert time.perf_counter() - started < 2.0


_FEE_ROW = "65,00 €/an Type d'usage "


# Card text a host could serve instead, about 100,000 characters each or more
# where one label costs little: runs of blanks and of digits after a formula,
# an index or a levy, and runs of headings, on which every place was tried as
# the start of a figure or a table and read the rest of the run again.
@pytest.mark.parametrize(
    ("reader", "crafted"),
    [
        pytest.param(
            "formula",
            "Formule de prix hors TVA" + "\xa0" * 100_000,
            id="formula blanks",
        ),
        pytest.param(
            "index", "EPEXDAM connue (0,0€" + "0" * 100_000, id="index digits"
        ),
        pytest.param(
            "index", "EPEXDAM connue (0,0" + "\xa0" * 100_000, id="index blanks"
        ),
        pytest.param("index", "EPEXDAM connue (0,0€ " * 10_000, id="index headings"),
        pytest.param(
            "index", "EPEX DAM connue (0,0€ " * 10_000, id="spaced index headings"
        ),
        pytest.param(
            "endex", "ENDEX101 du mois = 0,0 " + "\xa0" * 100_000, id="endex blanks"
        ),
        pytest.param(
            "named", "EPEXDAM connue (a 2000: 0,0" + "\xa0" * 100_000, id="month blanks"
        ),
        pytest.param(
            "contribution",
            "Cotisation sur l'énergie 0 " + "\xa0" * 100_000,
            id="levy blanks",
        ),
        pytest.param("excise", "Accise fédérale" * 20_000, id="excise headings"),
        pytest.param(
            "green cost",
            "Consommation(2) (c€/kWh) 1,1\n"
            + "Coûts énergie verte & cogénération(5) pour la " * 2_000
            + " " * 100_000,
            id="green cost headings",
        ),
        pytest.param("flanders", "Compteur digital " * 6_000, id="table headings"),
        pytest.param("wallonia", "ORES(\n" * 25_000, id="open brackets"),
    ],
)
def test_a_crafted_row_is_read_in_time_linear_in_its_length(
    reader: str, crafted: str
) -> None:
    from custom_components.be_electricity_prices.providers import (
        _engie_cards,
        _engie_overlays,
    )

    readers: dict[str, Callable[[str], object]] = {
        "formula": lambda text: _engie_cards._extract_energy(
            _FEE_ROW + text, "dynamic"
        ),
        "index": lambda text: _engie_cards._card_index(text, "EPEXDAM"),
        "endex": lambda text: _engie_cards._card_index(text, "ENDEX101"),
        "named": _engie_cards.published_index,
        "contribution": _engie_overlays._extract_energy_contribution,
        "excise": _engie_overlays._extract_federal_excise,
        "green cost": _engie_overlays._extract_consumption_renewables,
        "flanders": lambda text: _engie_overlays._extract_flanders_dsos(
            text, quarter_hourly=False
        ),
        "wallonia": _engie_overlays._extract_wallonia_dsos,
    }
    started = time.perf_counter()
    try:
        found = readers[reader](crafted)
    except ExtractorError:
        found = None
    assert not found
    assert time.perf_counter() - started < 2.0


def test_easy_variable_carries_its_endex101_formulas() -> None:
    """Easy Variable indexes on ENDEX101, a futures average its card names for
    its own month ("du mois = 100,86 EUR/MWh, d'application pour Avril
    2026"), so the printed rates are the month's own and are billed as
    printed: not month-indexed. Its formulas are what a contract signed that
    month pays in every later month, so they are kept, each one reproducing
    the band it is printed beside, on both legs."""
    snap = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v.pdf")},
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.forward_indexed and not energy.month_indexed
    assert energy.index_realised == pytest.approx(0.10086)
    # "Normal = 3,3713 + (0,1169 x ENDEX101)" hors TVA, at 6%.
    assert energy.formula_factor == pytest.approx(0.1169 * 10.0 * 1.06)
    assert energy.formula_base == pytest.approx(3.3713 / 100.0 * 1.06)
    for rate, factor, base in (
        (energy.current, energy.formula_factor, energy.formula_base),
        (energy.peak, energy.formula_factor_peak, energy.formula_base_peak),
        (energy.offpeak, energy.formula_factor_offpeak, energy.formula_base_offpeak),
        (
            energy.exclusive_night,
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
        ),
    ):
        assert factor is not None and base is not None
        assert factor * 0.10086 + base == pytest.approx(rate, abs=2e-5)
    injection = snap.injection
    assert injection is not None
    assert injection.forward_indexed and not injection.month_indexed
    assert injection.factor is not None and injection.base is not None
    assert injection.factor == pytest.approx(0.0525 * 10.0)
    assert injection.base == pytest.approx(-0.8490 / 100.0)
    assert injection.factor * 0.10086 + injection.base == pytest.approx(
        injection.current, abs=2e-5
    )


def test_easy_variable_cohort_bills_its_signing_formulas_at_each_months_endex101() -> (
    None
):
    """The formulas are "valables pour tous les contrats conclus en Avril
    2026" and the price "indexé mensuellement" on ENDEX101, which each month's
    card names. So an April signer is billed August on April's formulas at
    August's 118,12 EUR/MWh, and credited the same way, where it used to be
    billed August's new-customer price: a January 2026 signer up to 1,28
    c/kWh under its contract."""
    from custom_components.be_electricity_prices.cohort_legs import (
        _at_forward_index,
        _cohort_energy_from_archived,
        _cohort_injection_from_archived,
    )

    april = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v.pdf")},
    )
    august = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v_2026-08.pdf")},
    )
    assert isinstance(april.energy, VariableRates)
    energy = _at_forward_index(april.energy, august)
    assert energy is not None
    assert energy.current == pytest.approx((3.3713 + 0.1169 * 118.12) * 1.06 / 100)
    assert energy.peak == pytest.approx((3.2813 + 0.1264 * 118.12) * 1.06 / 100)
    assert energy.exclusive_night == pytest.approx(
        (3.3773 + 0.1006 * 118.12) * 1.06 / 100
    )
    assert energy.yearly_fixed_fee == pytest.approx(april.energy.yearly_fixed_fee)
    injection = _cohort_injection_from_archived(april, august)
    assert injection is not None
    assert injection.current == pytest.approx((-0.8490 + 0.0525 * 118.12) / 100)
    # The signing month is its own card as printed, to the rounding the card
    # prints its rates at.
    signed = _at_forward_index(april.energy, april)
    assert signed is not None
    assert signed.current == pytest.approx(april.energy.current, abs=1e-5)
    # And the leg never becomes one a spot mean resolves.
    assert _cohort_energy_from_archived(april) is None


async def test_an_easy_variable_cohort_is_billed_without_a_key(
    hass: Any, freezer: Any
) -> None:
    """Through the cohort lookup the live tick and the month walk share, on an
    entry with no ENTSO-E key: the April cohort's August is the April
    formulas at August's ENDEX101 on both, a static rate no spot reaches."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from custom_components.be_electricity_prices.cohort import (
        _cohort_legs,
        _effective_snapshot_for_month,
    )
    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.providers.base import (
        SupplierExtractor,
        SupplierSnapshot,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )
    from tests.harness import MockConfigEntry

    freezer.move_to("2026-08-20 12:00:00+02:00")
    april = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v.pdf")},
    )
    august = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v_2026-08.pdf")},
    )

    async def _signing_card(*_a: object, **_k: object) -> SupplierSnapshot:
        return april

    async def _month(*_a: object, **_k: object) -> SupplierSnapshot:
        return august

    extractor = SupplierExtractor(
        id="engie",
        label="Engie",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_signing_card,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "engie",
            "contract": "engie_easy_variable",
            "region": REGION_FLANDERS,
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "contract_start_date": "2026-04-10",
        },
    )
    _monthly_snapshots(hass).clear()
    live = await _cohort_legs(
        hass,
        MagicMock(),
        extractor,
        "engie_easy_variable",
        REGION_FLANDERS,
        entry,
        august,
    )
    with patch(
        "custom_components.be_electricity_prices.cohort._snapshot_for_month", _month
    ):
        month = await _effective_snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            "engie_easy_variable",
            REGION_FLANDERS,
            date(2026, 8, 1),
            august,
            entry,
        )
    for billed in (live.splice(august), month):
        assert isinstance(billed.energy, VariableRates)
        assert billed.energy.current == pytest.approx(
            (3.3713 + 0.1169 * 118.12) * 1.06 / 100
        )
        assert billed.injection is not None
        assert billed.injection.current == pytest.approx(
            (-0.8490 + 0.0525 * 118.12) / 100
        )


def test_empty_house_is_mono_only() -> None:
    # The 'Tarif bâtiment vide' card has a single rate (no bihoraire, no
    # exclusive-night) because vacant homes don't run time-of-use loads.
    # The parser must accept the 1-price-+-1-renewables row layout
    # instead of the standard 4-prices-+-1-renewables.
    snap = parse_snapshot(
        "engie_empty_house",
        {REGION_FLANDERS: fixture_text("engie_empty_house_v.pdf")},
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.24505)
    assert snap.energy.peak is None
    assert snap.energy.offpeak is None
    assert snap.energy.exclusive_night is None
    assert snap.taxes.flanders_renewables == pytest.approx(0.01582)
    # A vacant home has no registered domicile, so it bills the card's
    # 'sans domicile' energy fund (10,07/mo), not the 'avec domicile' 0.
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(10.07)


def test_energy_fund_selects_domicile_case() -> None:
    # Default (normal contracts) reads 'avec domicile' (0 on this card);
    # sans_domicile=True (Empty House) reads the 'sans domicile' 10,07.
    from custom_components.be_electricity_prices.providers._engie_overlays import (
        _extract_energy_fund,
    )

    text = fixture_text("engie_empty_house_v.pdf")
    assert _extract_energy_fund(text) == pytest.approx(0.0)
    assert _extract_energy_fund(text, sans_domicile=True) == pytest.approx(10.07)


def test_easy_variable_uses_monthly_not_annual_estimate() -> None:
    snap = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v.pdf")},
    )
    assert isinstance(snap.energy, VariableRates)
    # The Variable PDF prints two Consommation rows: 'Prix mensuels' (the
    # rate Engie is actually charging this month) and 'Prix annuels
    # estimés'. The integration must take the first - the second would
    # over-bill users by ~7% in a falling-price month.
    assert snap.energy.current == pytest.approx(0.16072)
    assert snap.energy.peak == pytest.approx(0.16992)
    assert snap.energy.offpeak == pytest.approx(0.14335)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)


def test_unknown_contract_raises() -> None:
    async def _run() -> None:
        with pytest.raises(ExtractorError, match="unknown Engie contract"):
            await EXTRACTORS["engie"].fetch(None, "bogus", "flanders")  # type: ignore[arg-type]

    asyncio.run(_run())


def test_parse_snapshot_with_partial_regions_still_works() -> None:
    # If Engie's API is down for one region, the coordinator should still
    # build a snapshot from the others. parse_snapshot accepts whatever
    # the caller provides, so a single-region map yields a working
    # snapshot with only that region's DSOs.
    snap = parse_snapshot(
        "engie_dynamic",
        {REGION_BRUSSELS: fixture_text("engie_dynamic_b.pdf")},
    )
    assert set(snap.dsos) == {"sibelga"}
    assert snap.taxes.brussels_renewables == pytest.approx(0.02652)
    assert snap.taxes.flanders_renewables == 0.0
    assert snap.taxes.wallonia_renewables == 0.0


def test_august_2026_flat_excise_replaces_the_tier_table() -> None:
    """On 2026-08-01 the federal scheme folded the separate energy
    contribution into the special excise and flattened it, so Engie's card
    dropped the four-tier consumption table for a single "Toutes
    consommations" row and deleted the cotisation line. Parsing must follow
    both shapes: the flat rate when present, the 0-3.000 kWh tier otherwise.
    """
    from custom_components.be_electricity_prices.providers._engie_overlays import (
        _extract_energy_contribution,
        _extract_federal_excise,
    )

    august = "Accise fédérale(11) (c€/kWh)\nToutes consommations 4,87600\n"
    rate, bands = _extract_federal_excise(august)
    assert rate == pytest.approx(0.048760)
    assert bands is None
    # Row deleted because the levy is abolished, not because of drift.
    assert _extract_energy_contribution(august) == 0.0

    # The pre-August tiered card keeps working, contribution and all.
    july = (
        "Consommation entre 0 et 3.000 kWh 5,0329\nCotisation sur l'énergie 0,20417\n"
    )
    rate, bands = _extract_federal_excise(july)
    assert rate == pytest.approx(0.050329)
    assert bands is None
    assert _extract_energy_contribution(july) == pytest.approx(0.0020417)


def test_residential_degressive_excise_is_read_as_a_schedule() -> None:
    """The residential card printed four tranches until August 2026.

    Only the 0-3.000 row was read and the rest discarded, so every kWh was
    billed the first tranche's rate. The first two tranches carry the same
    rate, so a household under 20.000 kWh was unaffected, but above it the
    card says 4,81876 and then 4,74668 where 5,03288 was being charged:
    about 11 EUR a year at 25.000 kWh and 64 at 50.000, which a heat pump
    and a car reach.
    """
    from custom_components.be_electricity_prices.providers._engie_overlays import (
        _extract_federal_excise,
    )

    card = (
        "Accise fédérale(11) (c€/kWh)\n"
        "Consommation entre 0 et 3.000 kWh 5,03288\n"
        "Consommation entre 3.000 et 20.000 kWh 5,03288\n"
        "Consommation entre 20.000 et 50.000 kWh 4,81876\n"
        "Consommation entre 50.000 et 1.000.000 kWh 4,74668\n"
    )
    rate, bands = _extract_federal_excise(card)
    assert rate == pytest.approx(0.0503288)
    assert bands == (
        (3000.0, pytest.approx(0.0503288)),
        (20000.0, pytest.approx(0.0503288)),
        (50000.0, pytest.approx(0.0481876)),
        (1000000.0, pytest.approx(0.0474668)),
    )


# ---- professional cards ------------------------------------------------------


def _pro_easy_three_regions() -> dict[str, str]:
    return {
        REGION_FLANDERS: fixture_text("engie_pro_easy_indexed_v.pdf"),
        REGION_WALLONIA: fixture_text("engie_pro_easy_indexed_w.pdf"),
        REGION_BRUSSELS: fixture_text("engie_pro_easy_indexed_b.pdf"),
    }


def test_pro_contracts_are_registered() -> None:
    contract_ids = {c.id for c in EXTRACTORS["engie"].contracts}
    assert "engie_pro_easy_variable" in contract_ids
    assert "engie_pro_dynamic" in contract_ids
    assert "engie_pro_empower_flextime" in contract_ids
    assert "engie_pro_direct_online" in contract_ids
    # Basic Online is residential-only.
    assert "engie_pro_basic_online" not in contract_ids


def test_pro_document_url_switches_segment() -> None:
    from custom_components.be_electricity_prices.providers.engie import (
        _CONTRACTS_BY_ID,
        _document_url,
    )

    month = date(2026, 11, 1)
    res = _document_url(_CONTRACTS_BY_ID["engie_easy_variable"], "V", month, 0)
    pro = _document_url(_CONTRACTS_BY_ID["engie_pro_easy_variable"], "V", month, 0)
    assert "document=E_EASY_R_GREEN_C_I_12_V_F" in res
    assert "segment=R" in res
    assert "document=E_EASY_P_GREEN_C_I_12_V_F" in pro
    assert "segment=P" in pro
    # Brussels runs 12 months on the pro card, not the residential 36.
    assert "E_EASY_P_GREEN_C_I_12_B_F" in _document_url(
        _CONTRACTS_BY_ID["engie_pro_easy_variable"], "B", month, 0
    )
    # The pro Direct Online is GREY where the residential one is GREEN, and
    # runs 12 months in Brussels too.
    direct = _CONTRACTS_BY_ID["engie_pro_direct_online"]
    for region in ("V", "W", "B"):
        assert f"document=E_DIRECT_ONLINE_P_GREY_C_I_12_{region}_F&" in (
            _document_url(direct, region, month, 0)
        )


def test_pro_direct_online_card() -> None:
    """December 2026's Walloon card: "Normal = 1,3423 + (0,1132 x EPEXDAM)"
    ex VAT on the delivery month's EPEXDAM, printed at November's 232,86 as
    27,702 c/kWh, and the feed-in "-1,3570 + (0,0487 x EPEXDAM)" as 9,983."""
    snap = parse_snapshot(
        "engie_pro_direct_online",
        {REGION_WALLONIA: fixture_text("engie_pro_direct_online_w_2026-12.pdf")},
    )
    assert snap.publication_label == "Décembre 2026"
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed
    assert energy.current == pytest.approx(0.27702)
    assert energy.peak == pytest.approx(0.30613)
    assert energy.offpeak == pytest.approx(0.24474)
    assert energy.exclusive_night == pytest.approx(0.24474)
    assert energy.yearly_fixed_fee == pytest.approx(30.0)
    assert energy.formula_factor == pytest.approx(1.132)
    assert energy.formula_base == pytest.approx(0.013423)
    assert energy.current == pytest.approx(1.132 * 0.23286 + 0.013423, abs=1e-5)
    assert energy.day_night_under_impact
    assert snap.injection is not None
    assert snap.injection.month_indexed
    assert snap.injection.current == pytest.approx(0.09983)
    assert snap.injection.factor == pytest.approx(0.487)
    assert snap.injection.base == pytest.approx(-0.01357)
    assert snap.taxes.vat_rate == pytest.approx(0.21)
    assert snap.taxes.wallonia_renewables == pytest.approx(0.03)
    assert snap.taxes.federal_excise_bands == (
        (20_000.0, pytest.approx(0.0111)),
        (50_000.0, pytest.approx(0.009)),
        (1_000_000.0, pytest.approx(0.0083)),
    )
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}

    # December 2025's, the first headed "Direct Online pro Variable 1 an": "Normal = 1,7972 + (0,1197 x EPEXDAM)" at 86,19 is 12,114.
    first = parse_snapshot(
        "engie_pro_direct_online",
        {REGION_WALLONIA: fixture_text("engie_pro_direct_online_w_2025-12.pdf")},
    )
    assert first.publication_label == "Décembre 2025"
    assert isinstance(first.energy, VariableRates)
    assert first.energy.current == pytest.approx(0.12114)
    assert first.energy.formula_factor == pytest.approx(1.197)
    assert first.energy.formula_base == pytest.approx(0.017972)
    assert first.taxes.energy_contribution == pytest.approx(0.0019261)


def test_a_renumbered_term_keeps_its_old_code_for_the_months_before() -> None:
    """Empty House moved from "00" to "36" in November 2026, residential and
    pro alike, and only the months from November are filed under "36". A
    product Engie never renumbered keeps one code whatever the month."""
    from custom_components.be_electricity_prices.providers.engie import (
        _CONTRACTS_BY_ID,
        _document_url,
    )

    for contract_id, segment in (
        ("engie_empty_house", "R"),
        ("engie_pro_empty_house", "P"),
    ):
        contract = _CONTRACTS_BY_ID[contract_id]
        for region in ("V", "W", "B"):
            code = f"E_EMPTYHOUSE_{segment}_GREY_C_I_{{}}_{region}_F&"
            assert code.format("00") in _document_url(
                contract, region, date(2026, 10, 31), 1
            )
            assert code.format("36") in _document_url(
                contract, region, date(2026, 11, 1), 0
            )
    easy = _CONTRACTS_BY_ID["engie_easy_variable"]
    for month in (date(2024, 9, 1), date(2026, 11, 1)):
        assert "document=E_EASY_R_GREEN_C_I_12_V_F&" in _document_url(
            easy, "V", month, 0
        )


def test_a_renamed_product_keeps_its_old_name_for_the_months_before() -> None:
    """Basic Online and Direct Online were Basic and Direct up to November
    2025, and each month is filed under the name of its own time (issue #242).
    The settlement of November 2025 asks December's card, so it reads the new
    name while the month itself is asked under the old one."""
    from custom_components.be_electricity_prices.providers.engie import (
        _CONTRACTS_BY_ID,
        _document_url,
    )

    def code(contract_id: str, region: str, month: date) -> str:
        url = _document_url(_CONTRACTS_BY_ID[contract_id], region, month, 0)
        return url.split("document=")[1].split("&")[0]

    november, december = date(2025, 11, 30), date(2025, 12, 1)
    for contract_id, old, new, regions in (
        (
            "engie_basic_online",
            "E_BASIC_R_GREY_C_I",
            "E_BASIC_ONLINE_R_GREY_C_I",
            {"V": "24", "W": "24"},
        ),
        (
            "engie_direct_online",
            "E_DIRECT_R_GREEN_C_I",
            "E_DIRECT_ONLINE_R_GREEN_C_I",
            {"V": "12", "W": "12", "B": "36"},
        ),
        (
            "engie_pro_direct_online",
            "E_DIRECT_P_GREY_C_I",
            "E_DIRECT_ONLINE_P_GREY_C_I",
            {"V": "12", "W": "12", "B": "12"},
        ),
    ):
        assert set(_CONTRACTS_BY_ID[contract_id].months_per_region) == set(regions)
        for region, months in regions.items():
            assert code(contract_id, region, november) == f"{old}_{months}_{region}_F"
            assert code(contract_id, region, december) == f"{new}_{months}_{region}_F"

    # The residential Direct went from GREY to GREEN in October 2025.
    direct = "engie_direct_online"
    assert code(direct, "V", date(2025, 9, 30)) == "E_DIRECT_R_GREY_C_I_12_V_F"
    assert code(direct, "V", date(2025, 10, 1)) == "E_DIRECT_R_GREEN_C_I_12_V_F"


def test_the_basic_card_a_contract_of_april_2025_was_signed_on() -> None:
    """Issue #242's signing card, "BASIC Variable 2 ans": the formulas the
    reporter pays on, "2,0316 + (0,1294 x EPEXDAM)" by day before 6% VAT and
    "-1,9049 + (0,0586 x EPEXDAM)" for the feed-in, printed at March's 91,10."""
    snap = parse_snapshot(
        "engie_basic_online",
        {REGION_FLANDERS: fixture_text("engie_basic_v_2025-04.pdf")},
    )
    assert snap.publication_label == "Avril 2025"
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed
    assert energy.formula_base == pytest.approx(0.020316 * 1.06)
    assert energy.formula_factor == pytest.approx(1.169 * 1.06)
    assert energy.formula_factor_peak == pytest.approx(1.294 * 1.06)
    assert energy.formula_factor_offpeak == pytest.approx(0.928 * 1.06)
    assert energy.formula_factor_exclusive_night == pytest.approx(0.928 * 1.06)
    assert energy.current == pytest.approx(0.13442)
    assert energy.peak == pytest.approx(0.14649)
    assert energy.offpeak == pytest.approx(0.11115)
    assert energy.yearly_fixed_fee == pytest.approx(20.0)
    assert snap.injection is not None
    assert snap.injection.month_indexed
    assert snap.injection.current == pytest.approx(0.03434)
    assert snap.injection.base == pytest.approx(-0.019049)
    assert snap.injection.factor == pytest.approx(0.586)
    assert "fluvius_limburg" in snap.dsos


def test_a_contribution_row_without_its_figure_is_left_to_the_law() -> None:
    """The Basic card of April 2025 heads "Cotisation sur l'énergie" and prints
    no figure, where Engie's other cards of the month print 0,20417. A figure
    of 0 is a figure, and a card without the row says there is no levy."""
    text = fixture_text("engie_basic_v_2025-04.pdf")
    row = "Cotisation sur l'énergie"
    assert row in text
    for printed, unread in (
        (row, True),
        (f"{row} 0", False),
        (f"{row} 0,00", False),
        (f"{row} 0,00000", False),
        ("", False),
    ):
        card = text.replace(row, printed)
        taxes = parse_snapshot("engie_basic_online", {REGION_FLANDERS: card}).taxes
        assert taxes.energy_contribution == 0.0
        assert taxes.federal_levies_unread is unread, printed


def test_a_business_card_never_takes_the_household_levies() -> None:
    """A business card with the figure left out bills what it prints: the flag
    is for the household levies."""
    text = fixture_text("engie_pro_flow_w_2024-11.pdf")
    blank = re.sub(r"(Cotisation sur l['©]énergie)\s+0[,.\d]*", r"\1", text)
    assert blank != text
    taxes = parse_snapshot("engie_pro_flow", {REGION_WALLONIA: blank}).taxes
    assert taxes.energy_contribution == 0.0
    assert not taxes.federal_levies_unread


def test_pro_card_is_parsed_ex_vat_with_the_excise_schedule() -> None:
    snap = parse_snapshot("engie_pro_easy_variable", _pro_easy_three_regions())
    # The card prints "Prix tva exclue"; the snapshot says so rather than
    # grossing anything up here.
    assert snap.taxes.vat_rate == pytest.approx(0.21)
    # The degressive schedule the residential cards lost in August 2026.
    assert snap.taxes.federal_excise_bands == (
        (20_000.0, pytest.approx(0.01421)),
        (50_000.0, pytest.approx(0.01209)),
        (1_000_000.0, pytest.approx(0.01139)),
    )
    # The energy contribution is professional-only again: residential has
    # it folded into the excise.
    assert snap.taxes.energy_contribution == pytest.approx(0.0019261)
    # "Professionnel (basse tension)", not "Résidentiel (avec domicile)".
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(10.07)
    assert set(snap.dsos) >= {"fluvius_antwerpen", "ores", "sibelga"}


def test_pro_regulated_values_are_the_residential_ones_ex_vat() -> None:
    """The professional and residential cards carry the same regulated
    tables; the professional one prints them excluding the 6% VAT the
    residential one includes. Grossing the professional numbers by 1.06
    must reproduce the residential card exactly."""
    pro = parse_snapshot("engie_pro_easy_variable", _pro_easy_three_regions())
    res = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v.pdf")},
    )
    pro_fl = pro.dsos["fluvius_antwerpen"]
    res_fl = res.dsos["fluvius_antwerpen"]
    assert pro_fl.capacity_eur_per_kw_year is not None
    assert res_fl.capacity_eur_per_kw_year is not None
    assert pro_fl.capacity_eur_per_kw_year * 1.06 == pytest.approx(
        res_fl.capacity_eur_per_kw_year, rel=1e-4
    )
    assert pro_fl.distribution_single * 1.06 == pytest.approx(
        res_fl.distribution_single, rel=1e-4
    )
    assert pro_fl.data_management_per_year * 1.06 == pytest.approx(
        res_fl.data_management_per_year, rel=1e-3
    )


def test_pro_injection_is_taxed() -> None:
    snap = parse_snapshot(
        "engie_pro_dynamic", {REGION_FLANDERS: fixture_text("engie_pro_dynamic_v.pdf")}
    )
    assert snap.injection is not None
    assert snap.injection.vat_applies is True
    # ... and the residential one is not.
    res = parse_snapshot("engie_dynamic", _dynamic_three_regions())
    assert res.injection is not None
    assert res.injection.vat_applies is False


def test_pro_dynamic_formula_is_not_grossed_at_parse_time() -> None:
    """The residential parser bakes the 6% into the dynamic factor because
    the card is otherwise VAT-inclusive. The professional card is ex-VAT
    throughout, so the formula stays as printed and vat_rate carries the
    21% for apply_vat to resolve."""
    from custom_components.be_electricity_prices.providers._engie_cards import (
        _FORMULA_RE,
    )

    text = fixture_text("engie_pro_dynamic_v.pdf")
    snap = parse_snapshot("engie_pro_dynamic", {REGION_FLANDERS: text})
    assert isinstance(snap.energy, DynamicRates)
    printed = _FORMULA_RE.search(text)
    assert printed is not None
    factor_printed = float(printed.group(4).replace(",", "."))
    assert snap.energy.factor == pytest.approx(factor_printed * 10.0)


def test_pro_empower_still_yields_the_flextime_triplet() -> None:
    snap = parse_snapshot(
        "engie_pro_empower_flextime",
        {REGION_FLANDERS: fixture_text("engie_pro_empower_variable_v.pdf")},
    )
    assert isinstance(snap.energy, TimeOfUseRates)
    assert snap.energy.peak > snap.energy.transition > snap.energy.offpeak


def test_pro_card_without_the_ex_vat_header_is_refused() -> None:
    """A professional card that started printing VAT-inclusive numbers
    would silently under-price by 21%. Fail loudly instead."""
    from custom_components.be_electricity_prices.providers._engie_cards import (
        _vat_multiplier,
    )

    with pytest.raises(ExtractorError, match="tva exclue"):
        _vat_multiplier("Prix, 6% de tva comprise", professional=True)
    assert _vat_multiplier("Prix tva exclue", professional=True) == 1.0


def test_pro_excise_tier_bounds_are_whole_kwh() -> None:
    """The tier bound's dot is a thousands separator, not a decimal point.
    Reading 20.000 as twenty would band every site into the top tranche."""
    from custom_components.be_electricity_prices.providers._engie_overlays import (
        _extract_federal_excise,
    )

    text = (
        "Accise fédérale(11) (c€/kWh)\n"
        "Consommation entre 0 et 20.000 kWh 1,421\n"
        "Consommation entre 20.000 et 50.000 kWh 1,209\n"
        "Consommation entre 50.000 et 1.000.000 kWh 1,139\n"
    )
    rate, bands = _extract_federal_excise(text, professional=True)
    assert bands is not None
    assert [b[0] for b in bands] == [20_000.0, 50_000.0, 1_000_000.0]
    assert rate == pytest.approx(0.01421)


def test_pro_contract_is_flagged_in_the_registry() -> None:
    """The config flow gates its professional step on this flag, so it has
    to distinguish the two editions."""
    contracts = {c.id: c for c in EXTRACTORS["engie"].contracts}
    assert contracts["engie_pro_easy_variable"].professional is True
    assert contracts["engie_easy_variable"].professional is False


def test_flextime_credit_bakes_and_replays_on_the_month() -> None:
    """Both halves of the fix, on the engine side. Live: the coordinator bakes
    the three pairs onto the month mean and clears them, so the slot rate the
    sensor selects is this month's. Historical: the year-to-date walk hands the
    month mean to _historical_injection_rate, which resolves the slot's own
    pair. And once the ENERGY leg has re-priced to SpotMonthlyRates the slot
    is still chosen by the card's weekend rule, so the credit never falls off
    the triplet onto the flat Normal figure."""
    from datetime import datetime
    from types import SimpleNamespace

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg
    from custom_components.be_electricity_prices.const import (
        CONF_SOLAR_REGIME,
        SOLAR_REGIME_INJECTION,
    )
    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
        _historical_injection_rate,
        _injection_needs_month_spot,
        _injection_needs_spot,
        _injection_price_for_slot,
    )

    snap = parse_snapshot(
        "engie_empower_flextime",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    inj = snap.injection
    assert inj is not None
    entry = SimpleNamespace(
        data={
            CONF_SOLAR_REGIME: SOLAR_REGIME_INJECTION,
            "contract": "engie_empower_flextime",
            "api_key": "k",
        }
    )
    # A month formula, never a per-hour one.
    assert _injection_needs_month_spot(snap, entry)  # type: ignore[arg-type]
    assert not _injection_needs_spot(snap, entry)  # type: ignore[arg-type]

    mean = 0.07893  # April 2026, EUR/kWh
    baked = _bake_monthly_injection(snap, mean).injection
    assert baked is not None
    assert baked.peak == pytest.approx(0.0906 * 10 * mean + 0.0003)
    assert baked.transition == pytest.approx(0.0519 * 10 * mean + 0.0003)
    assert baked.offpeak == pytest.approx(0.0155 * 10 * mean + 0.0003)
    assert baked.factor_peak is None and baked.base_offpeak is None
    # No mean yet: the printed triplet stands rather than being wiped.
    assert _bake_monthly_injection(snap, None).injection == inj

    peak_hour = datetime(2026, 4, 15, 19, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    saturday_19 = datetime(2026, 4, 18, 19, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    # Historical replay on the month mean, slot by slot, off the card's leg.
    assert _historical_injection_rate(
        inj, mean, energy=snap.energy, when=peak_hour
    ) == pytest.approx(baked.peak)
    assert _historical_injection_rate(
        inj, mean, energy=snap.energy, when=saturday_19
    ) == pytest.approx(baked.transition)
    # With no mean the printed slot figure is the answer.
    assert _historical_injection_rate(
        inj, None, energy=snap.energy, when=peak_hour
    ) == pytest.approx(inj.peak)
    # And off the re-priced SpotMonthlyRates leg the slot is the same one.
    leg = _month_indexed_leg(snap, entry)  # type: ignore[arg-type]
    assert leg is not None
    assert _historical_injection_rate(
        inj, mean, energy=leg, when=saturday_19
    ) == pytest.approx(baked.transition)
    # The baked triplet still moves through the day, slot by slot.
    assert _injection_price_for_slot(baked, leg, None, peak_hour) == pytest.approx(
        baked.peak
    )
    assert _injection_price_for_slot(baked, leg, None, saturday_19) == pytest.approx(
        baked.transition
    )


def test_an_spp_indexed_triplet_replays_on_the_month_like_the_live_bake() -> None:
    """A per-slot feed-in indexed on the month's Belpex_SPP rather than its
    plain mean is resolved on that mean by the live bake, so the year-to-date
    walk must resolve it too instead of crediting the printed triplet."""
    from dataclasses import replace
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
        _historical_injection_rate,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _injection_on_month_mean,
    )

    snap = parse_snapshot(
        "engie_empower_flextime",
        {REGION_WALLONIA: fixture_text("engie_empower_flextime_w.pdf")},
    )
    assert snap.injection is not None
    snap = replace(
        snap,
        injection=replace(snap.injection, month_indexed=False, spp_indexed=True),
    )
    inj = snap.injection
    assert inj is not None
    assert _injection_on_month_mean(snap)
    mean = 0.08
    baked = _bake_monthly_injection(snap, mean).injection
    assert baked is not None
    tz = dt_util.DEFAULT_TIME_ZONE
    for when, slot_rate in (
        (datetime(2026, 4, 15, 19, tzinfo=tz), baked.peak),
        (datetime(2026, 4, 15, 13, tzinfo=tz), baked.transition),
        (datetime(2026, 4, 15, 3, tzinfo=tz), baked.offpeak),
    ):
        assert _historical_injection_rate(
            inj, mean, energy=snap.energy, when=when
        ) == pytest.approx(slot_rate)


# ---- month archive (fetch_for_month) ------------------------------------------


async def test_archive_addresses_a_past_month_by_its_offset_from_today(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The document API's monthOffset counts months back from the current
    card, so April 2026 is five months back from September 2026. Until this
    was wired a contract start date did nothing on an Engie entry."""
    from custom_components.be_electricity_prices.providers import engie

    freezer.move_to("2026-09-11 12:00:00+02:00")
    urls: list[str] = []

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        urls.append(url)
        return fixture_text("engie_easy_indexed_v.pdf")  # "Avril 2026"

    monkeypatch.setattr(engie, "fetch_pdf_text", _fake_pdf)
    snap = await engie.fetch_for_month(
        None,  # type: ignore[arg-type]
        "engie_easy_variable",
        REGION_FLANDERS,
        date(2026, 4, 20),
    )
    assert snap is not None
    assert "monthOffset=5" in urls[-1] and "segment=R" in urls[-1]
    assert snap.publication_label == "Avril 2026"
    assert snap.valid_until == date(2026, 4, 30)
    assert len(snap.dsos) == 8
    assert snap.source_url == urls[0]


async def test_fetch_links_the_card_it_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The endpoint answers 400 without a document, so the snapshot names
    the card's own address."""
    from custom_components.be_electricity_prices.providers import engie

    urls: list[str] = []

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        urls.append(url)
        return fixture_text("engie_easy_indexed_v.pdf")

    monkeypatch.setattr(engie, "fetch_pdf_text", _fake_pdf)
    snap = await engie.fetch(
        None,  # type: ignore[arg-type]
        "engie_easy_variable",
        REGION_FLANDERS,
    )
    assert urls and "document=E_EASY_R_" in urls[0]
    assert snap.source_url == urls[0]


async def test_archive_refuses_a_future_month_and_a_card_for_another_month(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A month ahead of today is refused before any request (the API answers
    it with 404), and a card that names another month than the one asked for
    is rejected rather than billed against it."""
    from custom_components.be_electricity_prices.providers import engie

    freezer.move_to("2026-09-11 12:00:00+02:00")
    urls: list[str] = []

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        urls.append(url)
        return fixture_text("engie_easy_indexed_v.pdf")  # "Avril 2026"

    monkeypatch.setattr(engie, "fetch_pdf_text", _fake_pdf)
    assert (
        await engie.fetch_for_month(
            None,  # type: ignore[arg-type]
            "engie_easy_variable",
            REGION_FLANDERS,
            date(2026, 10, 1),
        )
        is None
    )
    assert urls == []
    assert (
        await engie.fetch_for_month(
            None,  # type: ignore[arg-type]
            "engie_easy_variable",
            REGION_FLANDERS,
            date(2026, 6, 1),
        )
        is None
    )
    assert "monthOffset=3" in urls[-1]


async def test_archive_swallows_failures_and_unsold_combinations(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """One month the API cannot serve is that month's answer, never the whole
    year's; a region the contract is not sold in asks nothing."""
    from custom_components.be_electricity_prices.providers import engie
    from custom_components.be_electricity_prices.providers.base import ExtractorError

    freezer.move_to("2026-09-11 12:00:00+02:00")
    asked: list[str] = []

    async def _boom(session: object, url: str, **kwargs: object) -> str:
        asked.append(url)
        raise ExtractorError("HTTP 404")

    monkeypatch.setattr(engie, "fetch_pdf_text", _boom)
    assert (
        await engie.fetch_for_month(
            None,  # type: ignore[arg-type]
            "engie_easy_variable",
            REGION_FLANDERS,
            date(2023, 9, 1),
        )
        is None
    )
    assert len(asked) == 1
    assert (
        await engie.fetch_for_month(
            None,  # type: ignore[arg-type]
            "engie_easy_variable",
            "germany",
            date(2026, 6, 1),
        )
        is None
    )
    assert (
        await engie.fetch_for_month(
            None,  # type: ignore[arg-type]
            "engie_gas",
            REGION_FLANDERS,
            date(2026, 6, 1),
        )
        is None
    )
    assert len(asked) == 1
    assert EXTRACTORS["engie"].fetch_for_month is engie.fetch_for_month


async def test_archive_offset_counts_from_the_brussels_date(
    freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The month offset the document API takes is the calendar distance from
    today, and today was the OS clock's. On a UTC host that is still
    yesterday until 02:00 Brussels, so on the first of a month the offset for
    the month just closed was one short and the archive answered with the
    card after it, which the validity check then refused."""
    from custom_components.be_electricity_prices.providers import engie
    from custom_components.be_electricity_prices.providers.base import ExtractorError

    freezer.move_to("2026-10-01 00:30:00+02:00")
    asked: list[str] = []

    async def _capture(session: Any, url: str, *a: Any, **k: Any) -> str:
        asked.append(url)
        raise ExtractorError("HTTP 404 fetching " + url)

    monkeypatch.setattr(engie, "fetch_pdf_text", _capture)
    assert (
        await engie.fetch_for_month(
            None,  # type: ignore[arg-type]
            "engie_easy_fixed",
            "wallonia",
            date(2026, 9, 1),
        )
        is None
    )
    assert asked and "monthOffset=1&" in asked[0]


async def test_a_closed_epexdam_month_is_settled_on_the_index_the_next_card_names(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """An EPEXDAM card prints its rates at the previous month's index, so a
    keyless entry billed every closed month a month behind: 3,38 c/kWh under
    in September 2026 on Empower Variable, 2,88 over in February. The next
    card names what the month closed at, "EPEXDAM connue (Avril 2026: 78,94
    EUR/MWh)", and every rate with a formula behind it is rebuilt on it, the
    feed-in credit and the three Flextime slots included."""
    from custom_components.be_electricity_prices.providers import engie

    freezer.move_to("2026-09-11 12:00:00+02:00")
    following = "... la derniere valeur du EPEXDAM connue (Avril 2026: 78,94 €/MWh)."
    urls: list[str] = []

    def _serving(card: str, next_card: str) -> Any:
        async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
            urls.append(url)
            return card if "monthOffset=5&" in url else next_card

        return _fake_pdf

    for contract, fixture, region in (
        ("engie_empower_variable", "engie_empower_variable_v.pdf", REGION_FLANDERS),
        ("engie_empower_flextime", "engie_empower_flextime_w.pdf", REGION_WALLONIA),
    ):
        text = fixture_text(fixture)  # "Avril 2026", printed at March's 92,57
        printed = engie.parse_snapshot(contract, {region: text})
        urls.clear()
        monkeypatch.setattr(engie, "fetch_pdf_text", _serving(text, following))
        snap = await engie.fetch_for_month(
            None,  # type: ignore[arg-type]
            contract,
            region,
            date(2026, 4, 1),
        )
        assert snap is not None and not snap.provisional
        assert "monthOffset=4&" in urls[-1]
        inj, inj0 = snap.injection, printed.injection
        assert inj is not None and inj0 is not None
        assert inj.index_realised == pytest.approx(0.07894)
        energy = snap.energy
        if isinstance(energy, VariableRates):
            e0 = printed.energy
            assert isinstance(e0, VariableRates)
            assert energy.index_realised == pytest.approx(0.07894)
            for value, factor, base in (
                (energy.current, e0.formula_factor, e0.formula_base),
                (energy.peak, e0.formula_factor_peak, e0.formula_base_peak),
                (energy.offpeak, e0.formula_factor_offpeak, e0.formula_base_offpeak),
                (
                    energy.exclusive_night,
                    e0.formula_factor_exclusive_night,
                    e0.formula_base_exclusive_night,
                ),
            ):
                assert factor is not None and base is not None
                assert value == pytest.approx(factor * 0.07894 + base)
            assert energy.current < e0.current
            assert inj0.factor is not None and inj0.base is not None
            assert inj.current == pytest.approx(inj0.factor * 0.07894 + inj0.base)
        else:
            assert isinstance(energy, TimeOfUseRates)
            e0 = printed.energy
            assert isinstance(e0, TimeOfUseRates)
            assert e0.formula_factor_peak is not None
            assert e0.formula_base_peak is not None
            assert energy.peak == pytest.approx(
                e0.formula_factor_peak * 0.07894 + e0.formula_base_peak
            )
            assert inj0.factor_offpeak is not None and inj0.base_offpeak is not None
            assert inj.offpeak == pytest.approx(
                inj0.factor_offpeak * 0.07894 + inj0.base_offpeak
            )

    # The running month has no next card yet: the estimate stands and says
    # it can still move, and nothing more is asked.
    text = fixture_text("engie_empower_variable_v.pdf")
    freezer.move_to("2026-04-20 12:00:00+02:00")
    urls.clear()

    async def _only_current(session: object, url: str, **kwargs: object) -> str:
        urls.append(url)
        return text

    monkeypatch.setattr(engie, "fetch_pdf_text", _only_current)
    running = await engie.fetch_for_month(
        None,  # type: ignore[arg-type]
        "engie_empower_variable",
        REGION_FLANDERS,
        date(2026, 4, 1),
    )
    assert running is not None and running.provisional
    assert len(urls) == 1
    assert EXTRACTORS["engie"].settles_on_next_card is True


@pytest.mark.parametrize(
    ("contract", "fixture", "fee", "green", "prices", "feed_in"),
    [
        (
            "engie_empower_variable",
            "engie_empower_variable_v_2025-06.pdf",
            85.0,
            0.01582,
            {
                "current": (2.3200, 0.1155),
                "peak": (2.7700, 0.1280),
                "offpeak": (1.7148, 0.0926),
                "exclusive_night": (2.4477, 0.0938),
            },
            {"current": 0.0543},
        ),
        (
            "engie_empower_flextime",
            "engie_empower_variable_v_2025-06.pdf",
            85.0,
            0.01582,
            {
                "peak": (2.2613, 0.1431),
                "transition": (2.1613, 0.1016),
                "offpeak": (1.4613, 0.0789),
            },
            {"peak": 0.0996, "transition": 0.0525, "offpeak": 0.0145},
        ),
        (
            "engie_pro_empower_variable",
            "engie_pro_empower_variable_v_2025-06.pdf",
            95.0,
            0.01492,
            {
                "current": (2.8622, 0.1155),
                "peak": (2.8622, 0.1279),
                "offpeak": (1.8569, 0.0927),
                "exclusive_night": (3.1045, 0.0939),
            },
            {"current": 0.0544},
        ),
        (
            "engie_pro_empower_flextime",
            "engie_pro_empower_variable_v_2025-06.pdf",
            95.0,
            0.01492,
            {
                "peak": (2.4613, 0.1431),
                "transition": (2.3613, 0.1016),
                "offpeak": (1.7613, 0.0789),
            },
            {"peak": 0.0996, "transition": 0.0525, "offpeak": 0.0145},
        ),
    ],
)
async def test_the_first_flemish_empower_card_prices_its_month(
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    contract: str,
    fixture: str,
    fee: float,
    green: float,
    prices: dict[str, tuple[float, float]],
    feed_in: dict[str, float],
) -> None:
    """The June 2025 cards print "Redevance fixe(1) 85,00 €/an" over the table,
    state the unit on the price row and keep the green energy cost off it. They
    were refused, and the month was priced on today's card: 30,89 c/kWh in
    December 2026 for 10,46."""
    from custom_components.be_electricity_prices.providers import engie

    freezer.move_to("2026-12-27 12:00:00+01:00")

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        if "monthOffset=18&" in url:
            return fixture_text(fixture)
        return "... valeur du EPEXDAM connue (Juin 2025: 65,33 €/MWh)."

    monkeypatch.setattr(engie, "fetch_pdf_text", _fake_pdf)
    snap = await engie.fetch_for_month(
        None,  # type: ignore[arg-type]
        contract,
        REGION_FLANDERS,
        date(2025, 6, 1),
    )
    assert snap is not None and not snap.provisional
    assert isinstance(snap.energy, VariableRates | TimeOfUseRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.taxes.flanders_renewables == pytest.approx(green)
    vat = 1.0 if "pro" in contract else 1.06
    for band, (base, factor) in prices.items():
        assert getattr(snap.energy, band) == pytest.approx(
            (base + factor * 65.33) / 100.0 * vat
        )
    assert snap.injection is not None
    for band, factor in feed_in.items():
        assert getattr(snap.injection, band) == pytest.approx(
            (0.0300 + factor * 65.33) / 100.0
        )
    assert len(snap.dsos) == 8


@pytest.mark.parametrize(
    ("printed", "restated", "refusal"),
    [
        # The night price would be the last figure of a row still ending on the
        # green energy cost, and that cost a night price.
        ("6,657 8,667", "6,657 8,667 1,582", "price column count"),
        ("Coûts énergie verte &\ncogénération(5)", "Coûts(5)", "renewables"),
        ("(c€/kWh) 9,936", "(€/kWh) 9,936", "prices headed '€/kWh'"),
        ("85,00 €/an", "7,08 €/mois", "yearly fee"),
    ],
)
def test_the_first_flemish_empower_card_is_read_by_what_it_states(
    printed: str, restated: str, refusal: str
) -> None:
    text = fixture_text("engie_empower_variable_v_2025-06.pdf")
    assert text.count(printed) == 1
    with pytest.raises(ExtractorError, match=re.escape(refusal)):
        parse_snapshot(
            "engie_empower_variable",
            {REGION_FLANDERS: text.replace(printed, restated)},
        )


@pytest.mark.parametrize("named", ["Mars", "Février", "Mai"])
async def test_a_month_whose_next_card_is_not_out_stays_provisional(
    monkeypatch: pytest.MonkeyPatch, freezer: Any, named: str
) -> None:
    """On the 1st, before Engie puts the new month's card out, the card one
    offset closer can still be the closed month's own, which names the month
    before it. That settled nothing and the month came back final, so the
    store kept it on the printed estimate for good. A next card naming an
    earlier month than the one asked is not out yet: the month stays
    provisional and is asked again. So does one naming a later month, which
    is not the next card either: the card archive filed 29 August 2026 rows
    on July's index that way."""
    from custom_components.be_electricity_prices.providers import engie

    freezer.move_to("2026-05-01 03:00:00+02:00")
    text = fixture_text("engie_empower_variable_v.pdf")  # "Avril 2026"
    following = f"... la derniere valeur du EPEXDAM connue ({named} 2026: 92,57 €/MWh)."

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        return text if "monthOffset=1&" in url else following

    monkeypatch.setattr(engie, "fetch_pdf_text", _fake_pdf)
    snap = await engie.fetch_for_month(
        None,  # type: ignore[arg-type]
        "engie_empower_variable",
        REGION_FLANDERS,
        date(2026, 4, 1),
    )
    assert snap is not None and snap.provisional
    assert (
        snap.energy
        == parse_snapshot("engie_empower_variable", {REGION_FLANDERS: text}).energy
    )


async def test_empty_house_cards_are_asked_under_the_code_of_their_month(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Empty House became a three-year product in November 2026 and its code
    moved from "00" to "36". The new code serves November's card and nothing
    before it, the old one every month up to October and nothing after.
    Asked under "00", the current card answered 404, and October could never
    settle, since the card naming the EPEXDAM it closed at is November's."""
    from custom_components.be_electricity_prices.providers import engie

    october = fixture_text("engie_empty_house_w_2026-10.pdf")
    november = fixture_text("engie_empty_house_w_2026-11.pdf")
    asked: list[str] = []

    def _serving(cards: dict[str, str]) -> Any:
        async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
            asked.append(url.split("document=")[1].split("&segment=")[0])
            for key, text in cards.items():
                if f"document={key}&" in url:
                    return text
            raise ExtractorError(f"HTTP 404 fetching {url}")

        return _fake_pdf

    freezer.move_to("2026-11-03 12:00:00+01:00")
    monkeypatch.setattr(
        engie,
        "fetch_pdf_text",
        _serving(
            {
                "E_EMPTYHOUSE_R_GREY_C_I_36_W_F&monthOffset=0": november,
                "E_EMPTYHOUSE_R_GREY_C_I_00_W_F&monthOffset=1": october,
            }
        ),
    )
    current = await engie.fetch(
        None,  # type: ignore[arg-type]
        "engie_empty_house",
        REGION_WALLONIA,
    )
    assert current.publication_label == "Novembre 2026"
    assert asked == ["E_EMPTYHOUSE_R_GREY_C_I_36_W_F&monthOffset=0"]

    asked.clear()
    closed = await engie.fetch_for_month(
        None,  # type: ignore[arg-type]
        "engie_empty_house",
        REGION_WALLONIA,
        date(2026, 10, 1),
    )
    assert asked == [
        "E_EMPTYHOUSE_R_GREY_C_I_00_W_F&monthOffset=1",
        "E_EMPTYHOUSE_R_GREY_C_I_36_W_F&monthOffset=0",
    ]
    assert closed is not None and not closed.provisional
    assert closed.publication_label == "Octobre 2026"
    # Printed at September's 156,41 EUR/MWh, settled at the 174,40 that
    # November's card names for October.
    energy, injection = closed.energy, closed.injection
    assert isinstance(energy, VariableRates) and injection is not None
    assert energy.formula_factor is not None and energy.formula_base is not None
    assert energy.index_realised == pytest.approx(0.1744)
    assert energy.current == pytest.approx(
        energy.formula_factor * 0.1744 + energy.formula_base
    )
    assert injection.index_realised == pytest.approx(0.1744)

    # The card archive replays a card with the clock on the day it was read,
    # so one read in October is asked where it was read.
    freezer.move_to("2026-10-29 12:00:00+01:00")
    asked.clear()
    monkeypatch.setattr(
        engie,
        "fetch_pdf_text",
        _serving({"E_EMPTYHOUSE_R_GREY_C_I_00_W_F&monthOffset=0": october}),
    )
    replayed = await engie.fetch(
        None,  # type: ignore[arg-type]
        "engie_empty_house",
        REGION_WALLONIA,
    )
    assert replayed.publication_label == "Octobre 2026"
    assert asked == ["E_EMPTYHOUSE_R_GREY_C_I_00_W_F&monthOffset=0"]


def test_the_two_epexdam_sets_are_two_objects() -> None:
    """A card can index its feed-in credit on the monthly EPEXDAM and still
    print an energy rate published in advance, which is why the ENDEX101
    products are in neither set. The two flags are independent properties.

    This shipped as ``frozenset(_EPEXDAM_INJECTION_CONTRACTS)`` under a comment
    claiming the memberships could move apart. They could not: ``frozenset(x)``
    on a frozenset returns THE SAME OBJECT, so adding an id to one literal
    moved both flags and every test stayed green. Identity is the whole claim,
    so identity is what this asserts.
    """
    from custom_components.be_electricity_prices.providers.engie import (
        _EPEXDAM_ENERGY_CONTRACTS,
        _EPEXDAM_INJECTION_CONTRACTS,
    )

    assert _EPEXDAM_ENERGY_CONTRACTS is not _EPEXDAM_INJECTION_CONTRACTS
    # Equal today, which is the state the registry flags reflect.
    assert _EPEXDAM_ENERGY_CONTRACTS == _EPEXDAM_INJECTION_CONTRACTS

    # And every id in both is a real contract, so a rename cannot leave a
    # product silently unflagged on either side.
    from custom_components.be_electricity_prices.providers import EXTRACTORS

    known = {c.id for c in EXTRACTORS["engie"].contracts}
    assert known >= _EPEXDAM_INJECTION_CONTRACTS
    assert known >= _EPEXDAM_ENERGY_CONTRACTS


async def test_flow_cards_of_2024_are_asked_under_the_one_year_code(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Flow was "FLOW Variable 1 an" in 2024: Engie serves its cards up to
    December 2024 under "12" ("36" in Brussels) and 404 under "24", the code
    from January 2025. Asked under "24", every 2024 month had no card and
    billed the current one."""
    from custom_components.be_electricity_prices.providers import engie

    served = {
        "E_FLOW_R_GREEN_C_I_12_W_F&monthOffset=24": fixture_text(
            "engie_flow_w_2024-12.pdf"
        ),
        "E_FLOW_R_GREEN_C_I_24_W_F&monthOffset=23": fixture_text(
            "engie_flow_w_2025-01.pdf"
        ),
    }
    asked: list[str] = []

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        key = url.split("document=")[1].split("&segment=")[0]
        asked.append(key)
        if key in served:
            return served[key]
        raise ExtractorError(f"HTTP 404 fetching {url}")

    freezer.move_to("2026-12-09 12:00:00+01:00")
    monkeypatch.setattr(engie, "fetch_pdf_text", _fake_pdf)
    december = await engie.fetch_for_month(
        None,  # type: ignore[arg-type]
        "engie_flow",
        REGION_WALLONIA,
        date(2024, 12, 1),
    )
    assert asked == [
        "E_FLOW_R_GREEN_C_I_12_W_F&monthOffset=24",
        "E_FLOW_R_GREEN_C_I_24_W_F&monthOffset=23",
    ]
    assert december is not None and not december.provisional
    assert december.publication_label == "Décembre 2024"
    # "Normal = 2,8636 + (0,1159 x EPEXDAM)" c/kWh excluding VAT, settled at
    # the 105,22 EUR/MWh January's card names for December.
    energy = december.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised == pytest.approx(0.10522)
    assert energy.formula_factor == pytest.approx(1.159 * 1.06)
    assert energy.formula_base == pytest.approx(0.028636 * 1.06)
    assert energy.current == pytest.approx((1.159 * 0.10522 + 0.028636) * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(59.0)
    # The feed-in settles at the same index, each register on its own formula.
    injection = december.injection
    assert injection is not None and injection.bi_hourly
    assert injection.current == pytest.approx(0.608 * 0.10522 + 0.0003)
    assert injection.peak == pytest.approx(0.737 * 0.10522 + 0.0003)
    assert injection.offpeak == pytest.approx(0.288 * 0.10522 + 0.0003)

    from custom_components.be_electricity_prices.providers.engie import (
        _CONTRACTS_BY_ID,
        _document_url,
    )

    contract = _CONTRACTS_BY_ID["engie_flow"]
    for region, old, new in (("V", "12", "24"), ("W", "12", "24"), ("B", "36", "48")):
        slug = f"E_FLOW_R_GREEN_C_I_{{}}_{region}_F&"
        assert slug.format(old) in _document_url(contract, region, date(2024, 1, 1), 35)
        assert slug.format(old) in _document_url(
            contract, region, date(2024, 12, 31), 24
        )
        assert slug.format(new) in _document_url(contract, region, date(2025, 1, 1), 23)


@pytest.mark.parametrize(
    ("fixture", "contract", "region", "printed"),
    [
        # "Consommation(2) 16,165 16,965 13,842 13,842 1,000 2,940", the
        # 1,000 under "Option énergie verte(4)".
        (
            "engie_pro_easy_variable_w_2024-12.pdf",
            "engie_pro_easy_variable",
            REGION_WALLONIA,
            (0.16165, 0.16965, 0.13842, 0.13842, 62.0, 0.05652),
        ),
        # "Consommation(2) 15,678 16,317 13,801 13,801 1,000 2,595".
        (
            "engie_pro_easy_fixed_b_2025-01.pdf",
            "engie_pro_easy_fixed",
            REGION_BRUSSELS,
            (0.15678, 0.16317, 0.13801, 0.13801, 65.0, 0.02897),
        ),
    ],
)
def test_pro_cards_before_october_2025_read_without_the_green_option(
    fixture: str,
    contract: str,
    region: str,
    printed: tuple[float, float, float, float, float, float],
) -> None:
    """The pro Easy and Flow cards up to September 2025 head a green option
    column before the renewables one, and the reader refused them for its
    fifth price: "unexpected price column count for Engie variable: 5". The
    four tariffs are the ones printed, ex VAT, and the option is left out as
    on a Dynamic card whose household did not take it."""
    snap = parse_snapshot(contract, {region: fixture_text(fixture)})
    single, peak, offpeak, night, fee, feed_in = printed
    energy = snap.energy
    assert isinstance(energy, (FixedRates, VariableRates))
    mono = energy.single if isinstance(energy, FixedRates) else energy.current
    assert mono == pytest.approx(single)
    assert energy.peak == pytest.approx(peak)
    assert energy.offpeak == pytest.approx(offpeak)
    assert energy.exclusive_night == pytest.approx(night)
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(feed_in)
    assert snap.injection.vat_applies is True
    assert snap.taxes.vat_rate == pytest.approx(0.21)
    assert snap.green_option_eur_per_kwh is None
    renewables = snap.taxes.wallonia_renewables or snap.taxes.brussels_renewables
    assert renewables == pytest.approx(0.0294 if region == REGION_WALLONIA else 0.02595)


def test_pro_easy_variable_of_2024_binds_its_endex_formulas() -> None:
    """December 2024: "Normal = 4,4410 + (0,1177 x ENDEX101)" ex VAT at the
    99,61 EUR/MWh the card names, which gives the printed 16,165."""
    snap = parse_snapshot(
        "engie_pro_easy_variable",
        {REGION_WALLONIA: fixture_text("engie_pro_easy_variable_w_2024-12.pdf")},
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.forward_indexed is True
    assert energy.index_realised == pytest.approx(0.09961)
    assert energy.formula_factor == pytest.approx(1.177)
    assert energy.formula_base == pytest.approx(0.04441)
    assert energy.formula_factor_peak == pytest.approx(1.254)
    assert energy.formula_base_offpeak == pytest.approx(0.03662)


@pytest.mark.parametrize(
    ("fixture", "contract", "region", "printed", "pairs", "index"),
    [
        # "Injection(3) 6,654 8,059 3,167": "Normal = 0,0300 + (0,0608 x
        # EPEXDAM)", heures pleines 0,0737, heures creuses 0,0288, at
        # November's 108,94 EUR/MWh.
        (
            "engie_flow_w_2024-12.pdf",
            "engie_flow",
            REGION_WALLONIA,
            (0.06654, 0.08059, 0.03167),
            ((0.737, 0.0003), (0.288, 0.0003)),
            0.10894,
        ),
        # "Injection(3) 6,643 8,059 3,146": 0,0607, 0,0737 and 0,0286.
        (
            "engie_pro_flow_w_2024-12.pdf",
            "engie_pro_flow",
            REGION_WALLONIA,
            (0.06643, 0.08059, 0.03146),
            ((0.737, 0.0003), (0.286, 0.0003)),
            0.10894,
        ),
        # "Injection(3) 5,652 6,887 2,564": "-0,1850 + (0,0710 x ENDEX101)"
        # and "-0,1850 + (0,0276 x ENDEX101)" at the 99,61 the card names.
        (
            "engie_pro_easy_variable_w_2024-12.pdf",
            "engie_pro_easy_variable",
            REGION_WALLONIA,
            (0.05652, 0.06887, 0.02564),
            ((0.710, -0.00185), (0.276, -0.00185)),
            0.09961,
        ),
        # "Injection(3) 2,897 3,302 1,205", fixed, with no formula.
        (
            "engie_pro_easy_fixed_b_2025-01.pdf",
            "engie_pro_easy_fixed",
            REGION_BRUSSELS,
            (0.02897, 0.03302, 0.01205),
            None,
            None,
        ),
    ],
)
def test_cards_up_to_february_2025_credit_each_register_its_own_feed_in(
    fixture: str,
    contract: str,
    region: str,
    printed: tuple[float, float, float],
    pairs: tuple[tuple[float, float], tuple[float, float]] | None,
    index: float | None,
) -> None:
    """The cards up to February 2025 print a feed-in rate per register under
    Normal, Bihoraire heures pleines and heures creuses, and a formula for
    each on the variable ones. The reader took the Normal rate alone, so a
    two-register meter was credited it on both registers."""
    inj = parse_snapshot(contract, {region: fixture_text(fixture)}).injection
    assert inj is not None
    assert inj.bi_hourly is True
    assert (inj.current, inj.peak, inj.offpeak) == pytest.approx(printed)
    assert inj.transition is None and inj.factor_transition is None
    if pairs is None or index is None:
        assert inj.factor_peak is None and inj.factor_offpeak is None
        assert inj.fixed_for_term is True
        return
    (f_day, b_day), (f_night, b_night) = pairs
    assert (inj.factor_peak, inj.base_peak) == pytest.approx((f_day, b_day))
    assert (inj.factor_offpeak, inj.base_offpeak) == pytest.approx((f_night, b_night))
    assert f_day * index + b_day == pytest.approx(printed[1], abs=1e-5)
    assert f_night * index + b_night == pytest.approx(printed[2], abs=1e-5)


@pytest.mark.parametrize(
    ("fixture", "contract", "region"),
    [
        ("engie_easy_fixed_w_2026-11.pdf", "engie_easy_fixed", REGION_WALLONIA),
        ("engie_easy_indexed_v.pdf", "engie_easy_variable", REGION_FLANDERS),
        ("engie_empower_variable_v.pdf", "engie_empower_variable", REGION_FLANDERS),
        ("engie_pro_easy_indexed_w.pdf", "engie_pro_easy_variable", REGION_WALLONIA),
    ],
)
def test_a_card_printing_one_feed_in_rate_three_times_stays_one_rate(
    fixture: str, contract: str, region: str
) -> None:
    """From March 2025 the three columns are equal, and the leg is read as
    before: one rate, no register pair."""
    inj = parse_snapshot(contract, {region: fixture_text(fixture)}).injection
    assert inj is not None
    assert inj.bi_hourly is False
    assert inj.peak is None and inj.offpeak is None
    assert inj.factor_peak is None and inj.factor_offpeak is None


def test_a_bi_hourly_meter_is_credited_each_register_on_its_formula() -> None:
    """December 2024 on Flow, at the 105,22 EUR/MWh it settled at: the day
    register 0,0300 + 0,0737 x 105,22 = 7,785 c/kWh and the night one
    0,0300 + 0,0288 x 105,22 = 3,060, where both were credited the Normal
    0,0300 + 0,0608 x 105,22 = 6,427. A single register keeps the Normal."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
        _historical_injection_rate,
        _injection_price_for_slot,
    )
    from custom_components.be_electricity_prices.pricing import MeterType

    snap = parse_snapshot(
        "engie_flow", {REGION_WALLONIA: fixture_text("engie_flow_w_2024-12.pdf")}
    )
    inj = snap.injection
    assert inj is not None
    mean = 0.10522
    baked = _bake_monthly_injection(snap, mean)
    assert baked.injection is not None
    brussels = ZoneInfo("Europe/Brussels")
    day = datetime(2024, 12, 11, 19, tzinfo=brussels)
    night = datetime(2024, 12, 11, 23, tzinfo=brussels)
    normal = 0.608 * mean + 0.0003
    cases: tuple[tuple[datetime, MeterType, float], ...] = (
        (day, "bi", 0.737 * mean + 0.0003),
        (night, "bi", 0.288 * mean + 0.0003),
        (day, "mono", normal),
        (night, "mono", normal),
    )
    for when, meter, expected in cases:
        live = _injection_price_for_slot(
            baked.injection,
            baked.energy,
            None,
            when,
            meter=meter,
            region=REGION_WALLONIA,
        )
        walked = _historical_injection_rate(
            inj,
            mean,
            energy=snap.energy,
            when=when,
            meter=meter,
            region=REGION_WALLONIA,
        )
        assert live == pytest.approx(expected)
        assert walked == pytest.approx(expected)


def test_a_cohort_signed_before_march_2025_keeps_its_register_formulas() -> None:
    """A December 2024 signer keeps December's pair per register. On Flow the
    pairs are frozen for the month mean to resolve; on Easy Variable they are
    credited at the ENDEX101 each month's card names, where only the Normal
    pair was, on both registers."""
    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_injection_from_archived,
    )

    december = parse_snapshot(
        "engie_flow", {REGION_WALLONIA: fixture_text("engie_flow_w_2024-12.pdf")}
    )
    january = parse_snapshot(
        "engie_flow", {REGION_WALLONIA: fixture_text("engie_flow_w_2025-01.pdf")}
    )
    frozen = _cohort_injection_from_archived(december, january)
    assert frozen is not None and frozen.bi_hourly
    assert (frozen.factor_peak, frozen.base_peak) == pytest.approx((0.737, 0.0003))
    assert (frozen.factor_offpeak, frozen.base_offpeak) == pytest.approx(
        (0.288, 0.0003)
    )

    signed = parse_snapshot(
        "engie_pro_easy_variable",
        {REGION_WALLONIA: fixture_text("engie_pro_easy_variable_w_2024-12.pdf")},
    )
    later = parse_snapshot(
        "engie_pro_easy_variable",
        {REGION_WALLONIA: fixture_text("engie_pro_easy_indexed_w.pdf")},
    )
    assert later.injection is not None and not later.injection.bi_hourly
    endex = getattr(later.energy, "index_realised", None)
    assert endex is not None
    leg = _cohort_injection_from_archived(signed, later)
    assert leg is not None and leg.bi_hourly
    assert leg.current == pytest.approx((-0.1850 + 0.0586 * endex * 1000) / 100)
    assert leg.peak == pytest.approx((-0.1850 + 0.0710 * endex * 1000) / 100)
    assert leg.offpeak == pytest.approx((-0.1850 + 0.0276 * endex * 1000) / 100)


def test_a_green_option_head_without_its_figure_is_refused() -> None:
    """The column is dropped only where its head is printed over the row, and
    a row that lost the figure then holds three prices, which is refused
    rather than read one tariff short."""
    text = fixture_text("engie_pro_easy_variable_w_2024-12.pdf")
    dropped = text.replace("13,842 1,000 2,940", "13,842 2,940", 1)
    assert dropped != text, "the fixture stopped printing the option"
    with pytest.raises(ExtractorError, match="price column count"):
        parse_snapshot("engie_pro_easy_variable", {REGION_WALLONIA: dropped})


async def test_pro_flow_cards_of_2024_are_asked_under_the_one_year_code(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The pro Flow cards of 2024 are "FLOW pro Variable 1 an", served under
    "12" in every region, Brussels too, and 404 under "24". Asked under "24",
    every 2024 month had no card and billed the current one. Before October
    2025 they are asked under GREY, which prints the same text as GREEN in
    2024 and is the only colour serving January to September 2025."""
    from custom_components.be_electricity_prices.providers import engie

    served = {
        "E_FLOW_P_GREY_C_I_12_W_F&monthOffset=25": fixture_text(
            "engie_pro_flow_w_2024-11.pdf"
        ),
        "E_FLOW_P_GREY_C_I_12_W_F&monthOffset=24": fixture_text(
            "engie_pro_flow_w_2024-12.pdf"
        ),
        "E_FLOW_P_GREY_C_I_24_W_F&monthOffset=23": fixture_text(
            "engie_pro_flow_w_2025-01.pdf"
        ),
    }
    asked: list[str] = []

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        key = url.split("document=")[1].split("&segment=")[0]
        asked.append(key)
        if key in served:
            return served[key]
        raise ExtractorError(f"HTTP 404 fetching {url}")

    freezer.move_to("2026-12-09 12:00:00+01:00")
    monkeypatch.setattr(engie, "fetch_pdf_text", _fake_pdf)
    november = await engie.fetch_for_month(
        None,  # type: ignore[arg-type]
        "engie_pro_flow",
        REGION_WALLONIA,
        date(2024, 11, 1),
    )
    assert asked == [
        "E_FLOW_P_GREY_C_I_12_W_F&monthOffset=25",
        "E_FLOW_P_GREY_C_I_12_W_F&monthOffset=24",
    ]
    assert november is not None and not november.provisional
    assert november.publication_label == "Novembre 2024"
    # "Normal = 3,3056 + (0,1157 x EPEXDAM)" c/kWh excluding VAT, printed at
    # October's 77,89 as 12,317 and settled at the 108,94 EUR/MWh December's
    # card names for November. A pro card stays ex VAT.
    energy = november.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised == pytest.approx(0.10894)
    assert energy.formula_factor == pytest.approx(1.157)
    assert energy.formula_base == pytest.approx(0.033056)
    assert energy.current == pytest.approx(1.157 * 0.10894 + 0.033056)
    assert energy.yearly_fixed_fee == pytest.approx(60.0)
    assert november.taxes.vat_rate == pytest.approx(0.21)
    # "Normal = 0,0300 + (0,0621 x EPEXDAM)" for the feed-in, settled alike.
    assert november.injection is not None
    assert november.injection.current == pytest.approx(0.621 * 0.10894 + 0.0003)

    # December settles on January 2025's card, "FLOW pro Variable 2 ans" under
    # GREY "24", which names December's EPEXDAM: 105,22 EUR/MWh, on December's
    # "Normal = 3,4048 + (0,1160 x EPEXDAM)", printed at 108,94 as 16,042.
    asked.clear()
    december = await engie.fetch_for_month(
        None,  # type: ignore[arg-type]
        "engie_pro_flow",
        REGION_WALLONIA,
        date(2024, 12, 1),
    )
    assert asked == [
        "E_FLOW_P_GREY_C_I_12_W_F&monthOffset=24",
        "E_FLOW_P_GREY_C_I_24_W_F&monthOffset=23",
    ]
    assert december is not None and not december.provisional
    assert isinstance(december.energy, VariableRates)
    assert december.energy.index_realised == pytest.approx(0.10522)
    assert december.energy.current == pytest.approx(1.160 * 0.10522 + 0.034048)

    from custom_components.be_electricity_prices.providers.engie import (
        _CONTRACTS_BY_ID,
        _document_url,
    )

    contract = _CONTRACTS_BY_ID["engie_pro_flow"]
    for region in ("V", "W", "B"):
        slug = f"E_FLOW_P_{{}}_C_I_{{}}_{region}_F&"
        assert slug.format("GREY", "12") in _document_url(
            contract, region, date(2023, 12, 1), 36
        )
        assert slug.format("GREY", "12") in _document_url(
            contract, region, date(2024, 12, 31), 24
        )
        assert slug.format("GREY", "24") in _document_url(
            contract, region, date(2025, 1, 1), 23
        )
        assert slug.format("GREY", "24") in _document_url(
            contract, region, date(2025, 9, 30), 15
        )
        assert slug.format("GREEN", "24") in _document_url(
            contract, region, date(2025, 10, 1), 14
        )


def test_pro_easy_variable_before_october_2025_is_asked_under_grey() -> None:
    """The pro Easy Variable was a grey product with a green option up to
    September 2025: GREY serves its cards from December 2023 to September
    2025, GREEN none of January to September 2025, so those months had no
    card and billed the current one."""
    from custom_components.be_electricity_prices.providers.engie import (
        _CONTRACTS_BY_ID,
        _document_url,
    )

    contract = _CONTRACTS_BY_ID["engie_pro_easy_variable"]
    for region in ("V", "W", "B"):
        slug = f"E_EASY_P_{{}}_C_I_12_{region}_F&"
        assert slug.format("GREY") in _document_url(
            contract, region, date(2023, 12, 1), 36
        )
        assert slug.format("GREY") in _document_url(
            contract, region, date(2025, 9, 30), 15
        )
        assert slug.format("GREEN") in _document_url(
            contract, region, date(2025, 10, 1), 14
        )
    # The pro Easy Fixed is GREEN from January 2024 and GREY only before:
    # its December 2023 card answered 404 under GREEN.
    fixed = _CONTRACTS_BY_ID["engie_pro_easy_fixed"]
    assert "E_EASY_P_GREY_C_F_12_W_F&" in _document_url(
        fixed, "W", date(2023, 12, 1), 36
    )
    assert "E_EASY_P_GREEN_C_F_12_W_F&" in _document_url(
        fixed, "W", date(2024, 1, 1), 35
    )
    assert "E_EASY_P_GREEN_C_F_12_W_F&" in _document_url(
        fixed, "W", date(2025, 3, 1), 21
    )
