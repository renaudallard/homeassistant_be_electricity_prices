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

"""Cociter PDF extractor tests against April 2026 fixtures."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.be_electricity_prices.pricing import (
    dso_impact_band,
    energy_eur_per_kwh,
)
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers import cociter as cociter_mod
from custom_components.be_electricity_prices.providers._cociter_settle import (
    belix_in_eur_per_mwh,
    published_belix,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    ImpactRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import ExtractorError
from custom_components.be_electricity_prices.providers.cociter import (
    fetch,
    fetch_for_month,
    parse_snapshot,
)
from tests import fixture_text, make_text_session


def test_cociter_is_registered() -> None:
    assert "cociter" in EXTRACTORS
    assert EXTRACTORS["cociter"].label == "Cociter"
    contract_ids = {c.id for c in EXTRACTORS["cociter"].contracts}
    assert contract_ids == {
        "cociter_variable",
        "cociter_variable_impact",
        "cociter_dynamic",
    }


def test_variable_extracts_indicative_rates() -> None:
    snap = parse_snapshot(
        fixture_text("cociter_var_2604.pdf"),
        "cociter_variable",
        "test://var",
        "2026-04",
    )
    assert isinstance(snap.energy, VariableRates)
    # Indicative rates printed in the PDF (TVAC).
    assert snap.energy.current == pytest.approx(0.126625)
    assert snap.energy.peak == pytest.approx(0.136442)
    assert snap.energy.offpeak == pytest.approx(0.116808)
    assert snap.energy.exclusive_night == pytest.approx(0.116808)
    assert snap.energy.yearly_fixed_fee == pytest.approx(53.0)
    assert snap.energy.formula is not None and "BELIX" in snap.energy.formula
    # Numeric BELIX coefficients for signing-cohort re-pricing, converted to the
    # EUR/kWh basis applied against the monthly mean: (0,075 x BELIX + 5) c€/kWh
    # + 6% VAT -> factor 0.075 * 1.06 * 10, base 5 * 1.06 / 100.
    assert snap.energy.formula_factor == pytest.approx(0.795)
    assert snap.energy.formula_base == pytest.approx(0.053)


def test_variable_extracts_dso_overlay() -> None:
    snap = parse_snapshot(
        fixture_text("cociter_var_2604.pdf"),
        "cociter_variable",
        "test://var",
        "2026-04",
    )
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1087)
    assert aieg.distribution_peak == pytest.approx(0.1205)
    assert aieg.distribution_offpeak == pytest.approx(0.0666)
    assert aieg.transport == pytest.approx(0.0274252)
    assert aieg.data_management_per_year == pytest.approx(19.49)
    # Variable PDF prints the compensation-regime prosumer tariff per DSO.
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(81.03)


def test_a_live_card_missing_an_area_is_refused(freezer: Any) -> None:
    """A live card whose table lost a row to a relabel is refused rather than
    adopted without that area, which left an entry on it failing every tick
    while the last good card was gone from the cache. The same card as a past
    month keeps its energy, which a contract signed then is billed on. As the
    running month's it is refused too, or the month walk would drop that
    month on the missing area where the last good card stands in."""
    text = fixture_text("cociter_var_2604.pdf")
    relabelled = text.replace("\nREW ", "\nR.E.W. ")
    assert relabelled != text, "the fixture stopped printing the REW row"
    url = "https://www.cociter.be/wp-content/uploads/RCVar_YMR_Coop-2604-fr.pdf"
    with (
        patch(
            "custom_components.be_electricity_prices.providers.cociter._find_latest",
            new=AsyncMock(return_value=(url, "2026-04")),
        ),
        patch(
            "custom_components.be_electricity_prices.providers.cociter.fetch_pdf_text",
            new=AsyncMock(return_value=relabelled),
        ),
    ):
        with pytest.raises(ExtractorError, match=r"DSO rows not found for \['rew'\]"):
            asyncio.run(fetch(None, "cociter_variable", "wallonia"))  # type: ignore[arg-type]
        snap = asyncio.run(
            fetch_for_month(
                make_text_session(f'<a href="{url}">April 2026</a>'),  # type: ignore[arg-type]
                "cociter_variable",
                "wallonia",
                date(2026, 4, 1),
            )
        )
        freezer.move_to("2026-04-20 12:00:00+02:00")
        running = asyncio.run(
            fetch_for_month(
                make_text_session(f'<a href="{url}">April 2026</a>'),  # type: ignore[arg-type]
                "cociter_variable",
                "wallonia",
                date(2026, 4, 1),
            )
        )
    assert snap is not None
    assert isinstance(snap.energy, VariableRates)
    assert "rew" not in snap.dsos and "aieg" in snap.dsos
    assert running is None


def test_variable_extracts_supplier_prosumer_forfait() -> None:
    # The variable card also bills a supplier-side compensation-regime PV
    # forfait (37,10 EUR/kVA/an TVAC) on top of the DSO prosumer tariff.
    snap = parse_snapshot(
        fixture_text("cociter_var_2604.pdf"),
        "cociter_variable",
        "test://var",
        "2026-04",
    )
    assert snap.supplier_prosumer_eur_per_kva_year == pytest.approx(37.10)


def test_trihoraire_extracts_the_three_impact_bands() -> None:
    """The September 2026 trihoraire card prints one BELIX formula per CWaPE
    band, so the energy leg is ImpactRates and not a variable rate with an
    Impact overlay. Rates are the card's own indicatives (TVAC)."""
    snap = parse_snapshot(
        fixture_text("cociter_vai_2609.pdf"),
        "cociter_variable_impact",
        "test://vai",
        "2026-09",
    )
    assert isinstance(snap.energy, ImpactRates)
    assert snap.energy.pic == pytest.approx(0.190079)
    assert snap.energy.medium == pytest.approx(0.162663)
    assert snap.energy.eco == pytest.approx(0.135248)
    assert snap.energy.yearly_fixed_fee == pytest.approx(53.0)
    # (0,1 x BELIX + 5) c€/kWh + 6% VAT -> factor 0.1 * 1.06 * 10, base
    # 5 * 1.06 / 100. Same conversion as the variable card's mono row.
    assert snap.energy.pic_factor == pytest.approx(1.06)
    assert snap.energy.medium_factor == pytest.approx(0.848)
    assert snap.energy.eco_factor == pytest.approx(0.636)
    for base in (
        snap.energy.pic_base,
        snap.energy.medium_base,
        snap.energy.eco_base,
    ):
        assert base == pytest.approx(0.053)
    # The coefficients resolve to the printed indicative at the BELIX the card
    # quotes (129,32 EUR/MWh), which is what catches a x10 or a VAT slip.
    pic_factor, pic_base = snap.energy.pic_factor, snap.energy.pic_base
    assert pic_factor is not None and pic_base is not None
    assert pic_factor * 0.12932 + pic_base == pytest.approx(snap.energy.pic, abs=1e-6)


def test_trihoraire_band_miss_is_fatal() -> None:
    """Every band is mandatory: defaulting one to another's rate would bill a
    third of the day at the wrong price, silently."""
    raw = fixture_text("cociter_vai_2609.pdf")
    with pytest.raises(ExtractorError):
        parse_snapshot(
            raw.replace("Heures MEDIUM", "Heures MIDDLE"),
            "cociter_variable_impact",
            "test://vai",
            "2026-09",
        )


