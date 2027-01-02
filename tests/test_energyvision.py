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

"""Fixture-based tests for the EnergyVision extractor."""

from __future__ import annotations

import re
import time
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from custom_components.be_electricity_prices import snapshot_resolve
from custom_components.be_electricity_prices.compare_inputs import _quote_entry
from custom_components.be_electricity_prices.const import (
    DSO_AIEG,
    DSO_AIESH,
    DSO_ORES,
    DSO_RESA,
    DSO_REW,
    DSO_SIBELGA,
    FLUVIUS_KEYS,
    WELCOME_CREDIT_ANNIVERSARY,
    WELCOME_CREDIT_PRO_RATA,
)
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    _energyvision_cards,
    _energyvision_overlays,
    _energyvision_wallonia,
    energyvision,
)
from custom_components.be_electricity_prices.providers._energyvision_contracts import (
    _BRUSOL_GRS_URL,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    SpotMonthlyRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.energyvision import (
    DISCOVER_IDS,
    parse_snapshot,
)
from tests import fixture_text

_DYNAMIC = "energyvision_dynamic"
_FIXED = "energyvision_fixed_3y"
_FIXED_5Y = "energyvision_fixed_5y"
_FIXED_WAL = "energyvision_fixed_1y"


def _dyn_text() -> str:
    return fixture_text("energyvision_dynamic_jul.pdf", layout=True)


def _fixed_text() -> str:
    return fixture_text("energyvision_fixed_3y_jul.pdf", layout=True)


def _dyn() -> SupplierSnapshot:
    return parse_snapshot(_DYNAMIC, _dyn_text(), "test://ev-dynamic-jul")


def _fixed() -> SupplierSnapshot:
    return parse_snapshot(
        _FIXED, _fixed_text(), "test://ev-fixed-jul", region="flanders"
    )


class _Card(str):
    """A stand-in for a parsed card, named for what it was read from, whose
    network table prints every area of every region."""

    dsos = dict.fromkeys(
        (*FLUVIUS_KEYS, DSO_SIBELGA, DSO_AIEG, DSO_AIESH, DSO_ORES, DSO_RESA, DSO_REW)
    )


def _wal_text() -> str:
    return fixture_text("energyvision_fixed_1y_wal_jul.pdf", layout=True)


def _wal() -> SupplierSnapshot:
    return parse_snapshot(_FIXED_WAL, _wal_text(), "test://ev-wal-jul")


def _wal_aug_text() -> str:
    """The August 2026 card: EnergyVision deleted the whole supplements
    sub-block (energy contribution + connection fee) and replaced the
    four-tier excise table with one flat "Accise speciale" row."""
    return fixture_text("energyvision_fixed_1y_wal_aug.pdf", layout=True)


def _wal_aug() -> SupplierSnapshot:
    return parse_snapshot(_FIXED_WAL, _wal_aug_text(), "test://ev-wal-aug")


_TIERED_1800 = "energyvision_tiered_1800"
_TIERED_VI3 = "energyvision_fixed_injection_3y"
_TIERED_LP = "energyvision_laadpunt"
_TIERED_GGS = "energyvision_goedkope_groene_stroom"


def _tiered(
    contract_id: str, fixture: str, region: str = "flanders"
) -> SupplierSnapshot:
    return parse_snapshot(
        contract_id,
        fixture_text(fixture, layout=True),
        f"test://{contract_id}",
        region=region,
    )


def _tiered_1800() -> SupplierSnapshot:
    return _tiered(_TIERED_1800, "energyvision_tiered_1800_sep.pdf")


def _bxl_1800() -> SupplierSnapshot:
    """The Brussels twin of the 1.800 kWh card, published as Brusol."""
    return _tiered(
        _TIERED_1800, "energyvision_tiered_1800_bxl_sep.pdf", region="brussels"
    )


# ---- dynamic card (GSDYN) ---------------------------------------------------


def test_dynamic_energy_is_quarter_hourly() -> None:
    """The card indexes 'op kwartierbasis' on the EPEX day-ahead 15-min curve."""
    snap = _dyn()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is True


def test_dynamic_energy_factor() -> None:
    """1,05 x Belpex + 15 EUR/MWh, Belpex in EUR/MWh => factor = 1,05 * 1,06.

    The coefficient is a dimensionless Belpex multiplier (Bolt axis), so it is
    NOT scaled by ten the way Frank's cents-output coefficient is.
    """
    snap = _dyn()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.05 * 1.06)


def test_dynamic_energy_base() -> None:
    """base = 15 EUR/MWh => 0,015 EUR/kWh, times the 1,06 VAT multiplier."""
    snap = _dyn()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.base == pytest.approx(15.0 / 1000.0 * 1.06)


def test_dynamic_yearly_fixed_fee() -> None:
    """Vaste vergoeding 50 EUR/jaar, carried through unscaled."""
    snap = _dyn()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(50.0)


def test_dynamic_injection_factor_is_one() -> None:
    """1 x Belpex - 15 EUR/MWh, VAT-exempt => factor exactly 1,0."""
    snap = _dyn()
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)


def test_dynamic_injection_base() -> None:
    """base = -15 EUR/MWh => -0,015 EUR/kWh (no VAT)."""
    snap = _dyn()
    assert snap.injection is not None
    assert snap.injection.base == pytest.approx(-15.0 / 1000.0)


def test_dynamic_injection_current_is_none() -> None:
    """Spot-indexed injection: priced off the live spot, no monthly indicative."""
    snap = _dyn()
    assert snap.injection is not None
    assert snap.injection.current is None


# ---- fixed card (GS3JV) -----------------------------------------------------


def test_fixed_energy_is_fixed_rates() -> None:
    snap = _fixed()
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(13.57 / 100.0)


def test_the_november_2026_fixed_card_drops_tarief_from_its_energy_row() -> None:
    """From November 2026 the 3-year card prints "Groene stroom - vast 18,40
    €cent/kWh" where every card before printed "vast tarief", and the parser
    refused it. It reads now, and the rest of the card with it."""
    snap = parse_snapshot(
        _FIXED,
        fixture_text("energyvision_fixed_3y_nov.pdf", layout=True),
        "test://ev-fixed-nov",
        region="flanders",
    )
    assert snap.publication_label == "november 2026"
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.184)
    assert snap.energy.yearly_fixed_fee == pytest.approx(75.0)
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0413)
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-0.015)
    assert inj.minimum == pytest.approx(0.01)
    assert inj.spp_indexed is True
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


def test_fixed_yearly_fixed_fee() -> None:
    """Vaste vergoeding 75 EUR/jaar on the 3-year fixed card."""
    snap = _fixed()
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(75.0)


def test_fixed_injection_carries_the_spp_formula() -> None:
    """The card's "0,6 x Belpex-SPP-M - 15 EUR/MWh" is surfaced as month
    coefficients, with the printed 2,07 c€/kWh kept as the fallback for a
    month whose index is not published yet."""
    snap = _fixed()
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(2.07 / 100.0)
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-15.0 / 1000.0)
    assert inj.spp_indexed is True
    assert inj.formula == "0,6 x Belpex-SPP-M - 15 EUR/MWh"


def test_fixed_injection_guarantee_is_parsed() -> None:
    """ "Als de berekening van onze formule lager zou uitkomen dan 1 EURcent
    /kWh, dan garanderen wij in elk geval 1 EURcent/kWh." Parsed off the card,
    not hardcoded, and it is a floor above zero rather than a zero clamp."""
    snap = _fixed()
    inj = snap.injection
    assert inj is not None
    assert inj.minimum == pytest.approx(0.01)
    assert inj.floor_at_zero is False


def test_fixed_injection_is_never_priced_per_hour() -> None:
    """Month coefficients on a flat-energy card. If the engine read them as an
    hourly formula the credit would follow the current slot's spot, which is
    the mis-credit the spp_indexed flag exists to prevent."""
    from custom_components.be_electricity_prices.injection import (
        _injection_is_spot_formula,
    )

    snap = _fixed()
    assert snap.injection is not None
    assert _injection_is_spot_formula(snap.injection, snap.energy) is False


def test_fixed_injection_resolves_the_delivery_month() -> None:
    """April 2026's Belpex-SPP-M settled far below the July card's printed
    figure, and low enough that the 1 c€/kWh guarantee binds."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
        _compute_injection_price,
        _injection_needs_month_spot,
    )

    snap = _fixed()
    entry = SimpleNamespace(data={"solar_regime": "injection"})
    assert _injection_needs_month_spot(snap, entry) is True  # type: ignore[arg-type]

    july = _bake_monthly_injection(snap, 0.063445)
    assert _compute_injection_price(july, entry, {}) == pytest.approx(  # type: ignore[arg-type]
        0.6 * 0.063445 - 0.015
    )
    # April resolves to 0,25 c€/kWh, so the guarantee lifts it to 1,00.
    april = _bake_monthly_injection(snap, 0.029166)
    assert _compute_injection_price(april, entry, {}) == pytest.approx(0.01)  # type: ignore[arg-type]


# ---- shared DSO + tax blocks (identical on both cards) ----------------------


@pytest.mark.parametrize("snap_fn", [_dyn, _fixed])
def test_dsos_cover_all_eight_fluvius_subareas(snap_fn) -> None:  # type: ignore[no-untyped-def]
    assert set(snap_fn().dsos) == set(FLUVIUS_KEYS)


def _without_limburg() -> str:
    lines = _dyn_text().splitlines()
    kept = [line for line in lines if "FLUVIUS LIMBURG" not in line]
    assert len(kept) < len(lines)
    return "\n".join(kept)


def _without_resa() -> str:
    lines = _wal_text().splitlines()
    kept = [line for line in lines if not line.startswith("TECTEO RESA")]
    assert len(kept) < len(lines)
    return "\n".join(kept)


@pytest.mark.parametrize(
    ("contract_id", "region", "text", "missing"),
    [
        (_DYNAMIC, "flanders", _without_limburg, "fluvius_limburg"),
        (_FIXED_WAL, "wallonia", _without_resa, "resa"),
    ],
)
async def test_a_live_card_missing_a_dso_row_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    contract_id: str,
    region: str,
    text: Any,
    missing: str,
) -> None:
    """A partial table used to be adopted, persisted and shared: the entry on
    the missing area then hit a KeyError on every tick with no Repairs card,
    while the last good card was gone from the cache. Both of this
    supplier's tables leave the area out, and the live card is refused for
    it."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    short = text()
    snap = parse_snapshot(contract_id, short, "test://ev", region=region)
    assert missing not in snap.dsos and len(snap.dsos) > 1

    async def current(*_args: Any) -> tuple[str, None]:
        return "test://ev", None

    async def read(_session: Any, _url: str) -> str:
        return short

    monkeypatch.setattr(ev, "_current_upload", current)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", read)
    with pytest.raises(
        ExtractorError, match=rf"DSO rows not found for \['{missing}'\]"
    ):
        await ev.fetch(None, contract_id, region)  # type: ignore[arg-type]


