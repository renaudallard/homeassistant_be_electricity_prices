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

"""OCTA+ PDF extractor tests against April 2026 fixtures."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections.abc import Callable
from dataclasses import fields, replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices.cohort_legs import _manual_energy_leg
from custom_components.be_electricity_prices.const import FLUVIUS_KEYS
from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers._octaplus_overlays import (
    _extract_flanders_renewables,
    _extract_taxes,
    _extract_wallonia_renewables,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    ImpactRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import ExtractorError
from custom_components.be_electricity_prices.providers.octaplus import (
    _meter_value,
    parse_snapshot,
)
from custom_components.be_electricity_prices.signing_month import (
    _signed_as,
    credited_from,
)
from custom_components.be_electricity_prices.snapshot_codec import _energy_to_dict
from custom_components.be_electricity_prices.welcome_credit import (
    grants_a_welcome_credit,
)
from tests import FIXTURES, fixture_text, make_entry, make_snapshot


def _text(name: str) -> str:
    return fixture_text(name, aligned=True)


def test_octaplus_is_registered() -> None:
    assert "octaplus" in EXTRACTORS
    assert EXTRACTORS["octaplus"].label == "OCTA+"
    contract_ids = {c.id for c in EXTRACTORS["octaplus"].contracts}
    assert "octaplus_fixed" in contract_ids
    assert "octaplus_dynamic" in contract_ids
    assert "octaplus_fixed_impact" in contract_ids
    assert len(contract_ids) == 15
    # Impact comptage is a Walloon CWaPE concept; the Flanders fixed cards
    # carry no Impact block, so the variants must not be offered there.
    for impact_id in (
        "octaplus_fixed_impact",
        "octaplus_boostfix_impact",
        "octaplus_ecoboostfix_impact",
    ):
        impact = next(c for c in EXTRACTORS["octaplus"].contracts if c.id == impact_id)
        assert impact.regions == frozenset({"wallonia"})


def test_fixed_wallonia_extracts_meter_rates() -> None:
    snap = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_w.pdf"), "wallonia")
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1586)
    assert snap.energy.peak == pytest.approx(0.1867)
    assert snap.energy.offpeak == pytest.approx(0.1377)
    assert snap.energy.exclusive_night == pytest.approx(0.1485)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)
    # Injection is the second number on the 'Compteur monohoraire' line; a
    # column-index regression that grabbed the consumption rate instead
    # would over-credit feed-in ~3.4x. It sits under the card's "Prix
    # estimés" heading, so it is the fallback and not the rate.
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0472)


def test_variable_energy_carries_the_monthly_rlp_formula() -> None:
    """A variable card says the page-1 figures are not the rate: "Les prix de
    l'electricite consommee mentionnes en page 1 sont purement indicatifs et
    sont bases sur la valeur actuelle du parametre 'V-test' ... les prix
    moyens attendus pour les 12 mois a venir". A forward estimate of a year
    is not a lagged index, and we were billing it."""
    from custom_components.be_electricity_prices.providers._rates import VariableRates

    snap = parse_snapshot(
        "octaplus_smartvariable", _text("octaplus_smartvariable_w.pdf"), "wallonia"
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True
    # The profile of every operator's column averaged, which gives the "Epex
    # RLP Mois" octaplus.be/prixelec publishes.
    assert (energy.rlp_indexed, energy.rlp_blend) == (True, "columns")
    # HTVA on the card, TVAC in the snapshot, so every coefficient carries 1,06.
    assert energy.formula_factor == pytest.approx(1.150 * 1.06)
    assert energy.formula_base == pytest.approx(10.0 / 1000.0 * 1.06)
    assert energy.formula_factor_peak == pytest.approx(1.290 * 1.06)
    assert energy.formula_factor_offpeak == pytest.approx(1.011 * 1.06)
    # The printed estimate survives as the fallback for a keyless entry.
    assert energy.current == pytest.approx(0.1516)


def test_the_night_circuit_gets_its_own_formula() -> None:
    """ "exclusif nuit : Epex RLP M * 1,061" sits between the off-peak 1,011
    and the mono 1,150, so routing that circuit onto either neighbour is
    wrong by 5 to 8% on the meter that draws the large volumes."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.pricing import (
        MeterType,
        energy_eur_per_kwh,
    )

    snap = parse_snapshot(
        "octaplus_smartvariable", _text("octaplus_smartvariable_w.pdf"), "wallonia"
    )
    leg = _cohort_energy_from_archived(snap)
    assert leg is not None
    mean = 0.078812

    def rate(hour: int, meter: MeterType) -> float:
        when = datetime(2026, 4, 15, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        return energy_eur_per_kwh(leg, when, mean, meter=meter, region="wallonia")

    night = rate(3, "exclusive_night")
    assert night == pytest.approx((1.061 * mean + 0.010) * 1.06)
    # Its own formula, not the off-peak pair it sits next to, and the same
    # whatever the hour: it is a separate circuit, not a time band.
    assert night != pytest.approx(rate(3, "bi"))
    assert rate(14, "exclusive_night") == pytest.approx(night)


def test_the_august_variable_card_states_the_same_formula() -> None:
    """The August redesign reworded the meter labels and padded the numbers
    ("mono-horaire (simple) : Epex RLP M * 1,150 + 10,000"). Same contract,
    so the same coefficients have to come out."""
    from custom_components.be_electricity_prices.providers._rates import VariableRates

    apr = parse_snapshot(
        "octaplus_smartvariable", _text("octaplus_smartvariable_w.pdf"), "wallonia"
    ).energy
    assert isinstance(apr, VariableRates)
    assert apr.formula_factor_exclusive_night == pytest.approx(1.061 * 1.06)


def test_a_card_without_the_formula_keeps_its_printed_rates() -> None:
    """A layout drift must not silently bill the V-test estimate as if it
    were the contract, but it must not lose the entry its energy leg either.
    Dropping to the printed rates is the honest middle, and the live check is
    what says the formula went missing."""
    from custom_components.be_electricity_prices.providers._rates import VariableRates

    text = _text("octaplus_smartvariable_w.pdf").replace("Epex RLP", "Epex XXX")
    energy = parse_snapshot("octaplus_smartvariable", text, "wallonia").energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is False
    assert energy.formula_factor is None
    assert energy.current == pytest.approx(0.1516)


def test_fixed_injection_carries_the_monthly_spp_formula() -> None:
    """ "Le prix de votre injection est indexé mensuellement sur base du
    paramètre d'indexation de la Epex SPP ... monohoraire : Epex SPP x 0,852
    - 13,39". The printed 4,72 c€/kWh is in the "Prix estimés" column and the
    card says the month's Epex "ne sera connue qu'en fin de mois", so the
    formula is the contract and the figure is the fallback."""
    snap = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_w.pdf"), "wallonia")
    inj = snap.injection
    assert inj is not None
    assert inj.factor == pytest.approx(0.852)
    assert inj.base == pytest.approx(-13.39 / 1000.0)
    assert inj.spp_indexed is True
    assert inj.formula == "Epex SPP x 0,852 - 13,39"


def test_fixed_injection_is_never_priced_per_hour() -> None:
    """Epex SPP is a monthly mean. Reading its coefficients as an hourly
    formula would credit whatever the current slot costs, which on a fixed
    card is not even an index the contract names."""
    from custom_components.be_electricity_prices.injection import (
        _injection_is_spot_formula,
    )

    snap = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_w.pdf"), "wallonia")
    assert snap.injection is not None
    assert _injection_is_spot_formula(snap.injection, snap.energy) is False


def test_every_non_dynamic_kind_gets_the_spp_formula() -> None:
    """Fixed, Impact and Variable all print the same paragraph, so all three
    settle on it. Only the dynamic cards index per quarter-hour."""
    for cid, fixture in (
        ("octaplus_fixed", "octaplus_fixed_w.pdf"),
        ("octaplus_fixed_impact", "octaplus_fixed_w.pdf"),
        ("octaplus_smartvariable", "octaplus_smartvariable_w.pdf"),
    ):
        snap = parse_snapshot(cid, _text(fixture), "wallonia")
        assert snap.injection is not None, cid
        assert snap.injection.spp_indexed is True, cid
        assert snap.injection.factor == pytest.approx(0.852), cid

    dyn = parse_snapshot(
        "octaplus_dynamic", _text("octaplus_dynamic_w.pdf"), "wallonia"
    )
    assert dyn.injection is not None
    assert dyn.injection.spp_indexed is False


@pytest.mark.parametrize(
    ("contract_id", "fixture", "formula"),
    [
        ("octaplus_fixed", "octaplus_fixed_w_nov2023.pdf", "Belpex * 0,915 – 19,83"),
        ("octaplus_ecofixed", "octaplus_fixed_w_nov2023.pdf", "Belpex * 0,915 – 19,83"),
        ("octaplus_fixed", "octaplus_fixed_w_mar2025.pdf", "Belpex M * 0,915 – 19,83"),
        (
            "octaplus_smartvariable",
            "octaplus_smartvariable_w_jul2024.pdf",
            "Belpex M * 0,915 – 19,83",
        ),
    ],
)
def test_a_card_before_april_2025_reads_its_monthly_belpex_formula(
    contract_id: str, fixture: str, formula: str
) -> None:
    """Up to March 2025 the feed-in sentence names the Belpex itself, "Le prix
    de votre injection est indexé mensuellement sur base du paramètre
    d'indexation de la Belpex ... monohoraire : Belpex M * 0,915 – 19,83", the
    plain monthly mean. Read with no formula, a contract signed on one was
    credited the SPP formulas of the cards from April 2025."""
    inj = parse_snapshot(contract_id, _text(fixture), "wallonia").injection
    assert inj is not None
    assert inj.factor == pytest.approx(0.915)
    assert inj.base == pytest.approx(-19.83 / 1000.0)
    assert inj.formula == formula
    assert inj.month_indexed is True
    assert inj.spp_indexed is False


def test_the_monthly_belpex_formula_gives_the_cards_own_estimate() -> None:
    """The November 2023 card prices its estimate "sur base de la dernière
    valeur de la Belpex connue (86,4 €/MWh HTVA)", October's plain mean, and
    prints 5,92 c€/kWh: the formula read is that one, on that index."""
    text = _text("octaplus_fixed_w_nov2023.pdf")
    assert "(86,4 €/MWh HTVA)" in " ".join(text.split())
    inj = parse_snapshot("octaplus_fixed", text, "wallonia").injection
    assert inj is not None and inj.factor is not None and inj.base is not None
    assert inj.current == pytest.approx(0.0592)
    assert inj.factor * 0.0864 + inj.base == pytest.approx(0.0592, abs=5e-5)


def test_the_amr_clause_is_not_read_as_the_monthly_feed_in() -> None:
    """The same card quotes the AMR consumption formula as "Belpex * 1,02 +
    9,21". Without the feed-in sentence nothing is read, rather than that."""
    text = _text("octaplus_fixed_w_nov2023.pdf")
    assert re.search(r"Belpex \* 1,02 \+ 9,21", text)
    cut = re.sub(r"Le\s+prix\s+de\s+votre\s+injection", "Le prix", text)
    inj = parse_snapshot("octaplus_fixed", cut, "wallonia").injection
    assert inj is not None
    assert inj.factor is None and inj.base is None
    assert inj.month_indexed is False
    assert inj.current == pytest.approx(0.0592)


def test_a_cohort_signed_before_april_2025_keeps_its_belpex_formula() -> None:
    """A contract signed on the March 2025 card is credited its own formula
    on the plain monthly mean in August 2026, not that card's SPP one."""
    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_injection_from_archived,
    )
    from custom_components.be_electricity_prices.injection import (
        _injection_is_spot_formula,
    )

    signed = parse_snapshot(
        "octaplus_fixed", _text("octaplus_fixed_w_mar2025.pdf"), "wallonia"
    )
    august = parse_snapshot(
        "octaplus_fixed", _text("octaplus_fixed_w_aug.pdf"), "wallonia"
    )
    assert august.injection is not None and august.injection.spp_indexed
    leg = _cohort_injection_from_archived(signed, august)
    assert leg is not None
    assert leg.factor == pytest.approx(0.915)
    assert leg.base == pytest.approx(-19.83 / 1000.0)
    assert leg.month_indexed is True
    assert leg.spp_indexed is False
    assert _injection_is_spot_formula(leg, august.energy) is False