def test_trihoraire_dso_row_is_five_columns() -> None:
    """The trihoraire card drops the mono/bi columns outright: its row is
    terme fixe | PIC | MEDIUM | ECO | exclusif nuit, and there is no prosumer
    column beside them."""
    snap = parse_snapshot(
        fixture_text("cociter_vai_2609.pdf"),
        "cociter_variable_impact",
        "test://vai",
        "2026-09",
    )
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    aieg = snap.dsos["aieg"]
    assert aieg.data_management_per_year == pytest.approx(19.49)
    assert aieg.distribution_pic == pytest.approx(0.1508)
    assert aieg.distribution_medium == pytest.approx(0.0982)
    assert aieg.distribution_eco == pytest.approx(0.0456)
    assert aieg.distribution_exclusive_night == pytest.approx(0.0666)
    assert aieg.transport == pytest.approx(0.0274252)
    assert aieg.prosumer_eur_per_kva_year is None
    # No mono column exists on this card; the field is filled with the PIC
    # rate, which nothing reads because the contract always bills on the
    # Impact bands.
    assert aieg.distribution_single == pytest.approx(0.1508)
    # The supplier-side forfait IS printed, unlike on the dynamic card.
    assert snap.supplier_prosumer_eur_per_kva_year == pytest.approx(37.10)


def test_trihoraire_layout_is_chosen_by_the_card_title() -> None:
    """The card's own "prix variable trihoraire" title picks the five-column
    layout, and the column count backs the choice up rather than papering over
    a bad one. Take the title away and the variable and dynamic lookups both
    refuse the five-figure rows, where the old pattern read the last one by
    running past the end of the line onto the "3." of the taxes heading and
    landing PIC on the mono rate.
    """
    from custom_components.be_electricity_prices.providers.cociter import (
        _extract_dsos,
    )

    raw = fixture_text("cociter_vai_2609.pdf")
    proper = _extract_dsos(raw)
    assert proper["aieg"].distribution_pic == pytest.approx(0.1508)

    untitled = _extract_dsos(raw.replace("prix variable trihoraire", "prix variable"))
    assert untitled == {}


def test_trihoraire_injection_is_the_variable_card_formula() -> None:
    """Same injection block as the variable card: a BELPEX formula with no
    printed indicative, so the credit needs a spot the three-band energy leg
    never fetches, and the contract carries spot_indexed_injection."""
    snap = parse_snapshot(
        fixture_text("cociter_vai_2609.pdf"),
        "cociter_variable_impact",
        "test://vai",
        "2026-09",
    )
    assert snap.injection is not None
    assert snap.injection.current is None
    assert snap.injection.factor == pytest.approx(0.97)
    assert snap.injection.base == pytest.approx(-0.021)
    contracts = {c.id: c for c in EXTRACTORS["cociter"].contracts}
    assert contracts["cociter_variable_impact"].spot_indexed_injection is True
    assert contracts["cociter_variable_impact"].kind == "tou_impact"
    assert contracts["cociter_variable_impact"].regions == frozenset({"wallonia"})


def test_dynamic_has_no_prosumer_rate() -> None:
    # Dynamic SMR3 contract has no compensation regime - the row swaps the
    # prosumer column for three Tarif Impact columns.
    snap = parse_snapshot(
        fixture_text("cociter_dyn_2604.pdf"),
        "cociter_dynamic",
        "test://dyn",
        "2026-04",
    )
    assert snap.dsos["aieg"].prosumer_eur_per_kva_year is None
    # Dynamic dispenses with the compensation regime -> no supplier forfait.
    assert snap.supplier_prosumer_eur_per_kva_year is None


def test_dso_extraction_keys_off_header_not_column_count() -> None:
    # A future card layout could grow extra columns, but we discriminate
    # by the literal "Tarif prosumer" header text rather than column
    # count. Strip the header out of the variable card and the parser
    # must report no prosumer rate even though column 6 still has a
    # number that looks like one.
    raw = fixture_text("cociter_var_2604.pdf")
    without_header = raw.replace("Tarif prosumer", "Tarif Impact")
    from custom_components.be_electricity_prices.providers.cociter import (
        _extract_dsos,
    )

    overlay = _extract_dsos(without_header)["aieg"]
    assert overlay.prosumer_eur_per_kva_year is None
    # Distribution rates still parse - they don't depend on the header.
    assert overlay.distribution_single == pytest.approx(0.1087)


def test_missing_transport_or_abonnement_is_fatal() -> None:
    # The ELIA transport row and the abonnement are mandatory on every
    # card; a regex miss must raise rather than silently zero them.
    raw = fixture_text("cociter_var_2604.pdf")
    with pytest.raises(ExtractorError, match="transport"):
        parse_snapshot(
            raw.replace("Tarifs de transport", "XXX"),
            "cociter_variable",
            "test://var",
            "2026-04",
        )
    with pytest.raises(ExtractorError, match="abonnement"):
        parse_snapshot(
            raw.replace("€/an", "XXX"),
            "cociter_variable",
            "test://var",
            "2026-04",
        )


def test_variable_extracts_taxes() -> None:
    snap = parse_snapshot(
        fixture_text("cociter_var_2604.pdf"),
        "cociter_variable",
        "test://var",
        "2026-04",
    )
    assert snap.taxes.federal_excise == pytest.approx(0.0503288)
    assert snap.taxes.energy_contribution == pytest.approx(0.00204167)
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    # Cociter only operates in Wallonia.
    assert snap.taxes.wallonia_renewables == pytest.approx(0.02968)
    assert snap.taxes.flanders_renewables == 0.0
    assert snap.taxes.vat_rate == 0.0


def test_dynamic_extracts_factor_and_base() -> None:
    snap = parse_snapshot(
        fixture_text("cociter_dyn_2604.pdf"),
        "cociter_dynamic",
        "test://dyn",
        "2026-04",
    )
    assert isinstance(snap.energy, DynamicRates)
    # Cociter Dynamique bills on the quarter-hourly BELPEX spot.
    assert snap.energy.quarter_hourly is True
    # PDF: (0.103 x QUARTER_HOURLY_BELPEX_eur_per_mwh + 3) x 1.06 c€/kWh
    # Literal pinning so a unit-conversion swap can't cancel the test.
    assert snap.energy.factor == pytest.approx(1.0918, rel=1e-4)
    assert snap.energy.base == pytest.approx(0.0318, rel=1e-4)
    # At spot = 100 EUR/MWh = 0.10 EUR/kWh, all-in energy is ~0.14098 EUR/kWh.
    assert snap.energy.factor * 0.10 + snap.energy.base == pytest.approx(0.14098)


def test_variable_extracts_injection_formula() -> None:
    snap = parse_snapshot(
        fixture_text("cociter_var_2604.pdf"),
        "cociter_variable",
        "test://var",
        "2026-04",
    )
    inj = snap.injection
    assert inj is not None
    # PDF: "(0,097 x BELPEX – 2,1)" -> factor 0.97, base -0.021 (VAT-exempt).
    assert inj.factor == pytest.approx(0.97)
    assert inj.base == pytest.approx(-0.021)
    # No "maandprijs" printed for hourly-injection - current stays None.
    assert inj.current is None


def test_dynamic_extracts_injection_formula() -> None:
    snap = parse_snapshot(
        fixture_text("cociter_dyn_2604.pdf"),
        "cociter_dynamic",
        "test://dyn",
        "2026-04",
    )
    inj = snap.injection
    assert inj is not None
    # SMR3 quarter-hourly formula: same coefficients as variable.
    assert inj.factor == pytest.approx(0.97)
    assert inj.base == pytest.approx(-0.021)


def test_injection_missing_formula_raises() -> None:
    """Both Cociter products always publish an injection formula, so a
    parse miss must fail loud (keeping last-good data) rather than
    silently zeroing the solar credit."""
    from custom_components.be_electricity_prices.providers.cociter import (
        _extract_injection,
    )

    with pytest.raises(ExtractorError, match="injection"):
        _extract_injection("Tarief zonder injectieformule\n")


def test_unknown_contract_raises() -> None:
    async def _run() -> None:
        with pytest.raises(ExtractorError, match="unknown Cociter contract"):
            await EXTRACTORS["cociter"].fetch(None, "bogus", "wallonia")  # type: ignore[arg-type]

    asyncio.run(_run())


# ---- fetch_for_month -----------------------------------------------------------


