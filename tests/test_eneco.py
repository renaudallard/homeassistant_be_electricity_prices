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

"""Unit tests for the Eneco PDF extractor (run against fixture PDFs)."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable, Coroutine
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_electricity_prices.const import (
    FLUVIUS_KEYS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_electricity_prices.providers import (
    _eneco_units as eneco_units,
)
from custom_components.be_electricity_prices.providers import eneco as eneco_mod
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.eneco import (
    fetch_for_month,
    parse_snapshot,
)
from tests import FIXTURES, fixture_text


def test_every_contract_is_offered_in_both_regions() -> None:
    # The Dynamic card was "voor Vlaanderen" until September 2026; from the
    # October card it is "enkel beschikbaar in Vlaanderen en Wallonie", like
    # Fix, Flex and Flex One. Never Brussels.
    regions = {c.id: set(c.regions) for c in eneco_mod.EXTRACTOR.contracts}
    for cid in (
        "power_dynamic",
        "power_fix",
        "power_fix_one",
        "power_flex",
        "power_flex_one",
    ):
        assert regions[cid] == {"flanders", "wallonia"}, cid


@pytest.mark.parametrize(
    ("contract", "name", "data"),
    [
        ("power_fix", "eneco_fix_2024-06", 13.95),
        ("power_dynamic", "eneco_dyn_2024-06", 15.14),
    ],
)
def test_2024_flemish_data_fee_follows_the_meter_reading(
    contract: str, name: str, data: float
) -> None:
    """The 2024 cards print the Fluvius data-management fee for SMR1 (monthly
    or yearly reading, 13,95) and SMR3 (quarter-hour, 15,14). Only the
    dynamic contract needs SMR3; the others bill SMR1."""
    text = (FIXTURES / f"{name}.pypdf72.txt").read_text(encoding="utf-8")
    snap = parse_snapshot(text, contract, "test://", REGION_FLANDERS)
    assert snap.dsos["fluvius_antwerpen"].data_management_per_year == (
        pytest.approx(data)
    )


def test_power_dynamic_parses_a_walloon_overlay() -> None:
    # The Walloon rows on the Dynamic card print seven figures, without the
    # Tarif Impact triplet the Fix card carries, so the bands stay unset and
    # the Impact mode falls back to the bi-horaire rates, disclosed by the
    # impact_rates_missing repair.
    snap = parse_snapshot(
        fixture_text("eneco_dyn.pdf"), "power_dynamic", "test://dyn", REGION_WALLONIA
    )
    ores = snap.dsos["ores"]
    assert ores.distribution_single is not None and ores.distribution_single > 0
    assert ores.transport is not None and ores.transport > 0
    assert ores.distribution_pic is None
    assert snap.taxes.wallonia_renewables > 0


def test_fix_extracts_energy_block() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "test://fix", REGION_FLANDERS
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1865)
    assert snap.energy.peak == pytest.approx(0.2055)
    assert snap.energy.offpeak == pytest.approx(0.1699)
    assert snap.energy.exclusive_night == pytest.approx(0.1699)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)


def test_the_impact_footnote_bands_the_pair_whatever_the_meter() -> None:
    """Every card since January 2026 footnotes its consumption prices "(*) In
    het geval u kiest voor het tarief IMPACT (MEDIUM, PIC, ECO) in Wallonië,
    wat betreft de prijs van energie, zullen de “ECO”-uren overeenkomen met de
    nachturen. De “MEDIUM”- en “PIC”-uren worden beschouwd als daguren",
    naming no meter. A Walloon Fix entry on Tarif Impact that answered mono
    was billed the single rate in every band, 35,88 EUR a year short on the
    October 2026 card at an evening-weighted 3500 kWh."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.be_electricity_prices.cohort_legs import (
        _manual_energy_leg,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from tests import make_entry

    for name, contract, stated in (
        ("eneco_fix.pdf", "power_fix", True),
        ("eneco_fix_one.pdf", "power_fix_one", True),
        ("eneco_flex.pdf", "power_flex", True),
        ("eneco_flex_one.pdf", "power_flex_one", True),
        ("eneco_flex_dec25.pdf", "power_flex", False),
        ("eneco_flex_jun25.pdf", "power_flex", False),
    ):
        snap = parse_snapshot(fixture_text(name), contract, "test://", REGION_WALLONIA)
        assert isinstance(snap.energy, (FixedRates, VariableRates)), name
        assert snap.energy.day_night_under_impact is stated, name

    snap = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "test://fix", REGION_WALLONIA
    )
    brussels = ZoneInfo("Europe/Brussels")
    eco = datetime(2026, 4, 15, 13, tzinfo=brussels)
    pic = datetime(2026, 4, 15, 19, tzinfo=brussels)
    medium = datetime(2026, 4, 15, 23, tzinfo=brussels)
    signed = _manual_energy_leg(make_entry(manual_energy_single=0.2), snap.energy)
    assert signed is not None
    for leg in (snap.energy, signed):
        for when, rate in ((eco, 0.1699), (pic, 0.2055), (medium, 0.2055)):
            assert energy_eur_per_kwh(
                leg, when, None, "mono", REGION_WALLONIA, "impact"
            ) == pytest.approx(rate), when
    # Off Impact the mono meter keeps the single rate.
    assert energy_eur_per_kwh(
        snap.energy, eco, None, "mono", REGION_WALLONIA, "bi_horaire"
    ) == pytest.approx(0.1865)


def test_fix_extracts_dso_overlay() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "test://fix", REGION_FLANDERS
    )
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1087)
    assert aieg.distribution_peak == pytest.approx(0.1205)
    assert aieg.distribution_offpeak == pytest.approx(0.0666)
    # The Wallonia row's "Uitsl. nacht" column is now propagated as the
    # dedicated exclusive-night meter distribution rate; it happens to
    # match offpeak on this card, but the field carries the published
    # number rather than falling back to a different column.
    assert aieg.distribution_exclusive_night == pytest.approx(0.0666)
    assert aieg.transport == pytest.approx(0.0274)
    assert aieg.data_management_per_year == pytest.approx(19.49)
    # Wallonia DSOs publish a prosumer (compensation-regime) tariff in the
    # last column. AIEG row trails with "81,04" EUR/kVA/year.
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(81.04)


def test_resa_printed_as_bare_tecteo_is_read() -> None:
    """The cards up to May 2025 label RESA's row "TECTEO", the later ones
    "TECTEO RESA", with the same figures either side of the change. The bare
    label is too far from the long one for the similarity match, and every
    Walloon card of 2023-10..2025-05 came out without RESA."""
    text = fixture_text("eneco_flex_jun25.pdf")
    bare = text.replace("TECTEO RESA", "TECTEO")
    assert bare != text, "the fixture stopped printing TECTEO RESA"
    resa = parse_snapshot(bare, "power_flex", "test://flex", REGION_WALLONIA).dsos
    assert "resa" in resa
    assert resa["resa"].distribution_single == pytest.approx(0.1062)
    assert resa["resa"].transport == pytest.approx(0.0298)
    assert resa["resa"].prosumer_eur_per_kva_year == pytest.approx(85.94)
    same = parse_snapshot(text, "power_flex", "test://flex", REGION_WALLONIA)
    assert same.dsos["resa"] == resa["resa"]


def test_a_card_splitting_the_ores_sub_areas_leaves_ores_out() -> None:
    """The cards of October 2023 to January 2024 print each ORES sub-area on
    a distribution tariff of its own (Brabant Wallon 8,63 c/kWh, Est 11,46),
    which one ``ores`` area cannot tell apart. Billing every sub-area on the
    Brabant Wallon row put Est 2,8 c/kWh under its own, so such a card leaves
    ORES out and keeps the other areas."""
    text = fixture_text("eneco_flex_jun25.pdf")
    split = text.replace("ORES (Est) 10,79 11,46", "ORES (Est) 11,46 12,24")
    assert split != text, "the fixture stopped printing ORES (Est)"
    whole = parse_snapshot(text, "power_flex", "test://flex", REGION_WALLONIA).dsos
    assert "ores" in whole
    dsos = parse_snapshot(split, "power_flex", "test://flex", REGION_WALLONIA).dsos
    assert "ores" not in dsos
    assert {"aieg", "aiesh", "resa", "rew"} <= set(dsos)


def test_a_live_card_missing_an_area_is_refused(freezer: Any) -> None:
    """Every card prints both regions' tables, and a live one missing an area
    is refused rather than adopted without it, which left an entry on that
    area failing every tick while the last good card was gone. The same card
    as a past month keeps its energy, which a contract signed then is billed
    on. As the running month's it is refused too, or the month walk would
    drop that month on the missing area where the last good card stands in."""
    text = fixture_text("eneco_fix.pdf")
    relabelled = text.replace("FLUVIUS WEST", "FLUVIUS W.")
    assert relabelled != text, "the fixture stopped printing FLUVIUS WEST"
    with (
        patch.object(eneco_mod, "_fetch_listing", new=AsyncMock(return_value="")),
        patch.object(eneco_mod, "_resolve_url", return_value="test://fix"),
        patch.object(eneco_mod, "head_or_raise", new=AsyncMock(return_value=None)),
        patch.object(
            eneco_mod, "fetch_pdf_text", new=AsyncMock(return_value=relabelled)
        ),
    ):
        with pytest.raises(eneco_mod.ExtractorError, match="DSO rows not found"):
            _run(eneco_mod.fetch(None, "power_fix", REGION_WALLONIA))  # type: ignore[arg-type]
        snap = _run(
            fetch_for_month(
                None,  # type: ignore[arg-type]
                "power_fix",
                REGION_WALLONIA,
                date(2026, 4, 1),
            )
        )
        freezer.move_to("2026-04-20 12:00:00+02:00")
        running = _run(
            fetch_for_month(
                None,  # type: ignore[arg-type]
                "power_fix",
                REGION_WALLONIA,
                date(2026, 4, 1),
            )
        )
    assert snap is not None
    assert isinstance(snap.energy, FixedRates)
    assert "fluvius_west" not in snap.dsos and "aieg" in snap.dsos
    assert running is None


def test_fix_fluvius_has_no_prosumer_rate() -> None:
    # Flemish digital meter rows print "-" for the prosumer column - SMR3
    # connections don't sit under the compensation regime.
    snap = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "test://fix", REGION_FLANDERS
    )
    assert snap.dsos["fluvius_antwerpen"].prosumer_eur_per_kva_year is None


def test_fix_extracts_all_fluvius_sub_areas() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "test://fix", REGION_FLANDERS
    )
    expected_keys = set(FLUVIUS_KEYS)
    assert expected_keys <= set(snap.dsos)

    # Antwerpen is the digital-meter row "FLUVIUS ANTWERPEN 5,35 4,81 18,92
    # 18,92 52,37 - -" -> distribution 5.35 c/kWh, capacity 52.37 EUR/kW/yr.
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.distribution_single == pytest.approx(0.0535)
    # No peak/offpeak split for Flemish digital meters post-capacity-tariff.
    assert antwerpen.distribution_peak is None
    assert antwerpen.distribution_offpeak is None
    # Fluvius's second column ("Uitsl. nacht" 4,81 c/kWh) is the
    # dedicated exclusive-night meter circuit rate, distinct from the
    # day rate.
    assert antwerpen.distribution_exclusive_night == pytest.approx(0.0481)
    # The Flemish Afnametarief already bundles Elia transmission, so the
    # Fluvius overlay carries no separate transport (the Walloon
    # "Transport-kosten" column does not apply here).
    assert antwerpen.transport == 0.0
    assert antwerpen.data_management_per_year == pytest.approx(18.92)
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(52.37)