@pytest.mark.parametrize(
    ("signed_on", "source", "mean", "expected"),
    [
        # The month's plain mean, on the formula of the card signed.
        ("octaplus_fixed_w_mar2025.pdf", {"api_key": "k"}, 0.12932, 0.0984978),
        # None yet, or no day-ahead source: the figure that card printed, never
        # the 4,42 August's card prints on the solar-weighted Belpex.
        ("octaplus_fixed_w_mar2025.pdf", {"api_key": "k"}, None, 0.0980),
        ("octaplus_fixed_w_mar2025.pdf", {}, None, 0.0980),
        # Signed on August's own index, which is held for neither: unmoved.
        ("octaplus_fixed_w_aug.pdf", {"api_key": "k"}, 0.12932, 0.0442),
        ("octaplus_fixed_w_aug.pdf", {}, None, 0.0442),
    ],
    ids=["month-mean", "no-prices-yet", "no-source", "same-index", "same-no-source"],
)
async def test_the_live_feed_in_reads_the_index_the_contract_was_signed_on(
    hass: HomeAssistant,
    freezer: Any,
    monkeypatch: pytest.MonkeyPatch,
    signed_on: str,
    source: dict[str, Any],
    mean: float | None,
    expected: float,
) -> None:
    """The sensor, the projection and the year to date credit one contract on
    one index. The tick asked the running card which one, so a contract signed
    in March 2025 was shown August 2026's estimate, another contract's, beside
    a year to date credited on its own formula."""
    from custom_components.be_electricity_prices import coordinator_costs
    from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_fetched_at,
        _monthly_snapshots,
    )

    freezer.move_to("2026-08-20 12:00:00+02:00")
    signed = parse_snapshot("octaplus_fixed", _text(signed_on), "wallonia")
    august = parse_snapshot(
        "octaplus_fixed", _text("octaplus_fixed_w_aug.pdf"), "wallonia"
    )
    entry = make_entry(
        supplier="octaplus",
        contract="octaplus_fixed",
        solar_regime="injection",
        contract_start_date="2025-03-10",
        **source,
    )
    entry.add_to_hass(hass)
    key = ("octaplus", "octaplus_fixed", "wallonia", "2025-03")
    _monthly_snapshots(hass)[key] = signed
    _monthly_fetched_at(hass)[key] = datetime(2026, 8, 20, tzinfo=UTC)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = coord._snapshot_raw = august
    quiet = ("_maybe_refresh_snapshot", "_track_monthly_peak", "_save_persistent")
    for name in (*quiet, "_ensure_historical_spots", "_ensure_spp_weights"):
        monkeypatch.setattr(coord, name, AsyncMock())
    monkeypatch.setattr(coord, "_fetch_spot_prices", AsyncMock(return_value={}))
    monkeypatch.setattr(coord, "_monthly_spot_mean", lambda *_args: mean)
    projected = AsyncMock(return_value=None)
    monkeypatch.setattr(coordinator_costs, "_compute_projected_year_cost", projected)
    monkeypatch.setattr(
        coordinator_costs, "_compute_current_year_cost", AsyncMock(return_value=0.0)
    )
    data = await coord._update_body()
    assert data.injection_price_eur_per_kwh == pytest.approx(expected)
    assert set(data.injection_hourly.values()) == {data.injection_price_eur_per_kwh}
    credited = projected.await_args.kwargs["credited"].injection  # type: ignore[union-attr]
    assert credited.current == pytest.approx(expected)


@pytest.mark.parametrize(
    ("contract_id", "fixture", "line", "figure"),
    [
        # Consumption twice, injection twice: the first injection column, the
        # 3,49 the Fixed card of July 2024 prints.
        (
            "octaplus_smartvariable",
            "octaplus_smartvariable_w_jul2024.pdf",
            "Compteur monohoraire 8,39 11,54 3,49 4,90",
            0.0349,
        ),
        # Consumption twice, injection once: the 1,92 of Fixed's July 2025.
        (
            "octaplus_flux",
            "octaplus_flux_w_jul2025.pdf",
            "Compteur monohoraire 8,07 11,14 1,92",
            0.0192,
        ),
        (
            "octaplus_smartvariable",
            "octaplus_smartvariable_w_may2025.pdf",
            "Compteur monohoraire 10,23 11,89 -0,99 1,23",
            -0.0099,
        ),
        # One fixed price, injection twice.
        (
            "octaplus_fixed",
            "octaplus_fixed_w_nov2023.pdf",
            "Compteur monohoraire 19,77 5,92 8,73",
            0.0592,
        ),
    ],
)
def test_the_printed_feed_in_figure_is_the_first_injection_column(
    contract_id: str, fixture: str, line: str, figure: float
) -> None:
    """Up to 2025 the variable cards print their consumption twice, "Prix
    mensuels" and "Prix estimés", ahead of the injection columns. Read as the
    meter line's second figure, they credited the consumption estimate as
    the feed-in wherever the formula could not be resolved."""
    text = _text(fixture)
    assert line in text
    inj = parse_snapshot(contract_id, text, "wallonia").injection
    assert inj is not None
    assert inj.current == pytest.approx(figure)


def test_august_redesign_formula_is_parsed() -> None:
    """OCTA+ reissued every card in August 2026 renaming the parameter to
    "Epex SPP M" and swapping the x for a star. The regex required a literal
    x, so the credit silently fell back to the printed V-test estimate on
    every live card while the April fixtures kept the tests green."""
    snap = parse_snapshot(
        "octaplus_fixed", _text("octaplus_fixed_w_aug.pdf"), "wallonia"
    )
    inj = snap.injection
    assert inj is not None
    assert snap.publication_label == "08/2026"
    assert inj.factor == pytest.approx(0.856)
    assert inj.base == pytest.approx(-16.20 / 1000.0)
    assert inj.spp_indexed is True
    assert inj.formula == "Epex SPP M * 0,8560 – 16,20"


def test_august_card_still_parses_everything_else() -> None:
    """The redesign moved more than the formula. Pin the rest of the card so a
    later reissue cannot quietly drop a DSO or a levy."""
    snap = parse_snapshot(
        "octaplus_fixed", _text("octaplus_fixed_w_aug.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1680)
    assert snap.energy.peak == pytest.approx(0.1978)
    assert snap.energy.offpeak == pytest.approx(0.1459)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)
    assert {"ores", "resa", "aieg", "aiesh"} <= set(snap.dsos)
    assert snap.taxes.wallonia_renewables > 0.0
    assert snap.taxes.federal_excise > 0.0


def test_the_parameter_name_alone_is_not_a_formula() -> None:
    """The August prose names the parameter before stating the formula:
    "sur base du paramètre « Epex SPP M » dont les dernières valeurs". The
    optional M has to be followed by the operator or that sentence binds as a
    formula with whatever digits happen to follow it."""
    from custom_components.be_electricity_prices.providers._octaplus_formulas import (
        _SPP_FORMULA_RE,
    )

    assert _SPP_FORMULA_RE.findall("le paramètre « Epex SPP M » dont 0,85 - 2,2") == []
    assert _SPP_FORMULA_RE.findall("Epex SPP M * 0,8560 – 16,20") == [
        ("0,8560", "–", "16,20")
    ]


def test_disagreeing_meter_formulas_keep_the_estimate() -> None:
    """The card states one formula per meter configuration and they are equal
    today. InjectionRates holds a single pair, so a card that splits them must
    fall back to the printed estimate rather than bill two of the three meter
    types on the wrong formula."""
    text = _text("octaplus_fixed_w.pdf").replace(
        "bihoraire heures creuses : Epex SPP x 0,852",
        "bihoraire heures creuses : Epex SPP x 0,900",
    )
    snap = parse_snapshot("octaplus_fixed", text, "wallonia")
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0472)
    assert snap.injection.factor is None
    assert snap.injection.spp_indexed is False


def test_fixed_impact_extracts_three_cwape_bands() -> None:
    # Impact comptage prices the three CWaPE bands (Eco / Medium / Pic) as
    # the supplier energy, pairing with the DSO's Impact distribution bands.
    from custom_components.be_electricity_prices.providers._rates import ImpactRates

    snap = parse_snapshot(
        "octaplus_fixed_impact", _text("octaplus_fixed_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, ImpactRates)
    assert snap.energy.eco == pytest.approx(0.1284)
    assert snap.energy.medium == pytest.approx(0.1683)
    assert snap.energy.pic == pytest.approx(0.1972)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)
    # Injection is the same flat feed-in credit as the standard Fixed card.
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0472)
    # The Walloon DSO carries the matching Impact distribution bands.
    ores = snap.dsos["ores"]
    assert ores.distribution_pic is not None
    assert ores.distribution_eco is not None


@pytest.mark.parametrize("month", [None, date(2026, 11, 1)])
@pytest.mark.parametrize(
    "contract",
    ["octaplus_boostfix_impact", "octaplus_ecoboostfix_impact"],
)
async def test_a_fixed_impact_contract_keeps_the_bands_it_was_signed_at(
    hass: HomeAssistant, freezer: Any, contract: str, month: date | None
) -> None:
    """On the live tick and on a past month. It moved with every new card,
    where Boost Fix off the same document kept its rates. The signing card
    is a stored one: no row written before says its bands are fixed."""
    from dataclasses import replace
    from unittest.mock import AsyncMock, MagicMock, patch

    from custom_components.be_electricity_prices.cohort import (
        _cohort_legs,
        _effective_snapshot_for_month,
    )
    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import ImpactRates
    from custom_components.be_electricity_prices.snapshot_codec import (
        _snapshot_from_dict,
        _snapshot_to_dict,
    )
    from tests import make_entry

    freezer.move_to("2026-12-22 12:00:00+01:00")
    card = parse_snapshot(contract, _text("octaplus_boostfix_w_oct.pdf"), "wallonia")
    signed = _snapshot_from_dict(_snapshot_to_dict(card, fetched_at=datetime.now(UTC)))
    assert isinstance(signed.energy, ImpactRates)
    later = replace(
        signed,
        dsos={"ores": replace(signed.dsos["ores"], distribution_pic=0.5)},
        taxes=replace(signed.taxes, federal_excise=0.09),
        energy=replace(
            signed.energy, pic=0.9, medium=0.8, eco=0.7, yearly_fixed_fee=1.0
        ),
    )
    entry = make_entry(
        supplier="octaplus",
        contract=contract,
        contract_start_date="2026-10-05",
        dso_tariff_mode="impact",
    )
    args = (hass, MagicMock(), EXTRACTORS["octaplus"], contract, "wallonia")
    with (
        patch(
            "custom_components.be_electricity_prices.cohort.month_card",
            AsyncMock(return_value=signed),
        ),
        patch(
            "custom_components.be_electricity_prices.cohort._snapshot_for_month",
            AsyncMock(return_value=later),
        ),
    ):
        if month is None:
            legs = await _cohort_legs(*args, entry, later)
            billed = legs.splice(later)
            assert legs.card == "10/2026"
        else:
            billed = await _effective_snapshot_for_month(*args, month, later, entry)
    assert billed.energy == signed.energy
    # The network and the taxes are the delivery month's.
    assert (billed.dsos, billed.taxes) == (later.dsos, later.taxes)
    assert billed.dsos != signed.dsos and billed.taxes != signed.taxes