_LISTING_HTML = """
<a href="https://www.cociter.be/wp-content/uploads/RCVar_YMR_Coop-2511-fr.pdf">November 2025</a>
<a href="https://www.cociter.be/wp-content/uploads/RCVar_YMR_Coop-2512-fr.pdf">December 2025</a>
<a href="https://www.cociter.be/wp-content/uploads/RCVar_YMR_Coop-2601-fr.pdf">January 2026</a>
"""


def test_fetch_for_month_returns_snapshot_when_listing_has_url() -> None:
    """The Dec-2025 fixture parses cleanly and the listing URL with
    matching YYMM is what fetch_for_month must surface."""
    text = fixture_text("cociter_var_2512.pdf")
    with patch(
        "custom_components.be_electricity_prices.providers.cociter.fetch_pdf_text",
        new=AsyncMock(return_value=text),
    ):
        snap = asyncio.run(
            fetch_for_month(
                make_text_session(_LISTING_HTML),  # type: ignore[arg-type]
                "cociter_variable",
                "wallonia",
                date(2025, 12, 1),
            )
        )
    assert snap is not None
    assert snap.publication_label == "2025-12"
    assert isinstance(snap.energy, VariableRates)


def test_fetch_for_month_returns_none_when_listing_has_no_match() -> None:
    """If Cociter never published (or has dropped) the requested month
    from its listing, fetch_for_month must return None so the
    coordinator falls back to the proxy."""
    snap = asyncio.run(
        fetch_for_month(
            make_text_session(_LISTING_HTML),  # type: ignore[arg-type]
            "cociter_variable",
            "wallonia",
            date(2024, 6, 1),
        )
    )
    assert snap is None


def test_fetch_for_month_unknown_contract_returns_none() -> None:
    """A contract id without a registered pattern must return None."""
    snap = asyncio.run(
        fetch_for_month(
            make_text_session(_LISTING_HTML),  # type: ignore[arg-type]
            "unknown_family",
            "wallonia",
            date(2025, 12, 1),
        )
    )
    assert snap is None


def _august_from(september: str) -> str:
    """A September card relabelled as August's, printing July's BELIX and the
    rates its formulas give at it, as the July card does: a formula that no
    longer gives its row's rate is not read."""
    return (
        september.replace("août 2026", "juillet 2026")
        .replace("septembre 2026", "août 2026")
        .replace("30/09/26", "31/08/26")
        .replace("129,32", "109,25")
        .replace("15,5809", "13,9854")
        .replace("16,9517", "15,1434")
        .replace("14,2101", "12,8273")
    )


def _settle(contract: str, family: str, cards: dict[str, str], month: date) -> Any:
    listing = "".join(
        f'<a href="https://www.cociter.be/wp-content/uploads/{family}_Coop-{yymm}-fr.pdf">m</a>'
        for yymm in cards
    )

    async def _pdf(_session: object, url: str, **_kw: object) -> str:
        for yymm, text in cards.items():
            if f"-{yymm}-" in url:
                return text
        raise AssertionError(url)

    with patch(
        "custom_components.be_electricity_prices.providers.cociter.fetch_pdf_text",
        new=_pdf,
    ):
        return asyncio.run(
            fetch_for_month(
                make_text_session(listing),  # type: ignore[arg-type]
                contract,
                "wallonia",
                month,
            )
        )


def test_a_closed_month_settles_on_the_belix_the_next_card_prints() -> None:
    """Note (7) bills the delivery month on its own BELIX, and the card prints
    its rates on the month before's. The September card names August's,
    "129,32 ... dans ce cas-ci août 2026", so August bills every row at it:
    the mono row comes out at the 15,5809 c€/kWh September printed, not the
    13,9854 August printed on July's 109,25."""
    september = fixture_text("cociter_var_2609.pdf")
    snap = _settle(
        "cociter_variable",
        "RCVar_YMR",
        {"2608": _august_from(september), "2609": september},
        date(2026, 8, 1),
    )
    assert snap is not None
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.index_realised == pytest.approx(0.12932)
    assert energy.current == pytest.approx(0.155809, abs=1e-6)
    assert energy.peak == pytest.approx(0.169517, abs=1e-6)
    assert energy.offpeak == pytest.approx(0.142101, abs=1e-6)
    assert energy.exclusive_night == pytest.approx(0.142101, abs=1e-6)
    assert snap.provisional is False


def test_a_trihoraire_month_settles_each_band_on_the_next_card() -> None:
    """Each band is rebuilt through its own formula: August's PIC, printed at
    July's 109,25 as (0,1 x 109,25 + 5) x 1,06 = 16,8805, bills at the
    19,0079 the same formula gives at August's 129,32.

    The leg records the BELIX too, as the variable card's does. Without it
    the month never counted as settled, so a row of it parsed under an older
    schema was asked of Cociter again, and a keyed entry billing it through
    the banded monthly leg had no index for it once the spot cache ran thin."""
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
    )
    from custom_components.be_electricity_prices.snapshot_months import (
        ArchivedCard,
        _awaits_settlement,
    )

    september = fixture_text("cociter_vai_2609.pdf")
    august = (
        _august_from(september)
        .replace("19,0079", "16,8805")
        .replace("16,2663", "14,5644")
        .replace("13,5248", "12,2483")
    )
    snap = _settle(
        "cociter_variable_impact",
        "RCVaI_SM3",
        {"2608": august, "2609": september},
        date(2026, 8, 1),
    )
    assert snap is not None
    energy = snap.energy
    assert isinstance(energy, ImpactRates)
    assert energy.pic == pytest.approx(0.190079, abs=1e-6)
    assert energy.medium == pytest.approx(0.162663, abs=1e-6)
    assert energy.eco == pytest.approx(0.135248, abs=1e-6)
    assert energy.index_realised == pytest.approx(0.12932)
    assert snap.provisional is False
    assert is_settled(snap)
    row = ArchivedCard(
        snapshot=snap, read_by_ocr=False, captured_live=False, parsed_before=True
    )
    assert not _awaits_settlement(row)


def test_a_month_waits_for_its_next_card_and_ignores_one_naming_another() -> None:
    """With no September card yet the printed rates stand and the month is
    provisional, so it is asked again. A next card naming some other month
    settles nothing and the month is final as printed."""
    september = fixture_text("cociter_var_2609.pdf")
    august = _august_from(september)
    waiting = _settle(
        "cociter_variable", "RCVar_YMR", {"2608": august}, date(2026, 8, 1)
    )
    assert waiting is not None
    assert waiting.provisional is True
    assert isinstance(waiting.energy, VariableRates)
    assert waiting.energy.index_realised is None
    assert waiting.energy.current == pytest.approx(0.139854, abs=1e-6)

    other = september.replace("dans ce cas-ci août 2026", "dans ce cas-ci mai 2026")
    unsettled = _settle(
        "cociter_variable",
        "RCVar_YMR",
        {"2608": august, "2609": other},
        date(2026, 8, 1),
    )
    assert unsettled is not None
    assert unsettled.provisional is False
    assert isinstance(unsettled.energy, VariableRates)
    assert unsettled.energy.index_realised is None


def _january_from(december: str) -> str:
    """The December 2026 trihoraire card relabelled as January 2027's,
    printing a December BELIX of 150,00 and the rates its formulas give at
    it, under the cap."""
    rows = {
        "232,86 28,0900": "150,00 21,2000",
        "232,86 25,0465": "150,00 18,0200",
        "232,86 20,1099": "150,00 14,8400",
    }
    january = (
        december.replace("décembre 2026", "janvier 2027")
        .replace("novembre 2026", "décembre 2026")
        .replace("31/12/26", "31/01/27")
    )
    for printed, restated in rows.items():
        january = january.replace(printed, restated)
    assert "232,86" not in january
    return january