def test_fix_fluvius_sub_areas_have_distinct_rates() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "test://fix", REGION_FLANDERS
    )
    rates = {
        key: snap.dsos[key].distribution_single
        for key in snap.dsos
        if key.startswith("fluvius_")
    }
    # Fluvius sub-areas publish materially different distribution rates;
    # if all eight collapsed to one value something is wrong upstream.
    assert len(set(rates.values())) > 1


def test_missing_connection_fee_is_fatal() -> None:
    # The Walloon connection fee is a mandatory all-in component with no
    # live_check gate; a regex miss must fail loud, not silently zero it.
    text = fixture_text("eneco_fix.pdf").replace(
        "Aansluitingsvergoeding elektriciteit", "REMOVED"
    )
    with pytest.raises(eneco_mod.ExtractorError, match="connection fee"):
        parse_snapshot(text, "power_fix", "test://fix", REGION_FLANDERS)


def test_energy_fund_is_flanders_only() -> None:
    """The Energiefonds table is headed "(Vlaanderen)" but rides on the one
    card Eneco serves to both regions, and fees.py bills 12 x the field with
    no region check of its own. Every issue published so far prints 0,00 in
    the domiciled low-voltage cell, so the real rate has to be patched in:
    against the real fixture both regions read 0,00 and the test proves
    nothing.
    """
    text = fixture_text("eneco_fix.pdf").replace(
        "(domicilieadres) 0,00", "(domicilieadres) 7,77"
    )
    flanders = parse_snapshot(text, "power_fix", "test://fix", REGION_FLANDERS)
    wallonia = parse_snapshot(text, "power_fix", "test://fix", REGION_WALLONIA)
    assert flanders.taxes.energy_fund_eur_per_month == pytest.approx(7.77)
    assert wallonia.taxes.energy_fund_eur_per_month == 0.0


def test_energy_fund_is_read_on_every_card_layout() -> None:
    """Only the Fix and Flex cards issued from January 2026 wrap between the
    label and "(domicilieadres)"; every 2025 issue and every Dynamic issue
    prints them on one line. Requiring the newline returned the 0.0 default
    for 45 of the 63 cards published since January 2025, which no test could
    see while that cell prints 0,00 on every one of them.

    The two archive fixtures carry the split: aug26 wraps, dec25 does not.
    """
    for fixture, contract in (
        ("eneco_fix.pdf", "power_fix"),
        ("eneco_flex.pdf", "power_flex"),
        ("eneco_dyn.pdf", "power_dynamic"),
        ("eneco_flex_aug26.pdf", "power_flex"),
        ("eneco_flex_dec25.pdf", "power_flex"),
    ):
        text = fixture_text(fixture).replace(
            "(domicilieadres) 0,00", "(domicilieadres) 7,77"
        )
        snap = parse_snapshot(text, contract, "test://x", REGION_FLANDERS)
        assert snap.taxes.energy_fund_eur_per_month == pytest.approx(7.77), fixture


def test_fix_extracts_taxes() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "test://fix", REGION_FLANDERS
    )
    assert snap.taxes.federal_excise == pytest.approx(0.050329)
    assert snap.taxes.energy_contribution == pytest.approx(0.002042)
    # Both regional rates are populated from the PDF; the pricing engine
    # picks the right one per region.
    assert snap.taxes.flanders_renewables == pytest.approx(0.0152)
    assert snap.taxes.wallonia_renewables == pytest.approx(0.0313)
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    assert snap.taxes.vat_rate == 0.0
    assert snap.publication_label.lower().startswith(
        (
            "januari",
            "februari",
            "maart",
            "april",
            "mei",
            "juni",
            "juli",
            "augustus",
            "september",
            "oktober",
            "november",
            "december",
        )
    )


def test_august_card_drops_the_energy_contribution_row() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_flex_aug26.pdf"),
        "power_flex",
        "test://fix",
        REGION_FLANDERS,
    )
    assert snap.taxes.federal_excise == pytest.approx(0.048760)
    assert snap.taxes.energy_contribution == pytest.approx(0.0)


def test_a_figure_on_the_line_below_the_excise_is_not_the_contribution() -> None:
    """The optional second figure of the excise row matched across a newline,
    so it was right only because the September layout prints the WKK label
    directly after the excise. A layout that put the WKK value on the next
    line would have read it as a contribution the law folded into the excise
    on 2026-08-01: 1,51 c/kWh on every Eneco kWh in both regions."""
    text = fixture_text("eneco_flex_aug26.pdf")
    assert "Alle verbruik 4,8760\nBijdrage groene stroom en WKK" in text
    moved = text.replace(
        "Alle verbruik 4,8760\nBijdrage groene stroom en WKK \nVlaanderen \n(€cent/kWh)\n1,51\n",
        "Alle verbruik 4,8760\n1,51\nBijdrage groene stroom en WKK \nVlaanderen \n(€cent/kWh)\n",
    )
    assert moved != text
    snap = parse_snapshot(moved, "power_flex", "test://fix", REGION_FLANDERS)
    assert snap.taxes.federal_excise == pytest.approx(0.048760)
    assert snap.taxes.energy_contribution == pytest.approx(0.0)


def test_flex_extracts_current_monthly_rate() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_flex.pdf"), "power_flex", "test://flex", REGION_FLANDERS
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1390)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)
    assert snap.energy.formula is not None and "BELPEX" in snap.energy.formula


def test_flex_one_is_registered_and_sold_in_both_regions() -> None:
    # Eneco's fourth residential card, POWER_FLEX_ONE on the CDN. It sat
    # unregistered while it was sold, and it is the cheaper of the two
    # variable cards: 15,98 against Flex's 17,61 c/kWh, 57,05 EUR/yr at
    # 3500 kWh, on the same 65,00 EUR fee.
    regions = {c.id: set(c.regions) for c in eneco_mod.EXTRACTOR.contracts}
    assert regions["power_flex_one"] == {"flanders", "wallonia"}
    assert eneco_mod._CONTRACT_SLUGS["power_flex_one"] == "FLEX_ONE"


def test_fix_one_is_registered_and_sold_in_both_regions() -> None:
    # A one-year fixed card first listed in October 2026. Without it a Fix
    # One household had to pick Vast and was billed 22,10 instead of 21,69
    # c/kWh mono on the same 65,00 EUR fee.
    regions = {c.id: set(c.regions) for c in eneco_mod.EXTRACTOR.contracts}
    assert regions["power_fix_one"] == {"flanders", "wallonia"}
    assert eneco_mod._CONTRACT_SLUGS["power_fix_one"] == "FIX_ONE"
    kinds = {c.id: c.kind for c in eneco_mod.EXTRACTOR.contracts}
    assert kinds["power_fix_one"] == "fixed"


def test_fix_one_parses_on_the_fix_energy_block() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_fix_one.pdf"),
        "power_fix_one",
        "test://fixone",
        REGION_WALLONIA,
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.2169)
    assert snap.energy.peak == pytest.approx(0.2469)
    assert snap.energy.offpeak == pytest.approx(0.1908)
    assert snap.energy.exclusive_night == pytest.approx(0.1908)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)
    assert snap.valid_until == date(2026, 10, 31)
    assert "ores" in snap.dsos
    # "0,077 X BELPEX -3", settled on the monthly Belpex-injectie.
    inj = snap.injection
    assert inj is not None
    assert inj.month_indexed is True
    assert inj.factor == pytest.approx(0.77)
    assert inj.base == pytest.approx(-0.03)


def test_fix_url_does_not_resolve_to_fix_one() -> None:
    # Both cards sit on the same listing; Vast's slug is a prefix of Fix
    # One's, so the resolver must stop at the extension.
    listing = (
        "BC_032_012610_NL_ENECO_POWER_FIX_ONE.pdf BC_032_012610_NL_ENECO_POWER_FIX.pdf"
    )
    fix = eneco_mod._resolve_url(listing, "power_fix", "wallonia")
    fix_one = eneco_mod._resolve_url(listing, "power_fix_one", "wallonia")
    assert fix is not None and fix.endswith("_POWER_FIX.pdf")
    assert fix_one is not None and fix_one.endswith("_POWER_FIX_ONE.pdf")


def test_flex_one_parses_on_the_flex_energy_block() -> None:
    # Same card layout as Flex, same 0,102 factor, lower base (1,462
    # against 3,001), so no parser changes hands: only the dispatch does.
    snap = parse_snapshot(
        fixture_text("eneco_flex_one.pdf"),
        "power_flex_one",
        "test://flexone",
        REGION_FLANDERS,
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1598)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)
    # (0,102 X BELPEX-RLP-M + 1,462) X 1,06, converted to EUR/kWh against
    # a spot in EUR/kWh: factor 0,102 x 1,06 x 10, base 1,462 x 1,06 / 100.
    assert snap.energy.formula_factor == pytest.approx(1.0812)
    assert snap.energy.formula_base == pytest.approx(0.0154972)


def test_flex_one_carries_the_full_overlay() -> None:
    # The DSO and tax parsers are shared, so the point of this is that the
    # new card really does carry both blocks: an energy leg that parses on
    # top of empty overlays would bill the network side at zero.
    snap = parse_snapshot(
        fixture_text("eneco_flex_one.pdf"),
        "power_flex_one",
        "test://flexone",
        REGION_FLANDERS,
    )
    assert set(snap.dsos) >= FLUVIUS_KEYS
    assert snap.taxes.federal_excise == pytest.approx(0.048760)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0151)
    assert snap.taxes.wallonia_renewables == pytest.approx(0.0322)
    assert snap.valid_until == date(2026, 9, 30)


def test_flex_one_extracts_injection_rates() -> None:
    # The same injection coefficients Flex's September card prints:
    # "0,084 X BELPEX -3" with a 7,86 c/kWh Maandprijs, settled on the
    # monthly Belpex-injectie. The month_indexed flag is what keeps the
    # coefficients off the hourly spot path, so it has to survive here too.
    snap = parse_snapshot(
        fixture_text("eneco_flex_one.pdf"),
        "power_flex_one",
        "test://flexone",
        REGION_FLANDERS,
    )
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0786)
    assert inj.month_indexed is True
    assert inj.factor == pytest.approx(0.84)
    assert inj.base == pytest.approx(-0.03)


def test_flex_yearly_fee_survives_extra_header_line() -> None:
    # The fee anchor keys off the (€/jaar) header and the "Geschatte
    # jaarprijs" row, not a fixed newline count, so an extra header line
    # the supplier might insert between them must not break parsing.
    text = fixture_text("eneco_flex.pdf").replace(
        "DAG NACHT", "DAG NACHT\nEXTRA HEADER LINE", 1
    )
    snap = parse_snapshot(text, "power_flex", "test://flex", REGION_FLANDERS)
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)


def test_num_parses_thousands_grouped_and_four_digit_values() -> None:
    # _NUM previously capped the integer part at three digits, truncating
    # any value >= 1000. A non-breaking-space-grouped fee and an
    # ungrouped four-digit value must now parse to their full magnitude.
    from custom_components.be_electricity_prices.providers._parse import to_float

    pattern = re.compile(eneco_mod._NUM)
    # Grouping uses a non-breaking space (U+00A0); ordinary ASCII
    # spaces stay column separators, so the two forms that must
    # round-trip to the full value are NBSP-grouped and ungrouped.
    for text, expected in (("1\u00a0200,00", 1200.0), ("1200,00", 1200.0)):
        m = pattern.search(text)
        assert m is not None
        assert to_float(m.group(1)) == pytest.approx(expected)