async def test_a_past_month_keeps_a_short_network_table(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A past month's card is what the month is billed on, so a table short
    of an area keeps the card; the month cache bills the missing area on the
    nearest card printing it. The reader refused it, and the month fell back
    to today's card for every area. As the running month's card it is
    refused, as ``fetch`` refuses it."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    async def uploads(_session: Any, url: str, _first: date) -> list[str]:
        return [url]

    async def read(_session: Any, _url: str) -> str:
        return _without_limburg()

    monkeypatch.setattr(ev, "_uploads_newest_first", uploads)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", read)
    freezer.move_to("2026-10-16 12:00:00+02:00")
    snap = await ev.fetch_for_month(
        None,  # type: ignore[arg-type]
        _DYNAMIC,
        "flanders",
        date(2026, 7, 1),
    )
    assert snap is not None
    assert set(snap.dsos) == FLUVIUS_KEYS - {"fluvius_limburg"}
    freezer.move_to("2026-07-20 12:00:00+02:00")
    assert (
        await ev.fetch_for_month(
            None,  # type: ignore[arg-type]
            _DYNAMIC,
            "flanders",
            date(2026, 7, 1),
        )
        is None
    )


def test_dso_antwerpen_digital_meter_columns() -> None:
    """Antwerpen digital meter: cap 52,3679 EUR/kW/yr, kWh 5,35329 c€,
    excl-nacht 4,81301 c€, databeheer 18,92 EUR/yr (maximumtarief ignored)."""
    a = _dyn().dsos["fluvius_antwerpen"]
    assert a.capacity_eur_per_kw_year == pytest.approx(52.3679)
    assert a.distribution_single == pytest.approx(5.35329 / 100.0)
    assert a.distribution_exclusive_night == pytest.approx(4.81301 / 100.0)
    assert a.data_management_per_year == pytest.approx(18.92)


def test_dso_kempen_maps_to_iveka() -> None:
    """'FLUVIUS KEMPEN' is the Iveka sub-area."""
    assert _dyn().dsos["fluvius_iveka"].capacity_eur_per_kw_year == pytest.approx(
        59.5794
    )


def test_dso_midden_vlaanderen_maps_to_intergem() -> None:
    assert _dyn().dsos["fluvius_intergem"].distribution_single == pytest.approx(
        5.27945 / 100.0
    )


def test_dso_transport_is_zero() -> None:
    for overlay in _dyn().dsos.values():
        assert overlay.transport == 0.0


def test_taxes_federal_excise() -> None:
    assert _dyn().taxes.federal_excise == pytest.approx(5.03288 / 100.0)


def test_taxes_energy_contribution() -> None:
    assert _dyn().taxes.energy_contribution == pytest.approx(0.20417 / 100.0)


def test_taxes_flanders_renewables_combined_gsc_wkc() -> None:
    """GSC + WKC print as a single combined 1,554 c€/kWh."""
    assert _dyn().taxes.flanders_renewables == pytest.approx(1.554 / 100.0)


def test_taxes_energy_fund_domiciled_zero() -> None:
    """Standard residential is domiciled (0 EUR/month), not the 10,07 row."""
    assert _dyn().taxes.energy_fund_eur_per_month == pytest.approx(0.0)


def test_taxes_vat_rate_zero() -> None:
    """The energy leg is pre-scaled to VAT-inclusive, so vat_rate stays 0.0."""
    assert _dyn().taxes.vat_rate == 0.0


# ---- metadata ---------------------------------------------------------------


def test_publication_label_and_valid_until() -> None:
    snap = _dyn()
    assert snap.publication_label == "juli 2026"
    assert snap.valid_until == date(2026, 7, 31)


def test_dot_decimal_render_matches_comma() -> None:
    # A dot-decimal PDF re-render must extract identical values, not truncate a
    # mandatory value to its integer part as a comma-only regex would.
    comma = _dyn()
    dot = parse_snapshot(_DYNAMIC, _dyn_text().replace(",", "."), "test://ev")
    assert isinstance(comma.energy, DynamicRates)
    assert isinstance(dot.energy, DynamicRates)
    assert dot.energy.factor == pytest.approx(comma.energy.factor)
    assert dot.energy.base == pytest.approx(comma.energy.base)
    assert dot.taxes.federal_excise == pytest.approx(comma.taxes.federal_excise)
    assert dot.injection is not None and comma.injection is not None
    assert dot.injection.base == pytest.approx(comma.injection.base)


# ---- loud-fail contract -----------------------------------------------------


def test_missing_fee_is_fatal() -> None:
    text = _dyn_text().replace("Vaste vergoeding", "XXX")
    with pytest.raises(ExtractorError, match="vaste vergoeding"):
        parse_snapshot(_DYNAMIC, text, "test://ev")


def test_missing_gsc_wkc_is_fatal() -> None:
    text = _dyn_text().replace("GSC en WKC", "XXX")
    # The shared Flemish helper names the row it lost, where this extractor
    # used to report "tax block" for a missing excise and a missing GSC alike.
    with pytest.raises(ExtractorError, match="GSC/WKK"):
        parse_snapshot(_DYNAMIC, text, "test://ev")


def test_missing_dynamic_injection_is_fatal() -> None:
    # Every dynamic card prints the injectietarief formula; a miss must raise
    # rather than silently zero the solar feed-in credit.
    text = _dyn_text().replace("injectietarief", "XXX")
    with pytest.raises(ExtractorError, match="injectie"):
        parse_snapshot(_DYNAMIC, text, "test://ev")


def test_missing_fixed_energy_is_fatal() -> None:
    text = _fixed_text().replace("vast tarief", "XXX")
    with pytest.raises(ExtractorError, match="fixed energy"):
        parse_snapshot(_FIXED, text, "test://ev", region="flanders")


# ---- registration -----------------------------------------------------------


def test_energyvision_is_registered() -> None:
    assert "energyvision" in EXTRACTORS
    assert EXTRACTORS["energyvision"].label == "EnergyVision"
    contract_ids = {c.id for c in EXTRACTORS["energyvision"].contracts}
    assert contract_ids == {
        _DYNAMIC,
        _FIXED,
        _FIXED_5Y,
        _FIXED_WAL,
        _TIERED_1800,
        _TIERED_VI3,
        _TIERED_LP,
        _TIERED_GGS,
        "energyvision_groene_stroom",
        "energyvision_goedkope_stroom",
    }


def test_each_contract_is_offered_exactly_where_a_card_exists() -> None:
    # A contract is never offered in a region whose card does not exist, and
    # never withheld from one that has it: GS1800V is published for Flanders
    # and Wallonia on energyvision.be and for Brussels, as Brusol, on
    # brusol.be.
    regions = {c.id: c.regions for c in EXTRACTORS["energyvision"].contracts}
    assert regions[_DYNAMIC] == frozenset({"flanders"})
    assert regions[_FIXED] == frozenset({"flanders", "wallonia"})
    assert regions[_FIXED_5Y] == frozenset({"flanders", "wallonia"})
    assert regions[_FIXED_WAL] == frozenset({"wallonia"})
    assert regions[_TIERED_1800] == frozenset({"flanders", "wallonia", "brussels"})
    for tiered in (_TIERED_VI3, _TIERED_LP, _TIERED_GGS):
        assert regions[tiered] == frozenset({"flanders"})


def test_contract_kinds() -> None:
    kinds = {c.id: c.kind for c in EXTRACTORS["energyvision"].contracts}
    assert kinds[_DYNAMIC] == "dynamic"
    assert kinds[_FIXED] == "fixed"
    assert kinds[_FIXED_5Y] == "fixed"
    assert kinds[_FIXED_WAL] == "fixed"
    # The tiered range settles on a monthly index once the tranche is spent,
    # so the flow collects the ENTSO-E key the way it does for a dynamic card.
    for tiered in (_TIERED_1800, _TIERED_VI3, _TIERED_LP, _TIERED_GGS):
        assert kinds[tiered] == "spot_monthly"


def test_discover_ids_superset_of_supported() -> None:
    """The codes the listing names now: GS5JV came in November 2026, and
    GS1JV, ended with October, is no longer listed."""
    assert {"GSDYN", "GS3JV", "GS5JV"} <= DISCOVER_IDS
    assert "GS1JV" not in DISCOVER_IDS


def test_the_walloon_1_year_fixed_product_is_withdrawn_in_november_2026() -> None:
    """EnergyVision's listing ends it with October 2026, when the 3-year and
    5-year products came to Wallonia: households on it keep its last card and
    the setup offers it marked withdrawn. The original Goedkope stroom is the
    only other one, from October 2025."""
    withdrawn = {c.id: c.withdrawn for c in EXTRACTORS["energyvision"].contracts}
    assert withdrawn[_FIXED_WAL] == date(2026, 11, 1)
    assert {key for key, day in withdrawn.items() if day is not None} == {
        _FIXED_WAL,
        "energyvision_goedkope_stroom",
    }


@pytest.mark.parametrize(
    ("contract", "region", "fixture", "price", "fee", "areas"),
    [
        (_FIXED, "wallonia", "energyvision_fixed_3y_wal_nov.pdf", 0.184, 95.0, 5),
        (_FIXED_5Y, "flanders", "energyvision_fixed_5y_nov.pdf", 0.169, 75.0, 8),
        (_FIXED_5Y, "wallonia", "energyvision_fixed_5y_wal_nov.pdf", 0.169, 95.0, 5),
    ],
)
def test_the_fixed_cards_new_in_november_2026_read(
    contract: str, region: str, fixture: str, price: float, fee: float, areas: int
) -> None:
    """The 3-year product's Walloon card and the 5-year product's two, all
    from November 2026, read with the readers of the cards before them: the
    price, the standing charge, the solar-weighted feed-in formula with its
    1 c€ minimum and every area of the region."""
    snap = parse_snapshot(
        contract,
        fixture_text(fixture, layout=True),
        f"test://{fixture}",
        region=region,
    )
    assert snap.valid_until == date(2026, 11, 30)
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(price)
    assert snap.energy.yearly_fixed_fee == pytest.approx(fee)
    inj = snap.injection
    assert inj is not None and inj.spp_indexed is True
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-0.015)
    assert inj.minimum == pytest.approx(0.01)
    assert len(snap.dsos) == areas


# ---- Wallonia fixed card (GS1JV) --------------------------------------------


def test_wallonia_card_publication_metadata() -> None:
    snap = _wal()
    assert snap.supplier == "energyvision"
    assert snap.contract == _FIXED_WAL
    # French card: "Carte tarifaire juillet 2026". The label regex uses \w
    # rather than [A-Za-z] so the accented months (fevrier, aout, decembre)
    # do not silently blank it.
    assert snap.publication_label == "juillet 2026"
    assert snap.valid_until == date(2026, 7, 31)


def test_wallonia_energy_is_one_flat_vat_inclusive_rate() -> None:
    """The card prints a single "Electricite verte - tarif fixe" rate: no
    bi-horaire or exclusive-night energy price (those words appear only as
    DSO-table column headers), so every meter type bills `single`."""
    snap = _wal()
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1357)
    assert snap.energy.peak is None
    assert snap.energy.offpeak is None
    assert snap.energy.exclusive_night is None
    # "Frais fixes 75 EUR/an", used as printed (TVAC).
    assert snap.energy.yearly_fixed_fee == pytest.approx(75.0)


def test_wallonia_injection_carries_the_same_spp_formula() -> None:
    """The French card states the identical formula, so the Walloon leg is
    month-indexed too and keeps its printed figure only as the fallback."""
    snap = _wal()
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0207)
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-15.0 / 1000.0)
    assert inj.spp_indexed is True
    # The guarantee is a floor above zero, so the zero clamp stays off.
    assert inj.minimum == pytest.approx(0.01)
    assert inj.floor_at_zero is False


def test_wallonia_taxes_carry_cv_and_connection_fee() -> None:
    """A Walloon card has no GSC/WKC and no Flemish energiefonds; it carries
    the CV green-certificate quota and the connection fee instead. Both are
    per-kWh, so silently zeroing either under-bills the whole contract."""
    taxes = _wal().taxes
    assert taxes.federal_excise == pytest.approx(0.0503288)
    assert taxes.energy_contribution == pytest.approx(0.0020417)
    assert taxes.wallonia_renewables == pytest.approx(0.03)
    assert taxes.region_connection_fee == pytest.approx(0.00075)
    assert taxes.flanders_renewables == 0.0
    assert taxes.energy_fund_eur_per_month == 0.0
    # Header: "Tous les prix et tarifs incluent la TVA a 6 %".
    assert taxes.vat_rate == 0.0


def test_wallonia_dsos_cover_every_walloon_key() -> None:
    snap = _wal()
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    # Seven ORES sub-areas print identical numbers and collapse onto one key;
    # Brabant Wallon is the representative row, as on the DATS 24 card.
    ores = snap.dsos["ores"]
    assert ores.distribution_single == pytest.approx(0.1198)
    assert ores.distribution_peak == pytest.approx(0.1327)
    assert ores.distribution_offpeak == pytest.approx(0.0739)
    assert ores.distribution_exclusive_night == pytest.approx(0.0739)
    assert ores.transport == pytest.approx(0.0274)
    assert ores.data_management_per_year == pytest.approx(14.10)
    assert ores.prosumer_eur_per_kva_year == pytest.approx(85.84)


def test_wallonia_impact_bands_are_not_swapped() -> None:
    """EnergyVision prints the CWaPE Impact bands cheapest-first
    (ECO | MEDIUM | PIC), the REVERSE of the DATS 24 card carrying the same
    regulated numbers. Reusing that positional mapping swaps peak and
    off-peak distribution for every Walloon Impact user, so pin the order by
    value rather than by column index."""
    ores = _wal().dsos["ores"]
    eco, medium, pic = (
        ores.distribution_eco,
        ores.distribution_medium,
        ores.distribution_pic,
    )
    assert eco is not None and medium is not None and pic is not None
    assert eco == pytest.approx(0.0509)
    assert medium == pytest.approx(0.1083)
    assert pic == pytest.approx(0.1657)
    assert eco < medium < pic


def test_wallonia_dsos_are_not_all_the_same_row() -> None:
    """Guards against a regex that anchors loosely and aligns every operator
    to the first matching row."""
    dsos = _wal().dsos
    assert dsos["aieg"].distribution_single == pytest.approx(0.1087)
    assert dsos["aiesh"].distribution_single == pytest.approx(0.1363)
    assert dsos["resa"].distribution_single == pytest.approx(0.1106)
    assert dsos["rew"].distribution_single == pytest.approx(0.1247)
    assert dsos["rew"].data_management_per_year == pytest.approx(26.44)