def test_a_month_its_card_prints_capped_settles_on_the_next_card() -> None:
    """The December 2026 trihoraire card prints PIC at its cap, "(0,1 x BELIX
    + 5) + 6% TVA 232,86 28,0900 c€/kWh 26,5 c€/kWh", where the formula
    gives 29,98. The PIC pair was dropped as a misread one is, and with it
    the indexing of all three bands, so December was never settled and
    stayed on November's BELIX. Each band now settles on the BELIX the next
    card prints for December."""
    december = fixture_text("cociter_vai_2612.pdf")
    snap = _settle(
        "cociter_variable_impact",
        "RCVaI_SM3",
        {"2612": december, "2701": _january_from(december)},
        date(2026, 12, 1),
    )
    assert snap is not None
    energy = snap.energy
    assert isinstance(energy, ImpactRates)
    assert energy.index_realised == pytest.approx(0.15)
    assert energy.pic == pytest.approx(0.212, abs=1e-6)
    assert energy.medium == pytest.approx(0.1802, abs=1e-6)
    assert energy.eco == pytest.approx(0.1484, abs=1e-6)
    assert snap.provisional is False


def test_a_listing_with_the_old_trihoraire_name_still_settles() -> None:
    """Cociter renamed its trihoraire cards from RCVaI_YMR to RCVaI_SM3 on
    10 December 2026. The archive replays its September to November rows
    against the listings stored with them, which link only the old name,
    so a month must still be found and settled from such a listing."""
    december = fixture_text("cociter_vai_2612.pdf")
    snap = _settle(
        "cociter_variable_impact",
        "RCVaI_YMR",
        {"2612": december, "2701": _january_from(december)},
        date(2026, 12, 1),
    )
    assert snap is not None
    assert "RCVaI_YMR_Coop-2612" in snap.source_url
    assert isinstance(snap.energy, ImpactRates)
    assert snap.energy.pic == pytest.approx(0.212, abs=1e-6)
    assert snap.provisional is False


def test_injection_formula_survives_a_meter_label_rewording() -> None:
    """Cociter rewords the meter-type label in front of the injection
    formula: "Tout compteur", "Compteur SMR3", and from the August 2026
    card "Compteur pouvant effectuer des mesures par quart d'heure". The
    label is prose, so match any of them rather than enumerating - the
    August rewording took the whole contract offline."""
    from custom_components.be_electricity_prices.providers.cociter import (
        _extract_injection,
    )

    august = (
        "Injection (10)\n"
        "Le prix de l'injection varie chaque quart d'heure. Il est calculé en "
        "fonction de l'indice QUARTER HOURL Y BELPEX *** avec la formule "
        "suivante :\n"
        "Type de compteur FORMULE DE PRIX\n"
        "Compteur pouvant effectuer des mesures par quart d'heure "
        "(0,097 x QUARTER HOURL Y BELPEX – 2,1)\n"
        "Les cotations journalières BEL PEX sont exprimées en €/MWh.\n"
    )
    inj = _extract_injection(august)
    assert inj is not None
    assert inj.factor == pytest.approx(0.97)
    assert inj.base == pytest.approx(-0.021)

    # The older wordings must keep working.
    older = august.replace(
        "Compteur pouvant effectuer des mesures par quart d'heure", "Compteur SMR3"
    )
    assert _extract_injection(older).factor == pytest.approx(0.97)


def test_wordpress_dedup_suffix_does_not_hide_a_month() -> None:
    """Cociter's site is WordPress, which appends "-1", "-2", ... when a file
    is re-uploaded under an existing name. July 2026's dynamic card is
    published as ``RCDyn_SM3_Coop-2607-fr-1.pdf``; requiring ``-fr.pdf`` to
    follow the month immediately dropped that month from the archive, and the
    year-to-date walk billed July at the current card instead."""
    from custom_components.be_electricity_prices.providers.cociter import (
        _DYN_RE,
        _VAR_RE,
    )

    html = (
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2606-fr.pdf">jun</a>'
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr-1.pdf">jul</a>'
        '<a href="https://www.cociter.be/wp-content/uploads/RCVar_YMR_Coop-2607-fr-2.pdf">jul var</a>'
    )
    assert sorted(m[1] for m in _DYN_RE.findall(html)) == ["2606", "2607"]
    assert sorted(m[1] for m in _VAR_RE.findall(html)) == ["2607"]


async def test_reupload_wins_over_the_superseded_card() -> None:
    """When both the original and a re-upload are listed, the suffixed URL is
    the newer file and must be the one fetched."""
    from datetime import date
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices.providers import cociter as cociter_mod

    html = (
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr.pdf">old</a>'
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr-1.pdf">new</a>'
    )
    seen: list[str] = []

    async def _capture(_session: object, url: str, **_kw: object) -> str:
        seen.append(url)
        raise ExtractorError("short-circuit before parse")

    with (
        patch.object(cociter_mod, "fetch_text", new=AsyncMock(return_value=html)),
        patch.object(cociter_mod, "fetch_pdf_text", new=_capture),
    ):
        await cociter_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "cociter_dynamic",
            "wallonia",
            date(2026, 7, 1),
        )
    # The re-upload is tried FIRST. It is not necessarily the one used: the
    # stub raises, and an edition that does not parse now falls through to the
    # one it displaced (see the test below), so assert the order, not the last.
    assert seen and seen[0].endswith("-fr-1.pdf")


async def test_an_unparseable_re_upload_falls_back_to_the_edition_it_displaced() -> (
    None
):
    """A re-upload is not always an improvement.

    July 2026's dynamic card was republished with the index renamed from
    "QUARTER HOURLY BELPEX" to "15 MIN BELPEX", the meter labels dropped and
    the injection prose moved below its own formula. Taking only the newest
    edition lost that month from the archive walk, and the walk billed July at
    the CURRENT card's overlays. The original still parses and is still served
    -- Cociter just stopped linking it -- so it is derived from the same "-N"
    convention and tried once every LISTED edition has failed.
    """
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices.providers import cociter as cociter_mod

    html = '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr-1.pdf">jul</a>'
    fetched: list[str] = []

    async def _fetch(_session: object, url: str, **_kw: object) -> str:
        fetched.append(url)
        return "text-of-" + url.rsplit("/", 1)[1]

    def _parse(text: str, *_a: object, **_kw: object) -> Any:
        # Only the displaced original parses.
        if text.endswith("-fr-1.pdf"):
            raise ExtractorError("could not parse Cociter dynamic formula")
        return SimpleNamespace(
            supplier="cociter", contract="cociter_dynamic", energy=None, dsos={}
        )

    with (
        patch.object(cociter_mod, "fetch_text", new=AsyncMock(return_value=html)),
        patch.object(cociter_mod, "fetch_pdf_text", new=_fetch),
        patch.object(cociter_mod, "parse_snapshot", new=_parse),
        patch.object(cociter_mod, "archive_validity_check", new=lambda s, *a, **k: s),
    ):
        snap = await cociter_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "cociter_dynamic",
            "wallonia",
            date(2026, 7, 1),
        )
    assert snap is not None, "the month must not be lost"
    assert [u.rsplit("/", 1)[1] for u in fetched] == [
        "RCDyn_SM3_Coop-2607-fr-1.pdf",
        "RCDyn_SM3_Coop-2607-fr.pdf",
    ]

    # A healthy month costs exactly one fetch: there is no suffix to strip, so
    # nothing extra is derived.
    fetched.clear()
    html = '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2606-fr.pdf">jun</a>'
    with (
        patch.object(cociter_mod, "fetch_text", new=AsyncMock(return_value=html)),
        patch.object(cociter_mod, "fetch_pdf_text", new=_fetch),
        patch.object(cociter_mod, "parse_snapshot", new=_parse),
        patch.object(cociter_mod, "archive_validity_check", new=lambda s, *a, **k: s),
    ):
        await cociter_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "cociter_dynamic",
            "wallonia",
            date(2026, 6, 1),
        )
    assert len(fetched) == 1