def test_only_the_contracts_with_fixed_bands_are_held_to_them() -> None:
    from custom_components.be_electricity_prices.providers import (
        EXTRACTORS,
        bands_are_fixed,
    )

    held = {
        contract.id
        for extractor in EXTRACTORS.values()
        for contract in extractor.contracts
        if bands_are_fixed(extractor.id, contract.id)
    }
    assert held == {
        "octaplus_fixed_impact",
        "octaplus_boostfix_impact",
        "octaplus_ecoboostfix_impact",
        "totalenergies_mycomfort_smart_fixed",
    }
    assert not bands_are_fixed("octaplus", "gone") and not bands_are_fixed(None, None)


def test_the_october_2026_range_parses_on_the_same_template() -> None:
    """OCTA+ replaced Fixed, Flux, Eco Fixed and Eco Flux with the Boost range
    on its October 2026 cards. They keep the August template, so the fixed card
    reads its printed rates and Impact bands and the variable one its monthly
    formula, with the feed-in on the Epex SPP M like every other static card."""
    from custom_components.be_electricity_prices.providers._rates import ImpactRates

    fixed = parse_snapshot(
        "octaplus_boostfix", _text("octaplus_boostfix_w_oct.pdf"), "wallonia"
    )
    assert isinstance(fixed.energy, FixedRates)
    assert fixed.publication_label == "10/2026"
    assert fixed.energy.single == pytest.approx(0.2027)
    assert fixed.energy.peak == pytest.approx(0.2372)
    assert fixed.energy.offpeak == pytest.approx(0.1772)
    assert fixed.energy.exclusive_night == pytest.approx(0.1904)
    assert fixed.energy.yearly_fixed_fee == pytest.approx(110.0)
    assert fixed.injection is not None
    assert fixed.injection.spp_indexed is True
    assert fixed.injection.factor == pytest.approx(0.879)
    assert fixed.injection.base == pytest.approx(-0.01615)

    impact = parse_snapshot(
        "octaplus_boostfix_impact", _text("octaplus_boostfix_w_oct.pdf"), "wallonia"
    )
    assert isinstance(impact.energy, ImpactRates)
    assert impact.energy.pic == pytest.approx(0.2499)
    assert impact.energy.medium == pytest.approx(0.2146)
    assert impact.energy.eco == pytest.approx(0.1658)

    flex = parse_snapshot(
        "octaplus_ecoboostflex", _text("octaplus_ecoboostflex_v_oct.pdf"), "flanders"
    )
    assert isinstance(flex.energy, VariableRates)
    assert flex.energy.month_indexed is True
    assert flex.energy.formula_factor == pytest.approx(1.056 * 1.06)
    assert flex.energy.formula_base == pytest.approx(33.45 / 1000.0 * 1.06)
    assert flex.energy.formula_factor_peak == pytest.approx(1.194 * 1.06)
    assert flex.energy.formula_factor_offpeak == pytest.approx(0.932 * 1.06)
    assert flex.energy.formula_factor_exclusive_night == pytest.approx(0.974 * 1.06)
    assert flex.energy.yearly_fixed_fee == pytest.approx(150.0)
    assert flex.valid_until == date(2026, 10, 31)


# The values paramètres_forward_fr.pdf (octaplus.be/prixattendus) lists for
# November 2026, in EUR/MWh HTVA: what that month's cards compute the estimates
# on their first page at.
_V_TEST_NOVEMBER_2026 = {
    "consumption weighted": 180.031,
    "consumption arithmetic": 173.23,
    "injection arithmetic": 145.611,
    "injection weighted": 93.778,
}


def test_the_november_2026_dynamic_card_is_read_in_its_own_units() -> None:
    """The November 2026 cards state the consumption formula in c€/kWh, "en
    cEUR/kWh HTVA : Epex 15' * 1,094 + 0,5520" where October printed "1,094 +
    5,520" in EUR/MWh, and the feed-in one as "en €/kWh HTVA : Epex 15' *
    0,0922 – 1,31" where October printed "0,9220 – 13,09" in €/MWh. The lead
    took EUR/MWh only, so the card did not parse. Read in its own units it bills
    what October's did, and the estimates on its first page, 20,67 c€/kWh for
    consumption and 12,12 for feed-in, come out of its formulas at the month's
    V-test values."""
    text = _text("octaplus_dynamic_v_nov.pdf")
    snap = parse_snapshot("octaplus_dynamic", text, "flanders")
    assert snap.publication_label == "11/2026"
    assert isinstance(snap.energy, DynamicRates)
    # 1,094 x 1,06, and 0,5520 c€/kWh / 100 x 1,06.
    assert snap.energy.factor == pytest.approx(1.15964)
    assert snap.energy.base == pytest.approx(0.0058512)
    assert snap.energy.quarter_hourly is True
    assert snap.injection is not None
    factor, base = snap.injection.factor, snap.injection.base
    assert factor is not None
    assert base is not None
    # 0,0922 on the parameter in EUR/MWh gives c€/kWh: 0,922 on the spot.
    assert factor == pytest.approx(0.922)
    assert base == pytest.approx(-0.0131)

    assert "Smart Meter Regime (SMR) 3 20,67 12,12" in text
    v_test = _V_TEST_NOVEMBER_2026
    consumption = snap.energy.factor * v_test["consumption arithmetic"] / 1000
    assert consumption + snap.energy.base == pytest.approx(0.2067, abs=5e-5)
    feed_in = factor * v_test["injection arithmetic"] / 1000
    assert feed_in + base == pytest.approx(0.1212, abs=5e-5)


def test_the_november_2026_variable_card_is_read_in_its_own_units() -> None:
    """The variable and fixed cards moved the same way: "en cEUR/kWh HTVA :
    mono-horaire (simple) : Epex RLP M * 1,066 + 0,6770" where October printed
    "1,066 + 6,770" in EUR/MWh, and the feed-in "en €/kWh HTVA : Epex SPP M *
    0,0879 – 1,61" where it printed "0,8790 – 16,15". These cards parsed, read
    as EUR/MWh, with every base and the feed-in factor ten times too small. The
    estimates on the first page, the Impact rows included, come out of the
    formulas read in their own units at the month's V-test values."""
    text = _text("octaplus_boostflex_w_nov.pdf")
    snap = parse_snapshot("octaplus_boostflex", text, "wallonia")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True
    # 1,066 x 1,06, and 0,6770 c€/kWh / 100 x 1,06.
    assert energy.formula_factor == pytest.approx(1.12996)
    assert energy.formula_base == pytest.approx(0.0071762)
    assert energy.formula_base_pic == pytest.approx(0.0071762)
    inj = snap.injection
    assert inj is not None
    assert inj.spp_indexed is True
    assert inj.factor is not None
    assert inj.base is not None
    assert inj.factor == pytest.approx(0.879)
    assert inj.base == pytest.approx(-0.0161)

    v_test = _V_TEST_NOVEMBER_2026["consumption weighted"] / 1000
    printed = [
        (energy.formula_factor, energy.formula_base, 0.2106),
        (energy.formula_factor_peak, energy.formula_base_peak, 0.2524),
        (energy.formula_factor_offpeak, energy.formula_base_offpeak, 0.1795),
        (
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
            0.1955,
        ),
        (energy.formula_factor_pic, energy.formula_base_pic, 0.2679),
        (energy.formula_factor_medium, energy.formula_base_medium, 0.2251),
        (energy.formula_factor_eco, energy.formula_base_eco, 0.1656),
    ]
    for factor, base, estimate in printed:
        assert factor is not None
        assert base is not None
        assert factor * v_test + base == pytest.approx(estimate, abs=5e-5)
    assert "Compteur monohoraire 21,06 6,63" in text
    feed_in = inj.factor * _V_TEST_NOVEMBER_2026["injection weighted"] / 1000
    assert feed_in + inj.base == pytest.approx(0.0663, abs=5e-5)
    assert inj.current == pytest.approx(0.0663)


@pytest.mark.parametrize(
    ("name", "contract", "region", "printed", "factor", "base", "v_test", "estimate"),
    [
        (
            "octaplus_boostflex_w_nov_reissue.pdf",
            "octaplus_boostflex",
            "wallonia",
            "Epex SPP M * 0,8790 – 1,61",
            0.879,
            -0.0161,
            "injection weighted",
            0.0663,
        ),
        (
            "octaplus_smartvariable_w_nov.pdf",
            "octaplus_smartvariable",
            "wallonia",
            "Epex SPP M * 0,8520 – 1,34",
            0.852,
            -0.0134,
            "injection weighted",
            0.0665,
        ),
        (
            "octaplus_dynamic_v_nov_reissue.pdf",
            "octaplus_dynamic",
            "flanders",
            "Epex 15' * 0,9220 –",
            0.922,
            -0.0131,
            "injection arithmetic",
            0.1212,
        ),
    ],
    ids=["boostflex", "smartvariable", "dynamic"],
)
def test_the_reissued_november_2026_cards_credit_what_october_did(
    name: str,
    contract: str,
    region: str,
    printed: str,
    factor: float,
    base: float,
    v_test: str,
    estimate: float,
) -> None:
    """OCTA+ put up its November cards again on 5 November with the feed-in
    factor printed for the parameter in c€/kWh, "Epex SPP M * 0,8790 – 1,61"
    where the cards of 1 November printed "0,0879 – 1,61", under the same "en
    €/kWh HTVA". Read as the first ones were, every card credited ten times
    the feed-in: 8,79 on the solar index, 9,22 on the dynamic cards' spot. The
    estimate on the first page comes out of the factor read now at the month's
    V-test value, as it does on the first cards."""
    text = _text(name)
    assert printed in " ".join(text.split())
    snap = parse_snapshot(contract, text, region)
    assert snap.publication_label == "11/2026"
    inj = snap.injection
    assert inj is not None
    assert inj.factor is not None
    assert inj.base is not None
    assert inj.factor == pytest.approx(factor)
    assert inj.base == pytest.approx(base)
    assert inj.factor * _V_TEST_NOVEMBER_2026[v_test] / 1000 + inj.base == (
        pytest.approx(estimate, abs=5e-5)
    )


def test_a_feed_in_factor_either_reading_could_be_is_refused() -> None:
    """Under "€/kWh" the factor is read on whichever parameter puts it between
    0,15 and 2 of the index. A factor both readings put there, or neither, is
    refused: the monthly credit keeps the printed estimate rather than one of
    two credits ten times apart."""
    from custom_components.be_electricity_prices.providers._octaplus_formulas import (
        _feed_in_factor,
    )

    assert _feed_in_factor(0.0879) == pytest.approx(0.879)
    assert _feed_in_factor(0.879) == pytest.approx(0.879)
    assert _feed_in_factor(0.18) is None
    assert _feed_in_factor(5.0) is None
    text = _text("octaplus_boostflex_w_nov_reissue.pdf")
    ambiguous = re.sub(r"(Epex SPP M? ?\* ?)0,8790", r"\g<1>0,1800", text)
    assert ambiguous != text
    snap = parse_snapshot("octaplus_boostflex", ambiguous, "wallonia")
    assert snap.injection is not None
    assert snap.injection.factor is None
    assert snap.injection.current == pytest.approx(0.0663)


def test_a_formula_in_a_unit_no_card_has_used_is_not_read() -> None:
    """Each formula is read in the unit its own sentence states. One stated in a
    unit no card has used, or a consumption formula in the €/kWh only the
    feed-in sentences print, is refused rather than guessed at: the dynamic
    card fails the parse, and a monthly feed-in keeps the printed estimate."""
    dynamic = _text("octaplus_dynamic_v_nov.pdf")
    for unit in ("cEUR/MWh", "EUR/kWh"):
        with pytest.raises(ExtractorError):
            parse_snapshot(
                "octaplus_dynamic",
                dynamic.replace("en cEUR/kWh HTVA", f"en {unit} HTVA"),
                "flanders",
            )
    with pytest.raises(ExtractorError, match="feed-in price not found"):
        parse_snapshot(
            "octaplus_dynamic",
            dynamic.replace("en €/kWh HTVA", "en c€/MWh HTVA"),
            "flanders",
        )

    flex = _text("octaplus_boostflex_w_nov.pdf").replace("en €/kWh", "en c€/MWh")
    snap = parse_snapshot("octaplus_boostflex", flex, "wallonia")
    assert snap.injection is not None
    assert snap.injection.factor is None
    assert snap.injection.spp_indexed is False
    assert snap.injection.current == pytest.approx(0.0663)