def test_wallonia_fee_printed_above_its_row_is_read() -> None:
    """The April to June 2026 cards print the "75" of "Frais fixes 75 €/an"
    a few points above its row, so the layout text has the figure on a line
    of its own. The card is read, standing charge included."""
    text = fixture_text("energyvision_fixed_1y_wal_apr.pdf", layout=True)
    assert re.search(r"^75\nFrais fixes €/an$", text, re.MULTILINE), (
        "the fixture stopped printing the figure above its row"
    )
    snap = parse_snapshot(_FIXED_WAL, text, "test://ev-wal-apr", region="wallonia")
    assert snap.publication_label == "avril 2026"
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(75.0)
    assert snap.energy.single == pytest.approx(0.1357)


def test_wallonia_2025_network_table_reads_without_impact_bands() -> None:
    """The November 2025 card prints the seven-column table from before the
    Impact tariff. Every area reads, column by column, with no Impact band."""
    text = fixture_text("energyvision_fixed_1y_wal_nov2025.pdf", layout=True)
    snap = parse_snapshot(_FIXED_WAL, text, "test://ev-wal-1125", region="wallonia")
    assert snap.publication_label == "novembre 2025"
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    ores = snap.dsos["ores"]
    assert ores.distribution_single == pytest.approx(0.1079)
    assert ores.distribution_peak == pytest.approx(0.1146)
    assert ores.distribution_offpeak == pytest.approx(0.0663)
    assert ores.distribution_exclusive_night == pytest.approx(0.0541)
    assert ores.transport == pytest.approx(0.0298)
    assert ores.data_management_per_year == pytest.approx(13.84)
    assert ores.prosumer_eur_per_kva_year == pytest.approx(86.96)
    assert snap.dsos["rew"].data_management_per_year == pytest.approx(28.09)
    for dso in snap.dsos.values():
        assert dso.distribution_pic is None
        assert dso.distribution_medium is None
        assert dso.distribution_eco is None


def test_wallonia_mandatory_rows_fail_loud() -> None:
    """Rows no Walloon card omits. A miss is layout drift, so raise rather
    than price a partial card. The energy contribution and the connection fee
    are deliberately absent from this list: see the two tests below."""
    for needle, match in (
        ("Électricité verte - tarif fixe", "energy price"),
        ("Injection – variable", "injection price"),
        ("Frais fixes", "frais fixes"),
        ("certificats de cogénération", "tax block"),
    ):
        text = _wal_text().replace(needle, "XXX")
        with pytest.raises(ExtractorError, match=match):
            parse_snapshot(_FIXED_WAL, text, "test://ev-wal-jul")


def test_august_card_parses_the_flat_excise() -> None:
    """The four-tier table is gone; the flat "Accise speciale" row is the
    authoritative single rate."""
    assert _wal_aug().taxes.federal_excise == pytest.approx(0.04876)


def test_august_card_reads_the_absent_contribution_as_abolished() -> None:
    """The levy went to zero on 2026-08-01 and the card drops the row, so an
    absent row is the abolished levy rather than layout drift."""
    assert _wal_aug().taxes.energy_contribution == 0.0


def test_august_card_bills_the_absent_connection_fee_as_zero_and_flags_it() -> None:
    """Wallonia still levies the fee, but EnergyVision publishes it nowhere.
    Bill 0 rather than take the contract offline, and flag it so the
    coordinator can disclose what the cost excludes."""
    taxes = _wal_aug().taxes
    assert taxes.region_connection_fee == 0.0
    assert taxes.region_connection_fee_unavailable is True


def test_august_card_still_reads_the_green_certificate_cost() -> None:
    """The one tax row that survived the rewrite."""
    assert _wal_aug().taxes.wallonia_renewables == pytest.approx(0.03)


def test_july_card_keeps_the_tiered_excise_and_the_connection_fee() -> None:
    """An older card must keep pricing off the 0-3.000 kWh tier and must not
    be flagged as missing a fee it actually prints."""
    taxes = _wal().taxes
    assert taxes.federal_excise == pytest.approx(0.0503288)
    assert taxes.energy_contribution == pytest.approx(0.0020417)
    assert taxes.region_connection_fee == pytest.approx(0.00075)
    assert taxes.region_connection_fee_unavailable is False


def test_flanders_parsers_are_not_used_for_the_walloon_card() -> None:
    """The two cards share no wording, so a Walloon card fed through the
    Dutch path must fail rather than silently produce a partial snapshot."""
    with pytest.raises(ExtractorError):
        parse_snapshot(_FIXED, _wal_text(), "test://ev-wal-jul", region="flanders")


def test_august_2026_flat_excise_replaces_the_tier_table() -> None:
    """On 2026-08-01 the federal scheme folded the separate energy
    contribution into the special excise and flattened it. EnergyVision
    made the switch a month after Engie / Mega / Eneco: its August Flemish
    card dropped both the "Verbruik tussen 0 & 3.000 kWh" tier row and the
    Energiebijdrage line, which took every Flemish contract offline."""
    from custom_components.be_electricity_prices.providers._energyvision_overlays import (
        _extract_taxes,
    )

    august = (
        "Kosten GSC en WKC geldig voor 1,554 €cent/kWh.\n"
        "Bijdrage energiefonds / toeslagen en federale accijns\n"
        "Standaard tarief gedomicilieerd: 0 €/maand\n"
        "Federale accijns (€cent/kWh)\n"
        "Bijzondere accijns 4,876 €cent/kWh\n"
    )
    taxes = _extract_taxes(august)
    assert taxes.federal_excise == pytest.approx(0.04876)
    # Row deleted because the levy is abolished, not because of drift.
    assert taxes.energy_contribution == 0.0
    assert taxes.flanders_renewables == pytest.approx(0.01554)

    # The pre-August tiered card keeps working, contribution and all.
    july = (
        "Kosten GSC en WKC geldig voor 1,554 €cent/kWh.\n"
        "Energiebijdrage 0,20417\n"
        "Verbruik tussen 0 & 3.000 kWh 5,0329\n"
    )
    taxes = _extract_taxes(july)
    assert taxes.federal_excise == pytest.approx(0.050329)
    assert taxes.energy_contribution == pytest.approx(0.0020417)


def test_missing_renewables_row_is_still_fatal() -> None:
    """Tolerating the abolished contribution must not make the whole tax
    block optional: the GSC/WKC quota cost is a per-kWh charge, so
    silently zeroing it under-bills every Flemish user."""
    from custom_components.be_electricity_prices.providers._energyvision_overlays import (
        _extract_taxes,
    )

    with pytest.raises(ExtractorError, match="GSC/WKK"):
        _extract_taxes("Bijzondere accijns 4,876 €cent/kWh\n")


# ---- tiered cards (GS1800V / GSVI3 / GSLP) ----------------------------------


def test_tiered_card_carries_the_tranche_and_the_formula() -> None:
    """The September card prints the tranche and its remainder as two rows:
    "Groene stroom (<1.800 kWh - vast tarief) 10,60 €cent/kWh" against
    "(>1.800 kWh - variabel tarief)", with footnote b indexing the remainder
    on "1,12 x Belpex-RLP-M + 20 EUR/MWh (exclusief btw)".

    Both halves are carried, not blended: which one a household pays depends
    on its yearly volume, which is entry data rather than card data."""
    snap = _tiered_1800()
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    # The bound's dot is a thousands separator; to_float would read it as 1,8.
    assert energy.tier_kwh == pytest.approx(1800.0)
    assert energy.tier_rate == pytest.approx(0.1060)
    # The formula is quoted ex-VAT against a VAT-inclusive card.
    assert energy.factor == pytest.approx(1.12 * 1.06)
    assert energy.base == pytest.approx(0.020 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(50.0)


def test_tiered_card_indexes_on_the_flanders_rlp_curve() -> None:
    """The card names "het rekenkundig gemiddelde van de
    RLP-verbruiksprofielen stroom van de verschillende distributienetbeheerders
    van Vlaanderen". Every Flemish sub-area shares one Synergrid curve, so the
    mean over them is that curve, which is the blend Energy Knights already
    bills on."""
    energy = _tiered_1800().energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.rlp_indexed is True
    assert energy.rlp_blend == "flanders"


def test_tiered_card_injection_is_spp_indexed_with_its_floor() -> None:
    """Footnote b indexes the credit on "0,6 x Belpex-SPP-M - 15 EUR/MWh" and
    condition 5 guarantees 1 €cent/kWh on a monthly basis."""
    inj = _tiered_1800().injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0278)
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-0.015)
    assert inj.spp_indexed is True
    assert inj.minimum == pytest.approx(0.01)


def test_tiered_card_keeps_the_regulated_side() -> None:
    """The tiered cards print the same Flemish net-tariff and levy tables as
    the rest of the range, so nothing about the energy shape may cost the
    snapshot its overlays."""
    snap = _tiered_1800()
    assert len(snap.dsos) == 8
    assert snap.publication_label == "september 2026"
    assert snap.taxes.flanders_renewables == pytest.approx(0.01554)
    assert snap.taxes.federal_excise == pytest.approx(0.04876)
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(52.3679)
    assert antwerpen.network_ceiling_eur_per_kwh == pytest.approx(0.3472738)


def test_the_laadpunt_card_reads_its_own_gsc_wording() -> None:
    """GSLP prints "Kosten GSC en WKC bedragen 1,554" where every sibling says
    "geldig voor". Same levy and same figure, two verbs, and pinning one of
    them lost the whole tax overlay on the other."""
    snap = _tiered(_TIERED_LP, "energyvision_laadpunt_sep.pdf")
    assert snap.taxes.flanders_renewables == pytest.approx(0.01554)
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.tier_kwh == pytest.approx(1000.0)
    assert energy.tier_rate == pytest.approx(0.0954)
    # The charging-point product carries a much larger standing charge.
    assert energy.yearly_fixed_fee == pytest.approx(410.0)


def test_the_goedkope_groene_stroom_card() -> None:
    """GGS, November 2026 as reissued (_0): the year's first 1.000 kWh at
    11,66 c/kWh, the rest on "1,12 x Belpex-RLP-M + 20 EUR/MWh", the feed-in
    on "0,6 x Belpex-SPP-M - 15 EUR/MWh" with its 1 c/kWh minimum. Footnote f
    describes a welcome credit and prints no amount, so none is granted."""
    snap = _tiered(_TIERED_GGS, "energyvision_goedkope_groene_stroom_nov.pdf")
    assert snap.publication_label == "november 2026"
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.tier_kwh == pytest.approx(1000.0)
    assert energy.tier_rate == pytest.approx(0.1166)
    assert energy.factor == pytest.approx(1.12 * 1.06)
    assert energy.base == pytest.approx(0.020 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(50.0)
    assert energy.rlp_indexed is True
    assert energy.rlp_blend == "flanders"
    # The printed 23,49 and 4,13 are worked out at the VNR's November 2026
    # year prices, 18,003 and 9,377 c/kWh.
    assert energy.factor * 0.18003 + energy.base == pytest.approx(0.2349, abs=5e-5)
    inj = snap.injection
    assert inj is not None
    assert inj.factor is not None and inj.base is not None
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-0.015)
    assert inj.factor * 0.09377 + inj.base == pytest.approx(0.0413, abs=5e-5)
    assert inj.spp_indexed is True
    assert inj.minimum == pytest.approx(0.01)
    assert snap.welcome_credit_eur is None
    assert len(snap.dsos) == 8
    assert snap.taxes.flanders_renewables == pytest.approx(0.01554)


def test_the_laadpunt_card_reads_the_levy_spelled_wkk() -> None:
    """The November 2026 card prints "Kosten GSC en WKK bedragen 1,554", the
    certificate named as in the heading above it, where October had WKC."""
    text = fixture_text("energyvision_laadpunt_nov.pdf", layout=True)
    assert "Kosten GSC en WKK bedragen 1,554" in text
    snap = _tiered(_TIERED_LP, "energyvision_laadpunt_nov.pdf")
    assert snap.publication_label == "november 2026"
    assert snap.taxes.flanders_renewables == pytest.approx(0.01554)
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.tier_kwh == pytest.approx(1000.0)
    assert energy.tier_rate == pytest.approx(0.1166)


def test_the_fixed_injection_card_prices_its_feed_in_flat() -> None:
    """GSVI3 fixes the feed-in price for the term ("Injectie - vast 4,00
    €cent/kWh") and prints no SPP formula, which is the only shape difference
    across the tiered range. It must not be left indexed on a formula the card
    does not carry."""
    snap = _tiered(_TIERED_VI3, "energyvision_vast_injectie_sep.pdf")
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.04)
    assert inj.factor is None
    assert inj.base is None
    assert inj.spp_indexed is False
    # "Het injectietarief van 4,00 EURcent/kWh ligt vast voor een bepaalde
    # duur van 3 jaar": a signing cohort keeps its own card's figure.
    assert inj.fixed_for_term is True
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.tier_kwh == pytest.approx(1000.0)
    assert energy.factor == pytest.approx(1.15 * 1.06)