async def test_the_live_card_and_the_archived_one_resolve_the_same_file() -> None:
    """`_find_latest` (the live fetch and the probe) must rank re-uploads too.

    It sorted on the month alone, so a month carrying both the original and a
    correction fell back to listing order, while `fetch_for_month` ranked on
    the re-upload counter. The two disagreed whenever the index listed the
    newest first -- the live price came off the superseded card, and the probe
    pinned the cache to it.
    """
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices.providers import cociter as cociter_mod

    for html in (
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr.pdf">old</a>'
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr-1.pdf">new</a>',
        # Newest first, the ordering that used to pick the superseded file.
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr-1.pdf">new</a>'
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr.pdf">old</a>',
    ):
        with patch.object(cociter_mod, "fetch_text", new=AsyncMock(return_value=html)):
            url, label = await cociter_mod._find_latest(
                None,  # type: ignore[arg-type]
                cociter_mod._DYN_RE,
            )
        assert url.endswith("-fr-1.pdf"), html
        assert label == "2026-07"

    # A newer month still wins over a heavily re-uploaded older one.
    html = (
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2607-fr-9.pdf">jul</a>'
        '<a href="https://www.cociter.be/wp-content/uploads/RCDyn_SM3_Coop-2608-fr.pdf">aug</a>'
    )
    with patch.object(cociter_mod, "fetch_text", new=AsyncMock(return_value=html)):
        url, label = await cociter_mod._find_latest(
            None,  # type: ignore[arg-type]
            cociter_mod._DYN_RE,
        )
    assert url.endswith("2608-fr.pdf")
    assert label == "2026-08"