@pytest.mark.parametrize(
    ("contract", "fixture", "region", "granted"),
    [
        # "vous recevrez une réduction (*) de 60 € TVA incluse", accorded
        # after "douze mois ininterrompus de consommation" on a credit note.
        ("octaplus_flux", "octaplus_flux_w_jul2025.pdf", "wallonia", 84.8),
        ("octaplus_fixed", "octaplus_fixed_w_nov2025.pdf", "wallonia", 30.0),
        ("octaplus_fixed", "octaplus_fixed_v_jan.pdf", "flanders", 60.0),
        ("octaplus_fixed", "octaplus_fixed_w.pdf", "wallonia", 60.0),
        ("octaplus_fixed_impact", "octaplus_fixed_w.pdf", "wallonia", 60.0),
        ("octaplus_dynamic", "octaplus_dynamic_w.pdf", "wallonia", 65.0),
        # "une note de crédit de 180 € après une année de consommation".
        ("octaplus_fixed", "octaplus_fixed_w_aug.pdf", "wallonia", 180.0),
        # March 2026's holds for contracts signed on the 1st to the 6th only.
        ("octaplus_fixed", "octaplus_fixed_v_mar.pdf", "flanders", None),
        ("octaplus_fixed", "octaplus_fixed_w_mar2025.pdf", "wallonia", None),
        ("octaplus_dynamic", "octaplus_dynamic_v_jan.pdf", "flanders", None),
        ("octaplus_ecoflux", "octaplus_ecoflux_w_mar.pdf", "wallonia", None),
        ("octaplus_boostfix", "octaplus_boostfix_w_oct.pdf", "wallonia", None),
    ],
)
def test_the_year_one_credit_note_is_read_as_an_anniversary_lump(
    contract: str, fixture: str, region: str, granted: float | None
) -> None:
    """Granted to every contract signed on the card once it has run a year.
    The cards before June 2026 call it a "réduction", taken for an offer of a
    few days, and their contracts were never credited."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    snap = parse_snapshot(contract, _text(fixture), region)
    assert snap.welcome_credit_eur == granted
    if granted is not None:
        assert snap.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY
        assert snap.welcome_credit_after_months == 12


def test_a_card_granting_no_note_keeps_the_default_credit_kind() -> None:
    """Every card was marked "anniversary", grant or not, which billed
    nothing differently and rewrote 175 archive rows that grant nothing."""
    from custom_components.be_electricity_prices.const import WELCOME_CREDIT_PRO_RATA
    from custom_components.be_electricity_prices.providers.base import (
        SupplierSnapshot,
    )

    default = next(
        f.default for f in fields(SupplierSnapshot) if f.name == "welcome_credit_kind"
    )
    assert default == WELCOME_CREDIT_PRO_RATA
    for contract, fixture in (
        ("octaplus_fixed", "octaplus_fixed_w_mar2025.pdf"),
        ("octaplus_boostfix", "octaplus_boostfix_w_oct.pdf"),
    ):
        snap = parse_snapshot(contract, _text(fixture), "wallonia")
        assert snap.welcome_credit_eur is None
        assert snap.welcome_credit_kind == default


def test_a_green_cost_with_its_figures_above_the_labels_is_read_whole() -> None:
    """The cogeneration figure stands above its label on the Dynamic cards up
    to April 2025, with "Les prix affichés" on the line after, which was taken
    for the footnote "Les coûts": 0,43 c€/kWh went unbilled. On January 2024's
    the green figure does too, and the other was read for it."""
    text = _text("octaplus_dynamic_v_feb2025.pdf")
    snap = parse_snapshot("octaplus_dynamic", text, "flanders")
    assert snap.taxes.flanders_renewables == pytest.approx(0.01596)
    both = "1,822\nCoûts énergie verte\n0,430\nCoûts cogénération\nLes prix affichés du coût"
    assert _extract_flanders_renewables(both) == pytest.approx(0.02252)
    # One row of the two is a card that changed, not a cheaper one.
    with pytest.raises(ExtractorError, match="surcharge not found"):
        _extract_flanders_renewables("Coûts énergie verte 1,166\nTotal")


def test_a_smart_variable_card_with_wrapped_labels_reads() -> None:
    """Four months of 2024 and 2025 print the fee with no unit and each of the
    day and night figures between the two words of its label: the card was
    refused and a contract signed on it had none."""
    text = _text("octaplus_smartvariable_w_aug2025.pdf")
    snap = parse_snapshot("octaplus_smartvariable", text, "wallonia")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert (
        energy.current,
        energy.peak,
        energy.offpeak,
        energy.exclusive_night,
    ) == pytest.approx((0.1144, 0.127, 0.1018, 0.1064))
    assert energy.yearly_fixed_fee == 65.0
    assert snap.injection is not None
    assert (snap.injection.factor, snap.injection.base) == pytest.approx(
        (0.908, -0.03901)
    )


def test_a_wrapped_label_is_searched_in_time_linear_in_its_figures() -> None:
    started = time.perf_counter()
    assert _meter_value("Heures 1" + "1" * 200_000, "Heures", "creuses") is None
    assert _meter_value("Heures 1 " * 50_000, "Heures", "creuses") is None
    assert time.perf_counter() - started < 2.0


def test_missing_regional_renewables_raises() -> None:
    # The regional green-energy surcharge is mandatory for its region; a
    # miss must raise rather than silently zero ~1.6-3.1 c€/kWh.
    with pytest.raises(ExtractorError, match="Wallonia green-energy"):
        _extract_wallonia_renewables("no green energy row")
    with pytest.raises(ExtractorError, match="Flanders green-energy"):
        _extract_flanders_renewables("no green energy row")


def test_green_energy_cost_is_read_when_it_sits_above_its_label() -> None:
    """The January to May 2026 Smart Variable cards print it on the line above.

    The Flemish block reads "Region flamande / 1,166 / Couts energie verte /
    Couts cogeneration 0,430": the cogeneration value follows its label and
    the green-energy one precedes it. Reading only the label-then-value form
    dropped 1,166 c€/kWh and billed the cogeneration row alone, 0,430 against
    a card total of 1,596, about 41 EUR a year at 3500 kWh.
    """
    both_after = (
        "Région flamande\nCoûts énergie verte 1,166\nCoûts cogénération 0,430\n"
    )
    assert _extract_flanders_renewables(both_after) == pytest.approx(0.01596)

    green_above = (
        "Région flamande\n1,166\nCoûts énergie verte\nCoûts cogénération 0,430\n"
    )
    assert _extract_flanders_renewables(green_above) == pytest.approx(0.01596)


def test_the_green_energy_heading_is_not_read_as_the_row() -> None:
    """The same label heads the block and opens the footnote under it.

    In both places it is followed by its unit or by prose, never by a figure,
    and the tax table above the heading ends in one. Taking the first match
    read 0,2042 as the green-energy cost.
    """
    with_heading = (
        "consommation entre 50.000 & 1.000.000 kWh 4,7467 0,2042\n"
        "Coûts énergie verte\n(c€/kWh)\n"
        "Les coûts « énergie verte » et « cogénération » peuvent être adaptés\n"
        "Région flamande\n1,166\nCoûts énergie verte\nCoûts cogénération 0,430\n"
    )
    assert _extract_flanders_renewables(with_heading) == pytest.approx(0.01596)


def test_missing_federal_tax_tier_raises() -> None:
    # The federal excise + energy contribution are mandatory; a layout
    # drift on the tier row must fail loud, not silently zero them.
    text = "Consommation entre 0 a 3 000 kWh 5,0329 0,2042\n"
    with pytest.raises(ExtractorError, match="federal tax tier"):
        _extract_taxes(text, "wallonia")


def test_an_excise_table_from_0_to_20000_kwh_is_read() -> None:
    """The law of 25 October 2026 set the household excise as one rate over
    tranches from 0 to 20.000 kWh, a table Ecopower's November card prints
    where every earlier one started at 0 to 3.000 kWh. The November card,
    which prints the new rate on the old rows, rewritten on that table reads
    the same rate and contribution."""
    text = _text("octaplus_boostflex_w_nov.pdf")
    new = text.replace("Consommation entre 0 & 3.000 kWh 4,4732 0,00\n", "", 1).replace(
        "Consommation entre 3.000 & 20.000 kWh", "Consommation entre 0 & 20.000 kWh", 1
    )
    assert "0 & 3.000" not in new and "0 & 20.000 kWh 4,4732 0,00" in new
    snap = parse_snapshot("octaplus_boostflex", new, "wallonia")
    assert snap.taxes.federal_excise == pytest.approx(0.044732)
    assert snap.taxes.energy_contribution == 0.0


def test_missing_bihourly_rates_raises() -> None:
    # OCTA+ always prints the bi-hourly table; a missing Heures pleines /
    # Heures creuses row is a drift that must fail loud rather than
    # silently billing a bi-hourly user the single (mono) rate.
    text = _text("octaplus_fixed_w.pdf").replace("Heures pleines", "XXX")
    with pytest.raises(ExtractorError, match="bi-hourly rates"):
        parse_snapshot("octaplus_fixed", text, "wallonia")


def test_fixed_flanders_extracts_meter_rates() -> None:
    snap = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_v.pdf"), "flanders")
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1589)


def test_smart_variable_returns_variable_rates() -> None:
    snap = parse_snapshot(
        "octaplus_smartvariable",
        _text("octaplus_smartvariable_w.pdf"),
        "wallonia",
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1516)


def test_dynamic_parses_smr3_formula() -> None:
    # OCTA+ Dynamic prints the consumption formula as prose:
    # "Epex 15' * 1,083 + 4,17". The factor and base must be VAT-adjusted
    # (6% residential) and the base converted from EUR/MWh to EUR/kWh.
    snap = parse_snapshot(
        "octaplus_dynamic", _text("octaplus_dynamic_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, DynamicRates)
    # Literal pinning: a unit-conversion bug (e.g. dropping the *1000
    # EUR/MWh→EUR/kWh divide and the 1.06 VAT) could still pass an
    # `approx(1.083 * 1.06)` style assertion. Keep the derivation in
    # the comment, the expected number in the assertion.
    assert snap.energy.factor == pytest.approx(1.14798)
    assert snap.energy.base == pytest.approx(0.0044202)
    # Epex 15' indexation bills per quarter-hour, like Engie / Cociter /
    # EBEM / Ecofix; the price table must keep the native 15-minute grid.
    assert snap.energy.quarter_hourly is True


def test_dynamic_extracts_injection_formula() -> None:
    # The injection formula sits later in the prose, anchored on
    # "Le prix de votre injection ... Epex 15' * 1 - 13,89 €/MWh".
    # Injection is VAT-exempt so the factor / base are not VAT-adjusted.
    snap = parse_snapshot(
        "octaplus_dynamic", _text("octaplus_dynamic_w.pdf"), "wallonia"
    )
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)
    assert snap.injection.base == pytest.approx(-0.01389)


def test_dynamic_consumption_formula_skips_injection_on_reorder() -> None:
    """Consumption and injection share the 'Epex 15' shape. Even if a
    future card prints the injection paragraph first, the consumption
    picker must not bind the injection formula as the consumption rate."""
    from custom_components.be_electricity_prices.providers._octaplus_formulas import (
        _dynamic_consumption_formula,
    )

    text = (
        "Le prix de votre injection est indexe sur Epex 15' * 1 - 13,89\n"
        "La formule tarifaire HTVA est la suivante: Epex 15' * 1,083 + 4,17\n"
    )
    match = _dynamic_consumption_formula(text)
    assert match is not None
    assert match.group(1) == "1,083"  # consumption factor, not injection "1"
    assert match.group(3) == "4,17"


def test_a_card_from_before_2026_is_read_on_the_hourly_index() -> None:
    """OCTA+'s dynamic cards from 2023 to 2025 print "Belpex Hourly * 1,038 +
    3,93" for the energy and "Belpex Hourly * 0,988 - 16,83" for the feed-in.
    Neither was read, so a contract signed before 2026 could not read its
    own card and was priced on today's formula. The card names the clock
    hour, so the leg settles by the hour rather than the quarter."""
    snap = parse_snapshot(
        "octaplus_dynamic", _text("octaplus_dynamic_v_dec2025.pdf"), "flanders"
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.038 * 1.06)
    assert snap.energy.base == pytest.approx(3.93 / 1000 * 1.06)
    assert snap.energy.quarter_hourly is False
    assert snap.injection is not None
    assert (snap.injection.factor, snap.injection.base) == pytest.approx(
        (0.988, -0.01683)
    )
    # And a card of this year keeps its quarter-hour grid.
    jan = parse_snapshot(
        "octaplus_dynamic", _text("octaplus_dynamic_v_jan.pdf"), "flanders"
    )
    assert isinstance(jan.energy, DynamicRates)
    assert jan.energy.quarter_hourly is True


@pytest.mark.parametrize(
    ("energy_unit", "feed_unit"),
    [
        pytest.param("EUR", "EUR", id="both-spelt-EUR"),
        pytest.param("€", "€", id="both-spelt-euro-sign"),
    ],
)
def test_the_june_leads_are_told_apart_by_more_than_the_unit(
    energy_unit: str, feed_unit: str
) -> None:
    """Since the June 2026 card both paragraphs open with "La formule de prix
    est la suivante", energy in EUR/MWh and feed-in in €/MWh. The anchor accepted the
    EUR spelling only: an energy lead written with € raised, and a feed-in
    paragraph printed first with an EUR lead was billed as the energy price."""
    from custom_components.be_electricity_prices.providers._octaplus_formulas import (
        _dynamic_consumption_formula,
    )

    text = (
        "Le prix de votre injection est indexé tous les quarts d'heure. "
        f"La formule de prix est la suivante, en {feed_unit}/MWh HTVA : "
        "Belpex 15' * 1 - 13,89\n"
        f"La formule de prix est la suivante, en {energy_unit}/MWh HTVA : "
        "Belpex 15' * 1,097 + 4,17\n"
    )
    match = _dynamic_consumption_formula(text)
    assert match is not None
    assert (match.group(1), match.group(3)) == ("1,097", "4,17")


def test_supplier_pv_forfait_extracted_and_absent_on_dynamic() -> None:
    # Fixed/variable cards print "+ 4,77 EUR/kVA par mois" (the Forfait
    # panneaux solaires for the compensation regime); 4,77 * 12 = 57,24
    # EUR/kVA/an, TVAC, billed on top of the DSO prosumer column. The SMR3
    # dynamic product drops the compensation regime and omits it.
    for cid, fixture, region in (
        ("octaplus_fixed", "octaplus_fixed_w.pdf", "wallonia"),
        ("octaplus_fixed", "octaplus_fixed_v.pdf", "flanders"),
        ("octaplus_smartvariable", "octaplus_smartvariable_w.pdf", "wallonia"),
    ):
        snap = parse_snapshot(cid, _text(fixture), region)
        assert snap.supplier_prosumer_eur_per_kva_year == pytest.approx(57.24)
    dyn = parse_snapshot(
        "octaplus_dynamic", _text("octaplus_dynamic_w.pdf"), "wallonia"
    )
    assert dyn.supplier_prosumer_eur_per_kva_year is None


def test_federal_taxes_use_first_tier() -> None:
    # OCTA+ tax page renders each character as its own pdfplumber word
    # ("5 ,0 3 2 9 0 ,2 0 4 2"); the aligned helper's gap-aware merge
    # must reassemble the values before we read tier 1 (0-3000 kWh).
    snap = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_w.pdf"), "wallonia")
    assert snap.taxes.federal_excise == pytest.approx(0.050329)
    assert snap.taxes.energy_contribution == pytest.approx(0.002042)


def test_taxes_split_correctly_per_region() -> None:
    wa = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_w.pdf"), "wallonia")
    fl = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_v.pdf"), "flanders")
    # Wallonia: green-energy + connection fee.
    assert wa.taxes.wallonia_renewables == pytest.approx(0.03095)
    assert wa.taxes.region_connection_fee == pytest.approx(0.00075)
    assert wa.taxes.flanders_renewables == 0.0
    # Flanders: green-energy + WKK, no connection fee.
    assert fl.taxes.flanders_renewables == pytest.approx((1.166 + 0.430) / 100.0)
    assert fl.taxes.region_connection_fee == 0.0


def test_wallonia_dsos_extract_full_set() -> None:
    snap = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_w.pdf"), "wallonia")
    assert {"aieg", "aiesh", "ores", "resa", "rew"} <= set(snap.dsos)
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1087)
    assert aieg.distribution_peak == pytest.approx(0.1205)
    assert aieg.distribution_offpeak == pytest.approx(0.0667)
    assert aieg.transport == pytest.approx(0.0275)
    assert aieg.data_management_per_year == pytest.approx(19.49)
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(81.04)


def test_wallonia_card_before_the_impact_tariff_reads_whole_rows() -> None:
    """The cards up to December 2025 print the Walloon table in seven columns,
    without the three Impact bands, and no row of it read. On most of them
    the aligned text damages the table, so only a row of seven whole figures
    is read: one that lost a glyph is left out, never read short."""
    text = _text("octaplus_ecofixed_w_dec2025.pdf")
    snap = parse_snapshot("octaplus_ecofixed", text, "wallonia")
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    # Aieg 9,46 9,56 7,65 7,00 19,08 2,98 78,99, Eneco's row of the month.
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.0946)
    assert aieg.distribution_exclusive_night == pytest.approx(0.0700)
    assert aieg.data_management_per_year == pytest.approx(19.08)
    assert aieg.transport == pytest.approx(0.0298)
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(78.99)
    assert aieg.distribution_pic is None
    damaged = text.replace("Aieg 9,46 9,56 7,65 7,00", "Aieg 9,46 9,56 7,65 ,00")
    assert damaged != text, "the fixture stopped printing AIEG's row whole"
    short = parse_snapshot("octaplus_ecofixed", damaged, "wallonia")
    assert set(short.dsos) == {"aiesh", "ores", "resa", "rew"}


def test_wallonia_dsos_new_2026_template() -> None:
    # The 2026 template recased/renamed the row labels (AIEG -> Aieg,
    # TECTEO - RESA -> RESA, REGIEDEWAVRE -> Régie de Wavre) and swapped
    # the last two columns (now terme_fixe | transport | prosumer). The
    # parser must still surface every DSO and keep the prosumer forfait
    # (~80 EUR/kVA/an) apart from the transport rate (~2-3 c€/kWh).
    from custom_components.be_electricity_prices.providers._octaplus_overlays import (
        _extract_wallonia_dsos,
    )

    text = (
        "Aieg 10,87 12,05 6,67 15,07 9,82 4,56 6,67 19,49 2,75 81,04\n"
        "Aiesh 13,64 15,17 8,22 19,07 12,29 5,50 8,22 17,92 2,75 99,29\n"
        "ORES (Brab. wallon) 11,98 13,27 7,39 16,58 10,83 5,09 7,39 14,10 2,75 85,84\n"
        "Régie de Wavre 12,48 13,78 7,83 17,12 11,31 5,51 7,83 26,44 2,75 93,00\n"
        "RESA 11,07 12,20 7,02 15,12 10,05 4,99 7,02 26,50 2,75 84,22\n"
    )
    dsos = _extract_wallonia_dsos(text)
    assert set(dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    aieg = dsos["aieg"]
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(81.04)
    assert aieg.transport == pytest.approx(0.0275)
    assert aieg.data_management_per_year == pytest.approx(19.49)


def test_publication_month_reads_fiche_tarifaire_banner() -> None:
    # The pre-2026 title line still parses, and the 2026 redesign's
    # "FICHE TARIFAIRE <MOIS> <YYYY>" banner is the fallback, including the
    # accented month names.
    from custom_components.be_electricity_prices.providers.octaplus import (
        _extract_publication_month,
    )

    assert (
        _extract_publication_month(
            "Clients résidentiels en Wallonie - 04/2026 - Tarifs 6% TVAC"
        )
        == "04/2026"
    )
    assert _extract_publication_month("FICHE TARIFAIRE JUILLET 2026") == "07/2026"
    assert _extract_publication_month("FICHE TARIFAIRE FÉVRIER 2026") == "02/2026"
    assert _extract_publication_month("FICHE TARIFAIRE AOÛT 2026") == "08/2026"


def test_dynamic_formulas_read_the_belpex_spelling() -> None:
    """The January and February 2026 cards name the quarter-hourly index Belpex.

    The Dynamic card of January 2026 prints both formulas that way,
    "suivante: Belpex 15' * 1,083 + 4,17" and "(en €/MWh) : Belpex 15' * 1 -
    13,89", where every later card says "Epex 15'". Only Epex was accepted, so
    the injection search ran on to the AMR fallback clause further down and
    billed its CONSUMPTION formula, "Epex 15' * 1,02 + 11,60", as the feed-in
    credit, and the consumption picker took that clause's injection formula,
    "Epex 15' * 1 - 9,59", as the energy price.
    """
    snap = parse_snapshot(
        "octaplus_dynamic", _text("octaplus_dynamic_v_jan.pdf"), "flanders"
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.14798)
    assert snap.energy.base == pytest.approx(0.0044202)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)
    assert snap.injection.base == pytest.approx(-0.01389)


def test_an_unread_consumption_formula_is_not_taken_from_the_amr_clause() -> None:
    """The consumption formula is anchored on its lead-in like the feed-in one.

    Every dynamic card that carries the AMR clause quotes two more formulas in
    it, and the picker took the first one it found that was not the feed-in
    formula. A consumption formula in a spelling the pattern does not know,
    which OCTA+ has printed before, was then billed off the clause: 1,02 x Epex
    + 11,60 EUR/MWh where the card says 1,083 x Belpex + 4,17. Refusing the
    card is what the live check reports; the clause's rate is a bill nobody
    notices is wrong.
    """
    text = _text("octaplus_dynamic_v_jan.pdf")
    assert "Belpex 15' * 1,083 + 4,17" in text
    with pytest.raises(ExtractorError):
        parse_snapshot(
            "octaplus_dynamic",
            text.replace("Belpex 15' * 1,083 + 4,17", "Belpex 15 min x 1,083 + 4,17"),
            "flanders",
        )


def test_the_monthly_feed_in_formula_reads_the_belpex_spelling() -> None:
    """The non-dynamic cards of January and February 2026 name the monthly
    index Belpex too: "Belpex SPP x 0,852 - 13,39", on every Fixed, Eco Fixed,
    Fixed Impact, Flux, Eco Flux and Smart Variable card of both months and
    regions. Only Epex was read, so those 22 rows kept the printed estimate
    alone, which is last month's figure, and a January or February cohort had
    no formula to lock. The real January 2026 Fixed card for Flanders."""
    snap = parse_snapshot(
        "octaplus_fixed", _text("octaplus_fixed_v_jan.pdf"), "flanders"
    )
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.852)
    assert snap.injection.base == pytest.approx(-0.01339)
    assert snap.injection.spp_indexed is True
    assert snap.injection.current == pytest.approx(0.0296)


def test_an_unread_injection_formula_is_not_taken_from_the_amr_clause() -> None:
    """A card spelling it in a way the pattern does not know is refused.

    The injection formula follows its lead-in within 252 characters on every
    card in the archive, while the AMR clause that quotes the consumption
    formula sits some 2.600 further on. Reading the next formula in the
    document is a credit nobody notices is wrong.
    """
    text = _text("octaplus_dynamic_v_jan.pdf")
    assert "Belpex 15' * 1 - 13,89" in text
    with pytest.raises(ExtractorError, match="feed-in price not found"):
        parse_snapshot(
            "octaplus_dynamic",
            text.replace("Belpex 15' * 1 - 13,89", "Belpex 15' fois 1 moins 13,89"),
            "flanders",
        )


def test_a_january_2027_card_is_refused_for_want_of_a_feed_in_price() -> None:
    """It holds the green cost in its price, "comprennent, dans leur
    composition", and prints the 3,2648 for information."""
    text = _text("octaplus_boostfix_w_2027-01.pdf")
    assert "3,2648" in text and "comprennent, dans leur" in " ".join(text.split())
    for contract in ("octaplus_boostfix", "octaplus_boostfix_impact"):
        with pytest.raises(ExtractorError, match="feed-in price not found"):
            parse_snapshot(contract, text, "wallonia")