def test_dynamic_extracts_factor_and_base() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_dyn.pdf"), "power_dynamic", "test://dyn", REGION_FLANDERS
    )
    assert isinstance(snap.energy, DynamicRates)
    # PDF formula: (0.102 x BELPEX-H_eur_per_mwh + 1) x 1.06  c€/kWh
    # ENTSO-E client gives spot in EUR/kWh, so the integration uses:
    #   energy_eur_per_kwh = factor * spot_eur_per_kwh + base
    # Literal pinning: `0.102 * 10.6` is exactly what the parser
    # computes; pinning the literal 1.0812 catches a unit-conversion
    # bug that would otherwise cancel.
    assert snap.energy.factor == pytest.approx(1.0812)
    assert snap.energy.base == pytest.approx(0.0106)
    assert snap.energy.yearly_fixed_fee == pytest.approx(100.0)
    # Realism check: at 100 EUR/MWh spot, all-in energy is ~0.119 EUR/kWh.
    assert snap.energy.factor * 0.10 + snap.energy.base == pytest.approx(0.11872)


def test_dynamic_bills_per_clock_hour() -> None:
    """The card sells an HOURLY index: Power Dynamic is quoted on Belpex-H,
    and ``quarter_hourly`` is what picks the ENTSO-E product the contract is
    fetched on and whether it is priced on 24 slots a day or 96. Nothing in
    this file read it, so flipping it would have moved the contract onto the
    quarter-hourly product with every test still green."""
    snap = parse_snapshot(
        fixture_text("eneco_dyn.pdf"), "power_dynamic", "test://dyn", REGION_FLANDERS
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is False


def test_dynamic_publication_label_present() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_dyn.pdf"), "power_dynamic", "test://dyn", REGION_FLANDERS
    )
    assert snap.publication_label  # non-empty


def test_extracts_valid_until_from_geldig_line() -> None:
    """Eneco's April-2026 cards print "Geldig van 1 april 2026 t.e.m
    30 april 2026"; the snapshot must surface the end date so the
    tomorrow_prices_available binary sensor flips OFF on April 30."""
    from datetime import date

    for fixture, contract in (
        ("eneco_fix.pdf", "power_fix"),
        ("eneco_flex.pdf", "power_flex"),
        ("eneco_dyn.pdf", "power_dynamic"),
    ):
        snap = parse_snapshot(
            fixture_text(fixture), contract, f"test://{fixture}", REGION_FLANDERS
        )
        assert snap.valid_until == date(2026, 4, 30), fixture


def test_fix_extracts_injection_rates() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "test://fix", REGION_FLANDERS
    )
    inj = snap.injection
    assert inj is not None
    # Power Fix prints "Maandprijs 4,76 c/kWh" and a MONTHLY Belpex-injectie
    # formula. Both are surfaced, with month_indexed marking the coefficients
    # as month coefficients: the engine resolves them against the delivery
    # month's mean and refuses them to the hourly-spot path.
    assert inj.current == pytest.approx(0.0476)
    assert inj.month_indexed is True
    assert inj.factor == pytest.approx(0.8)
    assert inj.base == pytest.approx(-0.0265)
    assert inj.formula is not None and "BELPEX" in inj.formula


def test_flex_extracts_injection_rates() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_flex.pdf"), "power_flex", "test://flex", REGION_FLANDERS
    )
    inj = snap.injection
    assert inj is not None
    # Power Flex settles injection on the monthly Belpex-injectie. It surfaces
    # the indicative AND the month coefficients, with month_indexed set: that
    # flag is what routes them to the delivery month's mean and refuses them to
    # the hourly-spot path, which is why they can be surfaced at all.
    assert inj.current == pytest.approx(0.0476)
    assert inj.month_indexed is True
    assert inj.factor == pytest.approx(0.8)
    assert inj.base == pytest.approx(-0.0265)


def test_dynamic_extracts_injection_rates() -> None:
    snap = parse_snapshot(
        fixture_text("eneco_dyn.pdf"), "power_dynamic", "test://dyn", REGION_FLANDERS
    )
    inj = snap.injection
    assert inj is not None
    # Power Dynamic formula: "0,1 X BELPEX-H -1,188". No "Maandprijs" - falls
    # back to "Geschatte jaarprijs" 5,92 c/kWh.
    assert inj.factor == pytest.approx(1.0)
    assert inj.base == pytest.approx(-0.01188)
    assert inj.current == pytest.approx(0.0592)


def test_injection_survives_valorisatie_suffix_drop() -> None:
    # The July 2026 cards renamed the injection heading from
    # "AFNAME EN INJECTIE / VALORISATIE" to just "AFNAME EN INJECTIE".
    # The old anchor keyed off the dropped "/ VALORISATIE" suffix, which
    # zeroed every Eneco injection credit (issue #35). Parsing must still
    # find the block after the rename.
    for fixture, contract, expected in (
        ("eneco_fix.pdf", "power_fix", 0.0476),
        ("eneco_flex.pdf", "power_flex", 0.0476),
        ("eneco_dyn.pdf", "power_dynamic", 0.0592),
    ):
        text = fixture_text(fixture).replace(
            "AFNAME EN INJECTIE / VALORISATIE", "AFNAME EN INJECTIE"
        )
        assert "VALORISATIE" not in text, fixture
        snap = parse_snapshot(text, contract, f"test://{fixture}", REGION_FLANDERS)
        assert snap.injection is not None, fixture
        assert snap.injection.current == pytest.approx(expected), fixture


# ---- fetch_for_month (historical billing) ----------------------------------


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def test_fetch_for_month_returns_snapshot_when_url_matches_month() -> None:
    """The Dec-2025 fixture parses cleanly and validates against the
    requested year-month: fetch_for_month must surface the snapshot."""
    text = fixture_text("eneco_flex_dec25.pdf")
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=AsyncMock(return_value=text),
        ),
    ):
        snap = _run(fetch_for_month(None, "power_flex", "wallonia", date(2025, 12, 1)))  # type: ignore[arg-type]
    assert snap is not None
    assert snap.publication_label == "december 2025"
    assert snap.valid_until == date(2025, 12, 31)


def test_fetch_for_month_rejects_when_validity_does_not_cover_month() -> None:
    """If the supplier silently overwrote the historical URL with the
    current card (the typical archive-miss failure mode), the parsed
    valid_until won't intersect the requested month and we must
    return None instead of trusting it."""
    text = fixture_text("eneco_flex_dec25.pdf")
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=AsyncMock(return_value=text),
        ),
    ):
        # The Dec-2025 fixture covers December, not March.
        snap = _run(fetch_for_month(None, "power_flex", "wallonia", date(2025, 3, 1)))  # type: ignore[arg-type]
    assert snap is None


def test_fetch_for_month_returns_none_on_404() -> None:
    """An archive miss (HEAD answers 404 for every candidate volume) must
    degrade gracefully so the coordinator can fall back to the proxy. A
    transient failure is another matter and is raised (test_archive_errors)."""
    with patch(
        "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
        new=AsyncMock(side_effect=eneco_mod.ExtractorError("HTTP 404 fetching x")),
    ):
        snap = _run(fetch_for_month(None, "power_flex", "wallonia", date(2024, 6, 1)))  # type: ignore[arg-type]
    assert snap is None


def test_fetch_for_month_unknown_contract_returns_none() -> None:
    """A contract id that isn't in _CONTRACT_SLUGS must return None
    rather than raise -- the coordinator's monthly cache treats None
    as 'no archive' and falls back to the current snapshot."""
    snap = _run(fetch_for_month(None, "gas_dynamic", "wallonia", date(2025, 12, 1)))  # type: ignore[arg-type]
    assert snap is None


def test_fetch_for_month_gates_the_energy_fund_by_region() -> None:
    """The archive path carries region too. A Walloon Flex entry bills past
    months through fetch_for_month, and the Flemish levy has to be zeroed
    there for the same reason it is zeroed on the live card: one PDF serves
    both regions and fees.py bills the field with no region check of its own.

    Without this, a mutant that hard-codes REGION_FLANDERS into the archive
    call passes every other test in this file. Every published card prints
    0,00 in that cell, so the rate has to be patched in to say anything.

    Uses the wrapped August 2026 card on purpose: the unwrapped December 2025
    one would also exercise the label-wrap fix, so a failure here would have
    two possible causes instead of one.
    """
    text = fixture_text("eneco_flex_aug26.pdf").replace(
        "(domicilieadres) 0,00", "(domicilieadres) 7,77"
    )
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=AsyncMock(return_value=text),
        ),
    ):
        month = date(2026, 8, 1)
        wallonia = _run(fetch_for_month(None, "power_flex", REGION_WALLONIA, month))  # type: ignore[arg-type]
        flanders = _run(fetch_for_month(None, "power_flex", REGION_FLANDERS, month))  # type: ignore[arg-type]
    assert wallonia is not None
    assert flanders is not None
    assert wallonia.taxes.energy_fund_eur_per_month == 0.0
    assert flanders.taxes.energy_fund_eur_per_month == pytest.approx(7.77)


def test_flex_extracts_cohort_coefficients() -> None:
    """The variable card's BELPEX-RLP-M factor / base are surfaced (VAT-baked)
    so a signing cohort can be re-priced against the monthly mean. Applying them
    to the card's stated last-known index (96,8502 EUR/MWh) reproduces the
    printed monthly indicative."""
    snap = parse_snapshot(
        fixture_text("eneco_flex.pdf"), "power_flex", "test://flex", REGION_FLANDERS
    )
    assert isinstance(snap.energy, VariableRates)
    # (0,102 X BELPEX-RLP-M + 3,237) incl 6% VAT:
    # factor 0,102 * 1.06 * 10, base 3,237 * 1.06 / 100.
    factor = snap.energy.formula_factor
    base = snap.energy.formula_base
    assert factor is not None and base is not None
    assert factor == pytest.approx(1.0812, rel=1e-4)
    assert base == pytest.approx(0.034312, rel=1e-4)
    ref = 96.8502 / 1000.0
    assert factor * ref + base == pytest.approx(snap.energy.current, rel=2e-3)


def test_fix_and_flex_credit_the_delivery_month_not_the_printed_indicative() -> None:
    """The card says the credit is "maandelijks geindexeerd op basis van de
    indexatieparameter Belpex-injectie" and that the printed figures are "een
    prijsinschatting ... berekend op basis van de LAATST GEKENDE waarde van
    Belpex-injectie (07/2026)". So the printed rate is last month's index and
    the volume settles on the delivery month's, retroactively.

    Belpex-injectie is the plain arithmetic monthly mean of the Belgian
    day-ahead: measured against the real 2026 series it reproduces the card's
    own published values to four decimals (March 92,6102 against 92,6114 and
    July 109,2488 against 109,2498), so the coefficients resolve exactly."""
    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
        _historical_injection_rate,
        _injection_is_spot_formula,
    )

    snap = parse_snapshot(
        fixture_text("eneco_flex_aug26.pdf"), "power_flex", "flanders", REGION_FLANDERS
    )
    inj = snap.injection
    assert inj is not None
    assert inj.month_indexed is True
    assert inj.factor == pytest.approx(0.84)
    assert inj.base == pytest.approx(-0.028)

    # Month coefficients are refused to the per-hour path outright, whatever
    # else the card prints. That guard is what makes surfacing them safe.
    assert _injection_is_spot_formula(inj, snap.energy) is False

    august = 0.1293439  # the delivery month's own Belpex-injectie, EUR/kWh
    assert _historical_injection_rate(inj, august) == pytest.approx(0.080649, abs=1e-6)
    # The printed indicative is July's index, and 20,9% below what August pays.
    assert inj.current == pytest.approx(0.0638)
    # The live sensor bakes the same number the year-to-date bills.
    baked = _bake_monthly_injection(snap, august)
    assert baked.injection is not None
    assert baked.injection.current == pytest.approx(0.080649, abs=1e-6)

    # Power Dynamic keeps its HOURLY index and is untouched.
    dyn = parse_snapshot(
        fixture_text("eneco_dyn.pdf"), "power_dynamic", "flanders", REGION_FLANDERS
    )
    assert dyn.injection is not None
    assert dyn.injection.month_indexed is False
    assert _injection_is_spot_formula(dyn.injection, dyn.energy) is True