def test_tiered_card_bills_the_year_the_card_says() -> None:
    """End to end, in euros: the resolved leg has to cost
    ``1.800 x 10,60c + rest x formula`` over the year, which is what the
    Voordeelzekerheid clause settles a tiered year at."""
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_volume_tier,
    )

    snap = _tiered_1800()
    mean = 0.075
    for annual in (2500.0, 3500.0, 6000.0):
        rate = energy_eur_per_kwh(
            resolve_volume_tier(snap, annual).energy,
            datetime(2026, 3, 4, 9, tzinfo=UTC),
            mean,
        )
        variable = 1.12 * 1.06 * mean + 0.020 * 1.06
        assert rate * annual == pytest.approx(
            1800 * 0.1060 + (annual - 1800) * variable
        )


def _entry(runtime: object = None, **data: object) -> SimpleNamespace:
    """A stand-in config entry. ``_resolve_snapshot`` reads ``.data`` and, for
    the yearly volume, ``.runtime_data``; the call sites carry the ignore so
    the production signature keeps asking for a real ConfigEntry."""
    base: dict[str, object] = {
        "supplier": "energyvision",
        "contract": _TIERED_1800,
        "meter": "mono",
    }
    base.update(data)
    entry = SimpleNamespace(data=base)
    if runtime is not None:
        entry.runtime_data = runtime
    return entry


def _blended_rate(entry: SimpleNamespace, mean: float) -> float:
    from custom_components.be_electricity_prices import (
        snapshot_resolve,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh

    resolved = snapshot_resolve._resolve_snapshot(entry, _tiered_1800())  # type: ignore[arg-type]
    return energy_eur_per_kwh(
        resolved.energy, datetime(2026, 3, 4, 9, tzinfo=UTC), mean
    )


def test_tranche_splits_against_the_measured_volume_not_the_default() -> None:
    """The config flow asks for a yearly volume on a PROFESSIONAL card only and
    drops the key on a residential one, so every residential tiered entry used
    to split its tranche against the 3.500 kWh household default. At August
    2026's index that billed a 6.000 kWh household 88 EUR/year under its own
    card. The coordinator's measured figure is what the split has to use."""
    mean = 129.317 / 1000.0
    formula = 1.12 * 1.06 * mean + 0.020 * 1.06

    for annual in (2000.0, 3500.0, 6000.0):
        entry = _entry(SimpleNamespace(_annual_kwh=annual))
        billed = _blended_rate(entry, mean) * annual
        assert billed == pytest.approx(1800 * 0.1060 + (annual - 1800) * formula)

    # What it did before, kept as the arithmetic that made it wrong: the
    # 3.500 kWh blend applied to a 6.000 kWh year.
    stale = _blended_rate(_entry(), mean) * 6000.0
    correct = _blended_rate(_entry(SimpleNamespace(_annual_kwh=6000.0)), mean) * 6000.0
    assert correct - stale == pytest.approx(88.4, abs=0.5)


def test_tranche_falls_back_to_the_typed_volume_then_the_default() -> None:
    """A meter with under 90 days of history leaves the coordinator holding
    nothing, and a compare-page proxy carries no coordinator at all. Both have
    to keep working: the typed figure first, the household default last."""
    mean = 129.317 / 1000.0
    formula = 1.12 * 1.06 * mean + 0.020 * 1.06

    typed = _blended_rate(_entry(annual_consumption_kwh=6000.0), mean) * 6000.0
    assert typed == pytest.approx(1800 * 0.1060 + 4200 * formula)

    default = _blended_rate(_entry(), mean) * 3500.0
    assert default == pytest.approx(1800 * 0.1060 + 1700 * formula)

    # A FULL YEAR of meter outranks a typed figure: it measures the year the
    # tranche is settled over rather than estimating it.
    full = _entry(
        SimpleNamespace(_annual_kwh=2000.0, _annual_kwh_full_year=True),
        annual_consumption_kwh=6000.0,
    )
    assert _blended_rate(full, mean) * 2000.0 == pytest.approx(
        1800 * 0.1060 + 200 * formula
    )

    # A quarter scaled up to a year does not. A stated volume is a claim about
    # the year; three months multiplied by four is not, and on a card that
    # bands the excise the extrapolation can cross a band.
    scaled = _entry(
        SimpleNamespace(_annual_kwh=2000.0, _annual_kwh_full_year=False),
        annual_consumption_kwh=6000.0,
    )
    assert _blended_rate(scaled, mean) * 6000.0 == pytest.approx(
        1800 * 0.1060 + 4200 * formula
    )


@pytest.mark.parametrize("index", ["RLP", "SPP"])
@pytest.mark.parametrize(
    ("printed", "factor"),
    [("1,02", 1.02), ("1 ,02", 1.02), ("1.02", 1.02), ("1, 02", None), ("1,,02", None)],
)
def test_a_formula_factor_is_not_read_from_its_middle(
    index: str, printed: str, factor: float | None
) -> None:
    """The cards lay some figures out in two pieces, "8 ,50"; a factor so
    printed read as 2."""
    from custom_components.be_electricity_prices.providers import (
        _energyvision_cards as cards,
    )

    pattern = cards._RLP_FORMULA_RE if index == "RLP" else cards._SPP_FORMULA_RE
    found = pattern.search(f"formule: {printed} x Belpex-{index}-M + 20 EUR/MWh")
    read = None if found is None else cards.to_float(found.group(1))
    assert read == factor


def test_a_typed_signing_pair_keeps_the_tranche() -> None:
    """The signing-rate step's factor and base are the formula the card
    prints, which on this card prices only what is left after the first 1.800
    kWh. The leg they are typed over has the tranche folded in already, so
    they are folded the same way: the card's own pair typed back in changes
    nothing, where it used to replace the blend and bill the whole year on
    the formula."""
    from custom_components.be_electricity_prices.cohort_legs import _manual_energy_leg
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_volume_tier,
    )

    folded = resolve_volume_tier(_tiered_1800(), 3500.0).energy
    assert isinstance(folded, SpotMonthlyRates)
    own = (1.12 * 1.06, 0.020 * 1.06)

    def typed(**boxes: float) -> float:
        leg = _manual_energy_leg(_entry(**boxes), folded)  # type: ignore[arg-type]
        assert leg is not None
        return energy_eur_per_kwh(leg, datetime(2026, 3, 4, 9, tzinfo=UTC), 0.09)

    card = energy_eur_per_kwh(folded, datetime(2026, 3, 4, 9, tzinfo=UTC), 0.09)
    assert typed(manual_energy_factor=own[0], manual_energy_base=own[1]) == (
        pytest.approx(card)
    )
    # A negotiated factor still bills the first 1.800 kWh at the flat rate.
    assert typed(manual_energy_factor=1.0) * 3500 == pytest.approx(
        1800 * 0.1060 + 1700 * (1.0 * 0.09 + own[1])
    )


def test_night_circuit_entry_is_billed_the_formula_alone() -> None:
    """Footnote a: *"Niet van toepassing op het exclusief nacht tarief."*"""
    mean = 129.317 / 1000.0
    entry = _entry(SimpleNamespace(_annual_kwh=3500.0), meter="exclusive_night")
    assert _blended_rate(entry, mean) == pytest.approx(
        1.12 * 1.06 * mean + 0.020 * 1.06
    )


def test_welcome_credit_is_read_where_the_card_prints_one() -> None:
    """Four of the six cards print a one-off welcome credit and two do not.
    Laadpunt has no such row, and the Walloon card carries footnote e
    describing the credit while printing no amount for it, so there is nothing
    to grant. A missing row is a card that grants nothing rather than a layout
    drift, so unlike the standing charge it must not raise."""
    assert _dyn().welcome_credit_eur == pytest.approx(180.0)
    assert _fixed().welcome_credit_eur == pytest.approx(240.0)
    assert _tiered_1800().welcome_credit_eur == pytest.approx(200.0)
    vi3 = _tiered(_TIERED_VI3, "energyvision_vast_injectie_sep.pdf")
    assert vi3.welcome_credit_eur == pytest.approx(50.0)

    lp = _tiered(_TIERED_LP, "energyvision_laadpunt_sep.pdf")
    assert lp.welcome_credit_eur is None
    assert _wal_aug().welcome_credit_eur is None


def _credit_rule(snap: SupplierSnapshot) -> tuple[float | None, str, bool]:
    return (
        snap.welcome_credit_eur,
        snap.welcome_credit_kind,
        snap.welcome_credit_lump_capped,
    )


def test_welcome_credit_is_paid_as_each_cards_own_footnote_says() -> None:
    """The welcome footnote says when the credit lands, and it changed in July
    2026. Up to June: *"De korting wordt pas toegekend na één ononderbroken
    jaar verbruik en wordt toegepast op de afrekeningsfactuur"*, a lump at the
    anniversary, which the April to June cards hold to *"maximaal het bedrag
    van deze som"* of the energy, standing charge and green contribution. From
    July: *"De korting wordt toegekend pro rata per dag over de facturatie
    periode"*. The earlier cards also print "pro rata per dag" in footnotes a
    and 4, about the 1.800 kWh allowance and energy sharing, which say nothing
    about the credit."""
    feb = _tiered(_TIERED_1800, "energyvision_tiered_1800_feb.pdf")
    assert _credit_rule(feb) == (300.0, WELCOME_CREDIT_ANNIVERSARY, False)
    jun = _tiered(_TIERED_1800, "energyvision_tiered_1800_jun.pdf")
    assert _credit_rule(jun) == (250.0, WELCOME_CREDIT_ANNIVERSARY, True)
    assert _credit_rule(_tiered_1800()) == (200.0, WELCOME_CREDIT_PRO_RATA, True)
    # The dynamic card letters the same footnote d.
    assert _credit_rule(_dyn()) == (180.0, WELCOME_CREDIT_PRO_RATA, True)


def test_a_february_2026_signing_is_credited_at_its_anniversary_only() -> None:
    """A GS1800V signed on 10 February 2026 gets its 300 EUR on the settlement
    invoice after a year, not 0,82 EUR a day from the start: nothing in the
    2026 bill, the whole of it in 2027's."""
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
    )

    feb = _tiered(_TIERED_1800, "energyvision_tiered_1800_feb.pdf")
    start = date(2026, 2, 10)
    assert (
        _welcome_credit_eur(feb, start, date(2026, 1, 1), date(2026, 12, 31), 900.0)
        == 0.0
    )
    assert _welcome_credit_eur(
        feb, start, date(2027, 1, 1), date(2027, 2, 10), 900.0
    ) == pytest.approx(300.0)


def test_archive_reads_a_past_month_by_its_plain_filename() -> None:
    """The live fetch scrapes the listing because the CURRENT card carries
    Drupal's dedup suffix, but a past month is not on that listing and its
    plain filename resolves directly. Parsed offline here from the fixtures;
    the URL shape itself was measured against the live site across five
    products and March to September 2026."""
    from custom_components.be_electricity_prices.providers import energyvision

    assert energyvision.EXTRACTOR.fetch_for_month is not None


def test_an_archived_month_carries_its_whole_card_not_just_the_energy_block() -> None:
    """Making an old card's energy block parse while its DSO, tax and feed-in
    overlays quietly come back empty is worse than the loud failure it
    replaces: an empty-dsos month bills the network at zero. The August 2026
    card is the one that would show it, because that is when EnergyVision
    deleted the supplements sub-block and flattened the excise."""
    snap = _tiered(_TIERED_1800, "energyvision_tiered_1800_sep.pdf")
    assert len(snap.dsos) == 8
    assert snap.taxes.federal_excise > 0.0
    assert snap.taxes.flanders_renewables > 0.0
    assert snap.injection is not None
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.tier_kwh == pytest.approx(1800.0)


# ---- Brussels (Brusol) card: GS1800V -----------------------------------------


def test_brussels_energy_leg_is_the_flemish_one_figure_for_figure() -> None:
    """The Dutch Brussels card is worded exactly like the Flemish card of the
    same product and prices it identically, which is why it goes through the
    same parser rather than a second set of regexes. If the two ever diverge
    this test says so before a Brussels entry is billed a Flemish rate."""
    bxl, vl = _bxl_1800().energy, _tiered_1800().energy
    assert isinstance(bxl, SpotMonthlyRates) and isinstance(vl, SpotMonthlyRates)
    assert (bxl.factor, bxl.base) == (vl.factor, vl.base)
    assert (bxl.tier_kwh, bxl.tier_rate) == (vl.tier_kwh, vl.tier_rate)
    assert bxl.yearly_fixed_fee == vl.yearly_fixed_fee == 50.0
    assert bxl.rlp_indexed is True