def test_dynamic_injection_survives_reworded_lead_in() -> None:
    # The 2026 dynamic card reworded the injection lead-in from "Le prix
    # de votre injection ..." to "les prix de l'électricité injectée sont
    # indexés ..."; the formula anchor must still bind so the feed-in
    # credit is not zeroed.
    reworded = _text("octaplus_dynamic_w.pdf").replace(
        "Le prix de votre injection",
        "les prix de l'électricité injectée sont indexés",
    )
    assert "Le prix de votre injection" not in reworded
    snap = parse_snapshot("octaplus_dynamic", reworded, "wallonia")
    assert snap.injection is not None
    assert snap.injection.factor is not None
    assert snap.injection.base is not None


def test_dynamic_pdf_uses_spaced_dso_label() -> None:
    # The Dynamic card renders "REGIE DE WAVRE" with regular spaces
    # (vs. the Fixed card's "REGIEDEWAVRE"); the label regex tolerates
    # both, so REW is still picked up here.
    snap = parse_snapshot(
        "octaplus_dynamic", _text("octaplus_dynamic_w.pdf"), "wallonia"
    )
    assert "rew" in snap.dsos


def test_flanders_dsos_extract_full_set() -> None:
    snap = parse_snapshot("octaplus_fixed", _text("octaplus_fixed_v.pdf"), "flanders")
    expected = set(FLUVIUS_KEYS)
    assert expected <= set(snap.dsos)
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.transport == 0.0
    assert antwerpen.distribution_single == pytest.approx(0.0535)
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(52.37)
    assert antwerpen.prosumer_eur_per_kva_year == pytest.approx(54.63)