def test_flex_reads_the_bullet_prefixed_archive_card() -> None:
    """Every issue up to June 2025 prefixed the row label with a ">"
    bullet, which the Maandprijs anchor refused. That cost fetch_for_month
    the 27 Flex issues from April 2023 to June 2025, so a cohort signed on
    15 June 2025 was priced off a different card from one signed a month
    later."""
    text = fixture_text("eneco_flex_jun25.pdf")
    assert "> Maandprijs" in text
    snap = parse_snapshot(text, "power_flex", "test://jun25", REGION_FLANDERS)
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1067)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)
    assert snap.energy.formula_factor == pytest.approx(1.0812, rel=1e-4)
    assert snap.valid_until == date(2025, 6, 30)
    # The same bullet nulled the injection leg on the cards whose energy
    # block did parse: 26 Fix and 23 Dynamic issues.
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0290)


def test_unreadable_injection_row_is_fatal() -> None:
    """A printed injection figure we cannot read must fail the card rather
    than store it with an empty leg. With the bullet unread the archive
    check still accepted 49 issues carrying no credit at all, so swap the
    bullet for one the anchor does not know: the next such change has to
    fail loudly."""
    text = fixture_text("eneco_fix.pdf")
    for label in ("Maandprijs", "Geschatte jaarprijs"):
        text = text.replace(label, f"» {label}")
    with pytest.raises(eneco_mod.ExtractorError, match="injection row"):
        parse_snapshot(text, "power_fix", "test://fix", REGION_FLANDERS)


def test_energy_anchor_does_not_reach_the_injection_page() -> None:
    """The bullet left the consumption anchor loose enough to match the
    injection row, which prints the same shape. The June 2021 Flex card is
    the live instance: it prices a Kwartaalprijs, so the only four figure
    "> Maandprijs" row in the whole document is the injection one, and
    reading it would bill an injection credit as the consumption price.
    That card cannot carry the test because it fails on the fixed fee
    first, so give the June 2025 card the same shape."""
    text = fixture_text("eneco_flex_jun25.pdf")
    text = text.replace(
        "10,67 10,67 10,67 10,67 > Maandprijs",
        "Zie afname Zie afname Zie afname Zie afname > Kwartaalprijs",
    )
    text = text.replace(
        "2,90 2,90 2,90 > Maandprijs", "4,91 4,91 4,91 4,91 > Maandprijs"
    )
    # Keep the test from going vacuous if the fixture is ever regenerated:
    # the one row the anchor can match has to sit on the injection side.
    rows = [m.start() for m in re.finditer(r"(?:\d,\d+ ){4}> Maandprijs", text)]
    assert len(rows) == 1
    assert rows[0] > text.index("AFNAME EN INJECTIE")
    with pytest.raises(eneco_mod.ExtractorError, match="variable energy block"):
        parse_snapshot(text, "power_flex", "test://jun21shape", REGION_FLANDERS)


@pytest.mark.parametrize(
    ("fixture", "old", "new"),
    [
        ("eneco_flex.pdf", "VERBRUIK(*)\n(€cent/kWh)", "VERBRUIK(*)\n(€/MWh)"),
        ("eneco_flex.pdf", "VERBRUIK(*)\n(€cent/kWh)", "VERBRUIK(*)\n"),
        # Until June 2025 the fixed fee's "(€/jaar)" sits between this
        # heading and the formulas, nearer them, and is no stand-in for it.
        ("eneco_flex_jun25.pdf", "VERBRUIK (€cent/kWh)", "VERBRUIK (€/MWh)"),
        # The footnote's Belpex-RLP-M restated alone, the factor left as it
        # was: the heading still holds, the index no longer does.
        (
            "eneco_flex.pdf",
            "Belpex-RLP-M (03/2026: €96,8502/MWh)",
            "Belpex-RLP-M (03/2026: 9,68502 c€/kWh)",
        ),
        (
            "eneco_flex.pdf",
            "Belpex-RLP-M (03/2026: €96,8502/MWh)",
            "Belpex-RLP-M (03/2026: 0,0968502 €/kWh)",
        ),
    ],
    ids=["restated", "no unit", "June 2025 layout", "index c€/kWh", "index €/kWh"],
)
def test_a_flex_formula_under_another_unit_is_dropped(
    fixture: str, old: str, new: str
) -> None:
    """Every issue since November 2023 heads the consumption column
    "(€cent/kWh)" and footnotes Belpex-RLP-M in €/MWh, the scale the formula
    is read on. Under any other unit, or none, the formula is dropped like
    one that does not match: the printed Maandprijs bills and the month is no
    longer indexed."""
    text = fixture_text(fixture)
    assert text.count(old) == 1
    energy = parse_snapshot(text, "power_flex", "test://", REGION_FLANDERS).energy
    assert isinstance(energy, VariableRates)
    assert energy.formula_factor == pytest.approx(1.0812)
    assert energy.month_indexed
    restated = parse_snapshot(
        text.replace(old, new), "power_flex", "test://", REGION_FLANDERS
    ).energy
    assert isinstance(restated, VariableRates)
    assert restated.formula is None
    assert restated.formula_factor is None and restated.formula_base is None
    assert not restated.month_indexed and not restated.rlp_indexed
    assert restated.current == energy.current


def test_a_flex_formula_whose_index_is_not_footnoted_is_dropped() -> None:
    """Both of the footnote's Belpex-RLP-M figures gone, the card no longer
    says what scale the index is on."""
    text = fixture_text("eneco_flex.pdf")
    for old in ("(03/2026: €96,8502/MWh)", "(€115,6468/MWh)"):
        assert text.count(f"Belpex-RLP-M {old}") == 1
        text = text.replace(f"Belpex-RLP-M {old}", "Belpex-RLP-M")
    energy = parse_snapshot(text, "power_flex", "test://", REGION_FLANDERS).energy
    assert isinstance(energy, VariableRates)
    assert energy.formula_factor is None and not energy.month_indexed


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (
            "VERBRUIK \n(€cent/kWh)",
            "VERBRUIK \n(€/MWh)",
            "dynamic formula stated in €/MWh",
        ),
        ("VERBRUIK \n(€cent/kWh)", "VERBRUIK \n", "dynamic formula stated in no unit"),
        (
            "Belpex-H (€115,6468/MWh)",
            "Belpex-H (11,56468 c€/kWh)",
            "dynamic index stated in 11,56468 c€/kWh",
        ),
        # The feed-in's own Belpex-H further on is out of reach and no
        # stand-in for the consumption one.
        ("Belpex-H (€115,6468/MWh)", "Belpex-H", "dynamic index stated in no unit"),
    ],
    ids=["restated", "no unit", "index restated", "no index unit"],
)
def test_a_dynamic_formula_under_another_unit_is_refused(
    old: str, new: str, error: str
) -> None:
    """The dynamic reader refuses a card whose formula it cannot read, so it
    refuses one whose formula or index is stated in another unit, or in
    none."""
    text = fixture_text("eneco_dyn.pdf")
    assert text.count(old) == 1
    energy = parse_snapshot(text, "power_dynamic", "test://", REGION_FLANDERS).energy
    assert isinstance(energy, DynamicRates)
    assert energy.factor == pytest.approx(1.0812)
    assert energy.base == pytest.approx(0.0106)
    with pytest.raises(eneco_mod.ExtractorError, match=re.escape(error)):
        parse_snapshot(
            text.replace(old, new), "power_dynamic", "test://", REGION_FLANDERS
        )


@pytest.mark.parametrize(
    ("fixture", "contract", "old", "new", "factor", "base"),
    [
        (
            "eneco_flex.pdf",
            "power_flex",
            "INJECTIE \n(€cent/kWh)",
            "INJECTIE \n(€/MWh)",
            0.8,
            -0.0265,
        ),
        (
            "eneco_fix.pdf",
            "power_fix",
            "INJECTIE\n(€cent/kWh)",
            "INJECTIE\n(€/MWh)",
            0.8,
            -0.0265,
        ),
        (
            "eneco_dyn.pdf",
            "power_dynamic",
            "INJECTIE \n(€cent/kWh)",
            "INJECTIE \n(€/MWh)",
            1.0,
            -0.01188,
        ),
        (
            "eneco_dyn.pdf",
            "power_dynamic",
            "Belpex-H (€71,0575/MWh)",
            "Belpex-H (7,10575 c€/kWh)",
            1.0,
            -0.01188,
        ),
    ],
    ids=["flex", "fix", "dynamic", "dynamic index"],
)
def test_a_feed_in_formula_under_another_unit_is_dropped(
    fixture: str, contract: str, old: str, new: str, factor: float, base: float
) -> None:
    """The feed-in column is headed "(€cent/kWh)" on every card and its index
    footnoted in €/MWh. Under another unit its formula is dropped like one
    that does not match, and the printed credit stands."""
    text = fixture_text(fixture)
    assert text.count(old) == 1
    injection = parse_snapshot(text, contract, "test://", REGION_FLANDERS).injection
    assert injection is not None
    assert injection.factor == pytest.approx(factor)
    assert injection.base == pytest.approx(base)
    restated = parse_snapshot(
        text.replace(old, new), contract, "test://", REGION_FLANDERS
    ).injection
    assert restated is not None
    assert restated.formula is None
    assert restated.factor is None and restated.base is None
    assert not restated.month_indexed
    assert restated.current == injection.current


@pytest.mark.parametrize(
    ("fixture", "contract", "formula", "restated", "footnotes"),
    [
        (
            "eneco_flex.pdf",
            "power_flex",
            "0,08 X BELPEX -2,65",
            "0,8 X BELPEX -2,65",
            {
                "(03/2026: €92,6114/MWh)": "(03/2026: 9,26114 c€/kWh)",
                "(€104,4958/MWh)": "(10,44958 c€/kWh)",
            },
        ),
        (
            "eneco_fix.pdf",
            "power_fix",
            "0,08 X BELPEX -2,65",
            "0,8 X BELPEX -2,65",
            {
                "(03/2026: €92,6114/MWh)": "(03/2026: 9,26114 c€/kWh)",
                "(€104,4958/MWh)": "(10,44958 c€/kWh)",
            },
        ),
        (
            "eneco_flex_one.pdf",
            "power_flex_one",
            "0,084 X BELPEX -3",
            "0,84 X BELPEX -3",
            {
                "(08/2026: €129,3186/MWh)": "(08/2026: 12,93186 c€/kWh)",
                "(€109,4583/MWh)": "(10,94583 c€/kWh)",
            },
        ),
        (
            "eneco_fix_one.pdf",
            "power_fix_one",
            "0,077 X BELPEX -3",
            "0,77 X BELPEX -3",
            {
                "(09/2026: €156,4069/MWh)": "(09/2026: 15,64069 c€/kWh)",
                "(€122,1988/MWh)": "(12,21988 c€/kWh)",
            },
        ),
    ],
    ids=["flex", "fix", "flex one", "fix one"],
)
def test_a_feed_in_index_restated_in_cents_is_not_read_at_ten_times_the_credit(
    fixture: str,
    contract: str,
    formula: str,
    restated: str,
    footnotes: dict[str, str],
) -> None:
    """Belpex-injectie restated in c€/kWh, as OCTA+ restated its feed-in on
    5 November 2026, moves the factor a decimal place and leaves the
    heading's "(€cent/kWh)" true: "0,8 X BELPEX" still reads as a factor
    below one, and on the old scale it credited ten times what the card
    prints. The footnote now says the index is no longer in €/MWh, so the
    formula is dropped and the printed credit stands."""
    text = fixture_text(fixture)
    own = parse_snapshot(text, contract, "test://", REGION_FLANDERS).injection
    assert own is not None and own.month_indexed
    assert text.count(formula) == 3
    text = text.replace(formula, restated)
    for old, new in footnotes.items():
        assert text.count(f"Belpex-injectie {old}") == 1
        text = text.replace(f"Belpex-injectie {old}", f"Belpex-injectie {new}")
    injection = parse_snapshot(text, contract, "test://", REGION_FLANDERS).injection
    assert injection is not None
    assert injection.formula is None
    assert injection.factor is None and injection.base is None
    assert not injection.month_indexed
    assert injection.current == own.current