def test_brussels_injection_keeps_its_one_cent_floor() -> None:
    inj = _bxl_1800().injection
    assert inj is not None
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-0.015)
    assert inj.minimum == pytest.approx(0.01)
    assert inj.spp_indexed is True


def test_brussels_card_prints_no_welcome_credit() -> None:
    """The Flemish September card grants 200 EUR; the Brussels one prints the
    footnote and no amount, so there is nothing to bill."""
    assert _tiered_1800().welcome_credit_eur == pytest.approx(200.0)
    assert _bxl_1800().welcome_credit_eur is None


def test_brussels_dsos_are_sibelga_alone() -> None:
    snap = _bxl_1800()
    assert set(snap.dsos) == {"sibelga"}


def test_brussels_sibelga_columns() -> None:
    """SIBELGA 9,96 9,96 7,53 7,53 14,73 50,08 100,15 2,27, the same
    eight-column layout Engie's Brussels card prints. The two flat annual
    euros are the metering fee and the power term, billed together, so the
    fee is 14,73 + 50,08 and the above-13 kVA band 14,73 + 100,15."""
    o = _bxl_1800().dsos["sibelga"]
    assert o.distribution_single == pytest.approx(0.0996)
    assert o.distribution_peak == pytest.approx(0.0996)
    assert o.distribution_offpeak == pytest.approx(0.0753)
    assert o.distribution_exclusive_night == pytest.approx(0.0753)
    assert o.transport == pytest.approx(0.0227)
    assert o.data_management_per_year == pytest.approx(64.81)
    assert o.brussels_power_term_above_13kva == pytest.approx(114.88)
    # Brussels levies no capacity tariff; that is Flanders only.
    assert o.capacity_eur_per_kw_year is None


def test_brussels_osp_table_is_read_off_the_dutch_block() -> None:
    assert _bxl_1800().dsos["sibelga"].brussels_osp_by_tier == {
        "le1_44": 0.0,
        "le6": 13.36,
        "le9_6": 21.37,
        "le13": 26.71,
        "le18": 39.94,
        "le36": 53.30,
        "le56": 106.59,
        "gt56": 173.25,
    }


def test_brussels_taxes() -> None:
    """Two rows: the flat federal excise and the Brussels green levy. The
    energy fund is Flemish and the federal contribution was folded into the
    excise on 2026-08-01, so neither is on the card and both read zero."""
    taxes = _bxl_1800().taxes
    assert taxes.federal_excise == pytest.approx(0.04876)
    assert taxes.brussels_renewables == pytest.approx(0.02737)
    assert taxes.flanders_renewables == 0.0
    assert taxes.wallonia_renewables == 0.0
    assert taxes.energy_contribution == 0.0
    assert taxes.energy_fund_eur_per_month == 0.0
    assert taxes.vat_rate == 0.0


def test_brussels_card_before_august_reads_the_energy_contribution() -> None:
    """The January Brusol card still prints "Energiebijdrage 0,20417", which
    was read as zero while the Brussels reader did not look for it."""
    taxes = _tiered(
        "energyvision_groene_stroom",
        "energyvision_groene_stroom_bxl_jan.pdf",
        region="brussels",
    ).taxes
    assert taxes.energy_contribution == pytest.approx(0.0020417)
    assert taxes.energy_fund_eur_per_month == 0.0


def test_brussels_publication_metadata() -> None:
    snap = _bxl_1800()
    assert snap.publication_label == "september 2026"
    # The archive cross-check leans on this: without it a CDN serving the
    # current card under an archived name would price a past month at today's
    # rates.
    assert snap.valid_until == date(2026, 9, 30)


def test_a_brussels_card_missing_the_sibelga_row_is_refused() -> None:
    text = fixture_text("energyvision_tiered_1800_bxl_sep.pdf", layout=True)
    row = [line for line in text.splitlines() if line.strip().startswith("SIBELGA")]
    assert len(row) == 1, "the fixture stopped printing exactly one SIBELGA row"
    with pytest.raises(ExtractorError, match="Sibelga row"):
        parse_snapshot(
            _TIERED_1800,
            text.replace(row[0], ""),
            "test://bxl",
            region="brussels",
        )


def test_a_multi_region_contract_must_be_told_which_card_it_is_reading() -> None:
    """region and source_url are both str, so a positional argument in the
    wrong slot would silently parse a Brussels card as a Flemish one. The
    region is keyword-only and, where the contract is sold in more than one,
    mandatory."""
    with pytest.raises(ExtractorError, match="needs the region"):
        parse_snapshot(
            _TIERED_1800,
            fixture_text("energyvision_tiered_1800_bxl_sep.pdf", layout=True),
            "test://bxl",
        )


def test_a_region_the_contract_is_not_sold_in_is_refused() -> None:
    with pytest.raises(ExtractorError, match="not sold in 'brussels'"):
        parse_snapshot(_DYNAMIC, _dyn_text(), "test://dyn", region="brussels")


def test_brussels_archive_tries_both_upload_directories() -> None:
    """Brusol files a card under the month it uploaded it, which is usually
    the month before delivery and sometimes the delivery month: the April
    2026 card sits under 2026-04 and the May one under 2026-04 as well. One
    candidate would lose a month, so both are tried, the delivery month's
    first: a card in both was uploaded again, and the August 2026 cards in
    the July folder are the drafts."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    contract = ev._CONTRACTS_BY_ID[_TIERED_1800]
    urls = ev._archive_card_urls(contract, contract.cards["brussels"], date(2026, 5, 1))
    assert urls == (
        "https://www.brusol.be/sites/default/files/2026-05/EV-0526-GS1800V-BXL-nl.pdf",
        "https://www.brusol.be/sites/default/files/2026-04/EV-0526-GS1800V-BXL-nl.pdf",
    )
    # Flanders keeps the flat folder, where the filename locates the month.
    assert ev._archive_card_urls(
        contract, contract.cards["flanders"], date(2026, 5, 1)
    ) == (
        "https://www.energyvision.be/sites/default/files/inline-files/"
        "EV-0526-GS1800V-nl.pdf",
    )


async def test_an_archived_month_reads_the_newest_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EnergyVision corrects a card by uploading it again, which Drupal files
    as <name>_0.pdf, _1, ... beside the first draft. The March 2026 GS3JV
    card was uploaded five times after the plain one; the draft says 285 EUR
    of welcome credit where the reissue the listing linked says 300."""
    from custom_components.be_electricity_prices.providers import energyvision as ev
    from custom_components.be_electricity_prices.providers.base import (
        ExtractorError,
    )

    plain = (
        "https://www.energyvision.be/sites/default/files/inline-files/"
        "EV-0326-GS3JV-nl.pdf"
    )
    uploaded = {plain.replace(".pdf", f"_{n}.pdf") for n in range(5)}
    read: list[str] = []

    async def head(_session: Any, url: str, **_kw: Any) -> None:
        if url not in uploaded:
            raise ExtractorError(f"HTTP 404 fetching {url}")

    async def text(_session: Any, url: str) -> str:
        read.append(url)
        return url

    monkeypatch.setattr(ev, "head_or_raise", head)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    monkeypatch.setattr(ev, "parse_snapshot", lambda _c, t, *_a, **_k: _Card(t))
    monkeypatch.setattr(ev, "archive_validity_check", lambda snap, *_a: snap)
    snap = await ev.fetch_for_month(
        None,  # type: ignore[arg-type]
        _FIXED,
        "flanders",
        date(2026, 3, 1),
    )
    assert snap == plain.replace(".pdf", "_4.pdf")
    assert read == [snap]


async def test_a_reupload_of_another_month_falls_back_to_the_older_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The newest upload is only taken when it is the month's card: one that
    holds another month's is passed over for the next newest."""
    from custom_components.be_electricity_prices.providers import energyvision as ev
    from custom_components.be_electricity_prices.providers.base import (
        ExtractorError,
    )

    plain = (
        "https://www.energyvision.be/sites/default/files/inline-files/"
        "EV-0326-GS3JV-nl.pdf"
    )
    uploaded = {plain.replace(".pdf", f"_{n}.pdf") for n in range(2)}

    async def head(_session: Any, url: str, **_kw: Any) -> None:
        if url not in uploaded:
            raise ExtractorError(f"HTTP 404 fetching {url}")

    async def text(_session: Any, url: str) -> str:
        return url

    monkeypatch.setattr(ev, "head_or_raise", head)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    monkeypatch.setattr(ev, "parse_snapshot", lambda _c, t, *_a, **_k: _Card(t))
    monkeypatch.setattr(
        ev,
        "archive_validity_check",
        lambda snap, *_a: None if snap.endswith("_1.pdf") else snap,
    )
    snap = await ev.fetch_for_month(
        None,  # type: ignore[arg-type]
        _FIXED,
        "flanders",
        date(2026, 3, 1),
    )
    assert snap == plain.replace(".pdf", "_0.pdf")


async def test_an_upload_made_after_the_month_ended_is_not_its_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On 1 April 2026 the Walloon March card was uploaded again with a
    standing charge the uploads made during March did not print. The month
    ends at midnight in Brussels: an upload at 22:48 GMT on 31 March is
    already April there."""
    from custom_components.be_electricity_prices.providers import energyvision as ev
    from custom_components.be_electricity_prices.providers.base import (
        ExtractorError,
    )

    plain = (
        "https://www.energyvision.be/sites/default/files/inline-files/"
        "EV-0326-GS3JV-nl.pdf"
    )
    stamps = {
        plain.replace(".pdf", "_0.pdf"): "Sun, 01 Mar 2026 11:38:42 GMT",
        plain.replace(".pdf", "_1.pdf"): "Tue, 31 Mar 2026 21:59:59 GMT",
        plain.replace(".pdf", "_2.pdf"): "Tue, 31 Mar 2026 22:48:05 GMT",
        plain.replace(".pdf", "_3.pdf"): "Sat, 07 Mar 2026 10:11:07 -0000",
    }

    async def head(_session: Any, url: str, **_kw: Any) -> str:
        if url not in stamps:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return stamps[url]

    monkeypatch.setattr(ev, "head_or_raise", head)
    uploads = await ev._uploads_newest_first(
        None,  # type: ignore[arg-type]
        plain,
        date(2026, 3, 1),
    )
    assert uploads == [
        plain.replace(".pdf", "_3.pdf"),
        plain.replace(".pdf", "_1.pdf"),
        plain.replace(".pdf", "_0.pdf"),
        plain,
    ]


async def test_a_card_the_listing_names_otherwise_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For a month before October 2026 the listing's script names the file
    it shows, and GSVI3's January 2026 card has a name of its own there,
    "EV-0126-GSVI3-nl%20PDF_2.pdf", where the month's own name answers 404.
    Its uploads are walked like any card's: the 1st, twice the 5th, and the
    one the listing links, made on 2 February and so left out, which holds
    the same file as the last one made in January."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    stamps = {
        "EV-0126-GSVI3-nl%20PDF_0.pdf": "Mon, 05 Jan 2026 10:42:25 GMT",
        "EV-0126-GSVI3-nl%20PDF_1.pdf": "Mon, 05 Jan 2026 10:55:25 GMT",
        "EV-0126-GSVI3-nl%20PDF_2.pdf": "Mon, 02 Feb 2026 09:35:19 GMT",
    }
    served = {"EV-0126-GSVI3-nl%20PDF.pdf", *stamps}
    read: list[str] = []

    async def head(_session: Any, url: str, **_kw: Any) -> str:
        name = url.removeprefix(_EV_FILES)
        if name not in stamps:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return stamps[name]

    async def text(_session: Any, url: str) -> str:
        name = url.removeprefix(_EV_FILES)
        read.append(name)
        if name not in served:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return fixture_text("energyvision_fixed_injection_3y_jan.pdf", layout=True)

    monkeypatch.setattr(ev, "head_or_raise", head)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    snap = await ev.fetch_for_month(
        None,  # type: ignore[arg-type]
        _TIERED_VI3,
        "flanders",
        date(2026, 1, 1),
    )
    assert read == ["EV-0126-GSVI3-nl.pdf", "EV-0126-GSVI3-nl%20PDF_1.pdf"]
    assert snap is not None
    assert snap.source_url == f"{_EV_FILES}EV-0126-GSVI3-nl%20PDF_1.pdf"
    assert snap.valid_until == date(2026, 1, 31)
    assert snap.welcome_credit_eur == 100.0
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.tier_rate == pytest.approx(0.0954)


async def test_a_transient_probe_failure_is_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout says nothing about the month, so it is not settled on the
    draft: the month cache asks again."""
    from custom_components.be_electricity_prices.providers import energyvision as ev
    from custom_components.be_electricity_prices.providers.base import (
        ExtractorError,
    )

    async def head(_session: Any, url: str, **_kw: Any) -> None:
        raise ExtractorError(f"network error fetching {url}: timeout")

    monkeypatch.setattr(ev, "head_or_raise", head)
    with pytest.raises(ExtractorError, match="network error"):
        await ev.fetch_for_month(
            None,  # type: ignore[arg-type]
            _FIXED,
            "flanders",
            date(2026, 3, 1),
        )