def test_a_smeared_analog_prosumer_column_stores_nothing() -> None:
    """The aligned text of the Dynamic cards of February to April 2025 runs
    the leading digits of the analog meter's prosumer column into its first
    row, "566665768,43" for Antwerpen's 58,43, and leaves the other rows
    short, "5,46" for Halle-Vilvoorde's 65,46. Both were stored as the rate.
    A rate is read only as a whole figure with two or three digits before
    the comma, so this card stores none, and its digital rows read as
    before."""
    text = _text("octaplus_dynamic_v_feb2025.pdf")
    assert "133,15 566665768,43" in text, "the fixture stopped smearing the column"
    snap = parse_snapshot("octaplus_dynamic", text, "flanders")
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    assert {dso.prosumer_eur_per_kva_year for dso in snap.dsos.values()} == {None}
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.distribution_single == pytest.approx(0.0599)
    assert antwerpen.data_management_per_year == pytest.approx(18.56)
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(53.26)


def test_an_analog_row_printing_one_dash_cell_is_read() -> None:
    """The aligned text of some cards, Eco Dynamic and Eco Fixed above all,
    runs a dash cell of the analog rows into the first one ("- --------"),
    so every other row prints one dash where the reader wanted two, and
    seven of the eight areas stored no prosumer rate. February 2025, as the
    card prints the rates."""
    text = _text("octaplus_ecodynamic_v_feb2025.pdf")
    row = "Fluvius Imewo 9,40 8,36 18,56 - 141,10 63,48"
    assert row in text, "the fixture stopped printing one dash cell"
    snap = parse_snapshot("octaplus_ecodynamic", text, "flanders")
    prosumer = {key: dso.prosumer_eur_per_kva_year for key, dso in snap.dsos.items()}
    assert prosumer == pytest.approx(
        {
            "fluvius_antwerpen": 58.43,
            "fluvius_halle_vilvoorde": 65.46,
            "fluvius_imewo": 63.48,
            "fluvius_iveka": 65.61,
            "fluvius_limburg": 68.18,
            "fluvius_intergem": 59.75,
            "fluvius_west": 72.92,
            "fluvius_zenne_dijle": 67.08,
        }
    )


@pytest.mark.parametrize(
    ("fixture", "region", "label"),
    [
        ("octaplus_fixed_v.pdf", "flanders", "Fluvius West"),
        ("octaplus_fixed_w.pdf", "wallonia", "AIESH"),
    ],
)
async def test_a_live_card_missing_an_area_is_refused(
    monkeypatch: pytest.MonkeyPatch, fixture: str, region: str, label: str
) -> None:
    """A live card whose table lost a row to a relabel is refused rather than
    adopted without that area, which left an entry on it failing every tick
    while the last good card was gone from the cache."""
    from custom_components.be_electricity_prices.providers import octaplus

    text = _text(fixture)
    relabelled = text.replace(label, "X.")
    assert relabelled != text, f"the fixture stopped printing {label}"
    monkeypatch.setattr(
        octaplus, "fetch_pdf_text_aligned", AsyncMock(return_value=relabelled)
    )
    with pytest.raises(ExtractorError, match="DSO rows not found"):
        await octaplus.fetch(None, "octaplus_fixed", region)  # type: ignore[arg-type]


def test_unknown_contract_raises() -> None:
    async def _run() -> None:
        with pytest.raises(ExtractorError, match="unknown OCTA"):
            await EXTRACTORS["octaplus"].fetch(None, "bogus", "wallonia")  # type: ignore[arg-type]

    asyncio.run(_run())


def test_brussels_region_rejected() -> None:
    async def _run() -> None:
        with pytest.raises(ExtractorError, match="not available in region"):
            await EXTRACTORS["octaplus"].fetch(None, "octaplus_fixed", "brussels")  # type: ignore[arg-type]

    asyncio.run(_run())


def test_missing_wallonia_connection_fee_fails_loud() -> None:
    """A mandatory per-kWh Walloon levy zeroed on a label drift under-bills
    every Walloon entry silently. Every sibling extractor raises here; OCTA+
    returned 0 and said nothing."""
    text = _text("octaplus_fixed_w.pdf").replace(
        "Redevance raccordement Wallonie", "XXX"
    )
    with pytest.raises(ExtractorError, match="connection fee"):
        parse_snapshot("octaplus_fixed", text, "wallonia")


# ---- month archive (fetch_for_month) ------------------------------------------


def _archive_router(
    listing: list[dict[str, str]],
    sheet: bytes | None,
    asked: list[str],
    ok: str = "True",
) -> object:
    """Answer the listing endpoint with ``listing`` and the sheet endpoint
    with ``sheet`` wrapped the way the site wraps it: a base64 data URL in
    JSON."""

    async def _fake_fetch_text(session: object, url: str, **kwargs: object) -> str:
        asked.append(url)
        if "getTarifArchive" in url:
            return json.dumps({"Response": listing})
        if "getTariffSheet" in url:
            data = "" if sheet is None else base64.b64encode(sheet).decode()
            return json.dumps(
                {
                    "Response": {
                        "Ok": ok,
                        "TariffSheet": f"data:application/pdf;base64,{data}",
                    }
                }
            )
        raise AssertionError(url)

    return _fake_fetch_text


async def test_archive_resolves_the_months_card_by_its_listed_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The archive lists a month's cards by a file name that spells the same
    card the live URL does, spacing and plus sign aside, and serves the card
    as a base64 data URL in JSON. Until this was wired a contract start date
    did nothing on an OCTA+ entry."""
    from custom_components.be_electricity_prices.providers import octaplus

    asked: list[str] = []
    listing = [
        {
            "NomProduitFR": "ELECTRICITE - DYNAMIC",
            "NomPdf": "2026-04 E OCTA+DYNAMIC RE WL FR.pdf",
        },
        {
            "NomProduitFR": "ELECTRICITE - ECO DYNAMIC",
            "NomPdf": "2026-04 E OCTA+ECODYNAMIC RE WL FR.pdf",
        },
    ]
    monkeypatch.setattr(
        octaplus,
        "fetch_text",
        _archive_router(
            listing, (FIXTURES / "octaplus_dynamic_w.pdf").read_bytes(), asked
        ),
    )
    snap = await octaplus.fetch_for_month(
        None,  # type: ignore[arg-type]
        "octaplus_dynamic",
        "wallonia",
        date(2026, 4, 12),
    )
    assert snap is not None
    listing_q = parse_qs(urlsplit(asked[0]).query)
    assert listing_q["Region"] == ["WL"] and listing_q["AnneeMois"] == ["202604"]
    assert listing_q["TypeContrat"] == ["RE"] and listing_q["Nrj"] == ["E"]
    sheet_q = parse_qs(urlsplit(asked[1]).query)
    assert sheet_q["RequestedPDF"] == ["2026-04 E OCTA+DYNAMIC RE WL FR.pdf"]
    assert snap.publication_label == "04/2026"
    assert snap.valid_until == date(2026, 4, 30)
    assert isinstance(snap.energy, DynamicRates)
    assert len(snap.dsos) > 0


@pytest.mark.parametrize(
    ("contract", "listed"),
    [
        ("octaplus_fixed", "2026-03 E OCTA+FIXEDD RE VL FR.pdf"),
        ("octaplus_ecofixed", "2026-03 E OCTA+ECOFIXEDD RE VL FR.pdf"),
    ],
)
async def test_archive_finds_a_card_the_listing_misspells_by_a_letter(
    monkeypatch: pytest.MonkeyPatch, contract: str, listed: str
) -> None:
    """OCTA+'s March 2026 listing names its fixed cards FIXEDD and ECOFIXEDD,
    in both regions, and nowhere else. An exact match found nothing, so a
    March signer of Fixed, Eco Fixed or Fixed Impact was billed today's card:
    0,1838 EUR/kWh on Fixed in Flanders where the March card prints 0,145,
    136 EUR a year on 3500 kWh. A name that differs only by a doubled letter
    is taken when it is the only one."""
    from custom_components.be_electricity_prices.providers import octaplus

    asked: list[str] = []
    listing = [
        {"NomPdf": "2026-03 E OCTA+FIXEDD RE VL FR.pdf"},
        {"NomPdf": "2026-03 E OCTA+ECOFIXEDD RE VL FR.pdf"},
        {"NomPdf": "2026-03 E OCTA+DYNAMIC RE VL FR.pdf"},
    ]
    monkeypatch.setattr(
        octaplus,
        "fetch_text",
        # The real March card, which the listing names FIXEDD.
        _archive_router(
            listing, (FIXTURES / "octaplus_fixed_v_mar.pdf").read_bytes(), asked
        ),
    )
    snap = await octaplus.fetch_for_month(
        None,  # type: ignore[arg-type]
        contract,
        "flanders",
        date(2026, 3, 10),
    )
    assert snap is not None
    assert parse_qs(urlsplit(asked[1]).query)["RequestedPDF"] == [listed]


async def test_archive_refuses_to_guess_between_two_near_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The near match is taken only when it is the only one. A month listing
    two names that both fold onto the product's own would have the fallback
    pick one of them, and a past month would bill on whichever product's card
    came first, so the month is left unread instead."""
    from custom_components.be_electricity_prices.providers import octaplus

    asked: list[str] = []
    listing = [
        {"NomPdf": "2026-03 E OCTA+FIXEDD RE VL FR.pdf"},
        {"NomPdf": "2026-03 E OCTA+FFIXED RE VL FR.pdf"},
        {"NomPdf": "2026-03 E OCTA+DYNAMIC RE VL FR.pdf"},
    ]
    monkeypatch.setattr(
        octaplus,
        "fetch_text",
        _archive_router(
            listing, (FIXTURES / "octaplus_fixed_v_mar.pdf").read_bytes(), asked
        ),
    )
    snap = await octaplus.fetch_for_month(
        None,  # type: ignore[arg-type]
        "octaplus_fixed",
        "flanders",
        date(2026, 3, 10),
    )
    assert snap is None
    assert not any("getTariffSheet" in url for url in asked)