def test_published_index_is_the_index_the_printed_price_was_computed_at() -> None:
    """Every Flex card footnotes the Belpex-RLP-M its Maandprijs was computed
    on: "laatst gekende waarde van Belpex-RLP-M (08/2026: €133,4366/MWh)". The
    printed rate is the card's own formula at that value on all five cards, to
    the fourth decimal, which is what makes the footnote the settlement figure
    for the month it names rather than a decoration."""
    from custom_components.be_electricity_prices.providers.eneco import (
        published_index,
    )

    expected = {
        "eneco_flex_jun25.pdf": (date(2025, 5, 1), 63.7399),
        "eneco_flex_dec25.pdf": (date(2025, 11, 1), 89.3987),
        "eneco_flex.pdf": (date(2026, 3, 1), 96.8502),
        "eneco_flex_aug26.pdf": (date(2026, 7, 1), 112.5292),
        "eneco_flex_one.pdf": (date(2026, 8, 1), 133.4366),
    }
    for name, (month, eur_per_mwh) in expected.items():
        text = fixture_text(name)
        published = published_index(text)
        assert published is not None, name
        assert published[0] == month, name
        assert published[1] == pytest.approx(eur_per_mwh / 1000.0), name
        contract = "power_flex_one" if "one" in name else "power_flex"
        energy = parse_snapshot(text, contract, "test://", REGION_WALLONIA).energy
        assert isinstance(energy, VariableRates)
        assert energy.formula_factor is not None and energy.formula_base is not None
        assert energy.formula_factor * published[1] + energy.formula_base == (
            pytest.approx(energy.current, abs=5e-5)
        ), name
    # The Fix card prices energy at a fixed rate and footnotes only its
    # injection index, so there is no energy index to settle on.
    assert published_index(fixture_text("eneco_fix.pdf")) is None


def _archive_of(cards: dict[str, str]) -> tuple[Any, Any]:
    """HEAD and GET stand-ins serving ``cards`` keyed by the URL's issue."""

    async def head(_session: Any, url: str) -> None:
        if not any(issue in url for issue in cards):
            raise eneco_mod.ExtractorError(f"HTTP 404 fetching {url}")

    async def pdf(_session: Any, url: str) -> str:
        for issue, text in cards.items():
            if issue in url:
                return text
        raise AssertionError(url)

    return head, pdf


def test_fetch_for_month_settles_a_closed_month_on_the_next_cards_index() -> None:
    """August 2026 printed 15,41 c/kWh, the formula at JULY's 112,5292. The
    September card footnotes August's realised Belpex-RLP-M, 133,4366, so the
    archived August month is billed at the formula on that: 17,6686 c/kWh,
    which is 2,26 c/kWh more than the card said and what Eneco invoices."""
    head, pdf = _archive_of(
        {
            "012608": fixture_text("eneco_flex_aug26.pdf"),
            "012609": fixture_text("eneco_flex_one.pdf"),
        }
    )
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf,
        ),
    ):
        august = _run(fetch_for_month(None, "power_flex", "wallonia", date(2026, 8, 1)))  # type: ignore[arg-type]
    assert august is not None
    energy = august.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised == pytest.approx(0.1334366)
    # (0,102 x 133,4366 + 3,058) x 1,06 in c/kWh
    assert energy.current == pytest.approx(0.176686, abs=1e-6)
    assert energy.current > 0.1541
    # The coefficients are the August card's own, untouched.
    assert energy.formula_factor == pytest.approx(0.102 * 1.06 * 10)
    assert energy.formula_base == pytest.approx(3.058 * 1.06 / 100)
    assert august.provisional is False
    assert august.publication_label == "augustus 2026"
    # The feed-in credit settles from the same card on its own index, the
    # Belpex-injectie of August, 129,3186, with August's own coefficients:
    # 0,084 x 129,3186 - 2,8 = 8,06 c/kWh against the 6,38 printed on July's.
    inj = august.injection
    assert inj is not None
    assert inj.index_realised == pytest.approx(0.1293186)
    assert inj.current == pytest.approx(0.84 * 0.1293186 - 0.028)


def test_fetch_for_month_keeps_the_estimate_and_flags_it_while_the_next_card_is_out() -> (
    None
):
    """September 2026 with no October card yet: the printed figure stands, no
    realised index is recorded, and the row is provisional so the monthly cache
    asks again after its TTL instead of filing the estimate as a closed fact."""
    head, pdf = _archive_of({"012609": fixture_text("eneco_flex_aug26.pdf")})
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf,
        ),
    ):
        # The August fixture parses as the September issue here only because
        # the validity check is bypassed by the month name; what matters is
        # that no 012610 issue answers.
        running = _run(
            fetch_for_month(None, "power_flex", "wallonia", date(2026, 8, 1))  # type: ignore[arg-type]
        )
    assert running is None or running.provisional is True
    head, pdf = _archive_of({"012608": fixture_text("eneco_flex_aug26.pdf")})
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf,
        ),
    ):
        august = _run(fetch_for_month(None, "power_flex", "wallonia", date(2026, 8, 1)))  # type: ignore[arg-type]
    assert august is not None
    assert august.provisional is True
    energy = august.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised is None
    assert energy.current == pytest.approx(0.1541)


def _archived_text(name: str) -> str:
    """A card's text as the card archive stores it, read by pypdf 7.3."""
    return (FIXTURES / f"{name}.pypdf73.txt").read_text(encoding="utf-8")


def _october_2026_on(november: str) -> Any:
    """Flex's October 2026 as fetch_for_month reads it, ``november`` standing
    for the next card."""
    head, pdf = _archive_of(
        {"012610": _archived_text("eneco_flex_2026-10"), "012611": november}
    )
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf,
        ),
    ):
        return _run(fetch_for_month(None, "power_flex", "wallonia", date(2026, 10, 1)))  # type: ignore[arg-type]


def test_a_next_card_printed_before_the_month_closed_leaves_it_provisional() -> None:
    """Eneco uploaded November 2026's Flex card twice under one name: on
    1 November on September's figures, "Belpex-RLP-M (09/2026: €162,8800/MWh)",
    and by the next day on October's, "(10/2026: €181,2137/MWh)". Settled on
    the first, October came back as printed and final, and the card archive
    filed its 20,78 c/kWh and 9,04 c/kWh credit for good where the month
    settles at 22,76 and 10,41. Read on the first upload the month stays
    provisional, so it is asked again until the second one answers."""
    first = _october_2026_on(_archived_text("eneco_flex_2026-11_a9025273"))
    assert first is not None
    assert first.provisional is True
    energy, feed_in = first.energy, first.injection
    assert isinstance(energy, VariableRates) and feed_in is not None
    assert energy.index_realised is None and feed_in.index_realised is None
    assert (energy.current, feed_in.current) == pytest.approx((0.2078, 0.0904))

    again = _archived_text("eneco_flex_2026-11_29b00bd3")
    settled = _october_2026_on(again)
    assert settled is not None
    assert settled.provisional is False
    energy, feed_in = settled.energy, settled.injection
    assert isinstance(energy, VariableRates) and feed_in is not None
    # (0,102 x 181,2137 + 2,986) x 1,06 and 0,077 x 174,1942 - 3, in c/kWh.
    assert energy.index_realised == pytest.approx(0.1812137)
    assert energy.current == pytest.approx(0.227580, abs=1e-6)
    assert feed_in.index_realised == pytest.approx(0.1741942)
    assert feed_in.current == pytest.approx(0.104130, abs=1e-6)

    # One leg footnoting the month settles even while the other still waits.
    lagging = _october_2026_on(
        again.replace("Belpex-injectie (10/2026", "Belpex-injectie (09/2026")
    )
    assert lagging is not None
    assert lagging.provisional is True
    assert isinstance(lagging.energy, VariableRates)
    assert lagging.energy.index_realised == pytest.approx(0.1812137)
    assert lagging.injection is not None
    assert lagging.injection.index_realised is None

    # Footnoting a later month, the card was printed once that month had
    # closed too and will never name October: the estimate stands, final.
    later = _october_2026_on(again.replace("(10/2026", "(11/2026"))
    assert later is not None
    assert later.provisional is False
    assert isinstance(later.energy, VariableRates)
    assert later.energy.index_realised is None
    assert later.energy.current == pytest.approx(0.2078)


def test_a_feed_in_footnoted_on_plain_belpex_settles_its_month() -> None:
    """Up to the April 2024 card the feed-in page footnoted its index as plain
    "Belpex (12/2023: €69,4009/MWh)", Eneco's Belpex - Injectie (69,40 on the
    indexation document, where its Belpex column holds 82,33). Read as
    "Belpex-injectie" only, no month's credit up to March 2024 settled:
    December 2023 credited the 4,77 c/kWh printed on November's index where
    it settles at 3,14. The plain name is read on the feed-in page alone, so
    a footnote of the consumption page is never taken for it."""
    from custom_components.be_electricity_prices.providers.eneco import (
        published_injection_index,
    )

    january = _archived_text("eneco_flex_2024-01")
    head, pdf = _archive_of(
        {"012312": _archived_text("eneco_flex_2023-12"), "012401": january}
    )
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf,
        ),
    ):
        december = _run(
            fetch_for_month(None, "power_flex", "flanders", date(2023, 12, 1))  # type: ignore[arg-type]
        )
    assert december is not None
    assert december.provisional is False
    energy, feed_in = december.energy, december.injection
    assert isinstance(energy, VariableRates) and feed_in is not None
    assert energy.index_realised == pytest.approx(0.0712324)
    assert feed_in.index_realised == pytest.approx(0.0694009)
    # 0,074 x 69,4009 - 2, in c/kWh.
    assert feed_in.current == pytest.approx(0.74 * 0.0694009 - 0.02)

    page = january.index("AFNAME EN INJECTIE")
    misplaced = january[:page].replace(
        "Belpex-RLP-M (12/2023", "Belpex (12/2023"
    ) + january[page:].replace("Belpex (12/2023: ", "Belpex (")
    assert published_injection_index(misplaced) is None


def _fix_may_card() -> str:
    """The April Fix card relabelled as May's, footnoting April's index."""
    return (
        fixture_text("eneco_fix.pdf")
        .replace("april 2026", "mei 2026")
        .replace("03/2026: €92,6114", "04/2026: €78,9354")
    )