@pytest.mark.parametrize(
    ("linked", "filed", "served"),
    [
        # The page still links September on 1 October while October's card
        # is filed: October's card is served.
        ("EV-0926-GRS-BXL-nl.pdf", True, "filed"),
        # Nothing filed for October yet: the linked card, as before.
        ("EV-0926-GRS-BXL-nl.pdf", False, "linked"),
        # The page is current: no lookup at all.
        ("EV-1026-GRS-BXL-nl.pdf", True, "linked"),
    ],
)
async def test_a_page_lagging_the_upload_is_read_past(
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    linked: str,
    filed: bool,
    served: str,
) -> None:
    """Brusol's page linked the September 2026 cards on 1 October while the
    October ones had sat in its 2026-09 folder since the day before."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    freezer.move_to("2026-10-01 10:00:00+02:00")
    asked: list[date] = []

    async def resolve(*_args: Any) -> str:
        return f"https://www.brusol.be/sites/default/files/2026-08/{linked}"

    async def archived(*args: Any) -> Any:
        asked.append(args[-1])
        return "filed" if filed else None

    async def text(_session: Any, url: str) -> str:
        return url

    monkeypatch.setattr(ev, "_resolve_card_url", resolve)
    monkeypatch.setattr(ev, "_archived_card", archived)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    monkeypatch.setattr(ev, "parse_snapshot", lambda *_a, **_k: _Card("linked"))
    snap = await ev.fetch(None, _GRS, "brussels")  # type: ignore[arg-type]
    assert snap == served
    assert asked == ([] if linked.startswith("EV-1026") else [date(2026, 10, 1)])


async def test_a_page_two_months_behind_serves_last_month_s_card(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Brusol's page still linked November 2026's card on 23 December, with
    December's read past it since 30 November: until January's was up, the
    entry went back to November's on 1 January."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    freezer.move_to("2027-01-01 10:00:00+01:00")

    async def resolve(*_args: Any) -> str:
        return (
            "https://www.brusol.be/sites/default/files/2026-10/EV-1126-GRS-BXL-nl.pdf"
        )

    async def archived(*args: Any) -> Any:
        return "december" if args[-1] == date(2026, 12, 1) else None

    async def text(_session: Any, url: str) -> str:
        return url

    monkeypatch.setattr(ev, "_resolve_card_url", resolve)
    monkeypatch.setattr(ev, "_archived_card", archived)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    monkeypatch.setattr(ev, "parse_snapshot", lambda *_a, **_k: _Card("linked"))
    assert await ev.fetch(None, _GRS, "brussels") == "december"  # type: ignore[arg-type]


async def test_the_newest_card_a_page_links_is_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """From October 2026 Brusol's signup pages link last month's card in the
    form's consent checkbox, ahead of the current card on the button."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    base = "https://www.brusol.be/sites/default/files"
    html = (
        f'<label>Ik ga akkoord met de <a href="{base}/2026-08/EV-0926-GRS-BXL-nl.pdf">'
        f'tariefkaart</a></label><a class="btn" href="{base}/2026-09/'
        'EV-1026-GRS-BXL-nl.pdf">Tariefkaart 10/2026</a>'
    )

    async def page(_session: Any, _url: str, **_kw: Any) -> str:
        return html

    monkeypatch.setattr(ev, "fetch_text", page)
    contract = ev._CONTRACTS_BY_ID[_GRS]
    card = contract.card("brussels")
    assert card is not None and card.index_url is not None
    url = await ev._resolve_card_url(None, contract, card, card.index_url)  # type: ignore[arg-type]
    assert url == f"{base}/2026-09/EV-1026-GRS-BXL-nl.pdf"


async def test_a_card_href_ending_in_a_space_is_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Brusol's October 2026 page linked the gas card as "...-BXL-nl.pdf "."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    base = "https://www.brusol.be/sites/default/files"
    html = (
        f'<a class="btn" href="{base}/2026-09/EV-1026-GRS-BXL-nl.pdf ">Tariefkaart</a>'
    )

    async def page(_session: Any, _url: str, **_kw: Any) -> str:
        return html

    monkeypatch.setattr(ev, "fetch_text", page)
    contract = ev._CONTRACTS_BY_ID[_GRS]
    card = contract.card("brussels")
    assert card is not None and card.index_url is not None
    url = await ev._resolve_card_url(None, contract, card, card.index_url)  # type: ignore[arg-type]
    assert url == f"{base}/2026-09/EV-1026-GRS-BXL-nl.pdf"


@pytest.mark.parametrize(
    "host",
    [
        "https://cards.example",
        "https://www.brusol.be.cards.example",
        "https://www.brusol.be@cards.example",
        "http://www.brusol.be",
    ],
)
async def test_a_card_link_off_the_page_s_site_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    """Brusol's pages link their cards on www.brusol.be, absolute or from
    the site's root. A link to any other host, here for a newer month than
    the page's own card, is one a changed page carries, and was fetched."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    files = "/sites/default/files"
    crafted = f'<a href="{host}{files}/2026-10/EV-1126-GRS-BXL-nl.pdf">x</a>'
    html = f'{crafted}<a class="btn" href="{files}/2026-09/EV-1026-GRS-BXL-nl.pdf">'

    async def page(_session: Any, _url: str, **_kw: Any) -> str:
        return html

    monkeypatch.setattr(ev, "fetch_text", page)
    contract = ev._CONTRACTS_BY_ID[_GRS]
    card = contract.card("brussels")
    assert card is not None and card.index_url is not None
    url = await ev._resolve_card_url(None, contract, card, card.index_url)  # type: ignore[arg-type]
    assert url == f"https://www.brusol.be{files}/2026-09/EV-1026-GRS-BXL-nl.pdf"

    html = crafted
    with pytest.raises(ExtractorError, match="no listing entry"):
        await ev._resolve_card_url(None, contract, card, card.index_url)  # type: ignore[arg-type]


async def test_the_listing_script_is_read_off_the_listing_s_site_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing names the script its cards are drawn with; one named on
    another host is not fetched, and the catalogue reads as unknown."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    script = 'products:[{code:"GS3JV",region:"vlaanderen"}]'
    asked: list[str] = []
    src = "https://scripts.example/sites/default/files/ftp/tariefkaarten.min.js"

    async def text(_session: Any, url: str) -> str:
        asked.append(url)
        return f'<script src="{src}"></script>' if url == ev._LISTING_URL else script

    monkeypatch.setattr(ev, "fetch_text", text)
    assert await ev._listed_codes(None) == set()  # type: ignore[arg-type]
    assert asked == [ev._LISTING_URL]

    src = "/sites/default/files/ftp/tariefkaarten.min.js?v=2.23"
    assert await ev._listed_codes(None) == {"GS3JV"}  # type: ignore[arg-type]
    assert asked[-1] == f"https://www.energyvision.be{src}"


_EV_FILES = "https://www.energyvision.be/sites/default/files/inline-files/"


class _Uploads:
    """A HEAD answering for the EnergyVision files ``names``, each with a
    Last-Modified of its own, failing for ``down`` as a site that is down
    fails, and 404 for any other; it keeps the names it was asked. A name
    is the part of the URL after ``root``."""

    def __init__(self, *names: str, down: str = "", root: str = _EV_FILES) -> None:
        self.names = names
        self.down = down
        self.root = root
        self.asked: list[str] = []

    async def __call__(self, _session: Any, url: str, **_kw: Any) -> str:
        name = url.removeprefix(self.root)
        self.asked.append(name)
        if name == self.down:
            raise ExtractorError(f"network error fetching {url}: reset")
        if name not in self.names:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return f"stamp of {name}"


@pytest.mark.parametrize(
    ("contract_id", "region", "moment", "name", "fixture"),
    [
        (
            _DYNAMIC,
            "flanders",
            "2026-07-15 12:00:00+02:00",
            "EV-0726-GSDYN-nl.pdf",
            "energyvision_dynamic_jul.pdf",
        ),
        (
            _FIXED_WAL,
            "wallonia",
            "2026-07-15 12:00:00+02:00",
            "EV-0726-GS1JV-WAL-fr.pdf",
            "energyvision_fixed_1y_wal_jul.pdf",
        ),
        (
            _TIERED_1800,
            "flanders",
            "2026-09-15 12:00:00+02:00",
            "EV-0926-GS1800V-nl.pdf",
            "energyvision_tiered_1800_sep.pdf",
        ),
    ],
)
async def test_a_card_is_found_by_its_name(
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    contract_id: str,
    region: str,
    moment: str,
    name: str,
    fixture: str,
) -> None:
    """The listing links no card since 30 October 2026: its script asks for
    the month's name and the first two uploads after it, as the fetch does."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    freezer.move_to(moment)
    head = _Uploads(name)
    read: list[str] = []

    async def text(_session: Any, url: str) -> str:
        read.append(url)
        return fixture_text(fixture, layout=True)

    monkeypatch.setattr(ev, "head_or_raise", head)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    snap = await ev.fetch(None, contract_id, region)  # type: ignore[arg-type]
    stem = name.removesuffix(".pdf")
    assert head.asked == [name, f"{stem}_0.pdf", f"{stem}_1.pdf"]
    assert read == [_EV_FILES + name]
    assert snap.source_url == _EV_FILES + name


def test_from_november_2026_a_card_is_asked_in_the_upload_folders_first() -> None:
    """EnergyVision's listing has asked the delivery month's upload folder,
    then the month before's, then ``inline-files`` since its script of 2
    November 2026. The months before were sold off ``inline-files``, and the
    folders also hold their drafts, so they are asked there alone."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    contract = ev._CONTRACTS_BY_ID[_TIERED_1800]
    card = contract.cards["flanders"]
    files = "https://www.energyvision.be/sites/default/files/"
    assert ev._archive_card_urls(contract, card, date(2026, 11, 1)) == (
        f"{files}2026-11/EV-1126-GS1800V-nl.pdf",
        f"{files}2026-10/EV-1126-GS1800V-nl.pdf",
        f"{files}inline-files/EV-1126-GS1800V-nl.pdf",
    )
    assert ev._archive_card_urls(contract, card, date(2026, 10, 1)) == (
        f"{files}inline-files/EV-1026-GS1800V-nl.pdf",
    )


async def test_the_november_card_is_read_from_its_upload_folder(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """On 3 November 2026 the inline copy of the Flemish 1.800 kWh card
    answered 404 and the fetch, asking ``inline-files`` alone, fell back to
    October's card: 10,6 c EUR/kWh for the first 1.800 kWh where November's
    prints 12,72. The listing showed the card corrected on 2 November, filed
    in 2026-11 only, beside the drafts of 30 October in 2026-10."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    files = "https://www.energyvision.be/sites/default/files/"
    head = _Uploads(
        "2026-11/EV-1126-GS1800V-nl.pdf",
        "2026-10/EV-1126-GS1800V-nl.pdf",
        "2026-10/EV-1126-GS1800V-nl_0.pdf",
        "inline-files/EV-1026-GS1800V-nl.pdf",
        "inline-files/EV-1026-GS1800V-nl_0.pdf",
        "inline-files/EV-1026-GS1800V-nl_1.pdf",
        "inline-files/EV-1026-GS1800V-nl_2.pdf",
        root=files,
    )
    read: list[str] = []

    async def text(_session: Any, url: str) -> str:
        if url.removeprefix(files) not in head.names:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        read.append(url)
        return fixture_text("energyvision_tiered_1800_nov.pdf", layout=True)

    monkeypatch.setattr(ev, "head_or_raise", head)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    freezer.move_to("2026-11-03 12:00:00+01:00")
    snap = await ev.fetch(None, _TIERED_1800, "flanders")  # type: ignore[arg-type]
    assert read == [f"{files}2026-11/EV-1126-GS1800V-nl.pdf"]
    assert snap.publication_label == "november 2026"
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.tier_rate == pytest.approx(0.1272)
    assert snap.welcome_credit_eur == pytest.approx(35.0)

    # A month on, the archive finds it in the same folder.
    freezer.move_to("2026-12-10 12:00:00+01:00")
    read.clear()
    past = await ev.fetch_for_month(
        None,  # type: ignore[arg-type]
        _TIERED_1800,
        "flanders",
        date(2026, 11, 1),
    )
    assert past is not None and past.publication_label == "november 2026"
    assert read == [f"{files}2026-11/EV-1126-GS1800V-nl.pdf"]