async def test_archive_renders_the_base64_card_through_the_render_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The card arrives base64 inside JSON, never through a reader, so it is
    rendered through render_pdf: the card archiver listens there and keeps
    every card that passes, and this one must pass too."""
    from custom_components.be_electricity_prices.providers import _pdf, octaplus

    asked: list[str] = []
    listing = [
        {
            "NomProduitFR": "ELECTRICITE - DYNAMIC",
            "NomPdf": "2026-04 E OCTA+DYNAMIC RE WL FR.pdf",
        }
    ]
    sheet = (FIXTURES / "octaplus_dynamic_w.pdf").read_bytes()
    monkeypatch.setattr(octaplus, "fetch_text", _archive_router(listing, sheet, asked))
    seen: list[tuple[str, str, int]] = []

    async def hook(variant: str, url: str, payload: bytes, renderer: object) -> str:
        seen.append((variant, url, len(payload)))
        return octaplus.extract_pdf_text_aligned(payload, 3, 1.0)

    with _pdf.render_through(hook):
        snap = await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "octaplus_dynamic",
            "wallonia",
            date(2026, 4, 12),
        )
    assert snap is not None
    [(variant, url, size)] = seen
    assert variant == "aligned"
    assert url.startswith(octaplus._ARCHIVE_SHEET_URL)
    assert "2026-04 E OCTA+DYNAMIC RE WL FR.pdf" in url
    assert size == len(sheet)


@pytest.mark.parametrize(
    ("contract", "name", "listed", "renders"),
    [
        # The aligned text smears the table, "Exclu77555555565sif nuit" over
        # "Aieg 9,46 9,56 7,65 ,00 19,08 2,98 78,99", and no row of it reads.
        (
            "octaplus_fixed",
            "octaplus_fixed_w_nov2025.pdf",
            "2025-11 E OCTA+FIXED RE WL FR.pdf",
            ["aligned", "plain"],
        ),
        # Whole in the aligned text, which is all that is read.
        (
            "octaplus_ecofixed",
            "octaplus_ecofixed_w_dec2025.pdf",
            "2025-12 E OCTA+ECOFIXED RE WL FR.pdf",
            ["aligned"],
        ),
    ],
)
async def test_a_smeared_walloon_table_is_read_from_the_plain_render(
    monkeypatch: pytest.MonkeyPatch,
    contract: str,
    name: str,
    listed: str,
    renders: list[str],
) -> None:
    """59 of the 103 Walloon cards from October 2023 to December 2025 came
    back with an empty network table, so those months got no backfilled
    statistics: their aligned text smears the seven-column table. pypdf's
    render of the same bytes prints it whole, and is asked for only when the
    aligned text read no row, so a card that read whole is never rendered
    twice and reads as it did."""
    from custom_components.be_electricity_prices.providers import _pdf, octaplus

    monkeypatch.setattr(
        octaplus,
        "fetch_text",
        _archive_router([{"NomPdf": listed}], (FIXTURES / name).read_bytes(), []),
    )
    seen: list[str] = []

    async def hook(
        variant: str, url: str, payload: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        seen.append(variant)
        return renderer(payload)

    with _pdf.render_through(hook):
        snap = await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            contract,
            "wallonia",
            date(int(listed[:4]), int(listed[5:7]), 10),
        )
    assert seen == renders
    assert snap is not None
    # Both cards print the same table: mono, jour, nuit, exclusive night,
    # meter rental (€/an), transport, prosumer (€/kVA/an).
    printed = {
        "aieg": (9.46, 9.56, 7.65, 7.00, 19.08, 2.98, 78.99),
        "aiesh": (12.79, 14.21, 7.76, 7.76, 18.21, 2.98, 97.68),
        "ores": (10.79, 11.46, 6.64, 5.41, 13.84, 2.98, 86.96),
        "resa": (10.62, 12.00, 5.98, 5.04, 26.50, 2.98, 85.93),
        "rew": (11.48, 11.65, 7.21, 6.17, 28.09, 2.98, 89.91),
    }
    assert set(snap.dsos) == set(printed)
    for key, (mono, day, night, excl, rental, transport, prosumer) in printed.items():
        dso = snap.dsos[key]
        assert dso.distribution_single == pytest.approx(mono / 100), key
        assert dso.distribution_peak == pytest.approx(day / 100), key
        assert dso.distribution_offpeak == pytest.approx(night / 100), key
        assert dso.distribution_exclusive_night == pytest.approx(excl / 100), key
        assert dso.data_management_per_year == pytest.approx(rental), key
        assert dso.transport == pytest.approx(transport / 100), key
        assert dso.prosumer_eur_per_kva_year == pytest.approx(prosumer), key


async def test_a_card_pypdf_cannot_read_keeps_what_the_aligned_text_gave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plain render only fills in a table the aligned text could not
    read. Where pypdf fails on the card, the card keeps its energy and its
    empty table as before, rather than the month losing its card."""
    from custom_components.be_electricity_prices.providers import _pdf, octaplus

    monkeypatch.setattr(
        octaplus,
        "fetch_text",
        _archive_router(
            [{"NomPdf": "2025-11 E OCTA+FIXED RE WL FR.pdf"}],
            (FIXTURES / "octaplus_fixed_w_nov2025.pdf").read_bytes(),
            [],
        ),
    )

    async def hook(
        variant: str, url: str, payload: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        if variant == "plain":
            raise ExtractorError("PDF parse error: unreadable")
        return renderer(payload)

    with _pdf.render_through(hook):
        snap = await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "octaplus_fixed",
            "wallonia",
            date(2025, 11, 10),
        )
    assert snap is not None
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1224)
    assert snap.dsos == {}