def test_variable_bills_the_delivery_month_not_the_printed_indicative() -> None:
    """The printed rate is computed from the PREVIOUS month's BELIX and the
    card says so: "le prix indique est calcule avec l'indice BELIX du mois
    precedent ... renseigne a titre indicatif". Note (7) indexes the contract
    on "la moyenne arithmetique des cotations journalieres Day Ahead EPEX SPOT
    Belgium durant le mois de fourniture" and settles it retroactively.

    So billing the printed rate bills last month's index. The April 2026 card
    proves it: its printed 12,6625 c/kWh is exactly the formula at MARCH's
    BELIX of 92,61, while April settled at 78,93 and 11,5749."""
    from datetime import datetime
    from types import SimpleNamespace

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh

    snap = parse_snapshot(
        fixture_text("cociter_var_2604.pdf"),
        "cociter_variable",
        "test://var",
        "2026-04",
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True

    entry = SimpleNamespace(data={"contract": "cociter_variable", "api_key": "k"})
    leg = _month_indexed_leg(snap, entry)  # type: ignore[arg-type]
    assert leg is not None
    when = datetime(2026, 4, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)

    def at(belix_eur_per_kwh: float) -> float:
        return energy_eur_per_kwh(
            leg, when, belix_eur_per_kwh, meter="mono", region="wallonia"
        )

    # The printed indicative IS the formula at March's index, which is what the
    # card says and what made this a defect rather than a rounding difference.
    assert at(0.09261) == pytest.approx(energy.current)
    # April's own index is what April is billed at.
    assert at(0.07893) == pytest.approx(0.115749, abs=1e-6)
    # And May's, printed on the June card, matches too.
    assert at(0.09177) == pytest.approx(0.125957, abs=1e-6)

    # An entry with no ENTSO-E key keeps the printed rate rather than losing
    # its energy leg: the variable kind never prompts for one.
    assert (
        _month_indexed_leg(
            snap,
            SimpleNamespace(data={"contract": "cociter_variable"}),  # type: ignore[arg-type]
        )
        is None
    )


def test_variable_carries_a_formula_per_meter() -> None:
    """The card prints FOUR formulas, one per meter: "Compteur monohoraire
    (0,075 x BELIX + 5) + 6% TVA ... Heures pleines (0,085 x BELIX + 5) ...
    Heures creuses (0,065 x BELIX + 5) ... Compteur exclusif nuit (0,065 x
    BELIX + 5)". Only the mono row was read, so a bi-hourly or night cohort
    was re-priced on the mono pair.

    The night circuit is parsed on its own key even though it coincides with
    off-peak here: they are separate contractual formulas and Cociter can
    move one without the other.
    """
    snap = parse_snapshot(
        fixture_text("cociter_var_2604.pdf"), "cociter_variable", "t://v", "2026-04"
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    # c/kWh per EUR/MWh of index, with the "+ 6% TVA" printed outside the
    # parens landing on both coefficients.
    assert energy.formula_factor == pytest.approx(0.075 * 1.06 * 10)
    assert energy.formula_factor_peak == pytest.approx(0.085 * 1.06 * 10)
    assert energy.formula_factor_offpeak == pytest.approx(0.065 * 1.06 * 10)
    assert energy.formula_factor_exclusive_night == pytest.approx(0.065 * 1.06 * 10)
    for base in (
        energy.formula_base,
        energy.formula_base_peak,
        energy.formula_base_offpeak,
        energy.formula_base_exclusive_night,
    ):
        assert base == pytest.approx(5 * 1.06 / 100)


def test_the_dynamic_card_gains_no_bands() -> None:
    """The dynamic card publishes one SMR3 formula and excludes the very
    meter this is about: "Si le Client a un compteur exclusif nuit,
    l'application du present Contrat a prix dynamique est exclue"."""
    from custom_components.be_electricity_prices.providers.cociter import (
        _belix_band_coefficients,
    )

    assert _belix_band_coefficients(fixture_text("cociter_dyn_2604.pdf")) == {}


def test_variable_card_carries_the_price_ceiling() -> None:
    """Note (8) caps the supply price: "si le Belix venait a augmenter au
    point que l'application du prix variable donne une valeur superieure au
    prix maximum, c'est le prix maximum qui s'applique". The column is
    printed on every meter row and was read on none of them, so a month
    whose BELIX cleared the cap billed the uncapped formula."""
    snap = parse_snapshot(
        fixture_text("cociter_var_2609.pdf"),
        "cociter_variable",
        "test://var",
        "2026-09",
    )
    assert isinstance(snap.energy, VariableRates)
    for ceiling in (
        snap.energy.ceiling_single,
        snap.energy.ceiling_peak,
        snap.energy.ceiling_offpeak,
        snap.energy.ceiling_exclusive_night,
    ):
        assert ceiling == pytest.approx(0.265)
    # The cap is the SECOND c€/kWh figure on the row; reading the first would
    # silently clamp every kWh to the indicative.
    assert snap.energy.current == pytest.approx(0.155809)


def test_trihoraire_card_carries_the_price_ceiling() -> None:
    """Same cap, printed per band on the trihoraire card."""
    snap = parse_snapshot(
        fixture_text("cociter_vai_2609.pdf"),
        "cociter_variable_impact",
        "test://vai",
        "2026-09",
    )
    assert isinstance(snap.energy, ImpactRates)
    assert snap.energy.ceiling_pic == pytest.approx(0.265)
    assert snap.energy.ceiling_medium == pytest.approx(0.265)
    assert snap.energy.ceiling_eco == pytest.approx(0.265)
    assert snap.energy.pic == pytest.approx(0.190079)


def test_a_card_without_the_maximum_column_stays_uncapped() -> None:
    """The column arrived with the September 2026 cards: April prints the row
    ending at the indicative. Such a card has to yield None, not 0.0, or every
    kWh on it would clamp to zero. The dynamic card never carries a cap at
    all, which is the supplier leaving that contract deliberately uncapped."""
    older = parse_snapshot(
        fixture_text("cociter_var_2604.pdf"),
        "cociter_variable",
        "test://var",
        "2026-04",
    )
    assert isinstance(older.energy, VariableRates)
    assert older.energy.ceiling_single is None
    assert older.energy.ceiling_peak is None
    assert older.energy.ceiling_offpeak is None
    assert older.energy.ceiling_exclusive_night is None
    # and the rate it does publish is untouched by the miss
    assert older.energy.current == pytest.approx(0.126625)


def test_impact_band_rate_is_capped_by_its_ceiling() -> None:
    """The engine has to apply the Impact ceiling the way it already applies
    the variable one. Rates above the cap here because the published bands sit
    well under it: the cap only bites above a BELIX of about 200 EUR/MWh."""
    when = datetime(2026, 9, 15, 19, 30, tzinfo=ZoneInfo("Europe/Brussels"))
    assert dso_impact_band(when) == "pic"
    uncapped = ImpactRates(pic=0.30, medium=0.20, eco=0.10)
    assert energy_eur_per_kwh(uncapped, when, None, "dynamic", "wallonia") == (
        pytest.approx(0.30)
    )
    capped = ImpactRates(pic=0.30, medium=0.20, eco=0.10, ceiling_pic=0.265)
    assert energy_eur_per_kwh(capped, when, None, "dynamic", "wallonia") == (
        pytest.approx(0.265)
    )
    # A band under its own cap is untouched, and a band with no cap is too.
    eco_when = datetime(2026, 9, 15, 3, 30, tzinfo=ZoneInfo("Europe/Brussels"))
    assert energy_eur_per_kwh(capped, eco_when, None, "dynamic", "wallonia") == (
        pytest.approx(0.10)
    )


def test_trihoraire_is_billed_on_the_delivery_month() -> None:
    """The trihoraire card carries the variable card's note (7): "indexe
    mensuellement ... moyenne arithmetique des cotations journalieres Day Ahead
    EPEX SPOT Belgium durant le mois de fourniture", and prints its three bands
    at LAST month's BELIX (129,32 for August on the September 2026 card). So the
    printed bands are the fallback and the delivery month is billed on its own
    mean, per band, the way the variable card's mono pair already is."""
    from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    snap = parse_snapshot(
        fixture_text("cociter_vai_2609.pdf"),
        "cociter_variable_impact",
        "test://vai",
        "2026-09",
    )
    energy = snap.energy
    assert isinstance(energy, ImpactRates)
    assert energy.month_indexed is True

    entry = SimpleNamespace(
        data={"contract": "cociter_variable_impact", "api_key": "k"}
    )
    leg = _month_indexed_leg(snap, entry)  # type: ignore[arg-type]
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.factor_pic == pytest.approx(1.06)
    assert leg.factor_medium == pytest.approx(0.848)
    assert leg.factor_eco == pytest.approx(0.636)
    assert leg.ceiling_pic == pytest.approx(0.265)
    assert leg.yearly_fixed_fee == pytest.approx(53.0)

    def at(hour: int, belix_eur_per_kwh: float) -> float:
        when = datetime(2026, 9, 15, hour, 30, tzinfo=ZoneInfo("Europe/Brussels"))
        return energy_eur_per_kwh(
            leg, when, belix_eur_per_kwh, "dynamic", "wallonia", "impact"
        )

    # At August's index every band reproduces the printed indicative, which
    # is what the card says it computed and what made this a lag, not noise.
    assert at(19, 0.12932) == pytest.approx(energy.pic, abs=1e-6)
    assert at(9, 0.12932) == pytest.approx(energy.medium, abs=1e-6)
    assert at(13, 0.12932) == pytest.approx(energy.eco, abs=1e-6)
    # September's own mean is what September is billed at: 136,24 EUR/MWh to
    # the 7th moves PIC from 19,0079 to 19,7414 c/kWh.
    assert at(19, 0.13624) == pytest.approx(0.197414, abs=1e-6)
    assert at(13, 0.13624) == pytest.approx(0.139649, abs=1e-6)
    # The band is the CWaPE one every day of the week: a Saturday evening is
    # still PIC, unlike the bi-hourly or time-of-use rules.
    saturday = datetime(2026, 9, 19, 19, 30, tzinfo=ZoneInfo("Europe/Brussels"))
    assert energy_eur_per_kwh(leg, saturday, 0.13624, "dynamic", "wallonia") == (
        pytest.approx(0.197414, abs=1e-6)
    )
    # And the card's cap still binds on the re-priced leg.
    assert at(19, 0.30) == pytest.approx(0.265)

    # No ENTSO-E key: the printed bands stand, as on the variable card.
    assert (
        _month_indexed_leg(
            snap,
            SimpleNamespace(data={"contract": "cociter_variable_impact"}),  # type: ignore[arg-type]
        )
        is None
    )


def test_trihoraire_with_a_band_formula_unreadable_keeps_its_printed_bands() -> None:
    """A card whose indicative rates parse but one band's formula does not is
    billed on the printed bands for the whole month rather than on two
    formulas and a hole: the flag is only set when all three pairs are read."""
    from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg

    raw = fixture_text("cociter_vai_2609.pdf").replace(
        "(0,08 x BELIX + 5) + 6% TVA", "(0,08 x BELIX + 5) TVAC"
    )
    snap = parse_snapshot(raw, "cociter_variable_impact", "test://vai", "2026-09")
    energy = snap.energy
    assert isinstance(energy, ImpactRates)
    assert energy.medium == pytest.approx(0.162663)
    assert energy.medium_factor is None
    assert energy.pic_factor == pytest.approx(1.06)
    assert energy.month_indexed is False
    entry = SimpleNamespace(
        data={"contract": "cociter_variable_impact", "api_key": "k"}
    )
    assert _month_indexed_leg(snap, entry) is None  # type: ignore[arg-type]


def test_a_row_printed_at_its_cap_keeps_its_formula() -> None:
    """Note (8) bills the cap once the formula passes it, and a row past it
    prints the cap. The December 2026 trihoraire card prints PIC so: "(0,1 x
    BELIX + 5) + 6% TVA 232,86 28,0900 c€/kWh 26,5 c€/kWh", the formula
    giving 29,98 and 28,09 being 26,5 x 1,06. The pair was dropped as a
    misread one is, and with it the month indexing of all three bands. The
    variable card's rows are read the same way."""
    from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg

    snap = parse_snapshot(
        fixture_text("cociter_vai_2612.pdf"),
        "cociter_variable_impact",
        "test://vai",
        "2026-12",
    )
    energy = snap.energy
    assert isinstance(energy, ImpactRates)
    assert energy.pic == pytest.approx(0.2809)
    assert energy.ceiling_pic == pytest.approx(0.265)
    assert (energy.pic_factor, energy.pic_base) == pytest.approx((1.06, 0.053))
    assert (energy.medium_factor, energy.medium_base) == pytest.approx((0.848, 0.053))
    assert (energy.eco_factor, energy.eco_base) == pytest.approx((0.636, 0.053))
    assert energy.month_indexed is True
    entry = SimpleNamespace(
        data={"contract": "cociter_variable_impact", "api_key": "k"}
    )
    assert _month_indexed_leg(snap, entry) is not None  # type: ignore[arg-type]

    # The September variable card at a BELIX of 300: its mono and peak rows
    # pass the cap, the off-peak and night ones do not.
    text = fixture_text("cociter_var_2609.pdf")
    rows = {
        "129,32 15,5809": ("300,00 28,0900", 1),
        "129,32 16,9517": ("300,00 28,0900", 1),
        "129,32 14,2101": ("300,00 25,9700", 2),
    }
    for printed, (restated, count) in rows.items():
        assert text.count(printed) == count
        text = text.replace(printed, restated)
    variable = _variable(text)
    assert _formulas(variable) == pytest.approx([0.795, 0.901, 0.689, 0.689])
    assert variable.month_indexed
    assert _printed(variable) == pytest.approx([0.2809, 0.2809, 0.2597, 0.2597])


@pytest.mark.parametrize(
    ("formula", "printed", "read"),
    [
        ("(0,1 x BELIX + 5)", "28,0900", True),
        ("(0,1 x BELIX + 5)", "26,5000", True),
        ("(0,1 x BELIX + 5)", "28,5000", False),
        ("(0,09 x BELIX + 5)", "28,0900", False),
    ],
)
def test_a_row_is_read_at_its_cap_only_past_it(
    formula: str, printed: str, read: bool
) -> None:
    """A row's price is the cap, as the column prints it or grossed by the
    row's VAT, only where its formula passes that cap. A price that is
    neither the formula's nor the cap, or a formula under the cap it would
    be held to, drops the pair as before: (0,09 x 232,86 + 5) x 1,06 is
    27,51, above 26,5 and under 28,09."""
    text = fixture_text("cociter_vai_2612.pdf")
    row = "(0,1 x BELIX + 5) + 6% TVA 232,86 28,0900 c€/kWh 26,5 c€/kWh"
    assert text.count(row) == 1
    changed = text.replace(
        row, f"{formula} + 6% TVA 232,86 {printed} c€/kWh 26,5 c€/kWh"
    )
    energy = parse_snapshot(
        changed, "cociter_variable_impact", "test://vai", "2026-12"
    ).energy
    assert isinstance(energy, ImpactRates)
    assert (energy.pic_factor is not None) is read
    assert energy.month_indexed is read
    assert energy.pic == pytest.approx(float(printed.replace(",", ".")) / 100)


_BOX = "(en c€/kWh)"
_FOOTNOTE = "Il est exprimé en €/MWh."


def _variable(text: str) -> VariableRates:
    energy = parse_snapshot(text, "cociter_variable", "test://var", "2026-09").energy
    assert isinstance(energy, VariableRates)
    return energy


def _formulas(energy: VariableRates) -> list[float | None]:
    return [
        energy.formula_factor,
        energy.formula_factor_peak,
        energy.formula_factor_offpeak,
        energy.formula_factor_exclusive_night,
    ]


def _printed(energy: VariableRates) -> list[float | None]:
    return [energy.current, energy.peak, energy.offpeak, energy.exclusive_night]


@pytest.mark.parametrize(
    ("statement", "restated"),
    [
        (_BOX, "(en €/MWh)"),
        (_BOX, ""),
        (_FOOTNOTE, "Il est exprimé en c€/kWh."),
        (_FOOTNOTE, ""),
    ],
)
def test_a_formula_in_units_the_card_no_longer_states_is_not_read(
    statement: str, restated: str
) -> None:
    """The formulas are scaled as c€/kWh on a BELIX in €/MWh, the units the
    box above the table and the footnote under it state. A card restating
    either, or no longer stating it, keeps its printed rates and drops every
    formula, as a card whose formulas do not read does, and its BELIX settles
    nothing."""
    text = fixture_text("cociter_var_2609.pdf")
    assert text.count(statement) == 1
    card = _variable(text)
    assert _formulas(card) == pytest.approx([0.795, 0.901, 0.689, 0.689])
    assert card.month_indexed
    assert published_belix(text) == (date(2026, 8, 1), pytest.approx(0.12932))
    changed = text.replace(statement, restated)
    energy = _variable(changed)
    assert _formulas(energy) == [None] * 4
    assert energy.formula is None
    assert not energy.month_indexed
    assert _printed(energy) == pytest.approx(_printed(card))
    if statement == _FOOTNOTE:
        assert not belix_in_eur_per_mwh(changed)
        assert published_belix(changed) is None


def test_a_dynamic_formula_in_units_the_card_no_longer_states_is_refused() -> None:
    """The dynamic card prints no price for its formula, so the box is the
    only statement of its unit, and a card restating it, or no longer
    stating it, is refused as one whose formula does not read is."""
    text = fixture_text("cociter_dyn_2604.pdf")
    assert text.count(_BOX) == 1
    snap = parse_snapshot(text, "cociter_dynamic", "test://dyn", "2026-04")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.0918)
    with pytest.raises(ExtractorError, match="dynamic formula in €/MWh, expected"):
        parse_snapshot(
            text.replace(_BOX, "(en €/MWh)"), "cociter_dynamic", "test://dyn", "2026-04"
        )
    with pytest.raises(ExtractorError, match="dynamic formula in no stated unit"):
        parse_snapshot(
            text.replace(_BOX, ""), "cociter_dynamic", "test://dyn", "2026-04"
        )


@pytest.mark.parametrize("restated", ["c€/kWh.", ""])
def test_a_belpex_the_notes_no_longer_state_in_eur_per_mwh_is_refused(
    restated: str,
) -> None:
    """The dynamic and feed-in formulas multiply a BELPEX in €/MWh, which
    only the notes state, "Les cotations ... BELPEX sont exprimées en
    €/MWh." A card restating it, or no longer stating it, is refused, as one
    whose formula does not read is. A card moving its BELPEX to c€/kWh with
    the factor to match leaves the box above the formula true, and the
    factor would bill ten times out. pypdf 6 prints the variable card's
    index BEL PEX and 7 BELPEX: each is read."""
    dynamic = fixture_text("cociter_dyn_2604.pdf")
    note = "BELPEX sont exprimées en €/MWh."
    assert dynamic.count(note) == 1
    snap = parse_snapshot(dynamic, "cociter_dynamic", "test://dyn", "2026-04")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.0918)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.97)
    shown = restated.rstrip(".") or "no stated unit"
    changed = dynamic.replace(note, f"BELPEX sont exprimées en {restated}")
    with pytest.raises(ExtractorError, match=f"dynamic formula on a BELPEX in {shown}"):
        parse_snapshot(changed, "cociter_dynamic", "test://dyn", "2026-04")
    variable = fixture_text("cociter_var_2609.pdf")
    notes = [f"{index} sont exprimées en €/MWh." for index in ("BEL PEX", "BELPEX")]
    (rendered,) = (note for note in notes if note in variable)
    assert variable.count(rendered) == 1
    for note in notes:
        card = variable.replace(rendered, note)
        assert cociter_mod._extract_injection(card).factor == pytest.approx(0.97)
        changed = card.replace(note, note.replace("€/MWh.", restated))
        with pytest.raises(
            ExtractorError, match=f"injection formula on a BELPEX in {shown}"
        ):
            cociter_mod._extract_injection(changed)