@pytest.mark.parametrize(
    ("uploaded", "read", "asked"),
    [
        # Each upload after the first in turn, up to the first one missing.
        (("", "_0", "_1", "_2"), "_2", ("", "_0", "_1", "_2", "_3")),
        # A missing _0 is passed over, as the listing's script passes it.
        (("", "_1"), "_1", ("", "_0", "_1", "_2")),
        # A missing _1 ends the walk, whatever was uploaded after it.
        (("", "_0", "_2"), "_0", ("", "_0", "_1")),
        # No further than _9, the script's limit.
        (
            ("", *(f"_{n}" for n in range(11))),
            "_9",
            ("", *(f"_{n}" for n in range(10))),
        ),
    ],
)
async def test_the_newest_upload_is_read(
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    uploaded: tuple[str, ...],
    read: str,
    asked: tuple[str, ...],
) -> None:
    from custom_components.be_electricity_prices.providers import energyvision as ev

    freezer.move_to("2026-07-15 12:00:00+02:00")
    stem = "EV-0726-GSDYN-nl"
    head = _Uploads(*(f"{stem}{suffix}.pdf" for suffix in uploaded))
    fetched: list[str] = []

    async def text(_session: Any, url: str) -> str:
        fetched.append(url)
        return _dyn_text()

    monkeypatch.setattr(ev, "head_or_raise", head)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    await ev.fetch(None, _DYNAMIC, "flanders")  # type: ignore[arg-type]
    assert head.asked == [f"{stem}{suffix}.pdf" for suffix in asked]
    assert fetched == [f"{_EV_FILES}{stem}{read}.pdf"]