async def test_an_archived_card_short_of_an_area_keeps_its_energy(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A past month's card is what a contract signed then is billed on, even
    when its network table lacks an area: refusing it billed that contract's
    energy on today's card, and the month itself on today's rates where it
    used to be dropped. The live card is refused for it, and so is the
    running month's, or the month walk would drop the month on the missing
    area where the last good card stands in. The Walloon Fixed card of
    November 2025, whose aligned text reads no row of the table, with AIESH
    relabelled in both renders so the plain one reads all but that row."""
    from custom_components.be_electricity_prices.providers import _pdf, octaplus

    name = "octaplus_fixed_w_nov2025.pdf"
    monkeypatch.setattr(
        octaplus,
        "fetch_text",
        _archive_router(
            [{"NomPdf": "2025-11 E OCTA+FIXED RE WL FR.pdf"}],
            (FIXTURES / name).read_bytes(),
            [],
        ),
    )

    async def relabel(
        variant: str, url: str, payload: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        text = renderer(payload)
        assert "Aiesh" in text, "the card stopped printing AIESH"
        return text.replace("Aiesh", "X.")

    with _pdf.render_through(relabel):
        snap = await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "octaplus_fixed",
            "wallonia",
            date(2025, 11, 10),
        )
    assert snap is not None
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1224)
    assert set(snap.dsos) == {"aieg", "ores", "resa", "rew"}

    monkeypatch.setattr(
        octaplus, "fetch_pdf_text_aligned", AsyncMock(return_value=_text(name))
    )
    with pytest.raises(ExtractorError, match="DSO rows not found"):
        await octaplus.fetch(None, "octaplus_fixed", "wallonia")  # type: ignore[arg-type]

    freezer.move_to("2025-11-20 12:00:00+01:00")
    with _pdf.render_through(relabel):
        running = await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "octaplus_fixed",
            "wallonia",
            date(2025, 11, 1),
        )
    assert running is None


async def test_archive_answers_none_without_the_card_or_for_another_month(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.be_electricity_prices.providers import octaplus

    asked: list[str] = []
    listing = [{"NomPdf": "2026-04 E OCTA+DYNAMIC RE WL FR.pdf"}]
    monkeypatch.setattr(
        octaplus,
        "fetch_text",
        _archive_router(
            listing, (FIXTURES / "octaplus_dynamic_w.pdf").read_bytes(), asked
        ),
    )
    # A month whose listing lacks the product fetches no sheet.
    assert (
        await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "octaplus_fixed",
            "wallonia",
            date(2026, 4, 1),
        )
        is None
    )
    assert len(asked) == 1
    # A listing row that points at a card naming another month is rejected.
    listing[0]["NomPdf"] = "2026-06 E OCTA+DYNAMIC RE WL FR.pdf"
    assert (
        await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "octaplus_dynamic",
            "wallonia",
            date(2026, 6, 1),
        )
        is None
    )


async def test_archive_swallows_bad_payloads_and_unsold_combinations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.be_electricity_prices.providers import octaplus
    from custom_components.be_electricity_prices.providers.base import ExtractorError

    asked: list[str] = []
    listing = [{"NomPdf": "2026-04 E OCTA+DYNAMIC RE WL FR.pdf"}]
    # A sheet that is not a PDF once decoded.
    monkeypatch.setattr(
        octaplus, "fetch_text", _archive_router(listing, b"<html>nope</html>", asked)
    )
    assert (
        await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "octaplus_dynamic",
            "wallonia",
            date(2026, 4, 1),
        )
        is None
    )

    async def _boom(session: object, url: str, **kwargs: object) -> str:
        asked.append(url)
        raise ExtractorError("archive down")

    monkeypatch.setattr(octaplus, "fetch_text", _boom)
    assert (
        await octaplus.fetch_for_month(
            None,  # type: ignore[arg-type]
            "octaplus_dynamic",
            "wallonia",
            date(2026, 4, 1),
        )
        is None
    )
    before = len(asked)
    # Fixed Impact is Walloon only; Brussels is not served; gas is not ours.
    for contract_id, region in (
        ("octaplus_fixed_impact", "flanders"),
        ("octaplus_dynamic", "brussels"),
        ("octaplus_gas", "wallonia"),
    ):
        assert (
            await octaplus.fetch_for_month(
                None,  # type: ignore[arg-type]
                contract_id,
                region,
                date(2026, 4, 1),
            )
            is None
        )
    assert len(asked) == before
    assert EXTRACTORS["octaplus"].fetch_for_month is octaplus.fetch_for_month
    assert octaplus._archive_name_key("2026-04 E OCTA+DYNAMIC RE WL FR.pdf") == (
        octaplus._archive_name_key("2026-04_E_OCTA_DYNAMIC_RE_WL_FR.PDF")
    )


def test_a_walloon_variable_card_prices_the_impact_bands_it_prints() -> None:
    """The Walloon variable cards price the product a second way, on the
    three CWaPE bands: "Impact Pic 22,57 / Medium 18,99 / Eco 14,00" on page
    one and "Impact Pic : Epex RLP * 1,366 + 6,770" in the formula paragraph.
    Ignored, an Impact entry was billed the mono or day/night rate in every
    band, about 30 EUR a year too much on Boost Flex at 3500 kWh, and the
    hourly prices pointed the load the wrong way."""
    from datetime import datetime
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    snap = parse_snapshot(
        "octaplus_boostflex", _text("octaplus_boostflex_w_oct.pdf"), "wallonia"
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert (energy.impact_pic, energy.impact_medium, energy.impact_eco) == (
        pytest.approx(0.2257),
        pytest.approx(0.1899),
        pytest.approx(0.1400),
    )
    vat = 1.06
    assert energy.formula_factor_pic == pytest.approx(1.366 * vat)
    assert energy.formula_factor_medium == pytest.approx(1.142 * vat)
    assert energy.formula_factor_eco == pytest.approx(0.830 * vat)
    assert energy.formula_base_pic == pytest.approx(6.770 / 1000 * vat)

    pic = datetime(2026, 10, 7, 18)
    region = "wallonia"
    # No key: the printed band on Impact, the printed meter rate otherwise.
    assert energy_eur_per_kwh(energy, pic, None, "dynamic", region, "impact") == (
        pytest.approx(0.2257)
    )
    assert energy_eur_per_kwh(energy, pic, None, "mono", region, "bi_horaire") == (
        pytest.approx(energy.current)
    )
    # With a key: the band's own formula on the month's index.
    leg = _month_indexed_leg(snap, SimpleNamespace(data={"api_key": "k"}))  # type: ignore[arg-type]
    assert isinstance(leg, SpotMonthlyRates)
    spot = 0.16288
    assert energy_eur_per_kwh(leg, pic, spot, "dynamic", region, "impact") == (
        pytest.approx((1.366 * 162.88 + 6.770) / 1000 * vat)
    )
    assert energy_eur_per_kwh(leg, pic, spot, "mono", region, "bi_horaire") == (
        pytest.approx((1.066 * 162.88 + 6.770) / 1000 * vat)
    )


@pytest.mark.parametrize(
    ("contract", "fixture", "region"),
    [
        ("octaplus_smartvariable", "octaplus_smartvariable_w.pdf", "wallonia"),
        ("octaplus_ecoboostflex", "octaplus_ecoboostflex_v_oct.pdf", "flanders"),
    ],
)
def test_a_card_without_impact_prices_keeps_no_bands(
    contract: str, fixture: str, region: str
) -> None:
    """Smart Variable prints "-" in its Impact rows and the Flemish cards
    print none: neither carries bands."""
    energy = parse_snapshot(contract, _text(fixture), region).energy
    assert isinstance(energy, VariableRates)
    assert energy.impact_pic is None
    assert energy.formula_factor_pic is None


# Card text a host could serve instead, about 100,000 characters each: runs of
# digits, of blanks and of labels, on which every place was tried as the start
# of a figure, a row or a formula and read the rest of the run again.
@pytest.mark.parametrize(
    ("reader", "crafted"),
    [
        pytest.param("forfait", "0" * 100_000, id="forfait digits"),
        pytest.param(
            "fee", "Redevance raccordement Wallonie " * 3_200, id="fee labels"
        ),
        pytest.param("above", "0" * 100_000, id="value above digits"),
        pytest.param("walloon", "Régie de Wavre" + "0" * 100_000, id="walloon digits"),
        pytest.param("walloon", "AIEG " * 20_000, id="walloon labels"),
        pytest.param("walloon_2025", "AIESH" + " " * 100_000, id="2025 blanks"),
        pytest.param("walloon_2025", "AIEG " * 20_000, id="2025 labels"),
        pytest.param("flanders", "Fluvius " + " " * 100_000, id="flanders blanks"),
        pytest.param(
            "meters", "monohoraire : Epex RLP" + "\xa0" * 100_000, id="meter formulas"
        ),
        pytest.param(
            "bands", "Impact Eco : Epex RLP" + "\xa0" * 100_000, id="band formulas"
        ),
        pytest.param("feed_in", "Belpex SPP" + "\xa0" * 100_000, id="feed-in formulas"),
        pytest.param(
            "dynamic_feed_in",
            "Le prix de votre injection Belpex 15" + " " * 100_000,
            id="dynamic feed-in",
        ),
        pytest.param(
            "dynamic_energy",
            "La formule tarifaire HTVA est la suivante" + "\xa0" * 100_000,
            id="dynamic lead",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    reader: str, crafted: str
) -> None:
    from custom_components.be_electricity_prices.providers import (
        _octaplus_formulas,
        _octaplus_overlays,
        octaplus,
    )

    readers: dict[str, Callable[[str], object]] = {
        "forfait": lambda text: _octaplus_overlays._extract_supplier_prosumer(
            text, "fixed"
        ),
        "fee": lambda text: _octaplus_overlays._extract_taxes(
            "0 & 3.000 kWh 5,0329 0,2042 " + text, "wallonia"
        ),
        "above": lambda text: _octaplus_overlays._row_value(text, "Coûts cogénération"),
        "walloon": _octaplus_overlays._extract_wallonia_dsos,
        "walloon_2025": _octaplus_overlays._extract_wallonia_2025_dsos,
        "flanders": _octaplus_overlays._extract_flanders_dsos,
        "meters": lambda text: octaplus._rlp_coefficients(
            text, _octaplus_formulas._RLP_METER_RES, 1.0
        ),
        "bands": lambda text: octaplus._rlp_coefficients(
            text, _octaplus_formulas._RLP_IMPACT_RES, 1.0
        ),
        "feed_in": lambda text: octaplus._extract_injection(text, "variable"),
        "dynamic_feed_in": lambda text: octaplus._extract_injection(text, "dynamic"),
        "dynamic_energy": _octaplus_formulas._dynamic_consumption_formula,
    }
    started = time.perf_counter()
    try:
        found = readers[reader](crafted)
    except ExtractorError:
        found = None
    assert not found
    assert time.perf_counter() - started < 2.0


def test_a_card_up_to_2025_reads_its_belpex_rlp_formulas() -> None:
    """Until December 2025 the cards name the index "Belpex RLP": "la formule
    tarifaire est la suivante avec une valeur Belpex RLP de 71,05€/MWh HTVA:
    compteur monohoraire : Belpex RLP * 1,15 + 10". Read with no formula, a
    contract signed on one was billed each later card's instead. At the value
    the card quotes, each formula gives the price it prints."""
    text = _text("octaplus_smartvariable_w_jul2024.pdf")
    quoted = re.search(r"valeur Belpex RLP de ([\d,]+)", text)
    assert quoted is not None
    index = float(quoted.group(1).replace(",", ".")) / 1000
    energy = parse_snapshot("octaplus_smartvariable", text, "wallonia").energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and energy.rlp_indexed
    assert energy.formula_factor == pytest.approx(1.15 * 1.06)
    for factor, base, printed in (
        (energy.formula_factor, energy.formula_base, energy.current),
        (energy.formula_factor_peak, energy.formula_base_peak, energy.peak),
        (energy.formula_factor_offpeak, energy.formula_base_offpeak, energy.offpeak),
    ):
        assert factor is not None and base is not None and printed is not None
        assert factor * index + base == pytest.approx(printed, abs=1e-4)
    flux = parse_snapshot(
        "octaplus_flux", _text("octaplus_flux_w_jul2025.pdf"), "wallonia"
    ).energy
    assert isinstance(flux, VariableRates)
    assert flux.formula_factor == pytest.approx(1.058 * 1.06)


def test_a_walloon_fixed_card_prices_the_impact_bands_it_prints() -> None:
    """Boost Fix prints the three CWaPE bands beside its meters, as Boost Fix
    Impact's card does. An Impact connection was billed the day/night pair."""
    text = _text("octaplus_boostfix_w_oct.pdf")
    energy = parse_snapshot("octaplus_boostfix", text, "wallonia").energy
    impact = parse_snapshot("octaplus_boostfix_impact", text, "wallonia").energy
    assert isinstance(energy, FixedRates) and isinstance(impact, ImpactRates)
    assert (energy.impact_pic, energy.impact_medium, energy.impact_eco) == (
        impact.pic,
        impact.medium,
        impact.eco,
    )
    # A Wednesday at 18:00, 9:00 and 13:00: PIC, MEDIUM and ECO.
    for hour, price in ((18, impact.pic), (9, impact.medium), (13, impact.eco)):
        when = datetime(2026, 10, 7, hour)
        for meter in ("mono", "dynamic"):
            assert (
                energy_eur_per_kwh(energy, when, None, meter, "wallonia", "impact")  # type: ignore[arg-type]
                == price
            )
        assert energy_eur_per_kwh(
            energy, when, None, "exclusive_night", "wallonia", "impact"
        ) == (energy.exclusive_night)
        assert energy_eur_per_kwh(energy, when, None, "mono", "wallonia") == (
            energy.single
        )
    # A signed fee leaves the bands, a signed price replaces them.
    entry: Any = SimpleNamespace(data={"manual_yearly_fee": 50.0})
    typed = _manual_energy_leg(entry, energy, 0.0)
    assert typed == replace(energy, yearly_fixed_fee=50.0)
    entry.data = {"manual_energy_single": 0.2}
    typed = _manual_energy_leg(entry, energy, 0.0)
    assert isinstance(typed, FixedRates) and typed.impact_pic is None
    assert energy_eur_per_kwh(
        typed, datetime(2026, 10, 7, 18), None, "mono", "wallonia", "impact"
    ) == pytest.approx(0.2)


def test_only_a_card_with_impact_prices_stores_them() -> None:
    """A fixed row without them keeps the bytes it had."""
    text = _text("octaplus_boostfix_w_oct.pdf")
    energy = parse_snapshot("octaplus_boostfix", text, "wallonia").energy
    assert _energy_to_dict(energy)["impact_pic"] is not None
    assert "impact_pic" not in _energy_to_dict(FixedRates(single=0.2))


@pytest.mark.parametrize(
    ("contract", "region", "start", "signed", "since"),
    [
        ("octaplus_fixed_impact", "wallonia", "2025-11-10", None, None),
        ("octaplus_fixed_impact", "wallonia", "2026-01-05", None, "2026-01-05"),
        ("octaplus_flux", "flanders", "2025-06-30", None, None),
        ("octaplus_flux", "wallonia", "2025-07-01", None, "2025-07-01"),
        # On sale since before the first card on file.
        ("octaplus_fixed", "wallonia", "2023-05-01", None, "2023-05-01"),
        # Dated from the supply, on a card typed since, a renewal's included.
        ("octaplus_flux", "wallonia", "2025-05-10", "2026-02-01", "2026-02-01"),
        ("octaplus_flux", "wallonia", "2025-05-10", "2026-08-01", "2026-08-01"),
        ("octaplus_fixed", "wallonia", "2023-05-01", "2026-06-01", "2026-06-01"),
        # Signed the month before the supply began.
        ("octaplus_fixed", "wallonia", "2026-08-12", "2026-07-01", "2026-08-12"),
        # Withdrawn on 1 October 2026: a later month has no card to choose.
        ("octaplus_fixed", "wallonia", "2024-03-10", "2026-11-20", "2024-03-10"),
        ("octaplus_flux", "wallonia", "2025-10-05", "2026-10-10", "2025-10-05"),
        ("octaplus_flux", "wallonia", "2025-05-10", "2026-10-10", None),
    ],
)
def test_a_contract_older_than_its_product_is_given_no_note(
    contract: str, region: str, start: str, signed: str | None, since: str | None
) -> None:
    """OCTA+'s Fixed card has the Impact prices since January 2026 and Flux is
    listed since July 2025. Dated before, a contract had no card to stand on
    and was credited what the last one grants, 180 and 110 EUR. One that typed
    the card it is on since is given that card's, a year from its month: OCTA+
    grants it to the customers it already had too. A month typed after the last
    card moved the 110 EUR due on 5 October 2026 to October 2027."""
    card = make_snapshot(
        supplier="octaplus", contract=contract, welcome_credit_eur=180.0
    )
    dates: dict[str, Any] = {} if signed is None else {"tariff_card_date": signed}
    entry = make_entry(
        supplier="octaplus",
        contract=contract,
        region=region,
        contract_start_date=start,
        **dates,
    )
    granted = grants_a_welcome_credit(_signed_as(card, entry))
    credited = credited_from(entry) if granted else None
    assert credited == (None if since is None else date.fromisoformat(since))