def test_a_dynamic_formula_restated_with_its_belpex_is_refused() -> None:
    """The dynamic factor moved to a BELPEX in c€/kWh, and the notes with it,
    under the same box: refused rather than billed ten times out. pypdf 6
    prints the index QUARTER HOURL Y BELPEX and 7 QUARTER HOURLY BELPEX:
    each is read."""
    text = fixture_text("cociter_dyn_2604.pdf")
    indices = ("QUARTER HOURL Y", "QUARTER HOURLY")
    formulas = [f"(0,103 x {index} BELPEX + 3)" for index in indices]
    (rendered,) = (formula for formula in formulas if formula in text)
    assert text.count(rendered) == 1
    for formula in formulas:
        changed = text.replace(rendered, formula.replace("0,103", "1,03"))
        changed = changed.replace("exprimées en €/MWh", "exprimées en c€/kWh")
        with pytest.raises(
            ExtractorError, match="dynamic formula on a BELPEX in c€/kWh"
        ):
            parse_snapshot(changed, "cociter_dynamic", "test://dyn", "2026-04")


def test_a_belix_restated_with_its_factors_is_not_read() -> None:
    """Every row prints its rate at the BELIX beside it, which the footnote
    states in €/MWh. Restated in c€/kWh on every row along with every factor,
    the footnote left as it was, each rate still comes out of its formula, so
    a BELIX that is not the size of one in €/MWh drops the formulas and
    settles nothing, as a footnote in another unit does."""
    text = fixture_text("cociter_var_2609.pdf")
    card = _variable(text)
    changed, rows = re.subn(
        r"\(0,0(\d+) x BELIX \+ 5\) \+ 6% TVA 129,32 ",
        r"(0,\1 x BELIX + 5) + 6% TVA 12,932 ",
        text,
    )
    assert rows == 4
    assert "(0,75 x BELIX + 5) + 6% TVA 12,932 15,5809 c€/kWh" in changed
    energy = _variable(changed)
    assert _formulas(energy) == [None] * 4
    assert not energy.month_indexed
    assert _printed(energy) == pytest.approx(_printed(card))
    assert published_belix(changed) is None