def test_fetch_for_month_settles_a_fixed_cards_feed_in_on_the_next_card() -> None:
    """Power Fix prices energy at a fixed rate, but its feed-in credit is
    indexed on the delivery month's Belpex-injectie and printed at the
    previous month's: the April card credits 0,08 x 92,6114 - 2,65 = 4,76
    c/kWh on March's index. The May card footnotes April's, 78,9354, and that
    is what April is credited at: 3,66 c/kWh. The energy leg is untouched."""
    head, pdf = _archive_of(
        {"012604": fixture_text("eneco_fix.pdf"), "012605": _fix_may_card()}
    )
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf,
        ),
    ):
        april = _run(fetch_for_month(None, "power_fix", "flanders", date(2026, 4, 1)))  # type: ignore[arg-type]
    assert april is not None
    assert isinstance(april.energy, FixedRates)
    inj = april.injection
    assert inj is not None
    assert inj.index_realised == pytest.approx(0.0789354)
    assert inj.factor == pytest.approx(0.8)
    assert inj.base == pytest.approx(-0.0265)
    assert inj.current == pytest.approx(0.8 * 0.0789354 - 0.0265)
    assert april.provisional is False


def test_a_fixed_month_waits_for_the_next_card_and_dynamic_never_does() -> None:
    """With no May card yet, April's credit is the printed estimate and the
    month is provisional, so it is asked again. Power Dynamic credits the
    hourly Belpex-H, which no card settles: no second card is asked for and
    the month is final."""
    head, pdf = _archive_of({"012604": fixture_text("eneco_fix.pdf")})
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf,
        ),
    ):
        april = _run(fetch_for_month(None, "power_fix", "flanders", date(2026, 4, 1)))  # type: ignore[arg-type]
    assert april is not None
    assert april.provisional is True
    assert april.injection is not None
    assert april.injection.index_realised is None
    assert april.injection.current == pytest.approx(0.0476)

    head, pdf = _archive_of({"012604": fixture_text("eneco_dyn.pdf")})
    pdf_mock = AsyncMock(side_effect=pdf)
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf_mock,
        ),
    ):
        dynamic = _run(
            fetch_for_month(None, "power_dynamic", "flanders", date(2026, 4, 1))  # type: ignore[arg-type]
        )
    assert dynamic is not None
    assert dynamic.provisional is False
    assert dynamic.injection is not None
    assert dynamic.injection.index_realised is None
    assert pdf_mock.await_count == 1


def test_a_withdrawn_products_last_month_settles_on_its_successors_card() -> None:
    """Zon & Wind Vast's last card is October 2026's, so no card of its own
    names October's Belpex-injectie and the month waited for good, crediting
    the 9,04 c/kWh printed on September's index. Fix One, sold in its place,
    footnotes it on its November card, 174,1942, as every card of the month
    does and as Eneco's indexation document lists it (174,19), so October is
    credited the Vast card's own formula at that figure. The cards are keyed
    by product: no Vast card of November answers."""

    def month_of(cards: dict[str, str], month: date) -> Any:
        head, pdf = _archive_of(cards)
        with (
            patch(
                "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
                new=head,
            ),
            patch(
                "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
                new=pdf,
            ),
        ):
            return _run(fetch_for_month(None, "power_fix", "wallonia", month))  # type: ignore[arg-type]

    october = month_of(
        {
            "012610_NL_ENECO_POWER_FIX.pdf": _archived_text("eneco_fix_2026-10"),
            "012611_NL_ENECO_POWER_FIX_ONE.pdf": _archived_text(
                "eneco_fix_one_2026-11"
            ),
        },
        date(2026, 10, 1),
    )
    assert october is not None
    assert october.provisional is False
    assert october.injection is not None
    assert october.injection.index_realised == pytest.approx(0.1741942)
    # 0,077 x 174,1942 - 3 in c/kWh, the Vast card's factor, not Fix One's 0,076.
    assert october.injection.current == pytest.approx(0.77 * 0.1741942 - 0.03)

    # Every earlier month still settles on the product's own next card.
    april = month_of(
        {
            "012604_NL_ENECO_POWER_FIX.pdf": fixture_text("eneco_fix.pdf"),
            "012605_NL_ENECO_POWER_FIX.pdf": _fix_may_card(),
        },
        date(2026, 4, 1),
    )
    assert april is not None
    assert april.provisional is False
    assert april.injection is not None
    assert april.injection.index_realised == pytest.approx(0.0789354)