async def test_last_months_card_is_read_until_this_months_is_up(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Half past midnight on 1 August in Brussels, still 31 July in UTC: the
    month asked first is Home Assistant's."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    freezer.move_to("2026-08-01 00:30:00+02:00")
    head = _Uploads("EV-0726-GSDYN-nl.pdf")

    async def text(_session: Any, _url: str) -> str:
        return _dyn_text()

    monkeypatch.setattr(ev, "head_or_raise", head)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    snap = await ev.fetch(None, _DYNAMIC, "flanders")  # type: ignore[arg-type]
    assert head.asked == [
        "EV-0826-GSDYN-nl.pdf",
        "EV-0826-GSDYN-nl_0.pdf",
        "EV-0826-GSDYN-nl_1.pdf",
        "EV-0726-GSDYN-nl.pdf",
        "EV-0726-GSDYN-nl_0.pdf",
        "EV-0726-GSDYN-nl_1.pdf",
    ]
    assert snap.source_url == _EV_FILES + "EV-0726-GSDYN-nl.pdf"


async def test_no_card_this_month_or_the_month_before_fails_the_fetch(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Every name answered 404, so the failure reads as a card missing: the
    entry is told its card is not out, and a withdrawn product keeps its last
    card, rather than either being taken for a layout change."""
    from custom_components.be_electricity_prices.providers import energyvision as ev
    from custom_components.be_electricity_prices.providers._pdf import (
        is_missing_card_error,
    )

    freezer.move_to("2026-07-15 12:00:00+02:00")
    monkeypatch.setattr(ev, "head_or_raise", _Uploads("EV-0526-GSDYN-nl.pdf"))
    with pytest.raises(
        ExtractorError, match=r"no card GSDYN \(nl\) for 2026-07 or the month before"
    ) as caught:
        await ev.fetch(None, _DYNAMIC, "flanders")  # type: ignore[arg-type]
    assert is_missing_card_error(str(caught.value))


async def test_a_site_that_does_not_answer_fails_the_fetch_as_transient(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A name that fails for another reason than not being there is no
    month without a card: the fetch is tried again."""
    from custom_components.be_electricity_prices.providers import energyvision as ev
    from custom_components.be_electricity_prices.providers._pdf import (
        is_transient_fetch_error,
    )

    freezer.move_to("2026-07-15 12:00:00+02:00")
    fetched: list[str] = []

    async def text(_session: Any, url: str) -> str:
        fetched.append(url)
        return _dyn_text()

    monkeypatch.setattr(
        ev,
        "head_or_raise",
        _Uploads("EV-0726-GSDYN-nl.pdf", down="EV-0726-GSDYN-nl_0.pdf"),
    )
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    with pytest.raises(ExtractorError) as err:
        await ev.fetch(None, _DYNAMIC, "flanders")  # type: ignore[arg-type]
    assert is_transient_fetch_error(str(err.value))
    assert not fetched


async def test_the_probe_follows_the_current_card(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The listing's ETag no longer moves with a card: the key is the
    current card's URL and Last-Modified, which a card uploaded again
    moves, and None when the site does not answer."""
    from custom_components.be_electricity_prices.providers import energyvision as ev

    freezer.move_to("2026-07-15 12:00:00+02:00")
    plain, again = "EV-0726-GSDYN-nl.pdf", "EV-0726-GSDYN-nl_0.pdf"
    keys: list[str | None] = []
    for head in (_Uploads(plain), _Uploads(plain, again), _Uploads(plain, down=again)):
        monkeypatch.setattr(ev, "head_or_raise", head)
        keys.append(await ev.probe(None, _DYNAMIC, "flanders"))  # type: ignore[arg-type]
    assert keys == [
        f"{_EV_FILES}{plain} stamp of {plain}",
        f"{_EV_FILES}{again} stamp of {again}",
        None,
    ]


async def test_the_brussels_probe_heads_brusols_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.be_electricity_prices.providers import energyvision as ev

    headed: list[str] = []

    async def head(_session: Any, url: str, **_kw: Any) -> None:
        headed.append(url)

    monkeypatch.setattr(ev, "head_freshness_key", head)
    assert await ev.probe(None, _GRS, "brussels") is None  # type: ignore[arg-type]
    assert headed == [_BRUSOL_GRS_URL]


# ---- Brussels (Brusol) card: GRS "Groene stroom" -----------------------------

_GRS = "energyvision_groene_stroom"


def _grs() -> SupplierSnapshot:
    return _tiered(_GRS, "energyvision_groene_stroom_bxl_sep.pdf", region="brussels")


def test_groene_stroom_is_registered_for_brussels_only() -> None:
    contracts = {c.id: c for c in EXTRACTORS["energyvision"].contracts}
    assert contracts[_GRS].regions == frozenset({"brussels"})
    assert contracts[_GRS].kind == "spot_monthly"
    assert "GRS" in DISCOVER_IDS


def test_groene_stroom_bills_the_formula_from_the_first_kwh() -> None:
    """No tranche in front of the index, unlike the three tiered cards: the
    card prints one variable rate and the monthly formula behind it."""
    energy = _grs().energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.tier_kwh is None
    assert energy.tier_rate is None
    # 1,12 x Belpex-RLP-M + 38 EUR/MWh, quoted excluding VAT against
    # VAT-inclusive printed prices, so both legs take the 6% multiplier.
    assert energy.factor == pytest.approx(1.12 * 1.06)
    assert energy.base == pytest.approx(38.0 / 1000.0 * 1.06)
    assert energy.rlp_indexed is True
    assert energy.yearly_fixed_fee == pytest.approx(250.0)


def test_groene_stroom_injection() -> None:
    """0,6 x Belpex-SPP-M - 30 EUR/MWh. The card grants no minimum, where the
    1.800 kWh one guarantees 1 c€/kWh, so there is no floor to carry."""
    inj = _grs().injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0128)
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-30.0 / 1000.0)
    assert inj.spp_indexed is True
    assert inj.minimum is None


def test_groene_stroom_injection_row_is_read_through_its_parenthetical() -> None:
    """The row reads "Injectie - variabel (indien van toepassing) 1,28", where
    the tiered cards print the figure straight after "variabel". Tolerating
    the qualifier must not let the pattern reach past a figure into the next
    one, so the three tiered cards are re-read here."""
    assert _grs().injection is not None
    for snap, expected in (
        (_tiered_1800(), 0.0278),
        (_tiered(_TIERED_VI3, "energyvision_vast_injectie_sep.pdf"), 0.0400),
        (_tiered(_TIERED_LP, "energyvision_laadpunt_sep.pdf"), 0.0278),
    ):
        assert snap.injection is not None
        assert snap.injection.current == pytest.approx(expected)


def test_groene_stroom_network_and_taxes_are_the_brussels_ones() -> None:
    snap = _grs()
    assert set(snap.dsos) == {"sibelga"}
    assert snap.dsos["sibelga"].data_management_per_year == pytest.approx(64.81)
    assert snap.taxes.brussels_renewables == pytest.approx(0.02737)
    assert snap.taxes.federal_excise == pytest.approx(0.04876)
    assert snap.taxes.flanders_renewables == 0.0


def test_a_tiered_card_that_loses_its_tranche_row_still_fails_loud() -> None:
    """The untranched card is declared, not detected. A GS1800V card that
    stopped printing its tranche would otherwise bill every kWh at the
    indexed rate without a word."""
    text = fixture_text("energyvision_tiered_1800_sep.pdf", layout=True)
    row = [line for line in text.splitlines() if "vast tarief" in line]
    assert row, "the fixture stopped printing the tranche row"
    with pytest.raises(ExtractorError, match="fixed tranche row"):
        parse_snapshot(
            _TIERED_1800, text.replace(row[0], ""), "test://vl", region="flanders"
        )


# ---- Wallonia (GS1800V): the tiered range's French publication ---------------


def _wal_1800() -> SupplierSnapshot:
    return _tiered(
        _TIERED_1800, "energyvision_tiered_1800_wal_sep.pdf", region="wallonia"
    )


def test_wallonia_tiered_energy_leg_matches_the_dutch_cards() -> None:
    """The three regions price this product identically on the energy leg.
    Only the standing charge differs, and only in Wallonia: the September
    card prints "Frais fixes 0 €/an" where Flanders and Brussels charge 50."""
    wal, vl = _wal_1800().energy, _tiered_1800().energy
    assert isinstance(wal, SpotMonthlyRates) and isinstance(vl, SpotMonthlyRates)
    assert (wal.factor, wal.base) == (vl.factor, vl.base)
    assert (wal.tier_kwh, wal.tier_rate) == (vl.tier_kwh, vl.tier_rate)
    assert wal.yearly_fixed_fee == 0.0
    assert vl.yearly_fixed_fee == 50.0


def test_wallonia_tiered_indexes_on_the_flanders_curve() -> None:
    """The French card names "les différents gestionnaires de réseau de
    distribution" and no region, so the blend is not read off its wording.
    EnergyVision publishes one Belpex-RLP-M month table in both languages
    with identical values, so there is one index for the country and the
    Dutch card is what defines it."""
    energy = _wal_1800().energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.rlp_indexed is True
    assert energy.rlp_blend == "flanders"


def test_wallonia_tiered_injection() -> None:
    inj = _wal_1800().injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0278)
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-0.015)
    assert inj.minimum == pytest.approx(0.01)


def test_wallonia_tiered_network_and_taxes() -> None:
    """The DSO and tax blocks are the ones the 1-year fixed card already
    carries, so the same French parsers read them."""
    snap = _wal_1800()
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    assert snap.taxes.wallonia_renewables == pytest.approx(0.03)
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    assert snap.taxes.federal_excise == pytest.approx(0.04876)
    o = snap.dsos["ores"]
    # Cheapest first, the reverse of the DATS 24 layout: a positional mis-map
    # silently swaps peak and off-peak distribution.
    assert o.distribution_eco is not None and o.distribution_medium is not None
    assert o.distribution_pic is not None
    assert o.distribution_eco < o.distribution_medium < o.distribution_pic


def test_the_walloon_excise_row_is_read_with_either_thousands_separator() -> None:
    """EnergyVision groups the thousand two ways in the same row of the same
    regulated table: "3.000" on the 1-year fixed cards and "3 000" on the
    1.800 kWh ones, same month and same rate. Pinning the dot lost the whole
    tax block on the other publication, and with it every archived Walloon
    month of this contract."""
    dotted = fixture_text("energyvision_fixed_1y_wal_jul.pdf", layout=True)
    spaced = fixture_text("energyvision_tiered_1800_wal_sep.pdf", layout=True)
    assert "0 & 3.000 kWh" in dotted
    # September is on the flat excise, so the spaced form is asserted on the
    # row shape the older cards of this product print.
    spaced_old = spaced.replace(
        "Accise spéciale 4,876 €cent/kWh",
        "Consommation entre 0 & 3 000 kWh 5,03288",
    )
    assert parse_snapshot(
        _TIERED_1800, spaced_old, "test://wal", region="wallonia"
    ).taxes.federal_excise == pytest.approx(0.0503288)
    assert parse_snapshot(
        _FIXED_WAL, dotted, "test://wal", region="wallonia"
    ).taxes.federal_excise == pytest.approx(0.0503288)


def test_the_walloon_tranche_reads_a_bound_grouped_with_a_space() -> None:
    """The November 2026 card prints "Électricité verte (<1 800 kWh – tarif
    fixe) 12,72 €cent/kWh", the thousand grouped with a space where October
    had "<1.800", and the tranche row was refused."""
    text = fixture_text("energyvision_tiered_1800_wal_nov.pdf", layout=True)
    assert "(<1 800 kWh" in text
    snap = _tiered(
        _TIERED_1800, "energyvision_tiered_1800_wal_nov.pdf", region="wallonia"
    )
    assert snap.publication_label == "novembre 2026"
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.tier_kwh == pytest.approx(1800.0)
    assert energy.tier_rate == pytest.approx(0.1272)


def test_a_walloon_tiered_card_missing_its_tranche_is_refused() -> None:
    text = fixture_text("energyvision_tiered_1800_wal_sep.pdf", layout=True)
    row = [line for line in text.splitlines() if "tarif fixe)" in line]
    assert row, "the fixture stopped printing the tranche row"
    with pytest.raises(ExtractorError, match="fixed tranche row"):
        parse_snapshot(
            _TIERED_1800, text.replace(row[0], ""), "test://wal", region="wallonia"
        )


# ---- the direct-debit reduction ---------------------------------------------


def test_groene_stroom_carries_the_direct_debit_reduction() -> None:
    """The card states the charge, the reduction and the reduced total in one
    sentence. The REDUCTION is what the snapshot carries, so it cannot
    silently disagree with the standing charge beside it."""
    snap = _grs()
    assert snap.direct_debit_discount_eur == pytest.approx(20.0)
    assert snap.energy.yearly_fixed_fee == pytest.approx(250.0)


@pytest.mark.parametrize(
    "fixture",
    [
        "energyvision_tiered_1800_sep.pdf",
        "energyvision_tiered_1800_bxl_sep.pdf",
        "energyvision_tiered_1800_wal_sep.pdf",
    ],
)
def test_a_card_without_the_footnote_carries_no_reduction(fixture: str) -> None:
    """An absent footnote is a product that charges the same however it is
    paid, not a layout drift, so it must not raise."""
    region = (
        "brussels"
        if "bxl" in fixture
        else "wallonia"
        if "wal" in fixture
        else "flanders"
    )
    snap = _tiered(_TIERED_1800, fixture, region=region)
    assert snap.direct_debit_discount_eur is None


def test_a_direct_debit_footnote_that_stops_adding_up_is_refused() -> None:
    """Billing a household a discount taken off the wrong number is worse
    than billing it none, so the reading is checked against the card's own
    arithmetic rather than trusted."""
    text = fixture_text("energyvision_groene_stroom_bxl_sep.pdf", layout=True)
    assert "korting van € 20" in text
    with pytest.raises(ExtractorError, match="does not add up"):
        parse_snapshot(
            _GRS,
            text.replace("korting van € 20", "korting van € 35"),
            "test://grs",
            region="brussels",
        )


def test_the_registry_flag_and_the_parsed_reduction_agree() -> None:
    """With the flag unset no flow step ever asks, nothing is stored and the
    reduction is billed to nobody; with it set on a card that grants none the
    flow offers a box whose answer changes nothing. The two halves are held
    against each other here, the way the month-index flags are."""
    from custom_components.be_electricity_prices.providers import offers_direct_debit

    assert offers_direct_debit("energyvision", _GRS) is True
    assert _grs().direct_debit_discount_eur is not None
    for contract in EXTRACTORS["energyvision"].contracts:
        if contract.id != _GRS:
            assert contract.direct_debit_discount is False, contract.id


def _grs_entry(**data: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "supplier": "energyvision",
        "contract": _GRS,
        "meter": "mono",
    }
    base.update(data)
    return SimpleNamespace(data=base)


def _grs_fee(**data: object) -> float:

    resolved = snapshot_resolve._resolve_snapshot(
        _grs_entry(**data),  # type: ignore[arg-type]
        _grs(),
    )
    return float(resolved.energy.yearly_fixed_fee)


def test_direct_debit_comes_off_the_standing_charge_for_an_entry_that_pays_that_way() -> (
    None
):
    assert _grs_fee(direct_debit=True) == pytest.approx(230.0)
    assert _grs_fee(direct_debit=False) == pytest.approx(250.0)
    # A household that was never asked is billed the figure its card leads
    # with, not the reduced one.
    assert _grs_fee() == pytest.approx(250.0)


def test_a_resolved_snapshot_no_longer_carries_the_reduction() -> None:
    """Cleared either way, the way the volume tranche is: it is a fact about
    the card that has been answered for this entry, and a snapshot still
    holding it would look unresolved to the next reader of it."""

    for answer in (True, False):
        resolved = snapshot_resolve._resolve_snapshot(
            _grs_entry(direct_debit=answer),  # type: ignore[arg-type]
            _grs(),
        )
        assert resolved.direct_debit_discount_eur is None


def test_a_stored_answer_does_not_reach_a_card_that_grants_no_reduction() -> None:
    """The registry flag is asked about the CARD in hand, so an answer stored
    against Groene stroom cannot discount a 1.800 kWh entry, and cannot
    discount another supplier's row on the comparison page either."""

    entry = _entry(direct_debit=True)
    resolved = snapshot_resolve._resolve_snapshot(entry, _tiered_1800())  # type: ignore[arg-type]
    assert resolved.energy.yearly_fixed_fee == pytest.approx(50.0)


_BLANKS = " " * 100_000


# Card text a host could serve instead, about 100,000 characters each, on
# which a pattern was tried again from every place it could start or split a
# run of blanks between two of its own runs in every way: a figure followed by
# blanks and no unit, a row label followed by blanks, a line of the tranche
# row's label with no bracket (280,000, since each costs less), digits with
# no formula after them, the direct-debit sentence broken off at each of its
# figures, row names with no colon after them, a script path naming the
# cards' folder over and over with no closing quote, and a card's href naming
# the card over and over the same way (400,000, since each costs less).
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("pattern", "crafted"),
    [
        pytest.param(
            _energyvision_cards._FIXED_ENERGY_RE,
            "Groene stroom - vast 1" + _BLANKS,
            id="fixed energy",
        ),
        pytest.param(
            _energyvision_cards._FIXED_INJECTION_RE,
            "Injectie - variabel 1" + _BLANKS,
            id="fixed injection",
        ),
        pytest.param(
            _energyvision_cards._TIER_FIXED_RE,
            "Groene stroom (<1.800 kWh - vast tarief) 1" + _BLANKS,
            id="tier",
        ),
        pytest.param(
            _energyvision_cards._TIER_FIXED_RE,
            "Groene stroom " * 20_000,
            id="tier labels",
        ),
        pytest.param(
            _energyvision_cards._TIER_INJECTION_RE,
            "Injectie - variabel" + _BLANKS,
            id="tier injection label",
        ),
        pytest.param(
            _energyvision_cards._TIER_INJECTION_RE,
            "Injectie - variabel 1" + _BLANKS,
            id="tier injection figure",
        ),
        pytest.param(_energyvision_cards._RLP_FORMULA_RE, "1" * 100_000, id="rlp"),
        pytest.param(_energyvision_cards._SPP_FORMULA_RE, "1" * 100_000, id="spp"),
        pytest.param(_energyvision_cards._VAT_RE, "1" * 100_000, id="vat"),
        pytest.param(
            _energyvision_cards._GUARANTEE_RE,
            "garanderen wij in elk geval 1" + _BLANKS,
            id="guarantee",
        ),
        pytest.param(
            _energyvision_cards._DIRECT_DEBIT_RE,
            "vaste vergoeding bedraagt" + _BLANKS,
            id="direct debit label",
        ),
        pytest.param(
            _energyvision_cards._DIRECT_DEBIT_RE,
            "vaste vergoeding bedraagt 250" + _BLANKS,
            id="direct debit fee",
        ),
        pytest.param(
            _energyvision_cards._DIRECT_DEBIT_RE,
            "vaste vergoeding bedraagt 250 . Indien je kiest voor domiciliëring 20"
            + _BLANKS,
            id="direct debit reduction",
        ),
        pytest.param(
            _energyvision_cards._DYN_FORMULA_RE,
            "afnametarief " * 7_700,
            id="dynamic names",
        ),
        pytest.param(
            _energyvision_overlays._BRUSSELS_GREEN_RE,
            "Kosten Groene stroom 1" + _BLANKS,
            id="brussels green",
        ),
        pytest.param(
            _energyvision_wallonia._FIXED_ENERGY_FR_RE,
            "Électricité verte - tarif fixe 1" + _BLANKS,
            id="walloon energy",
        ),
        pytest.param(
            _energyvision_wallonia._FIXED_INJECTION_FR_RE,
            "Injection - variable 1" + _BLANKS,
            id="walloon injection",
        ),
        pytest.param(
            _energyvision_wallonia._TIER_FIXED_FR_RE,
            "Électricité verte (<1.800 kWh - tarif fixe) 1" + _BLANKS,
            id="walloon tier",
        ),
        pytest.param(
            _energyvision_wallonia._TIER_FIXED_FR_RE,
            "Électricité verte " * 20_000,
            id="walloon tier labels",
        ),
        pytest.param(
            _energyvision_wallonia._FEE_FR_RE,
            "Frais fixes 1" + _BLANKS,
            id="walloon fee",
        ),
        pytest.param(
            _energyvision_wallonia._FEE_FR_RE,
            "1" + _BLANKS + "\n" + "Frais fixes" + _BLANKS,
            id="walloon fee above",
        ),
        pytest.param(
            _energyvision_wallonia._EXCISE_FLAT_FR_RE,
            "Accise spéciale 1" + _BLANKS,
            id="walloon excise",
        ),
        pytest.param(
            _energyvision_wallonia._CV_FR_RE,
            "certificats verts et certificats de cogénération 1" + _BLANKS,
            id="walloon certificates",
        ),
        pytest.param(
            _energyvision_wallonia._CV_FR_RE,
            "certificats verts et certificats de cogénération " * 2_000,
            id="walloon certificate labels",
        ),
        pytest.param(
            energyvision._SCRIPT_SRC_RE,
            'src="' + "/tariefkaarten" * 7_150,
            id="listing script",
        ),
        pytest.param(
            energyvision._card_href_re("GRS", "BXL-nl"),
            'href="/sites/default/files/' + "EV-1026-GRS-BXL-nl.pdf" * 18_000,
            id="index page",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    pattern: re.Pattern[str], crafted: str
) -> None:
    started = time.perf_counter()
    assert pattern.search(crafted) is None
    assert time.perf_counter() - started < 2.0


def test_the_tranche_is_filled_by_the_kwh_a_netting_meter_leaves() -> None:
    """The Walloon card guarantees "1 800 kWh facturés à ce tarif fixe" and a
    home on compensation is invoiced its draw less its export. Shared out over
    the gross draw, half of the 1.500 kWh billed here were put on the formula."""
    mean = 129.317 / 1000.0
    formula = 1.12 * 1.06 * mean + 0.020 * 1.06

    def rate(drawn: float, fed_in: float, regime: str = "compensation") -> float:
        meters = SimpleNamespace(_annual_kwh=drawn, _annual_injection_kwh=fed_in)
        return _blended_rate(_entry(meters, solar_regime=regime), mean)

    assert rate(3500.0, 2000.0) == pytest.approx(0.1060)
    assert rate(5000.0, 2000.0) * 3000 == pytest.approx(1800 * 0.1060 + 1200 * formula)
    # Feeding in all it draws bills no kWh, and any billed is the tranche's.
    assert rate(3500.0, 4000.0) == pytest.approx(0.1060)
    # Sold rather than netted, every kWh drawn is billed.
    sold = rate(3500.0, 2000.0, "injection")
    assert sold * 3500 == pytest.approx(1800 * 0.1060 + 1700 * formula)
    # A quote carries no coordinator and reads the figures frozen on it.
    quoted = _entry(
        solar_regime="compensation",
        annual_consumption_kwh=3500.0,
        quoted_annual_netted_kwh=2000.0,
    )
    assert _blended_rate(quoted, mean) == pytest.approx(0.1060)
    # As one does that asks a home selling its export what compensation costs.
    meters = SimpleNamespace(
        _annual_kwh=3500.0, _annual_kwh_full_year=True, _annual_injection_kwh=2000.0
    )
    selling = _entry(meters, solar_regime="injection")
    asked = _quote_entry(cast(Any, selling), "compensation", meter=None)
    assert _blended_rate(cast(Any, asked), mean) == pytest.approx(0.1060)