def test_a_rate_printed_in_another_unit_is_not_billed_as_the_cap() -> None:
    """A row's rate is the figure after its BELIX, in the c€/kWh printed one
    space after it. Read as the row's first figure in c€/kWh, a rate restated
    in another unit was passed over for the "Prix maximum" column, and the
    cap billed. A mono or trihoraire rate in another unit now refuses the
    card, and another variable row is left out with its formula."""
    text = fixture_text("cociter_var_2609.pdf")
    mono = "15,5809 c€/kWh"
    peak = "16,9517 c€/kWh"
    assert text.count(mono) == 1 and text.count(peak) == 1
    with pytest.raises(ExtractorError, match="monohoraire indicative rate in €/MWh"):
        _variable(text.replace(mono, "15,5809 €/MWh"))
    energy = _variable(text.replace(peak, "16,9517 €/MWh"))
    assert energy.peak is None
    assert energy.formula_factor_peak is None
    assert energy.current == pytest.approx(0.155809)
    assert energy.formula_factor == pytest.approx(0.795)
    trihoraire = fixture_text("cociter_vai_2609.pdf")
    medium = "16,2663 c€/kWh"
    assert trihoraire.count(medium) == 1
    with pytest.raises(ExtractorError, match="trihoraire medium indicative rate in"):
        parse_snapshot(
            trihoraire.replace(medium, "162,663 €/MWh"),
            "cociter_variable_impact",
            "test://vai",
            "2026-09",
        )


@pytest.mark.parametrize(
    ("printed", "restated"),
    [
        ("(0,075 x BELIX + 5)", "(0,75 x BELIX + 50)"),
        ("(0,075 x BELIX + 5)", "(0,75 x BELIX + 5)"),
        ("(0,075 x BELIX + 5)", "(0,075 x BELIX + 50)"),
    ],
)
def test_a_formula_restated_under_the_same_box_is_not_read(
    printed: str, restated: str
) -> None:
    """Restated with the box left as it was, a formula still states c€/kWh,
    and read on that scale (0,75 x BELIX + 50) would bill 1,56 EUR/kWh where
    the row prints 0,16. Every row prints the BELIX and the rate the formula
    gives at it, so a formula that does not give it back is dropped as an
    unreadable one is, and the printed rate bills."""
    text = fixture_text("cociter_var_2609.pdf")
    assert text.count(printed) == 1
    energy = _variable(text.replace(printed, restated))
    assert energy.formula_factor is None
    assert energy.formula is None
    assert not energy.month_indexed
    assert energy.current == pytest.approx(0.155809)
    assert energy.formula_factor_peak == pytest.approx(0.901)
    trihoraire = fixture_text("cociter_vai_2609.pdf")
    pic = "(0,1 x BELIX + 5)"
    assert trihoraire.count(pic) == 1
    snap = parse_snapshot(
        trihoraire.replace(pic, "(1 x BELIX + 50)"),
        "cociter_variable_impact",
        "test://vai",
        "2026-09",
    )
    assert isinstance(snap.energy, ImpactRates)
    assert snap.energy.pic_factor is None
    assert snap.energy.pic == pytest.approx(0.190079)
    assert not snap.energy.month_indexed


@pytest.mark.parametrize(
    ("rate", "read"), [("15,5809", True), ("15,5810", True), ("15,5814", False)]
)
def test_a_rate_is_given_back_within_its_rounding(rate: str, read: bool) -> None:
    """The rates are the formulas at the BELIX, rounded to four decimals:
    (0,075 x 129,32 + 5) x 1,06 is 15,58094. Every archived row is within
    4,7e-6 of its price and the formula is kept within 2e-5, 3,1e-4 c€/kWh
    here: a rate one in its last decimal further than printed still reads,
    one five further does not."""
    text = fixture_text("cociter_var_2609.pdf")
    printed = "15,5809 c€/kWh"
    assert text.count(printed) == 1
    energy = _variable(text.replace(printed, f"{rate} c€/kWh"))
    assert (energy.formula_factor is not None) is read
    assert energy.current == pytest.approx(float(rate.replace(",", ".")) / 100)


def _quietly(read: Callable[[], object]) -> Callable[[], None]:
    """``read``, whatever it makes of a card it cannot parse."""

    def call() -> None:
        with contextlib.suppress(ExtractorError):
            read()

    return call


# Card text a host could serve instead, about 100,000 characters each, on
# which a pattern was tried again from every place it could start: a line of
# meter labels with no formula after them, a long number where a row, the
# standing charge or the forfait expects its figure, blank lines or blanks
# where a unit or a heading follows, a line of headings without the rows
# under them, feed-in lead-ins and meter labels with no formula, "x BELIX"
# with no bracket after it (200,000 for a line of the names, which cost the
# old pattern under 2 s at 100,000 on a fast machine), and a listing of
# family prefixes.
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(
            lambda: cociter_mod._belix_band_coefficients("Heures creuses " * 7_000),
            id="belix rows",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_energy(
                    "1,00 €/an TVAC\nCompteur monohoraire 0,0 c€/kW" + "0" * 100_000,
                    "cociter_variable",
                )
            ),
            id="indicative",
        ),
        pytest.param(
            lambda: cociter_mod._price_ceilings(
                "Heures pleines 0,0 c€/kWh 0,0 c€/kW" + "0" * 100_000,
                cociter_mod._VARIABLE_CEILING_ROWS,
            ),
            id="ceiling",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_energy(
                    "0" * 100_000 + " €/an", "cociter_dynamic"
                )
            ),
            id="standing charge",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_energy(
                    "1,0 €/an" + "\n" * 100_000, "cociter_dynamic"
                )
            ),
            id="standing charge unit",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_supplier_prosumer(
                    "0" * 100_000 + " €/kVA/an", "cociter_variable"
                )
            ),
            id="forfait",
        ),
        pytest.param(
            _quietly(lambda: cociter_mod._extract_taxes(" " * 100_000)),
            id="renewables",
        ),
        pytest.param(
            _quietly(lambda: cociter_mod._extract_taxes("Cotisation énergie " * 5_300)),
            id="taxes",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_transport(
                    "Tarifs de transport TVAC " * 4_000
                )
            ),
            id="transport",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_injection(
                    "Le prix de l'injection Compteur " * 3_000
                )
            ),
            id="injection lead-ins",
        ),
        pytest.param(
            _quietly(lambda: cociter_mod._extract_injection("Compteur " * 11_000)),
            id="injection labels",
        ),
        pytest.param(
            lambda: published_belix("x BELIX" + " " * 100_000), id="belix blanks"
        ),
        pytest.param(lambda: published_belix("x BELIX " * 25_000), id="belix names"),
        pytest.param(
            lambda: belix_in_eur_per_mwh(
                "x BELIX) + 6% TVA 1 " + "Il est exprimé en " * 6_000
            ),
            id="belix unit",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_energy(
                    "1,00 €/an TVAC\nCompteur SMR3 (0,1 x 15 MIN BELPEX + 3) + 6% TVA "
                    + "Coût de l’énergie proportionnel à la consommation (en " * 3_000,
                    "cociter_dynamic",
                )
            ),
            id="formula unit",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_energy(
                    "1,00 €/an TVAC\nCompteur monohoraire 1 1" + "0" * 100_000,
                    "cociter_variable",
                )
            ),
            id="rate unit",
        ),
        pytest.param(
            _quietly(
                lambda: cociter_mod._extract_injection(
                    "Compteur (0,1 x BELPEX - 1) "
                    + "BEL PEX sont exprimées en " * 4_000
                )
            ),
            id="belpex unit",
        ),
        pytest.param(
            lambda: asyncio.run(cociter_mod.discover(make_text_session("RC" * 50_000))),
            id="listing",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[], object],
) -> None:
    started = time.perf_counter()
    read()
    assert time.perf_counter() - started < 2.0