def test_flex_is_month_indexed_on_the_rlp_weighted_mean() -> None:
    """Eneco's own definition: Belpex-RLP-M is the RLP-weighted mean of the
    DELIVERY month's Belpex quotations, known only at month end, and the card
    prints the formula at the previous month's value. So the card is
    month-indexed, on the RLP-weighted mean, and an entry holding a key is
    re-priced through the same leg Cociter uses, with the weighting carried."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _energy_is_rlp_indexed,
    )

    for name, contract in (
        ("eneco_flex_aug26.pdf", "power_flex"),
        ("eneco_flex_one.pdf", "power_flex_one"),
    ):
        snap = parse_snapshot(fixture_text(name), contract, "test://", REGION_WALLONIA)
        energy = snap.energy
        assert isinstance(energy, VariableRates)
        assert energy.month_indexed is True
        assert energy.rlp_indexed is True
        assert _energy_is_rlp_indexed(energy)
        leg = _month_indexed_leg(
            snap,
            SimpleNamespace(data={"contract": contract, "api_key": "k"}),  # type: ignore[arg-type]
        )
        assert isinstance(leg, SpotMonthlyRates)
        assert leg.rlp_indexed is True
        assert leg.index_realised is None
        assert leg.factor == pytest.approx(0.102 * 1.06 * 10)
        assert _energy_is_rlp_indexed(leg)
        # No key: the printed figure stands, as on every month-indexed card.
        assert (
            _month_indexed_leg(
                snap,
                SimpleNamespace(data={"contract": contract}),  # type: ignore[arg-type]
            )
            is None
        )
    # The Fix card is a fixed rate and the Dynamic one a per-slot formula.
    fix = parse_snapshot(
        fixture_text("eneco_fix.pdf"), "power_fix", "t", REGION_WALLONIA
    )
    assert not _energy_is_rlp_indexed(fix.energy)


def test_a_flex_formula_with_an_integer_base_stays_month_indexed() -> None:
    """The card already prints integer coefficients elsewhere ("0,077 X
    BELPEX -3" on the feed-in side). A Flex base printed the same way must
    still be read, or the card parses cleanly with its month indexing gone."""
    text = fixture_text("eneco_flex_aug26.pdf").replace(
        "BELPEX-RLP-M + 3,058)", "BELPEX-RLP-M + 3)"
    )
    energy = parse_snapshot(text, "power_flex", "t", REGION_WALLONIA).energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True
    assert energy.rlp_indexed is True
    assert energy.formula_factor == pytest.approx(0.102 * 1.06 * 10)
    assert energy.formula_base == pytest.approx(3 * 1.06 / 100)


def test_zon_and_wind_vast_is_withdrawn_on_30_october() -> None:
    """The listing has linked no POWER_FIX card since 30 October 2026, Fix
    One being the fixed product Eneco sells since."""
    withdrawn = {
        c.id: c.withdrawn for c in eneco_mod.EXTRACTOR.contracts if c.withdrawn
    }
    assert withdrawn == {"power_fix": date(2026, 10, 30)}


@pytest.mark.parametrize(
    ("moment", "issue"),
    [
        # Its own month: the last card itself.
        ("2026-10-31 12:00:00+01:00", "012610"),
        # The month after: an issue the CDN answers with a 404.
        ("2026-11-02 12:00:00+01:00", "012611"),
    ],
)
def test_a_withdrawn_product_is_asked_for_this_month_by_name(
    freezer: Any, moment: str, issue: str
) -> None:
    """Off the listing, the fetch asks for this month's first issue by name.
    Past its last month the CDN answers 404, which reads as a missing card,
    so the coordinator keeps the last one rather than reporting a broken
    layout."""
    from custom_components.be_electricity_prices.providers._pdf import (
        is_missing_card_error,
    )

    freezer.move_to(moment)
    fetched = AsyncMock(side_effect=eneco_mod.ExtractorError("HTTP 404 fetching x"))
    with (
        patch.object(eneco_mod, "_fetch_listing", new=AsyncMock(return_value="")),
        patch.object(eneco_mod, "fetch_pdf_text", new=fetched),
        pytest.raises(eneco_mod.ExtractorError) as err,
    ):
        _run(eneco_mod.fetch(None, "power_fix", REGION_WALLONIA))  # type: ignore[arg-type]
    assert fetched.call_args.args[1] == (
        f"https://cdn.eneco.be/downloads/nl/general/tk/BC_032_{issue}_NL_ENECO_POWER_FIX.pdf"
    )
    assert is_missing_card_error(str(err.value))


def test_a_product_still_sold_off_the_listing_still_fails_loud() -> None:
    with (
        patch.object(eneco_mod, "_fetch_listing", new=AsyncMock(return_value="")),
        pytest.raises(eneco_mod.ExtractorError, match="did not advertise a PDF"),
    ):
        _run(eneco_mod.fetch(None, "power_fix_one", REGION_WALLONIA))  # type: ignore[arg-type]


def _quietly(read: Callable[[str], object]) -> Callable[[str], None]:
    """``read``, whatever it makes of the text: these cards print nothing."""

    def call(text: str) -> None:
        with contextlib.suppress(eneco_mod.ExtractorError):
            read(text)

    return call


def _discover_on(listing: str) -> None:
    with patch.object(eneco_mod, "_fetch_listing", new=AsyncMock(return_value=listing)):
        _run(eneco_mod.discover(None))  # type: ignore[arg-type]


# Card text and listings a host could serve instead, about 100,000 characters
# each or more where one piece costs little, on which a pattern was tried again
# from every place it could start or split: blank lines after the fixed header,
# the variable fee's unit and the dynamic fee's label, the variable unit over
# and over, digits before the variable row, digits, blanks, grouped numbers and
# blank lines in the injection block, schemes with no card file after them,
# product names glued together with no ".pdf", and blank lines and repeated
# labels in the tax block.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("read", "crafted"),
    [
        pytest.param(
            _quietly(eneco_mod._extract_fixed), "DAG NACHT" + "\n" * 100_000, id="fixed"
        ),
        pytest.param(
            _quietly(eneco_mod._extract_variable),
            "(€/jaar)" + "\n" * 100_000,
            id="variable fee",
        ),
        pytest.param(
            _quietly(eneco_mod._extract_variable), "(€/jaar)" * 20_000, id="fee units"
        ),
        pytest.param(
            _quietly(eneco_mod._extract_variable),
            "(€/jaar)\n1\nx Geschatte jaarprijs " + "0" * 100_000,
            id="variable row",
        ),
        pytest.param(
            _quietly(eneco_mod._extract_dynamic),
            "Enkelvoudige meter" + "\n" * 100_000,
            id="dynamic fee",
        ),
        pytest.param(
            _quietly(lambda text: eneco_mod._extract_injection(text, "power_fix")),
            "AFNAME EN INJECTIE " + "0" * 100_000,
            id="injection digits",
        ),
        pytest.param(
            _quietly(lambda text: eneco_mod._extract_injection(text, "power_fix")),
            "AFNAME EN INJECTIE 1 " + " " * 100_000,
            id="injection blanks",
        ),
        pytest.param(
            _quietly(lambda text: eneco_mod._extract_injection(text, "power_fix")),
            "AFNAME EN INJECTIE " + "000\xa0" * 25_000,
            id="injection groups",
        ),
        pytest.param(
            _quietly(lambda text: eneco_mod._extract_injection(text, "power_fix")),
            "AFNAME EN INJECTIE\n" + "\n" * 100_000,
            id="injection lines",
        ),
        pytest.param(
            lambda text: eneco_mod._resolve_url(text, "power_fix", "wallonia"),
            "http://" * 15_000,
            id="schemes",
        ),
        pytest.param(_discover_on, "BC___NL_ENECO_POWER_" * 10_000, id="names"),
        pytest.param(
            _quietly(lambda text: eneco_mod._extract_taxes(text, REGION_FLANDERS)),
            "Verbruik tussen" + "\n" * 100_000,
            id="excise",
        ),
        pytest.param(
            _quietly(lambda text: eneco_mod._extract_taxes(text, REGION_FLANDERS)),
            "Alle verbruik 1 Bijdrage groene stroom en WKK x(€cent/kWh)"
            + "\n" * 100_000,
            id="levy lines",
        ),
        pytest.param(
            _quietly(lambda text: eneco_mod._extract_taxes(text, REGION_FLANDERS)),
            "Alle verbruik 1\n" + "Bijdrage groene stroom en WKK x" * 10_000,
            id="levy labels",
        ),
        pytest.param(
            eneco_units._ENERGY_UNIT_RE.search,
            "VERBRUIK (" + "/" * 100_000,
            id="consumption heading slashes",
        ),
        pytest.param(
            eneco_units._INJECTION_UNIT_RE.search,
            "INJECTIE (" + "/" * 100_000,
            id="feed-in heading slashes",
        ),
        pytest.param(
            eneco_units._INJECTION_UNITS.footnote.search,
            "Belpex-injectie (" * 10_000,
            id="index statements",
        ),
        pytest.param(
            eneco_mod._QUARTER_FORMULA_RE.search,
            "(0," + "1" * 100_000,
            id="quarterly formula",
        ),
        pytest.param(
            eneco_mod._QUARTER_UNITS.footnote.search,
            "Belpex-RLP (" * 10_000,
            id="quarterly index statements",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[str], object], crafted: str
) -> None:
    started = time.perf_counter()
    read(crafted)
    assert time.perf_counter() - started < 2.0


# A real card with crafted rows of its energy and excise labels before it,
# which the old patterns read again from every place: the card's own figures
# are still the ones read.
@pytest.mark.timeout(60)
def test_crafted_rows_before_a_real_card_leave_its_reading_alone() -> None:
    real = fixture_text("eneco_fix.pdf")
    crafted = "DAG NACHT" + "\n" * 30_000 + "x\nVerbruik tussen" + "\n" * 30_000 + "x\n"
    started = time.perf_counter()
    snap = parse_snapshot(crafted + real, "power_fix", "test://fix", REGION_FLANDERS)
    assert time.perf_counter() - started < 2.0
    own = parse_snapshot(real, "power_fix", "test://fix", REGION_FLANDERS)
    assert (snap.energy, snap.taxes) == (own.energy, own.taxes)


def _quarterly_card(cards: dict[str, str], month: date) -> Any:
    head, pdf = _archive_of(cards)
    with (
        patch(
            "custom_components.be_electricity_prices.providers.eneco.head_or_raise",
            new=head,
        ),
        patch(
            "custom_components.be_electricity_prices.providers.eneco.fetch_pdf_text",
            new=pdf,
        ),
    ):
        return _run(fetch_for_month(None, "power_flex", "wallonia", month))  # type: ignore[arg-type]


def test_fetch_for_month_reads_the_quarterly_flex_cards_before_april_2023() -> None:
    """Until March 2023 Flex was indexed per quarter on Belpex-RLP, a formula
    per meter register and a "Kwartaalprijs" row where later cards print
    "Maandprijs", and its excise table started with 0 to 20.000 kWh. Every
    such month came back None, so a contract signed on one of these cards
    was billed on the card of each month instead. The October 2022 card:"""
    october = _quarterly_card(
        {"012210": fixture_text("eneco_flex_oct22.pdf")}, date(2022, 10, 1)
    )
    assert october is not None
    assert october.publication_label == "oktober 2022"
    energy = october.energy
    assert isinstance(energy, VariableRates)
    assert energy.quarter_indexed and energy.rlp_indexed
    assert not energy.month_indexed
    assert energy.index_realised is None
    assert energy.formula == "(0,1 X BELPEX-RLP + 5,966) X 1,06"
    assert energy.yearly_fixed_fee == pytest.approx(52.56)
    # The Kwartaalprijs row, single, day, night and exclusive night.
    printed = (energy.current, energy.peak, energy.offpeak, energy.exclusive_night)
    assert printed == pytest.approx((0.4617, 0.4633, 0.4605, 0.4605))
    # One formula per register, grossed by the 1,06 they print.
    pairs = (
        (energy.formula_factor, energy.formula_base),
        (energy.formula_factor_peak, energy.formula_base_peak),
        (energy.formula_factor_offpeak, energy.formula_base_offpeak),
        (energy.formula_factor_exclusive_night, energy.formula_base_exclusive_night),
    )
    for (factor, base), printed_base in zip(
        pairs, (5.966, 6.109, 5.849, 5.849), strict=True
    ):
        assert factor == pytest.approx(0.1 * 1.06 * 10)
        assert base == pytest.approx(printed_base * 1.06 / 100)
    # Each formula at the third quarter's 375,9488 EUR/MWh is the price the
    # card prints for its register.
    for (factor, base), rate in zip(pairs, printed, strict=True):
        assert factor is not None and base is not None
        assert factor * 0.3759488 + base == pytest.approx(rate, abs=5e-5)
    assert october.taxes.federal_excise == pytest.approx(0.014416)
    assert october.taxes.energy_contribution == pytest.approx(0.002042)


def test_a_quarterly_card_is_not_settled_on_the_next_cards_month_index() -> None:
    """March 2023 is the last quarterly card and April's the first monthly
    one, which footnotes March's Belpex-RLP-M (112,6165). That is a month's
    index, not the first quarter's Belpex-RLP the March formula is on, so
    the month keeps its printed rate and records no index."""
    march = _quarterly_card(
        {
            "012303": fixture_text("eneco_flex_mar23.pdf"),
            "012304": fixture_text("eneco_flex_apr23.pdf"),
        },
        date(2023, 3, 1),
    )
    assert march is not None
    energy = march.energy
    assert isinstance(energy, VariableRates) and energy.quarter_indexed
    assert energy.formula == "(0,102 X BELPEX-RLP + 5,113) X 1,06"
    assert energy.index_realised is None
    assert energy.current == pytest.approx(0.2856)
    assert energy.yearly_fixed_fee == pytest.approx(65.0)


_INDEX_DOCUMENTS = {
    "indexatieparameters-elek.pdf": "eneco_indexatieparameters_elek_2026-11.pdf",
    "indexatieparameters-elek-oud.pdf": "eneco_indexatieparameters_elek_oud_2026-10.pdf",
}


def _index_document(
    failing: str = "",
) -> Callable[[Any, str], Coroutine[Any, Any, str]]:
    """The two indexation documents as Eneco served them in November 2026,
    ``failing`` the one that answers an error."""

    async def pdf(_session: Any, url: str) -> str:
        name = url.rsplit("/", 1)[1]
        if failing and name == failing:
            raise eneco_mod.ExtractorError(f"HTTP 503 fetching {url}")
        return fixture_text(_INDEX_DOCUMENTS[name])

    return pdf


def test_the_indexation_documents_give_each_quarters_belpex_rlp() -> None:
    """Belpex-RLP is the quarter's, repeated over its months and left out
    until it is over; a short row says nothing of which figure is missing."""
    from custom_components.be_electricity_prices.providers._eneco_index import (
        parse_index_document,
    )

    current = parse_index_document(
        fixture_text("eneco_indexatieparameters_elek_2026-11.pdf")
    )
    older = parse_index_document(
        fixture_text("eneco_indexatieparameters_elek_oud_2026-10.pdf")
    )
    assert min(current) == date(2024, 1, 1)
    assert current[date(2025, 2, 1)] == pytest.approx((0.11385, 0.13141))
    assert current[date(2026, 9, 1)] == pytest.approx((0.13715, 0.16288))
    # October 2026 prints its Belpex-RLP-M and Belpex - Injectie only.
    assert date(2026, 10, 1) not in current
    # The older document has no Belpex-RLP-M before March 2023, and three
    # more columns.
    assert min(older) == date(2023, 3, 1)
    assert older[date(2023, 3, 1)] == pytest.approx((0.13127, 0.11262))
    assert older[date(2026, 9, 1)] == current[date(2026, 9, 1)]
    with pytest.raises(eneco_mod.ExtractorError):
        parse_index_document(fixture_text("eneco_flex_oct22.pdf"))


def test_the_older_indexation_document_is_read_where_it_answers() -> None:
    from custom_components.be_electricity_prices.providers import _eneco_index

    target = "custom_components.be_electricity_prices.providers._eneco_index"
    with patch(f"{target}.fetch_pdf_text", new=_index_document()):
        both = _run(_eneco_index.published_quarters(None))  # type: ignore[arg-type]
    assert min(both) == date(2023, 3, 1) and max(both) == date(2026, 9, 1)
    with patch(
        f"{target}.fetch_pdf_text",
        new=_index_document("indexatieparameters-elek-oud.pdf"),
    ):
        current = _run(_eneco_index.published_quarters(None))  # type: ignore[arg-type]
    assert min(current) == date(2024, 1, 1)
    with (
        patch(
            f"{target}.fetch_pdf_text",
            new=_index_document("indexatieparameters-elek.pdf"),
        ),
        pytest.raises(eneco_mod.ExtractorError),
    ):
        _run(_eneco_index.published_quarters(None))  # type: ignore[arg-type]


def _archived_flex_months() -> dict[date, Any]:
    """The Flex rows the card archive held for Wallonia on 23 November 2026,
    February 2025 to November 2026."""
    import json

    from custom_components.be_electricity_prices.snapshot_codec import (
        _archived_snapshot_from_dict,
    )
    from tests import FIXTURES

    rows = json.loads(
        (
            FIXTURES / "archive_rows_eneco_power_flex_wallonia_2025_02_to_2026_11.json"
        ).read_text(encoding="utf-8")
    )
    return {
        date.fromisoformat(f"{month}-01"): _archived_snapshot_from_dict(row)
        for month, row in rows.items()
    }


def _billed_on_the_october_2022_card(
    months: list[date], data: dict[str, Any], *, failing: str = ""
) -> dict[date, Any]:
    """Each month as ``_effective_snapshot_for_month`` bills it for a Walloon
    Flex contract signed on the October 2022 card, on the months' archived
    rows and the indexation documents."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices import cohort
    from custom_components.be_electricity_prices.const import (
        CONF_CONTRACT,
        CONF_METER,
        CONF_REGION,
        CONF_SUPPLIER,
        CONF_TARIFF_CARD_DATE,
    )
    from custom_components.be_electricity_prices.providers import EXTRACTORS

    signing = _quarterly_card(
        {"012210": fixture_text("eneco_flex_oct22.pdf")}, date(2022, 10, 1)
    )
    archived = _archived_flex_months()
    current = archived[date(2026, 11, 1)]

    async def _signing(*args: Any, **_k: object) -> Any:
        assert args[5] == date(2022, 10, 1)
        return signing

    async def _month(*args: Any, **_k: object) -> Any:
        return archived[args[5]]

    entry = SimpleNamespace(
        data={
            CONF_SUPPLIER: "eneco",
            CONF_CONTRACT: "power_flex",
            CONF_REGION: REGION_WALLONIA,
            CONF_METER: "mono",
            CONF_TARIFF_CARD_DATE: "2022-10-01",
        }
        | data
    )
    hass = SimpleNamespace(data={})

    async def _walk() -> dict[date, Any]:
        return {
            month: await cohort._effective_snapshot_for_month(
                hass,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                EXTRACTORS["eneco"],
                "power_flex",
                REGION_WALLONIA,
                month,
                current,
                entry,  # type: ignore[arg-type]
            )
            for month in months
        }

    with (
        patch.object(cohort, "month_card", new=_signing),
        patch.object(cohort, "_snapshot_for_month", new=_month),
        patch(
            "custom_components.be_electricity_prices.providers._eneco_index.fetch_pdf_text",
            new=_index_document(failing),
        ),
    ):
        return _run(_walk())


# The energy price of each month of the yearly bill of a Walloon Flex contract
# signed on the October 2022 card, in c€/kWh excluding VAT, and the quarter's
# Belpex-RLP it prints with it: "0,1 x BELPEX-RLP + 5,966".
_BILLED = {
    date(2025, 2, 1): (17.35, 113.85),
    date(2025, 3, 1): (17.35, 113.85),
    date(2025, 4, 1): (12.91, 69.41),
    date(2025, 5, 1): (12.91, 69.41),
    date(2025, 6, 1): (12.91, 69.41),
    date(2025, 7, 1): (13.42, 74.51),
    date(2025, 8, 1): (13.42, 74.51),
    date(2025, 9, 1): (13.42, 74.51),
    date(2025, 10, 1): (14.50, 85.31),
    date(2025, 11, 1): (14.50, 85.31),
    date(2025, 12, 1): (14.50, 85.31),
    date(2026, 1, 1): (15.89, 99.22),
}


@pytest.mark.parametrize("keyed", [False, True], ids=["keyless", "keyed"])
def test_a_contract_on_a_quarterly_card_bills_each_month_on_its_quarter(
    freezer: Any, keyed: bool
) -> None:
    """Eneco bills a Flex contract signed on the October 2022 card on that
    card's formula at the quarter's Belpex-RLP from its indexation document,
    in 2025 still: 17,35 c€/kWh in February where the month's own card and
    its Belpex-RLP-M give 19,11 on the same formula. Each month comes out at
    the bill's figure, with the card's standing charge, key or not.
    December 2025 is held to a card footnoting its Belpex-RLP-M at 85,3520,
    where the document lists 87,16."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.be_electricity_prices.const import CONF_API_KEY
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    freezer.move_to("2026-11-24 12:00:00+01:00")
    billed = _billed_on_the_october_2022_card(
        list(_BILLED), {CONF_API_KEY: "k"} if keyed else {}
    )
    for month, (price, index) in _BILLED.items():
        energy = billed[month].energy
        assert isinstance(energy, SpotMonthlyRates), month
        assert energy.quarter_indexed
        assert energy.index_realised == pytest.approx(index / 1000), month
        assert energy.yearly_fixed_fee == pytest.approx(52.56)
        noon = datetime(
            month.year, month.month, 15, 12, tzinfo=ZoneInfo("Europe/Brussels")
        )
        cents = energy_eur_per_kwh(energy, noon, None, "mono") / 1.06 * 100
        assert cents == pytest.approx(price, abs=0.005), month


def test_a_quarter_not_yet_published_bills_as_the_quarter_logic_does(
    freezer: Any,
) -> None:
    """October 2026's quarter is not on the document yet: keyless, the
    month's printed rate with the standing charge signed for; keyed, the
    quarter's own mean to date, which no published value pins. A month whose
    card names another index than the document is billed so too, and the
    document failing to read leaves every month so."""
    from custom_components.be_electricity_prices.const import CONF_API_KEY
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    freezer.move_to("2026-11-24 12:00:00+01:00")
    months = [date(2026, 9, 1), date(2026, 10, 1)]
    keyless = _billed_on_the_october_2022_card(months, {})
    printed = keyless[date(2026, 10, 1)].energy
    assert isinstance(printed, VariableRates)
    assert printed.current == pytest.approx(
        _archived_flex_months()[date(2026, 10, 1)].energy.current
    )
    assert printed.yearly_fixed_fee == pytest.approx(52.56)
    keyed = _billed_on_the_october_2022_card(months, {CONF_API_KEY: "k"})
    leg = keyed[date(2026, 10, 1)].energy
    assert isinstance(leg, SpotMonthlyRates) and leg.quarter_indexed
    assert leg.index_realised is None
    settled = keyed[date(2026, 9, 1)].energy
    assert isinstance(settled, SpotMonthlyRates)
    assert settled.index_realised == pytest.approx(0.13715)
    unread = _billed_on_the_october_2022_card(
        months, {CONF_API_KEY: "k"}, failing="indexatieparameters-elek.pdf"
    )
    assert all(
        isinstance(s.energy, SpotMonthlyRates) and s.energy.index_realised is None
        for s in unread.values()
    )


def test_a_published_quarter_moves_the_month_s_settlement(freezer: Any) -> None:
    """The price history check writes a month again once what it settled at
    moves. September 2026's quarter is on the document and settles the month,
    which it does not while the document cannot be read; October's is on
    neither, so its month does not move. A renewal on 1 November moves the
    months before it too, which the check leaves out (``terms_start``)."""
    from custom_components.be_electricity_prices.const import CONF_TARIFF_CARD_DATE
    from custom_components.be_electricity_prices.price_history import (
        indexed,
        settlement,
        terms_start,
    )

    freezer.move_to("2026-11-24 12:00:00+01:00")
    months = [date(2026, 9, 1), date(2026, 10, 1)]
    read = _billed_on_the_october_2022_card(months, {})
    unread = _billed_on_the_october_2022_card(
        months, {}, failing="indexatieparameters-elek.pdf"
    )
    september, october = months
    assert all(indexed(card) for card in (*read.values(), *unread.values()))
    assert settlement([read[september]]) != settlement([unread[september]])
    assert settlement([read[october]]) == settlement([unread[october]])
    renewed = _billed_on_the_october_2022_card(
        months, {CONF_TARIFF_CARD_DATE: "2026-11-01"}
    )
    assert settlement([renewed[september]]) != settlement([read[september]])
    assert terms_start({CONF_TARIFF_CARD_DATE: "2026-11-01"}) > september


def test_the_published_quarter_is_held_to_the_months_own_card(freezer: Any) -> None:
    """The document prints no unit. Its Belpex-RLP-M for the month has to be
    the one the month's card footnotes in €/MWh, or nothing on it is billed:
    a document read on another scale, here ten times the card's, gives no
    index. The swapped December 2025 footnote still passes."""
    from dataclasses import replace
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.quarter_indices import (
        published_quarter_index,
    )

    freezer.move_to("2026-11-24 12:00:00+01:00")
    archived = _archived_flex_months()
    september = archived[date(2026, 9, 1)]
    hass = SimpleNamespace(data={})

    def index(card: Any, month: date) -> float | None:
        return _run(
            published_quarter_index(
                hass,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                EXTRACTORS["eneco"],
                card,
                month,
            )
        )

    with patch(
        "custom_components.be_electricity_prices.providers._eneco_index.fetch_pdf_text",
        new=_index_document(),
    ):
        assert index(september, date(2026, 9, 1)) == pytest.approx(0.13715)
        assert index(archived[date(2025, 12, 1)], date(2025, 12, 1)) == (
            pytest.approx(0.08531)
        )
        off = replace(
            september, energy=replace(september.energy, index_realised=0.016288)
        )
        assert index(off, date(2026, 9, 1)) is None
        unsettled = replace(
            september, energy=replace(september.energy, index_realised=None)
        )
        assert index(unsettled, date(2026, 9, 1)) is None


def test_the_published_quarters_are_read_once_and_again_when_a_month_lacks(
    freezer: Any,
) -> None:
    """One read for every month listed; a month not listed asks again a day
    later, and a failed read half an hour later, keeping what it had."""
    from dataclasses import replace
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.quarter_indices import (
        published_quarter_index,
    )

    freezer.move_to("2026-11-24 12:00:00+01:00")
    archived = _archived_flex_months()
    # October settled on November's card, as the month cache settles it; the
    # document lists its Belpex-RLP-M, not yet the fourth quarter's value.
    october = archived[date(2026, 10, 1)]
    archived[date(2026, 10, 1)] = replace(
        october, energy=replace(october.energy, index_realised=0.1741873)
    )
    hass = SimpleNamespace(data={})
    reads: list[str] = []
    serve = _index_document()
    failing = False

    async def pdf(session: Any, url: str) -> str:
        reads.append(url)
        if failing:
            raise eneco_mod.ExtractorError(f"HTTP 503 fetching {url}")
        return await serve(session, url)

    def index(month: date) -> float | None:
        return _run(
            published_quarter_index(
                hass,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                EXTRACTORS["eneco"],
                archived[month],
                month,
            )
        )

    with patch(
        "custom_components.be_electricity_prices.providers._eneco_index.fetch_pdf_text",
        new=pdf,
    ):
        for month in (date(2025, 2, 1), date(2025, 7, 1), date(2026, 9, 1)):
            assert index(month) is not None
        assert len(reads) == 2
        assert index(date(2026, 10, 1)) is None
        assert len(reads) == 2
        freezer.tick(3600)
        assert index(date(2026, 10, 1)) is None
        assert len(reads) == 2
        freezer.tick(23 * 3600)
        failing = True
        assert index(date(2026, 10, 1)) is None
        assert len(reads) == 3
        assert index(date(2025, 2, 1)) == pytest.approx(0.11385)
        freezer.tick(20 * 60)
        assert index(date(2026, 10, 1)) is None
        assert len(reads) == 3
        freezer.tick(11 * 60)
        failing = False
        assert index(date(2026, 10, 1)) is None
        assert len(reads) == 5


def test_a_contract_on_the_october_2022_card_has_no_first_year_cut_off(
    freezer: Any,
) -> None:
    """Zon & Wind Flex runs for an indefinite term ("contract van onbepaalde
    duur"), and nothing ends the cohort after a year: every month of 2026
    whose quarter is listed still bills the October 2022 formula and fee,
    more than three years on, keyless and keyed alike."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.be_electricity_prices.const import CONF_API_KEY
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    freezer.move_to("2026-11-24 12:00:00+01:00")
    quarters = {1: 99.22, 4: 98.20, 7: 137.15}
    months = [date(2026, m, 1) for m in range(1, 10)]
    for data in ({}, {CONF_API_KEY: "k"}):
        billed = _billed_on_the_october_2022_card(months, data)
        for month in months:
            index = quarters[(month.month - 1) // 3 * 3 + 1]
            energy = billed[month].energy
            assert isinstance(energy, SpotMonthlyRates), month
            assert energy.yearly_fixed_fee == pytest.approx(52.56)
            noon = datetime(
                month.year, month.month, 15, 12, tzinfo=ZoneInfo("Europe/Brussels")
            )
            cents = energy_eur_per_kwh(energy, noon, None, "mono") / 1.06 * 100
            assert cents == pytest.approx(0.1 * index + 5.966, abs=1e-6), month


def test_an_index_row_named_by_unicode_folding_alone_is_skipped() -> None:
    """A long s matches "augustus" under IGNORECASE but is no month: the row
    is left out rather than failing the document with a ValueError, which
    the older document's reader does not catch."""
    from custom_components.be_electricity_prices.providers import _eneco_index

    text = "Maand Belpex-RLP Belpex-RLP-M\naugu\u017ftu\u017f 2026 80,1 81,2\n"
    assert _eneco_index.parse_index_document(text) == {}
