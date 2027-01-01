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

"""Tests for the pure helper functions in coordinator.py."""

from __future__ import annotations

import asyncio
import calendar
import contextlib
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.json import json_dumps
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    cohort,
    cohort_legs,
    energy_meters,
    meter_daily,
    meter_hourly,
    snapshot_codec,
    snapshot_months,
    snapshot_resolve,
    snapshot_store,
    ytd_cost,
    ytd_energy,
)
from custom_components.be_electricity_prices.cohort import (
    _cohort_energy_leg,
    _effective_snapshot_for_month,
)
from custom_components.be_electricity_prices.cohort_legs import (
    _cohort_energy_from_archived,
    _manual_energy_leg,
    _month_indexed_leg,
)
from custom_components.be_electricity_prices.const import (
    CARD_ARCHIVE_URL,
    CONF_API_KEY,
    CONF_CARD_ARCHIVE,
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_INCLUDE_VAT,
    CONF_MANUAL_ENERGY_BASE,
    CONF_MANUAL_ENERGY_EXCLUSIVE_NIGHT,
    CONF_MANUAL_ENERGY_FACTOR,
    CONF_MANUAL_ENERGY_OFFPEAK,
    CONF_MANUAL_ENERGY_PEAK,
    CONF_MANUAL_ENERGY_SINGLE,
    CONF_MANUAL_YEARLY_FEE,
    CONF_REGION,
    CONF_SUPPLIER,
    DOMAIN,
    SUPPLIER_CUSTOM,
)
from custom_components.be_electricity_prices.coordinator import (
    BePricesCoordinator,
)
from custom_components.be_electricity_prices.energy_meters import (
    _live_today_kwh,
    _recorder_daily_kwh,
)
from custom_components.be_electricity_prices.fees import (
    _capacity_rate,
    _compute_capacity,
    _compute_prosumer,
)
from custom_components.be_electricity_prices.injection import (
    _compute_injection_price,
    _historical_injection_rate,
    _injection_hourly_on_cohort,
    _injection_needs_month_spot,
    _injection_needs_spot,
    _injection_needs_spot_quarters,
    _injection_price_for_slot,
    _injection_replays_hourly_spot,
)
from custom_components.be_electricity_prices.pricing import (
    energy_eur_per_kwh,
    static_breakdown,
    yearly_fixed_fee_for_meter,
)
from custom_components.be_electricity_prices.projected_cost import (
    _compute_projected_year_cost,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    EnergyRates,
    FixedRates,
    ImpactRates,
    InjectionRates,
    SpotMonthlyRates,
    TimeOfUseRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
)
from custom_components.be_electricity_prices.signing_month import (
    _tariff_card_month,
    credited_from,
)
from custom_components.be_electricity_prices.snapshot_codec import (
    _DEGRADED_MIN_SCHEMA_VERSION,
    _SNAPSHOT_SCHEMA_VERSION,
    _energy_kind,
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.snapshot_month_rows import (
    monthly_rows_to_store,
    restore_monthly_rows,
)
from custom_components.be_electricity_prices.snapshot_months import (
    ArchivedCard,
    _archived_card_from_github,
    _snapshot_for_month,
)
from custom_components.be_electricity_prices.snapshot_store import (
    _month_row_is_provisional,
    _monthly_failed_fetches,
    _monthly_fetched_at,
    _monthly_snapshots,
    cached_month_card,
)
from custom_components.be_electricity_prices.spot_stats import (
    _bucket_by_local_month,
    _covered_month_mean,
)
from custom_components.be_electricity_prices.ytd_cost import _compute_current_year_cost
from custom_components.be_electricity_prices.ytd_energy import (
    _ytd_spot_injection_credit,
)
from custom_components.be_electricity_prices.ytd_legs import (
    _days_through,
    _ytd_static_fees,
)
from tests import FLUVIUS_CEILINGS, make_entry, make_snapshot, make_stub_extractor
from tests.harness import MockConfigEntry


def _snapshot(
    prosumer: float | None,
    capacity: float | None,
    injection: InjectionRates | None = None,
    energy: EnergyRates | None = None,
) -> SupplierSnapshot:
    return make_snapshot(
        energy=energy,  # None -> make_snapshot's FixedRates default
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                prosumer_eur_per_kva_year=prosumer,
                capacity_eur_per_kw_year=capacity,
            )
        },
        injection=injection,
    )


def _entry(**data: object) -> MockConfigEntry:
    # Default to a Walloon compensation entry (ores is a Walloon DSO) so
    # tests focus on math; compensation is Walloon-only, so the region must
    # be set for _compute_prosumer to bill. Override with region= /
    # solar_regime= when testing the gating logic.
    base = {
        "region": "wallonia",
        "dso": "ores",
        "solar_kva": 0.0,
        "solar_regime": "compensation",
    }
    base.update(data)
    return MockConfigEntry(domain=DOMAIN, data=base)


def test_prosumer_zero_kva_returns_zero() -> None:
    assert _compute_prosumer(_snapshot(prosumer=85.0, capacity=None), _entry()) == 0.0


def test_prosumer_compensation_regime_monthly_cost() -> None:
    # ORES rate ~85 EUR/kVA/yr, 5 kVA inverter -> 5 * 85 / 12 = 35.42 EUR/month.
    cost = _compute_prosumer(
        _snapshot(prosumer=85.0, capacity=None),
        _entry(solar_kva=5.0),
    )
    assert cost == pytest.approx(5.0 * 85.0 / 12.0)


def test_prosumer_compensation_is_walloon_only() -> None:
    # Compensation is Walloon-only. A Flanders compensation entry must not
    # bill the prosumer fee on top of the always-billed capaciteitstarief
    # (that would double-count grid-recovery); it returns 0 regardless of the
    # (now unbilled) Flanders prosumer rate on the overlay.
    snap = _snapshot(prosumer=85.0, capacity=52.37)
    walloon = _compute_prosumer(snap, _entry(solar_kva=5.0, region="wallonia"))
    flemish = _compute_prosumer(snap, _entry(solar_kva=5.0, region="flanders"))
    assert walloon == pytest.approx(5.0 * 85.0 / 12.0)
    assert flemish == 0.0


def test_prosumer_adds_supplier_forfait_on_top_of_dso() -> None:
    # Cociter Variable bills the DSO prosumer tariff AND a supplier-side
    # compensation forfait (37,10 EUR/kVA/an); both apply per kVA per year.
    snap = make_snapshot(
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                prosumer_eur_per_kva_year=81.03,
            )
        },
        supplier_prosumer_eur_per_kva_year=37.10,
    )
    cost = _compute_prosumer(snap, _entry(solar_kva=5.0))
    assert cost == pytest.approx(5.0 * (81.03 + 37.10) / 12.0)


def test_prosumer_supplier_forfait_billed_without_dso_rate() -> None:
    # The supplier forfait stands alone even when the DSO publishes no
    # prosumer tariff for the configured area.
    snap = make_snapshot(
        dsos={"ores": DsoOverlay(distribution_single=0.10, transport=0.0145)},
        supplier_prosumer_eur_per_kva_year=37.10,
    )
    cost = _compute_prosumer(snap, _entry(solar_kva=5.0))
    assert cost == pytest.approx(5.0 * 37.10 / 12.0)


def test_prosumer_no_rate_in_dso_overlay_returns_zero() -> None:
    # Flemish digital meter / Cociter SMR3: no compensation regime.
    cost = _compute_prosumer(
        _snapshot(prosumer=None, capacity=60.0),
        _entry(solar_kva=5.0),
    )
    assert cost == 0.0


def test_prosumer_unknown_dso_returns_zero() -> None:
    cost = _compute_prosumer(
        _snapshot(prosumer=85.0, capacity=None),
        _entry(dso="missing_dso", solar_kva=5.0),
    )
    assert cost == 0.0


def test_prosumer_ignores_negative_kva() -> None:
    cost = _compute_prosumer(
        _snapshot(prosumer=85.0, capacity=None),
        _entry(solar_kva=-3.0),
    )
    assert cost == 0.0


def test_prosumer_injection_regime_returns_zero() -> None:
    # Post-2024 Walloon installations are on the injection tariff and pay
    # no compensation-regime per-kVA fee, even if the DSO publishes one.
    cost = _compute_prosumer(
        _snapshot(prosumer=85.0, capacity=None),
        _entry(solar_kva=5.0, solar_regime="injection"),
    )
    assert cost == 0.0


def test_prosumer_no_regime_set_returns_zero() -> None:
    cost = _compute_prosumer(
        _snapshot(prosumer=85.0, capacity=None),
        _entry(solar_kva=5.0, solar_regime="none"),
    )
    assert cost == 0.0


def test_walloon_fixed_term_is_not_billed_on_the_impact_tariff() -> None:
    """CWaPE prints two configurations per Walloon DSO, and row C, the terme
    fixe, is a dash under the incitative one the cards sell as IMPACT. The
    suppliers say so too: "le terme fixe n'est pas d'application pour le tarif
    IMPACT". Nothing offsets it, since CWaPE set the capacity term that
    replaces it to 0 EUR/kW for 2026 through 2029.

    Every per-kWh leg already read the tariff mode. This fixed leg did not, so
    the term was billed on all four costing paths at once, 14 to 27 EUR/yr
    depending on the DSO."""
    from custom_components.be_electricity_prices.fees import (
        _annual_static_fees,
    )
    from custom_components.be_electricity_prices.providers import engie
    from tests import fixture_text

    snap = engie.parse_snapshot(
        "engie_empower_flextime",
        {"wallonia": fixture_text("engie_empower_flextime_w.pdf")},
    )
    assert snap.dsos["resa"].data_management_per_year == pytest.approx(26.5)

    def fees(
        mode: str,
        region: str = "wallonia",
        dso: str = "resa",
        day: date = date(2026, 6, 1),
    ) -> float:
        entry = SimpleNamespace(
            data={"dso": dso, "region": region, "dso_tariff_mode": mode}
        )
        return _annual_static_fees(snap, "bi", entry, day=day)  # type: ignore[arg-type]

    assert fees("bi_horaire") == pytest.approx(116.50)
    assert fees("impact") == pytest.approx(90.00)
    # The incitative configuration took effect on 1 January 2026: a day of a
    # backfill reaching into 2025 bills the standard one's fixed term.
    assert fees("impact", day=date(2025, 12, 31)) == pytest.approx(116.50)
    assert fees("impact", day=date(2026, 1, 1)) == pytest.approx(90.00)

    # The field carries three different charges. Only the Walloon one is tied
    # to the tariff configuration, so a Flemish databeheer or a Brussels
    # mesure keeps being billed whatever the mode says.
    flanders = make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.1,
                transport=0.01,
                data_management_per_year=18.92,
            )
        },
    )
    for mode in ("bi_horaire", "impact"):
        entry = SimpleNamespace(
            data={
                "dso": "fluvius_antwerpen",
                "region": "flanders",
                "dso_tariff_mode": mode,
            }
        )
        assert _annual_static_fees(
            flanders,
            "mono",
            entry,  # type: ignore[arg-type]
            day=date(2026, 6, 1),
        ) == pytest.approx(18.92)


def test_the_vreg_ceiling_is_the_regulators_figure_not_a_cards_copy() -> None:
    """One rate for the whole of Flanders, so a card stating another is wrong.

    Five suppliers print 0,3472738 including the 6% (Luminus, Frank and
    energie.be) or 0,3276168 excluding it (energie.be's professional card and
    Ecopower), and DATS 24 settles that it is not a per-DSO term by printing
    it as a COLUMN of its DSO table with eight identical copies, one per
    Fluvius area. Mega and Bolt print 0,2035480, the 2023 and 2024 ceiling,
    which would cap about 1,7 times too tight and UNDER-bill; Bolt prints it
    on its Wallonia and Brussels cards too, where no VREG tariff exists.

    Ten other suppliers print no ceiling at all, so the cap simply never bound
    for their Flemish entries.
    """
    from custom_components.be_electricity_prices.const import (
        DSO_FLUVIUS_ANTWERPEN,
        DSO_ORES,
        DSO_SIBELGA,
    )
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_vreg_network_ceiling,
    )

    sheet = FLUVIUS_CEILINGS[2026]
    tvac = sheet * 1.06

    def _card(ceiling: float | None, *, vat_rate: float = 0.0) -> Any:
        return make_snapshot(
            taxes=TaxOverlay(
                federal_excise=0.05, energy_contribution=0.0, vat_rate=vat_rate
            ),
            dsos={
                DSO_FLUVIUS_ANTWERPEN: DsoOverlay(
                    distribution_single=0.0535,
                    transport=0.0,
                    capacity_eur_per_kw_year=52.37,
                    network_ceiling_eur_per_kwh=ceiling,
                ),
                # A Walloon overlay on the same card: no VREG tariff applies.
                DSO_ORES: DsoOverlay(distribution_single=0.10, transport=0.0145),
                DSO_SIBELGA: DsoOverlay(distribution_single=0.09, transport=0.0145),
            },
        )

    inside = date(2026, 9, 1)

    # A card printing none is filled, on its own VAT basis.
    filled = resolve_vreg_network_ceiling(_card(None), inside, sheet)
    assert filled.dsos[DSO_FLUVIUS_ANTWERPEN].network_ceiling_eur_per_kwh == (
        pytest.approx(tvac)
    )
    # An ex-VAT card takes the figure as the regulator publishes it, because
    # the ceiling is compared against distribution_single as printed.
    pro = resolve_vreg_network_ceiling(_card(None, vat_rate=0.21), inside, sheet)
    assert pro.dsos[DSO_FLUVIUS_ANTWERPEN].network_ceiling_eur_per_kwh == (
        pytest.approx(sheet)
    )

    # Mega's and Bolt's figure is corrected, which is the whole point.
    corrected = resolve_vreg_network_ceiling(_card(0.2035480), inside, sheet)
    assert corrected.dsos[DSO_FLUVIUS_ANTWERPEN].network_ceiling_eur_per_kwh == (
        pytest.approx(tvac)
    )

    # Only the Flemish overlays: the other two are untouched objects.
    for snapshot in (filled, corrected):
        for key in (DSO_ORES, DSO_SIBELGA):
            assert snapshot.dsos[key].network_ceiling_eur_per_kwh is None

    # A card already stating it is identity, not a copy, so this is free for
    # the five suppliers that read it correctly.
    agrees = _card(tvac)
    assert resolve_vreg_network_ceiling(agrees, inside, sheet) is agrees

    # Without the year's sheet the card is read as before.
    untouched = _card(None)
    assert resolve_vreg_network_ceiling(untouched, inside, None) is untouched


def test_the_entry_resolver_applies_the_vreg_ceiling() -> None:
    """The resolver is only worth having if _resolve_snapshot calls it.

    It also has to run BEFORE apply_vat, which resolves the card's own basis
    away: the ceiling is stored as the card would print it and grossed where
    it is compared, so a professional entry must come out on the regulator's
    ex-VAT figure and a residential one 6% above it. Reverting either the
    call or its position is invisible to a test of the resolver alone, which
    is how this kind of fix has gone wrong before.

    The figure is the DELIVERY year's: 2024 was billed on 0,1920264, and a
    year whose sheet is not held keeps what the card prints.
    """
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.const import DSO_FLUVIUS_ANTWERPEN

    sheet = FLUVIUS_CEILINGS[2026]

    def _resolved(
        *, vat_rate: float, include_vat: bool, month: date = date(2026, 9, 1)
    ) -> float | None:
        card = make_snapshot(
            taxes=TaxOverlay(
                federal_excise=0.05, energy_contribution=0.0, vat_rate=vat_rate
            ),
            dsos={
                DSO_FLUVIUS_ANTWERPEN: DsoOverlay(
                    distribution_single=0.0535,
                    transport=0.0,
                    capacity_eur_per_kw_year=52.37,
                )
            },
        )
        entry = SimpleNamespace(
            data={
                "supplier": "test",
                "contract": "test",
                "region": "flanders",
                "dso": DSO_FLUVIUS_ANTWERPEN,
                "include_vat": include_vat,
            }
        )
        out = snapshot_resolve._resolve_snapshot(
            entry,  # type: ignore[arg-type]
            card,
            delivery_month=month,
        )
        return out.dsos[DSO_FLUVIUS_ANTWERPEN].network_ceiling_eur_per_kwh

    # A residential card prints VAT-inclusive, so the ceiling is grossed.
    assert _resolved(vat_rate=0.0, include_vat=True) == pytest.approx(sheet * 1.06)
    assert _resolved(
        vat_rate=0.0, include_vat=True, month=date(2024, 9, 1)
    ) == pytest.approx(FLUVIUS_CEILINGS[2024] * 1.06)
    assert _resolved(vat_rate=0.0, include_vat=True, month=date(2022, 9, 1)) is None
    # A professional card prints ex-VAT and keeps the regulator's own figure,
    # on the same basis as the distribution rate it is measured against.
    assert _resolved(vat_rate=0.21, include_vat=True) == pytest.approx(sheet)
    # And the business that DEDUCTS VAT is what pins the position: apply_vat
    # rewrites vat_rate to 0 for that entry, so a resolver running after it
    # would read the ex-VAT card as VAT-inclusive and gross a figure that is
    # already ex-VAT, putting the ceiling 6% above the rate it is compared
    # against.
    assert _resolved(vat_rate=0.21, include_vat=False) == pytest.approx(sheet)


def test_a_card_ahead_of_the_stand_in_ceiling_keeps_its_own() -> None:
    """From 1 January until Fluvius lists the year's sheet, the year before's
    ceiling stands in. A card printing a higher one prints its own year's and
    keeps it; one printing a lower one, as Mega's and Bolt's 2023 and 2024
    figure, gets the stand-in, as a card printing none does. Once the year's
    sheet is held it wins over every card, higher or lower."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices import fluvius
    from custom_components.be_electricity_prices.const import DSO_FLUVIUS_ANTWERPEN

    january = date(2027, 1, 1)

    def _resolved(printed: float | None) -> float | None:
        card = make_snapshot(
            taxes=TaxOverlay(
                federal_excise=0.05, energy_contribution=0.0, vat_rate=0.0
            ),
            dsos={
                DSO_FLUVIUS_ANTWERPEN: DsoOverlay(
                    distribution_single=0.0535,
                    transport=0.0,
                    capacity_eur_per_kw_year=52.37,
                    network_ceiling_eur_per_kwh=printed,
                )
            },
        )
        entry = SimpleNamespace(
            data={
                "supplier": "test",
                "contract": "test",
                "region": "flanders",
                "dso": DSO_FLUVIUS_ANTWERPEN,
                "include_vat": True,
            }
        )
        out = snapshot_resolve._resolve_snapshot(
            entry,  # type: ignore[arg-type]
            card,
            delivery_month=january,
        )
        return out.dsos[DSO_FLUVIUS_ANTWERPEN].network_ceiling_eur_per_kwh

    # The harness holds the sheets of 2023 to 2026, so 2027 stands on 2026's.
    assert not fluvius.tariff_sheet_held(2027)
    stood_in = _resolved(None)
    assert stood_in is not None
    vat = stood_in / FLUVIUS_CEILINGS[2026]
    assert vat == pytest.approx(1.06)
    ahead = 0.36 * vat
    assert _resolved(ahead) == pytest.approx(ahead)
    assert _resolved(0.2035480) == pytest.approx(stood_in)
    fluvius._cache[2027] = fluvius.SheetTerms(0.35, 2.5)
    assert _resolved(ahead) == pytest.approx(0.35 * vat)
    assert _resolved(0.2035480) == pytest.approx(0.35 * vat)


# Laying out the energie.be and Frank cards took 77 s on a Raspberry Pi 4 at
# load 10 with their text not cached yet, past the suite's 60 s.
@pytest.mark.timeout(180)
def test_the_fluvius_sheets_ceiling_is_what_the_fleet_prints() -> None:
    """The regulator's figure as Fluvius's 2026 sheet prints it, held against
    two suppliers that read the ceiling off their own footnote: they must
    agree to the last decimal, or the sheet is being read wrong."""
    from custom_components.be_electricity_prices.const import FLUVIUS_KEYS
    from custom_components.be_electricity_prices.fluvius import (
        parse_sheet,
    )
    from custom_components.be_electricity_prices.providers.energiebe import (
        parse_snapshot as energiebe_parse,
    )
    from custom_components.be_electricity_prices.providers.frank import (
        parse_snapshot as frank_parse,
    )
    from tests import FIXTURES, fixture_text

    terms = parse_sheet((FIXTURES / "fluvius_zenne_dijle_2026.xlsx").read_bytes(), 2026)
    assert terms is not None
    sheet = terms.ceiling
    cards = (
        energiebe_parse(fixture_text("energiebe_dynamic_jul.pdf", layout=True), "t://"),
        frank_parse(
            fixture_text("frank_dynamic_apr.pdf", layout=True),
            "t://",
            "frank_dynamic",
            "april 2026",
        ),
    )
    for snapshot in cards:
        # Both print VAT-inclusive, so the regulator's ex-VAT figure grossed.
        assert snapshot.taxes.vat_rate == 0.0
        printed = {
            overlay.network_ceiling_eur_per_kwh
            for key, overlay in snapshot.dsos.items()
            if key in FLUVIUS_KEYS
        }
        assert len(printed) == 1, "the card states one ceiling for every area"
        assert printed.pop() == pytest.approx(sheet * 1.06)


def test_the_flemish_network_ceiling_caps_the_capacity_charge() -> None:
    """Ecopower states the rule on its card: "zou u met het capaciteitstarief
    en het nettarief per kWh meer nettarieven betalen dan met het
    maximumtarief? Dan betaalt u het maximumtarief."

    The cards print the ceiling and nothing read it, so a connection whose
    capacity term dominates was billed straight through the cap. It binds
    under about 470 kWh a year at the 2026 rates and the regulated 2,5 kW
    floor: a garage box or a second home, not a household."""
    from custom_components.be_electricity_prices.fees import (
        _capped_capacity_annual,
    )

    overlay = DsoOverlay(
        distribution_single=0.0535329,
        transport=0.0,
        capacity_eur_per_kw_year=52.3679,
        network_ceiling_eur_per_kwh=0.3472738,
    )
    capacity = 2.5 * 52.3679  # the regulated floor, 130,92 EUR/year

    # A 600 kWh connection is over the ceiling, so the excess comes off the
    # capacity term: 600 x (0,3472738 - 0,0535329) = 176,24 headroom... which
    # is above the charge, so nothing is capped yet.
    assert _capped_capacity_annual(overlay, capacity, 600.0, "mono") == pytest.approx(
        capacity
    )
    # At 400 kWh the headroom is 117,50, which is BELOW the regulated
    # minimum, so the minimumbijdrage wins. The card states the rule as a
    # sandwich and this is its second half: "U betaalt dus nooit meer dan dat.
    # U betaalt wel minstens de minimumbijdrage van 2,5 kW."
    #
    # This assertion used to pin the 117,50 and so pinned an under-bill: the
    # ceiling binds only where capacity dominates, and in exactly that region
    # the headroom sits under the minimum, so a ceiling applied without the
    # floor is worse than no ceiling at all.
    assert _capped_capacity_annual(overlay, capacity, 400.0, "mono") == pytest.approx(
        capacity
    )
    # The cap still does real work where the headroom clears the minimum: at
    # 460 kWh it takes 135,12 down from... nothing, because the charge is
    # already lower. Push the charge up instead and the cap bites.
    assert _capped_capacity_annual(
        overlay, 5.0 * 52.3679, 460.0, "mono"
    ) == pytest.approx(460.0 * (0.3472738 - 0.0535329))
    # A household is nowhere near it.
    assert _capped_capacity_annual(overlay, capacity, 3500.0, "mono") == pytest.approx(
        capacity
    )
    # Never negative, however small the volume.
    assert _capped_capacity_annual(overlay, capacity, 1.0, "mono") >= 0.0

    # A card printing no ceiling, or an unknown volume, changes nothing.
    plain = DsoOverlay(
        distribution_single=0.0535329, transport=0.0, capacity_eur_per_kw_year=52.3679
    )
    assert _capped_capacity_annual(plain, capacity, 400.0, "mono") == pytest.approx(
        capacity
    )
    assert _capped_capacity_annual(overlay, capacity, 0.0, "mono") == pytest.approx(
        capacity
    )
    assert _capped_capacity_annual(None, capacity, 400.0, "mono") == pytest.approx(
        capacity
    )


def test_a_brussels_connection_above_13_kva_is_billed_its_own_band() -> None:
    """Sibelga bands both the power term and the Brugel OSP fee on connection
    power, and only the bands at or below 13 kVA were reachable.

    A 3x400 V / 25 A residential connection is 17,3 kVA, so a household with a
    heat pump or a charger sits above the line and was billed the smaller term
    plus an OSP fee capped at the 13 kVA row."""
    from custom_components.be_electricity_prices.fees import (
        _annual_static_fees,
    )
    from custom_components.be_electricity_prices.providers import engie
    from tests import fixture_text

    snap = engie.parse_snapshot(
        "engie_dynamic", {"brussels": fixture_text("engie_dynamic_b.pdf")}
    )
    overlay = snap.dsos["sibelga"]
    # The card prints both power-term columns and eight OSP bands.
    assert overlay.data_management_per_year == pytest.approx(64.80)
    assert overlay.brussels_power_term_above_13kva == pytest.approx(114.88)
    assert overlay.brussels_osp_by_tier == {
        "le1_44": pytest.approx(0.0),
        "le6": pytest.approx(13.36),
        "le9_6": pytest.approx(21.37),
        "le13": pytest.approx(26.71),
        "le18": pytest.approx(39.94),
        "le36": pytest.approx(53.30),
        "le56": pytest.approx(106.59),
        "gt56": pytest.approx(173.25),
    }

    def fees(tier: str) -> float:
        entry = SimpleNamespace(
            data={
                "dso": "sibelga",
                "region": "brussels",
                "connection_kva_tier": tier,
            }
        )
        return _annual_static_fees(snap, "mono", entry, day=date(2026, 6, 1))  # type: ignore[arg-type]

    # At or below the line nothing moves.
    assert fees("le13") - fees("le6") == pytest.approx(26.71 - 13.36)
    # Above it the power term steps up with the OSP fee, not instead of it.
    assert fees("le18") - fees("le13") == pytest.approx(
        (114.88 - 64.80) + (39.94 - 26.71)
    )
    assert fees("gt56") - fees("le13") == pytest.approx(
        (114.88 - 64.80) + (173.25 - 26.71)
    )


def test_the_three_capacity_paths_share_one_formula() -> None:
    """peak x rate was written out in the live tick, the year-to-date walk
    and the backfill's per-hour accrual, each with its own spelling of the two
    "nothing to bill" guards.

    _annual_static_fees is shared across those same three paths precisely so a
    fee component cannot drift between them; capacity was the one left out.
    Pin that the shared helper answers identically for every shape, including
    a card with no capacity row and a DSO missing from the snapshot.
    """
    from custom_components.be_electricity_prices.fees import (
        _capacity_year_eur,
    )

    def overlay(rate: float | None) -> DsoOverlay:
        return DsoOverlay(
            distribution_single=0.1, transport=0.01, capacity_eur_per_kw_year=rate
        )

    assert _capacity_year_eur(overlay(43.5), 6.4) == pytest.approx(278.4)
    assert _capacity_year_eur(overlay(43.5), 2.5) == pytest.approx(108.75)
    # Nothing to bill: no card row, a zero rate, no overlay at all, no peak.
    assert _capacity_year_eur(overlay(None), 6.4) == 0.0
    assert _capacity_year_eur(overlay(0.0), 6.4) == 0.0
    assert _capacity_year_eur(None, 6.4) == 0.0
    assert _capacity_year_eur(overlay(43.5), 0.0) == 0.0

    # The live wrapper keeps its own defensive read of a corrupt entry that
    # lost CONF_DSO; that guard is the wrapper's, not the helper's.
    snap = make_snapshot(dsos={"ores": overlay(43.5)})
    assert _compute_capacity(snap, SimpleNamespace(data={}), 6.4) == 0.0  # type: ignore[arg-type]


def test_capacity_returns_zero_when_no_capacity_rate() -> None:
    # Wallonia DSOs have no capacity tariff.
    cost = _compute_capacity(_snapshot(prosumer=85.0, capacity=None), _entry(), 5.0)
    assert cost == 0.0


def test_the_capacity_rate_is_unknown_without_a_card_row() -> None:
    """The rate the charge is worked out at, and never a free one where the
    card has no row, the DSO is missing or the entry lost its DSO."""
    snap = _snapshot(prosumer=None, capacity=60.0)
    assert _capacity_rate(snap, _entry()) == 60.0
    assert _capacity_rate(_snapshot(prosumer=None, capacity=None), _entry()) is None
    assert _capacity_rate(make_snapshot(dsos={}), _entry()) is None
    assert _capacity_rate(snap, SimpleNamespace(data={})) is None  # type: ignore[arg-type]


def test_capacity_yearly_cost() -> None:
    # 60 EUR/kW/yr x 4 kW peak = 240 EUR/yr.
    cost = _compute_capacity(_snapshot(prosumer=None, capacity=60.0), _entry(), 4.0)
    assert cost == pytest.approx(240.0)


def test_injection_price_returns_none_outside_injection_regime() -> None:
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        injection=InjectionRates(current=0.05),
    )
    # Compensation regime users don't get the injection sensor.
    entry = _entry(solar_regime="compensation")
    assert _compute_injection_price(snap, entry, {}) is None


def test_injection_price_static_fallback_when_no_spot() -> None:
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        injection=InjectionRates(current=0.0476),
    )
    entry = _entry(solar_regime="injection")
    # No spot prices passed -> static current is used.
    assert _compute_injection_price(snap, entry, {}) == pytest.approx(0.0476)


def test_injection_price_uses_formula_when_spot_available(freezer: Any) -> None:
    # Per-hour formula injection only applies on a DynamicRates contract
    # (those are the only ones the coordinator fetches spots for).
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=DynamicRates(factor=0.1, base=0.0),
        injection=InjectionRates(factor=0.97, base=-0.021, current=None),
    )
    entry = _entry(solar_regime="injection")
    # 0.10 EUR/kWh spot (= 100 EUR/MWh) -> 0.97 * 0.10 - 0.021 = 0.076.
    from homeassistant.util import dt as dt_util

    # Pin the wall clock so the test's now_hour key and the impl's own
    # dt_util.utcnow() lookup agree even when the suite straddles an
    # hour boundary.
    freezer.move_to("2026-05-15 12:00:00+02:00")
    now_hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    spot = {now_hour: 0.10}
    assert _compute_injection_price(snap, entry, spot) == pytest.approx(0.076)
    # And it can go negative at low spot - producer pays to inject.
    spot_low = {now_hour: 0.005}
    assert _compute_injection_price(snap, entry, spot_low) == pytest.approx(
        0.97 * 0.005 - 0.021
    )


def test_injection_price_quarter_hourly_rejects_spot_over_one_slot_away(
    freezer: Any,
) -> None:
    """On a quarter-hourly contract the substitute spot must be within one
    15-minute slot. A fixed 1 h window let the injection display use a spot
    up to four slots away; the window now scales to the billing grid."""
    from homeassistant.util import dt as dt_util

    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=DynamicRates(factor=0.1, base=0.0, quarter_hourly=True),
        injection=InjectionRates(factor=0.97, base=-0.021, current=None),
    )
    entry = _entry(solar_regime="injection")
    freezer.move_to("2026-05-15 12:00:00+02:00")
    now_slot = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    # A spot 30 min (two slots) away is rejected -> sensor unknown.
    assert (
        _compute_injection_price(snap, entry, {now_slot + timedelta(minutes=30): 0.10})
        is None
    )
    # The exact slot is still used.
    assert _compute_injection_price(snap, entry, {now_slot: 0.10}) == pytest.approx(
        0.97 * 0.10 - 0.021
    )


def test_injection_price_returns_none_when_no_data() -> None:
    snap = _snapshot(prosumer=None, capacity=None, injection=None)
    entry = _entry(solar_regime="injection")
    assert _compute_injection_price(snap, entry, {}) is None


def test_historical_injection_rate_prefers_formula_over_current() -> None:
    # Dynamic-injection cards (engie/octaplus/totalenergies/luminus/mega)
    # publish BOTH a flat `current` indicative and factor/base. The YTD
    # rate must use the spot formula when a spot is available, matching
    # the live _compute_injection_price, instead of the flat indicative.
    both = InjectionRates(current=0.045, factor=0.9, base=-0.01)
    assert _historical_injection_rate(both, 0.10) == pytest.approx(0.9 * 0.10 - 0.01)
    # No spot (static YTD path) -> fall back to the monthly indicative.
    assert _historical_injection_rate(both, None) == pytest.approx(0.045)
    # Pure static card (no formula) -> the indicative, with or without spot.
    static = InjectionRates(current=0.0476)
    assert _historical_injection_rate(static, 0.10) == pytest.approx(0.0476)
    assert _historical_injection_rate(None, 0.10) is None
    # A card that calls its printed figure an illustration of the formula
    # (slot_indexed: every Bolt fixed and variable card) has no indicative to
    # fall back on. Answering "no rate" is what leaves the credit to the
    # per-hour replay instead of billing a figure the card disowns.
    illustrated = InjectionRates(
        current=0.0531, factor=0.94, base=-0.01133, slot_indexed=True
    )
    assert _historical_injection_rate(illustrated, 0.005) == pytest.approx(
        0.94 * 0.005 - 0.01133
    )
    assert _historical_injection_rate(illustrated, None) is None


def test_historical_injection_rate_picks_tou_slot() -> None:
    # Issue #34: Engie Empower Flextime's feed-in tariff varies by slot.
    # With the energy + hour given, the per-slot rate is selected with the
    # same tou_slot() rule as consumption; without them it falls back to
    # the single ``current``.
    energy = TimeOfUseRates(
        peak=0.20, transition=0.15, offpeak=0.10, weekend_rule="weekend_no_peak"
    )
    inj = InjectionRates(current=0.05, peak=0.084, transition=0.048, offpeak=0.015)
    wed = date(2026, 4, 29)  # a weekday
    peak_h = datetime.combine(wed, datetime.min.time()).replace(hour=9)
    trans_h = datetime.combine(wed, datetime.min.time()).replace(hour=13)
    off_h = datetime.combine(wed, datetime.min.time()).replace(hour=3)
    assert _historical_injection_rate(inj, energy=energy, when=peak_h) == pytest.approx(
        0.084
    )
    assert _historical_injection_rate(
        inj, energy=energy, when=trans_h
    ) == pytest.approx(0.048)
    assert _historical_injection_rate(inj, energy=energy, when=off_h) == pytest.approx(
        0.015
    )
    # No energy/when context -> single-rate fallback.
    assert _historical_injection_rate(inj) == pytest.approx(0.05)
    # A non-TOU contract ignores the per-slot fields entirely.
    assert _historical_injection_rate(
        inj, energy=FixedRates(single=0.20), when=peak_h
    ) == pytest.approx(0.05)
    # A card that flags the pair as its meter registers (Trevion Vast) is
    # credited by register on a two-register meter, on the region's own
    # day/night schedule, and at the single rate on a single-register one.
    pair = InjectionRates(current=0.05, peak=0.084, offpeak=0.015, bi_hourly=True)
    fixed = FixedRates(single=0.20, peak=0.22, offpeak=0.18)
    assert _historical_injection_rate(
        pair, energy=fixed, when=peak_h, meter="bi"
    ) == pytest.approx(0.084)
    assert _historical_injection_rate(
        pair, energy=fixed, when=off_h, meter="dynamic"
    ) == pytest.approx(0.015)
    assert _historical_injection_rate(pair, energy=fixed, when=peak_h) == pytest.approx(
        0.05
    )
    assert _historical_injection_rate(
        pair, energy=fixed, when=peak_h, meter="mono"
    ) == pytest.approx(0.05)


def test_injection_price_dynamic_returns_none_without_spot() -> None:
    """A DynamicRates contract's per-hour formula injection must surface
    None when no spot is available -- falling back to the snapshot's
    static `current` would be the wrong rate for a per-hour contract."""
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=DynamicRates(factor=0.1, base=0.0),
        injection=InjectionRates(factor=0.97, base=-0.021, current=0.05),
    )
    entry = _entry(solar_regime="injection")
    # Spot cache empty -> sensor goes unknown rather than show 0.05.
    assert _compute_injection_price(snap, entry, {}) is None


def test_injection_price_static_energy_monthly_injection_uses_current() -> None:
    """A static-energy contract (Fixed/Variable) whose injection carries a
    MONTHLY index formula (Ecofix Flexy's BELPEX-SPP-M) never receives a
    per-hour spot, so the live sensor must show the realized monthly
    `current` rather than going unknown forever -- matching the YTD credit
    (_historical_injection_rate) for the same hour."""
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(current=0.0432, factor=0.884, base=-0.005),
    )
    entry = _entry(solar_regime="injection")
    # No spots are ever fetched for a variable contract; surface the
    # monthly indicative, not None.
    assert _compute_injection_price(snap, entry, {}) == pytest.approx(0.0432)


def test_injection_price_spot_indexed_static_uses_formula(freezer: Any) -> None:
    """A static-energy contract whose injection is an hourly spot formula
    with NO monthly indicative (Cociter Variable, EBEM Variabel/B@sic+)
    must price the injection from the spot when one is available, and go
    unknown when it isn't -- not fall back to a non-existent current."""
    from homeassistant.util import dt as dt_util

    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(factor=0.97, base=-0.021, current=None),
    )
    entry = _entry(solar_regime="injection")
    freezer.move_to("2026-05-15 12:00:00+02:00")
    now_hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    assert _compute_injection_price(snap, entry, {now_hour: 0.10}) == pytest.approx(
        0.97 * 0.10 - 0.021
    )
    # No spot -> unknown (there is no monthly indicative to fall back to).
    assert _compute_injection_price(snap, entry, {}) is None


# --- today/tomorrow injection array (issue #40) -------------------------


def _slot(hour: int) -> datetime:
    """A UTC grid key at ``hour`` on the pinned synthetic day."""
    return datetime(2026, 5, 15, hour, tzinfo=UTC)


def test_injection_price_for_slot_spot_formula() -> None:
    inj = InjectionRates(factor=0.97, base=-0.021, current=None)
    energy = DynamicRates(factor=0.1, base=0.0)
    when = _slot(12)
    assert _injection_price_for_slot(inj, energy, 0.10, when) == pytest.approx(
        0.97 * 0.10 - 0.021
    )
    # Spot-indexed but no spot for the slot -> None (never fabricate a value).
    assert _injection_price_for_slot(inj, energy, None, when) is None


def test_injection_price_for_slot_flat_current_ignores_spot() -> None:
    inj = InjectionRates(current=0.0476)
    energy = FixedRates(single=0.20)
    when = _slot(12)
    assert _injection_price_for_slot(inj, energy, 0.10, when) == pytest.approx(0.0476)
    assert _injection_price_for_slot(inj, energy, None, when) == pytest.approx(0.0476)


def test_injection_price_for_slot_dual_published_static_stays_on_current() -> None:
    # Static energy + injection carrying BOTH a monthly `current` and
    # factor/base (Ecofix Flexy, EBEM B@sic+): the guard must keep it on the
    # flat monthly rate even when a spot is present, or the flat credit would
    # flip to a spot-varying one (the F41-class shape bug).
    inj = InjectionRates(current=0.0432, factor=0.884, base=-0.005)
    energy = VariableRates(current=0.16)
    assert _injection_price_for_slot(inj, energy, 0.10, _slot(12)) == pytest.approx(
        0.0432
    )


def test_injection_price_for_slot_tou_picks_slot_over_spot() -> None:
    energy = TimeOfUseRates(
        peak=0.20, transition=0.15, offpeak=0.10, weekend_rule="weekend_no_peak"
    )
    inj = InjectionRates(current=0.05, peak=0.084, transition=0.048, offpeak=0.015)
    wed = date(2026, 4, 29)
    peak_h = datetime.combine(wed, datetime.min.time()).replace(hour=9)
    off_h = datetime.combine(wed, datetime.min.time()).replace(hour=3)
    # The TOU rate wins even when a spot is passed; the slot is picked by hour.
    assert _injection_price_for_slot(inj, energy, 0.99, peak_h) == pytest.approx(0.084)
    assert _injection_price_for_slot(inj, energy, 0.99, off_h) == pytest.approx(0.015)


def test_injection_price_for_slot_floors_negative() -> None:
    inj = InjectionRates(factor=0.9, base=-0.5, current=None, floor_at_zero=True)
    energy = DynamicRates(factor=0.1, base=0.0)
    # 0.9 * 0.10 - 0.5 = -0.41 -> clamped to 0.
    assert _injection_price_for_slot(inj, energy, 0.10, _slot(12)) == 0.0


def test_a_slot_or_register_rate_is_floored_too() -> None:
    """The floor held on the formula and on ``current`` but not on a slot or
    register rate: both credit paths returned ``_tou_injection_rate``'s answer
    as it came, so a card pairing a slot triplet (Engie Empower Flextime) or a
    day and night pair (Trevion Vast) with ``floor_at_zero`` or a ``minimum``
    would credit a negative rate. No card combines the two today; the peak
    figure below is Flextime's September peak resolved on a month mean of
    -5 EUR/MWh."""
    energy = TimeOfUseRates(
        peak=0.20, transition=0.15, offpeak=0.10, weekend_rule="weekend_no_peak"
    )
    wed = date(2026, 4, 29)
    peak_h = datetime.combine(wed, datetime.min.time()).replace(hour=9)
    off_h = datetime.combine(wed, datetime.min.time()).replace(hour=3)
    triplet = InjectionRates(
        current=0.05,
        peak=-0.004705,
        transition=-0.001945,
        offpeak=0.000295,
        floor_at_zero=True,
    )
    assert _injection_price_for_slot(triplet, energy, None, peak_h) == 0.0
    assert _historical_injection_rate(triplet, energy=energy, when=peak_h) == 0.0
    assert _injection_price_for_slot(triplet, energy, None, off_h) == pytest.approx(
        0.000295
    )
    # A stated minimum floors the same way.
    minimum = replace(triplet, floor_at_zero=False, minimum=0.01)
    assert _injection_price_for_slot(minimum, energy, None, peak_h) == pytest.approx(
        0.01
    )
    # The same slot resolved from the card's own coefficients on a month mean.
    indexed = replace(
        triplet,
        month_indexed=True,
        factor_peak=1.001,
        base_peak=0.0003,
        factor_transition=0.4501,
        base_transition=0.0003,
        factor_offpeak=0.001,
        base_offpeak=0.0003,
    )
    assert (
        _historical_injection_rate(indexed, -0.005, energy=energy, when=peak_h) == 0.0
    )
    # Every slot, not the peak alone: the clamp sits on each of the method's
    # returns, and a test holding one of them let the others go unfloored.
    from custom_components.be_electricity_prices.pricing import tou_slot

    hour_of = {
        tou_slot(
            datetime.combine(wed, datetime.min.time()).replace(hour=h),
            energy.weekend_rule,
        ): h
        for h in range(24)
    }
    below = replace(triplet, offpeak=-0.000295)
    coefs_below = replace(indexed, base_offpeak=-0.001)
    for slot in ("peak", "transition", "offpeak"):
        when = datetime.combine(wed, datetime.min.time()).replace(hour=hour_of[slot])
        assert _injection_price_for_slot(below, energy, None, when) == 0.0, slot
        assert _historical_injection_rate(below, energy=energy, when=when) == 0.0, slot
        assert (
            _historical_injection_rate(coefs_below, -0.005, energy=energy, when=when)
            == 0.0
        ), slot
    # And a register pair, on a two-register meter, on both paths.
    pair = InjectionRates(
        current=0.05, peak=-0.01, offpeak=-0.02, bi_hourly=True, floor_at_zero=True
    )
    fixed = FixedRates(single=0.20, peak=0.22, offpeak=0.18)
    assert (
        _historical_injection_rate(pair, energy=fixed, when=peak_h, meter="bi") == 0.0
    )
    assert _injection_price_for_slot(pair, fixed, None, off_h, meter="dynamic") == 0.0


def test_historical_injection_rate_averages_floored_quarters() -> None:
    """A floored feed-in formula is convex, so the hour is worth the mean of
    its quarters' rates, not the rate of their mean.

    The numbers are the ones measured when this was written down as a known
    approximation: quarters of -0,060 / -0,020 / 0,010 / 0,050 mean -0,005, so
    flooring once at the hour credits nothing, while the live per-slot array
    credits the two positive quarters."""
    inj = InjectionRates(factor=1.0, base=0.0, current=None, floor_at_zero=True)
    quarters = [-0.060, -0.020, 0.010, 0.050]
    assert _historical_injection_rate(inj, -0.005) == 0.0
    assert _historical_injection_rate(inj, -0.005, quarters=quarters) == pytest.approx(
        0.015
    )
    # A 3 kWh hour is 4,5 cents of credit, not zero.
    assert pytest.approx(0.045) == 3.0 * 0.015


def test_historical_injection_rate_quarters_are_a_no_op_when_linear() -> None:
    """Without the floor the formula is affine, so both orders agree, and an
    entry with nothing cached must answer exactly what it always did."""
    inj = InjectionRates(factor=1.0, base=0.0, current=None)
    quarters = [-0.060, -0.020, 0.010, 0.050]
    assert _historical_injection_rate(inj, -0.005, quarters=quarters) == pytest.approx(
        _historical_injection_rate(inj, -0.005)
    )
    assert _historical_injection_rate(inj, 0.08, quarters=None) == pytest.approx(0.08)
    assert _historical_injection_rate(inj, 0.08, quarters=[]) == pytest.approx(0.08)
    # One slot is all an hour holds when ENTSO-E answered PT15M with PT60M.
    assert _historical_injection_rate(inj, 0.08, quarters=[0.08]) == pytest.approx(0.08)


def test_injection_needs_spot_quarters_truth_table() -> None:
    """Only a floored per-slot formula on quarter-hourly energy needs them."""
    inj_regime = _entry(solar_regime="injection")
    floored = InjectionRates(factor=1.0, base=0.0, current=None, floor_at_zero=True)
    quarter_energy = DynamicRates(factor=1.0, base=0.0, quarter_hourly=True)

    def _snap(energy: Any, injection: InjectionRates | None) -> Any:
        return _snapshot(
            prosumer=None, capacity=None, energy=energy, injection=injection
        )

    assert _injection_needs_spot_quarters(_snap(quarter_energy, floored), inj_regime)
    # Not on the injection regime: nothing reads the credit.
    assert not _injection_needs_spot_quarters(
        _snap(quarter_energy, floored), _entry(solar_regime="none")
    )
    # Unfloored: the formula is linear and the hour's mean prices it exactly.
    assert not _injection_needs_spot_quarters(
        _snap(quarter_energy, InjectionRates(factor=1.0, base=0.0, current=None)),
        inj_regime,
    )
    # Hourly-billed energy: the hour's spot IS the hour's price.
    assert not _injection_needs_spot_quarters(
        _snap(DynamicRates(factor=1.0, base=0.0), floored), inj_regime
    )
    # A printed monthly indicative with no formula: no spot in play at all.
    assert not _injection_needs_spot_quarters(
        _snap(quarter_energy, InjectionRates(current=0.04, floor_at_zero=True)),
        inj_regime,
    )
    assert not _injection_needs_spot_quarters(_snap(quarter_energy, None), inj_regime)
    # A stated minimum is a floor too, and just as convex: the live sensor
    # clamps every slot at it, so the walk needs the slots to agree. Gating
    # on floor_at_zero alone replayed it off the hourly mean, 8 EUR/MWh
    # apart on quarters that straddle the floor.
    assert _injection_needs_spot_quarters(
        _snap(quarter_energy, InjectionRates(factor=1.0, base=0.0, minimum=0.01)),
        inj_regime,
    )


def test_replayed_hour_rate_equals_the_mean_of_the_published_slots() -> None:
    """The whole point of caching the quarters: the replayed hour must equal
    the slots the injection_price sensor publishes.

    The recorder only keeps hourly consumption, so the year-to-date credit is
    earned per hour whatever the sensor shows; a replay that floored the hour
    mean instead of averaging the floored slots put that credit below the
    numbers the user is looking at. The sensor now publishes the slots
    themselves rather than an hourly mean of them, so this is the invariant
    that ties the two together."""
    inj = InjectionRates(factor=1.0, base=0.0, current=None, floor_at_zero=True)
    energy = DynamicRates(factor=1.0, base=0.0, quarter_hourly=True)
    hour = datetime(2026, 6, 15, 10, tzinfo=UTC)
    quarters = [-0.060, -0.020, 0.010, 0.050]
    slots = {hour + timedelta(minutes=15 * i): q for i, q in enumerate(quarters)}
    live = {
        slot: rate
        for slot, spot in slots.items()
        if (rate := _injection_price_for_slot(inj, energy, spot, slot)) is not None
    }
    assert len(live) == 4, "all four slots must reach the sensor"
    # These four rates are exactly what the attribute now carries, one row per
    # slot rather than one averaged row per hour, so their mean is the number
    # the replay has to land on.
    mean_spot = sum(quarters) / 4
    replayed = _historical_injection_rate(inj, mean_spot, quarters=quarters)
    floored_mean = _historical_injection_rate(inj, mean_spot)
    assert replayed is not None and floored_mean is not None
    assert sum(live.values()) / len(live) == pytest.approx(replayed)
    # Flooring the hour's mean spot instead is the mistake this guards against:
    # the formula is convex, so that is strictly the smaller number.
    assert floored_mean < replayed


def _build_injection_hourly(
    entry: MockConfigEntry,
    snap: SupplierSnapshot,
    spot_prices: dict[datetime, float],
    grid_keys: list[datetime],
) -> dict[datetime, float]:
    """Call the coordinator method with a light stub (only ``entry`` is read)."""
    stub = SimpleNamespace(entry=entry)
    return BePricesCoordinator._build_injection_hourly(
        stub,  # type: ignore[arg-type]
        snap,
        snap.energy,
        spot_prices,
        grid_keys,
    )


def test_build_injection_hourly_prices_each_slot() -> None:
    entry = _entry(solar_regime="injection")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=DynamicRates(factor=0.1, base=0.0),
        injection=InjectionRates(factor=0.97, base=-0.021, current=None),
    )
    spots = {_slot(10): 0.10, _slot(11): 0.20}
    out = _build_injection_hourly(entry, snap, spots, [_slot(10), _slot(11)])
    assert out[_slot(10)] == pytest.approx(0.97 * 0.10 - 0.021)
    assert out[_slot(11)] == pytest.approx(0.97 * 0.20 - 0.021)


def test_build_injection_hourly_drops_slots_without_spot() -> None:
    # Tomorrow's slots have no spot until the day-ahead publishes -> dropped,
    # exactly like the consumption tomorrow array.
    entry = _entry(solar_regime="injection")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=DynamicRates(factor=0.1, base=0.0),
        injection=InjectionRates(factor=0.97, base=-0.021, current=None),
    )
    out = _build_injection_hourly(
        entry, snap, {_slot(10): 0.10}, [_slot(10), _slot(11)]
    )
    assert list(out) == [_slot(10)]


def test_build_injection_hourly_prices_each_tou_slot() -> None:
    # Engie Empower Flextime: no spot is involved, but the array must still
    # carry the per-band rate for every slot, because that array is what the
    # injection_price sensor reads for the current slot (issue #44). Without
    # it the sensor falls back to the scalar the coordinator baked at its last
    # tick and lags the band change.
    entry = _entry(solar_regime="injection")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=TimeOfUseRates(
            peak=0.16738,
            transition=0.13072,
            offpeak=0.09796,
            weekend_rule="weekend_no_peak",
        ),
        injection=InjectionRates(
            current=0.04918, peak=0.08417, transition=0.04834, offpeak=0.01465
        ),
    )
    # The pinned day is a Friday, Brussels is UTC+2, so the UTC grid keys land
    # on 02:00 / 07:00 / 11:00 local.
    out = _build_injection_hourly(entry, snap, {}, [_slot(0), _slot(5), _slot(9)])
    assert out[_slot(0)] == pytest.approx(0.01465)  # super-creuses
    assert out[_slot(5)] == pytest.approx(0.08417)  # pleines
    assert out[_slot(9)] == pytest.approx(0.04834)  # creuses


def test_build_injection_hourly_empty_off_injection_regime() -> None:
    entry = _entry(solar_regime="compensation")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=DynamicRates(factor=0.1, base=0.0),
        injection=InjectionRates(factor=0.97, base=-0.021, current=None),
    )
    assert _build_injection_hourly(entry, snap, {_slot(10): 0.10}, [_slot(10)]) == {}


def test_build_injection_hourly_repeats_a_flat_credit() -> None:
    # A flat feed-in fills every slot with the figure the sensor shows, the
    # way the price arrays repeat a fixed card's price, so a chart drawn off
    # the arrays works for it too. No spot is needed for any slot.
    entry = _entry(solar_regime="injection")
    snap = _snapshot(
        prosumer=None, capacity=None, injection=InjectionRates(current=0.0476)
    )
    out = _build_injection_hourly(entry, snap, {}, [_slot(10), _slot(11)])
    assert out == {_slot(10): pytest.approx(0.0476), _slot(11): pytest.approx(0.0476)}


def test_build_injection_hourly_repeats_a_month_indexed_credit() -> None:
    # Issue #108: Aspiravi Eco Plus Flex credits the feed-in on the month's
    # Belpex average, so the credit is the same all month. Its arrays used to
    # be empty and the README's injection chart never drew. Each slot now
    # carries the scalar the sensor shows, today and tomorrow, with or without
    # a day-ahead spot for the slot.
    entry = _entry(solar_regime="injection")
    inj = InjectionRates(current=0.08948, factor=0.7, base=-0.02, month_indexed=True)
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.21458, month_indexed=True),
        injection=inj,
    )
    scalar = _compute_injection_price(snap, entry, {_slot(10): 0.30})
    assert scalar == pytest.approx(0.08948)
    tomorrow = _slot(10) + timedelta(days=1)
    out = _build_injection_hourly(
        entry, snap, {_slot(10): 0.30}, [_slot(10), _slot(11), tomorrow]
    )
    assert out == {
        _slot(10): pytest.approx(scalar),
        _slot(11): pytest.approx(scalar),
        tomorrow: pytest.approx(scalar),
    }


def test_build_injection_hourly_empty_without_a_feed_in_price() -> None:
    # A card that prints no feed-in (TotalEnergies' October 2026 fixed cards)
    # credits nothing, so there is no array rather than a row of zeros.
    entry = _entry(solar_regime="injection")
    snap = _snapshot(prosumer=None, capacity=None, injection=None)
    assert _build_injection_hourly(entry, snap, {}, [_slot(10), _slot(11)]) == {}


def test_injection_needs_spot_only_for_static_spot_indexed_injection() -> None:
    inj_regime = _entry(solar_regime="injection")
    none_regime = _entry(solar_regime="none")
    spot_inj = InjectionRates(factor=0.9, base=-0.01, current=None)
    monthly_inj = InjectionRates(factor=0.9, base=-0.01, current=0.04)
    # Static energy + spot-indexed injection (current None) on injection
    # regime -> needs a spot.
    snap = _snapshot(prosumer=None, capacity=None, energy=VariableRates(current=0.16))
    assert _injection_needs_spot(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=VariableRates(current=0.16),
            injection=spot_inj,
        ),
        inj_regime,
    )
    # Monthly-indexed (current set) -> no extra spot needed.
    assert not _injection_needs_spot(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=VariableRates(current=0.16),
            injection=monthly_inj,
        ),
        inj_regime,
    )
    # Dynamic energy already fetches spots via the energy path -> excluded.
    assert not _injection_needs_spot(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=DynamicRates(factor=0.1, base=0.0),
            injection=spot_inj,
        ),
        inj_regime,
    )
    # Not on the injection regime -> never.
    assert not _injection_needs_spot(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=VariableRates(current=0.16),
            injection=spot_inj,
        ),
        none_regime,
    )
    assert snap is not None  # silence unused in some linters


async def test_ytd_spot_injection_credit_replays_hourly_spots(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The isolated YTD credit sums per-hour injected kWh * (factor*spot +
    base) for a spot-indexed-injection contract; hours without a cached
    spot are skipped, and a contract with a monthly indicative is a
    no-op (handled by the daily path instead)."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    today = dt_util.now().date()
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(factor=0.9, base=-0.01, current=None),
    )
    entry = _entry(solar_regime="injection", injection_kwh="sensor.inj_total")
    h1 = dt_util.start_of_local_day(datetime(2026, 1, 6)).astimezone(UTC) + timedelta(
        hours=11
    )
    h2 = h1 + timedelta(hours=1)
    spots = {h1: 0.10, h2: 0.20}  # h3 below has no spot -> skipped

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj_total":
            return {h1: 2.0, h2: 1.0, h2 + timedelta(hours=1): 5.0}
        return {}

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        credit = await _ytd_spot_injection_credit(
            hass, snap, entry, today, spots, window_start=date(2026, 1, 1)
        )
    # 2*(0.9*0.10-0.01) + 1*(0.9*0.20-0.01); the 5 kWh hour has no spot.
    assert credit == pytest.approx(2 * (0.9 * 0.10 - 0.01) + 1 * (0.9 * 0.20 - 0.01))
    # Monthly-indicative injection -> no-op here (the daily path credits it).
    monthly = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(factor=0.9, base=-0.01, current=0.04),
    )
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        assert (
            await _ytd_spot_injection_credit(
                hass, monthly, entry, today, spots, window_start=date(2026, 1, 1)
            )
            == 0.0
        )


async def test_ytd_spot_injection_credit_leaves_a_silent_feed_in_out_today(
    freezer: Any,
) -> None:
    """A feed-in meter whose statistics stopped in August while its state
    still reads: the per-day walk leaves today's feed-in out, since the meter
    went silent under the consumption, but the spot credit read the feed-in
    on its own and credited today's live reading until midnight took it
    back. It follows the same rule now."""
    freezer.move_to("2026-09-26 15:30:00+02:00")
    today = date(2026, 9, 26)
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(factor=1.0, base=0.0, current=None),
    )
    hours = [
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
        + timedelta(hours=h)
        for h in range(24 * 269)
    ]
    now = dt_util.utcnow()
    stopped = datetime(2026, 8, 1, tzinfo=UTC)

    async def _hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj":
            return {h: 1.0 for h in hours if h < stopped}
        return {h: 0.5 for h in hours if h < now}

    live = AsyncMock(return_value=5.0)
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        patch.object(energy_meters, "_live_today_kwh", new=live),
    ):
        credit = await _ytd_spot_injection_credit(
            None,  # type: ignore[arg-type]
            snap,
            _TOTALS_BOTH_SIDES,  # type: ignore[arg-type]
            today,
            dict.fromkeys(hours, 0.1),
            window_start=date(2026, 1, 1),
        )
    assert credit == pytest.approx(0.1 * sum(1 for h in hours if h < stopped))
    live.assert_not_awaited()


async def test_ytd_spot_injection_credit_keeps_the_feed_in_of_a_billed_day(
    freezer: Any,
) -> None:
    """A consumption meter missing six midday hours a day through June, which
    the day rows still cover: the per-day walk bills those days in full with
    their feed-in, and the credit added to it dropped the feed-in of every
    hour consumption missed, 180 kWh here. It credits what the walk bills."""
    freezer.move_to("2026-09-26 15:30:00+02:00")
    today = date(2026, 9, 26)
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(factor=1.0, base=0.0, current=None),
    )
    now = dt_util.utcnow()
    hours = [
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
        + timedelta(hours=h)
        for h in range(24 * 269)
    ]
    hours = [h for h in hours if h < now.replace(minute=0)]

    def _gap(hour: datetime) -> bool:
        local = dt_util.as_local(hour)
        return local.month == 6 and 9 <= local.hour < 15

    async def _hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj":
            return dict.fromkeys(hours, 1.0)
        return {h: 0.5 for h in hours if not _gap(h)}

    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        credit = await _ytd_spot_injection_credit(
            None,  # type: ignore[arg-type]
            snap,
            _TOTALS_BOTH_SIDES,  # type: ignore[arg-type]
            today,
            dict.fromkeys(hours, 0.1),
            window_start=date(2026, 1, 1),
            billed_days={dt_util.as_local(h).date() for h in hours},
        )
    assert credit == pytest.approx(0.1 * len(hours))


async def test_ytd_spot_injection_credit_keeps_what_one_register_booked_alone(
    freezer: Any,
) -> None:
    """An injection register pair whose day half missed six midday rows a day
    through June, booking their energy on its next row. The day rows hold all
    of it and the per-day walk bills it, but the credit read only the hours
    both halves reported and dropped the night half's energy of the missed
    hours, 90 kWh here. It now reads each half over its own hours."""
    freezer.move_to("2026-09-26 15:30:00+02:00")
    today = date(2026, 9, 26)
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(factor=1.0, base=0.0, current=None),
    )
    entry = SimpleNamespace(
        data={
            "consumption_kwh": "sensor.cons",
            "day_injection_kwh": "sensor.inj_day",
            "night_injection_kwh": "sensor.inj_night",
            "solar_regime": "injection",
        }
    )
    now = dt_util.utcnow()
    hours = [
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
        + timedelta(hours=h)
        for h in range(24 * 269)
    ]
    hours = [h for h in hours if h < now.replace(minute=0)]

    def _missed(hour: datetime) -> bool:
        local = dt_util.as_local(hour)
        return local.month == 6 and 9 <= local.hour < 15

    day_half = {h: 1.0 for h in hours if not _missed(h)}
    for hour in hours:
        if _missed(hour) and dt_util.as_local(hour).hour == 14:
            day_half[hour + timedelta(hours=1)] += 6.0
    per_sensor = {
        "sensor.cons": dict.fromkeys(hours, 0.5),
        "sensor.inj_day": day_half,
        "sensor.inj_night": dict.fromkeys(hours, 0.5),
    }

    async def _hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return dict(per_sensor[entity_id])

    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        credit = await _ytd_spot_injection_credit(
            None,  # type: ignore[arg-type]
            snap,
            entry,  # type: ignore[arg-type]
            today,
            dict.fromkeys(hours, 0.1),
            window_start=date(2026, 1, 1),
            billed_days={dt_util.as_local(h).date() for h in hours},
        )
    assert credit == pytest.approx(0.1 * 1.5 * len(hours))


@pytest.mark.parametrize(
    ("pair", "other"),
    [
        pytest.param(
            ("day_consumption_kwh", "night_consumption_kwh"),
            "injection_kwh",
            id="consumption",
        ),
        pytest.param(
            ("day_injection_kwh", "night_injection_kwh"),
            "consumption_kwh",
            id="injection",
        ),
    ],
)
async def test_the_hourly_walks_bill_each_register_over_its_own_hours(
    freezer: Any, pair: tuple[str, str], other: str
) -> None:
    """A register pair whose day half missed six midday rows a day through
    June, booking their energy on its next row. The per-day walk bills the
    whole day rows, but every hourly-billed contract and the backfill billed
    only the hours both halves reported, which dropped what the night half
    booked in the missed hours. Each half is now billed over its own hours,
    each priced at its own hour, on the days both report."""
    freezer.move_to("2026-09-26 15:30:00+02:00")
    now = dt_util.utcnow()
    hours = [
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
        + timedelta(hours=h)
        for h in range(24 * 269)
    ]
    hours = [h for h in hours if h < now.replace(minute=0)]

    def _missed(hour: datetime) -> bool:
        local = dt_util.as_local(hour)
        return local.month == 6 and 9 <= local.hour < 15

    day_half = {h: 1.0 for h in hours if not _missed(h)}
    for hour in hours:
        if _missed(hour) and dt_util.as_local(hour).hour == 14:
            day_half[hour + timedelta(hours=1)] += 6.0
    per_sensor = {
        "sensor.day": day_half,
        "sensor.night": dict.fromkeys(hours, 0.5),
        "sensor.other": dict.fromkeys(hours, 0.25),
    }
    entry = SimpleNamespace(
        data={
            pair[0]: "sensor.day",
            pair[1]: "sensor.night",
            other: "sensor.other",
            "solar_regime": "injection",
        }
    )

    async def _hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return dict(per_sensor[entity_id])

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly):
        sides = await meter_hourly._metered_sides(
            None,  # type: ignore[arg-type]
            entry,  # type: ignore[arg-type]
            date(2026, 1, 1),
            date(2026, 9, 26),
        )
    assert sides is not None
    metered = (
        sides.consumption if pair[0].endswith("consumption_kwh") else sides.injection
    )
    assert metered.kwh == {h: day_half.get(h, 0.0) + 0.5 for h in hours}
    assert sum(metered.kwh.values()) == pytest.approx(1.5 * len(hours))
    assert not metered.unknown
    assert sides.silent == ()


async def test_year_cost_credits_a_slot_indexed_card_off_the_spot(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card that prints a feed-in indicative and calls it an illustration
    must be credited at its formula by the year-to-date walk, not at the
    printed figure.

    Bolt's fixed and variable cards are the shape: they carry the Belpex
    formula and say the printed column only illustrates it. The
    injection_price sensor, the backfill and the compare page all bill the
    formula; the static per-day walk credited the printed figure, because
    the walk hands it no spot and the per-hour replay excluded it on the
    strength of that same printed figure. At a sunny-midday quote the two
    answers do not even share a sign.
    """

    freezer.move_to("2026-01-03 12:00:00+01:00")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=FixedRates(single=0.18),
        injection=InjectionRates(
            current=0.0531, factor=0.94, base=-0.01133, slot_indexed=True
        ),
    )
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="injection",
        meter="mono",
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    hours = [
        dt_util.start_of_local_day(datetime(2026, 1, day)).astimezone(UTC)
        + timedelta(hours=11)
        for day in (1, 2, 3)
    ]
    # 5 EUR/MWh is an ordinary sunny midday quotation, and the formula is
    # below its own break-even (12,1 EUR/MWh) there.
    spots = {hour: 0.005 for hour in hours}

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.inj_total":
            return {date(2026, 1, day): 10.0 for day in (1, 2, 3)}
        return {date(2026, 1, day): 0.0 for day in (1, 2, 3)}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj_total":
            return {hour: 10.0 for hour in hours}
        return dict.fromkeys(hours, 0.0)

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            historical_spots=spots,
        )
    assert snap.injection is not None
    live = _injection_price_for_slot(snap.injection, snap.energy, 0.005, dt_util.now())
    assert live is not None and live < 0.0
    # No consumption wired, so the whole bill is the feed-in credit and it
    # has to be the rate the sensor beside it shows, not the printed 0,0531.
    assert cost == pytest.approx(-30.0 * live)


@pytest.mark.parametrize(
    ("dso_mode", "february"),
    [
        ("bi_horaire", "no_dso_row"),
        ("bi_horaire", "dynamic"),
        ("impact", "no_dso_row"),
    ],
)
async def test_a_month_left_off_the_bill_is_left_off_its_coverage(
    hass: HomeAssistant, freezer: Any, caplog: Any, dso_mode: str, february: str
) -> None:
    """A month whose card cannot bill the entry is dropped from the year, and
    the coverage attributes and volumes beside the bill say so.

    An archived card that lost the entry's DSO row, or one on a dynamic rate
    under a flat current card, drops that month whole: the bill fell by a
    third while days_seen, hours_seen and consumption_ytd_kwh read a full
    quarter, the dynamic case logged nothing, and the hourly walk's shortfall
    in hours_priced was described as a thin spot cache. Now the month is
    warned about once, days_priced (hours_priced) falls short of days_seen
    (hours_seen) by its days, and its kWh leave the published volumes.
    """
    freezer.move_to("2026-03-31 20:00:00+02:00")
    good = make_snapshot(energy=FixedRates(single=0.18))
    lost = (
        make_snapshot(
            energy=FixedRates(single=0.18),
            dsos={"resa": good.dsos["ores"]},
        )
        if february == "no_dso_row"
        else make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    )
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="none",
        meter="mono",
        dso_tariff_mode=dso_mode,
        consumption_kwh="sensor.cons",
    )
    hours = [
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
        + timedelta(hours=h)
        for h in range(24 * 89)
    ]

    def _for(month: date) -> SupplierSnapshot:
        return lost if month == date(2026, 2, 1) else good

    async def _month(*args: Any, **_k: Any) -> SupplierSnapshot:
        return _for(args[5])

    def _cache(*_a: object, **_k: object) -> Any:
        async def _resolve(month: date) -> SupplierSnapshot:
            return _for(month)

        return _resolve

    async def _daily(
        _hass: object, _entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        return {start + timedelta(days=i): 10.0 for i in range((end - start).days)}

    async def _hourly(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return dict.fromkeys(hours, 0.5)

    breakdown: dict[str, float] = {}
    with (
        caplog.at_level("WARNING"),
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        patch.object(
            energy_meters, "_live_today_kwh", new=AsyncMock(return_value=None)
        ),
        patch.object(ytd_energy, "_top_up_today_hourly", new=AsyncMock()),
        patch.object(ytd_cost, "_effective_snapshot_for_month", new=_month),
        patch.object(ytd_energy, "_month_snapshot_cache", new=_cache),
    ):
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            good,
            entry,
            breakdown=breakdown,
        )
    dropped = [r for r in caplog.records if "2026-02-01" in r.getMessage()]
    assert len(dropped) == 1, caplog.text
    assert "dropped from the year-to-date figure" in dropped[0].getMessage()
    if dso_mode == "impact":
        assert breakdown["hours_seen"] == len(hours)
        assert breakdown["hours_priced"] == len(hours) - 28 * 24
        assert breakdown["consumption_ytd_kwh"] == pytest.approx(
            0.5 * (len(hours) - 28 * 24)
        )
    else:
        assert breakdown["days_seen"] == 89
        assert breakdown["days_priced"] == 89 - 28
        assert breakdown["consumption_ytd_kwh"] == pytest.approx(10.0 * (89 - 28))


@pytest.mark.parametrize("dso_mode", ["bi_horaire", "impact"])
async def test_year_cost_counts_the_feed_in_hours_it_could_not_credit(
    hass: HomeAssistant, freezer: Any, dso_mode: str
) -> None:
    """A per-slot feed-in credit with no cached spot for an hour credits
    nothing for it, and the year-to-date says how many hours that was.

    Bolt's fixed and variable cards and Cociter's price the feed-in off the
    hour's spot while their energy is a fixed rate, so the energy side is
    fully priced whatever the cache holds and hours_priced read full coverage
    with part of the credit missing. The per-day walk (bi-horaire) and the
    hourly one (Tarif Impact) are both asked, with the cache holding one day
    of three and then nothing at all.
    """
    freezer.move_to("2026-01-03 12:00:00+01:00")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=FixedRates(single=0.18),
        injection=InjectionRates(
            current=0.0531, factor=0.94, base=-0.01133, slot_indexed=True
        ),
    )
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="injection",
        meter="mono",
        dso_tariff_mode=dso_mode,
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    hours = [
        dt_util.start_of_local_day(datetime(2026, 1, day)).astimezone(UTC)
        + timedelta(hours=11)
        for day in (1, 2, 3)
    ]

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        kwh = 10.0 if entity_id == "sensor.inj_total" else 0.0
        return {date(2026, 1, day): kwh for day in (1, 2, 3)}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        kwh = 10.0 if entity_id == "sensor.inj_total" else 0.0
        return dict.fromkeys(hours, kwh)

    for spots, uncredited in (
        ({hour: 0.08 for hour in hours}, None),
        ({hours[0]: 0.08}, 2.0),
        (None, 3.0),
    ):
        breakdown: dict[str, float] = {}
        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
            patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        ):
            cost = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                historical_spots=spots,
                breakdown=breakdown,
            )
        credited = 3.0 - (uncredited or 0.0)
        assert cost == pytest.approx(-10.0 * credited * (0.94 * 0.08 - 0.01133))
        assert breakdown.get("injection_hours_uncredited") == uncredited


async def test_no_december_hour_reaches_a_january_bill(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The day-ahead is kept for a trailing year, so on 3 January the cache
    holds December beside January. Every walk reads an hour by its own key or
    a month by its (year, month), so the year-to-date and a month window bill
    exactly what they bill with December absent, on each shape that reads the
    cache: an hourly dynamic leg, a month-mean leg and a per-slot feed-in, and
    on the month-indexed feed-in re-priced on its month."""

    freezer.move_to("2026-01-03 12:00:00+01:00")
    january = [
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
        + timedelta(hours=h)
        for h in range(24 * 2 + 12)
    ]
    december = [
        dt_util.start_of_local_day(date(2025, 12, 1)).astimezone(UTC)
        + timedelta(hours=h)
        for h in range(24 * 31)
    ]
    held = {h: 0.08 + 0.001 * (h.hour % 7) for h in january}
    with_december = {**{h: 3.0 for h in december}, **held}
    moved = {h: v + 0.05 for h, v in held.items()}

    async def _fake_daily(
        _hass: object, _entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        return {start + timedelta(days=i): 12.0 for i in range((end - start).days + 1)}

    async def _fake_hourly(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {h: 0.5 for h in january}

    shapes = {
        "dynamic": _snapshot(
            prosumer=None, capacity=None, energy=DynamicRates(factor=1.0, base=0.02)
        ),
        "spot_monthly": _snapshot(
            prosumer=None,
            capacity=None,
            energy=SpotMonthlyRates(factor=1.1, base=0.01),
        ),
        "per_slot_feed_in": _snapshot(
            prosumer=None,
            capacity=None,
            energy=FixedRates(single=0.18),
            injection=InjectionRates(
                current=0.05, factor=0.94, base=-0.01, slot_indexed=True
            ),
        ),
        "month_feed_in": _snapshot(
            prosumer=None,
            capacity=None,
            energy=FixedRates(single=0.18),
            injection=InjectionRates(
                current=0.05, factor=0.9, base=-0.01, month_indexed=True
            ),
        ),
    }
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="injection",
        meter="mono",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
        api_key="K",
    )
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
    ):
        for name, snap in shapes.items():
            for window in (None, date(2026, 1, 2)):
                bills = [
                    await _compute_current_year_cost(
                        hass,
                        None,  # type: ignore[arg-type]
                        make_stub_extractor(),
                        snap,
                        entry,
                        historical_spots=dict(spots),
                        window_start_override=window,
                    )
                    for spots in (held, with_december, moved)
                ]
                assert bills[0] == pytest.approx(bills[1], abs=1e-9), (name, window)
                # The control: January's own prices do move each bill, so the
                # equality above is not a walk that ignores the cache.
                assert bills[2] != pytest.approx(bills[0], abs=1e-6), (name, window)


async def test_a_day_one_register_did_not_report_is_billed_on_neither_side(
    hass: HomeAssistant,
) -> None:
    """A stopped register drops the day from its pair, and the round left the
    feed-in of that day in: 10 days carried a credit with no consumption in a
    30-day case, and days_seen counted them as billed."""
    d0 = date(2026, 1, 1)
    entry = SimpleNamespace(
        data={
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
            "injection_kwh": "sensor.inj",
            "solar_regime": "injection",
        }
    )
    rows, live = _pair_through_the_recorder(
        {
            "sensor.day": [d0 + timedelta(days=i) for i in range(30)],
            "sensor.night": [d0 + timedelta(days=i) for i in range(20)],
            "sensor.inj": [d0 + timedelta(days=i) for i in range(30)],
        },
        {},
    )
    with rows, live:
        daily = await meter_daily._resolve_daily_kwh(
            hass,
            entry,  # type: ignore[arg-type]
            d0 + timedelta(days=29),
            d0,
        )
    assert daily is not None
    assert sorted(daily) == [d0 + timedelta(days=i) for i in range(20)]
    assert sum(r[2] + r[3] for r in daily.values()) == pytest.approx(20.0)


def _slot_indexed_year(
    night_days: tuple[int, ...], inj_days: tuple[int, ...]
) -> tuple[Any, Any, dict[datetime, float]]:
    """Fakes for a three-day year: a consumption pair and a feed-in total
    whose credit is replayed hour by hour off the spot."""
    hours = {
        day: dt_util.start_of_local_day(datetime(2026, 1, day)).astimezone(UTC)
        + timedelta(hours=11)
        for day in (1, 2, 3)
    }
    days = {"sensor.day": (1, 2, 3), "sensor.night": night_days, "sensor.inj": inj_days}

    async def _daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {date(2026, 1, day): 10.0 for day in days.get(entity_id, ())}

    async def _hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {hours[day]: 10.0 for day in days.get(entity_id, ())}

    return _daily, _hourly, {hour: 0.08 for hour in hours.values()}


async def test_the_spot_credit_skips_a_day_the_walk_did_not_bill(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The per-hour feed-in credit added to the per-day walk credited every
    day's export, the ones that walk left out for a missing register too."""
    freezer.move_to("2026-01-05 12:00:00+01:00")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=FixedRates(single=0.18),
        injection=InjectionRates(
            current=0.0531, factor=0.94, base=-0.01133, slot_indexed=True
        ),
    )
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="injection",
        meter="mono",
        day_consumption_kwh="sensor.day",
        night_consumption_kwh="sensor.night",
        injection_kwh="sensor.inj",
    )
    costs = []
    for inj_days in ((1, 2, 3), (1, 2)):
        daily, hourly, spots = _slot_indexed_year((1, 2), inj_days)
        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
            patch.object(energy_meters, "_recorder_hourly_kwh", new=hourly),
        ):
            costs.append(
                await _compute_current_year_cost(
                    hass,
                    None,  # type: ignore[arg-type]
                    make_stub_extractor(),
                    snap,
                    entry,
                    historical_spots=spots,
                )
            )
    # Day 3 is not billed, so what was exported on it cannot move the year.
    assert costs[0] == pytest.approx(costs[1])


async def test_the_hourly_walk_skips_an_hour_one_register_did_not_report(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The hourly walk billed the paired hours of consumption but the feed-in
    of every hour, so an hour a register missed was credited with nothing
    charged against it."""
    freezer.move_to("2026-01-05 12:00:00+01:00")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=DynamicRates(factor=1.0, base=0.01),
        injection=InjectionRates(factor=0.9, base=-0.01, current=None),
    )
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="injection",
        meter="dynamic",
        day_consumption_kwh="sensor.day",
        night_consumption_kwh="sensor.night",
        injection_kwh="sensor.inj",
    )
    costs = []
    for inj_days in ((1, 2, 3), (1, 2)):
        daily, hourly, spots = _slot_indexed_year((1, 2), inj_days)
        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
            patch.object(energy_meters, "_recorder_hourly_kwh", new=hourly),
            patch.object(ytd_energy, "_top_up_today_hourly", new=AsyncMock()),
        ):
            costs.append(
                await _compute_current_year_cost(
                    hass,
                    None,  # type: ignore[arg-type]
                    make_stub_extractor(),
                    snap,
                    entry,
                    historical_spots=spots,
                )
            )
    assert costs[0] == pytest.approx(costs[1])


def test_the_tick_and_the_page_ask_the_per_hour_gate_of_the_priced_leg() -> None:
    """The live tick passed today's unspliced card, whose feed-in leg is
    today's, and the compare page today's card carrying the signed leg; the
    shared rule now asks with the priced leg whichever the caller hands it.
    A cohort that signed a month-indexed formula bakes to the month mean even
    when today's card indexes its feed-in per hour."""
    from custom_components.be_electricity_prices.injection import (
        _injection_bakes_to_month_mean,
    )

    entry = _entry(solar_regime="injection", api_key="k")
    signed = InjectionRates(factor=0.9, base=-0.01, month_indexed=True)
    priced = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.02), injection=signed
    )
    per_hour = InjectionRates(factor=0.97, base=-0.021)
    today = make_snapshot(energy=VariableRates(current=0.19), injection=per_hour)
    assert _injection_bakes_to_month_mean(priced, today, entry)
    assert _injection_bakes_to_month_mean(
        priced, replace(today, injection=signed), entry
    )
    # And a cohort that signed the per-hour formula keeps it per hour.
    hourly_priced = replace(priced, injection=per_hour)
    assert not _injection_bakes_to_month_mean(hourly_priced, today, entry)


async def test_the_walk_asks_the_per_hour_gate_of_the_leg_it_credits(
    freezer: Any,
) -> None:
    """Whether a cohort's feed-in keeps a per-hour index under its monthly
    energy re-price was asked of TODAY's feed-in leg by the live tick and the
    walks, and of the signed leg by the compare page, so a product that
    changed its feed-in shape after a cohort signed was credited two ways.
    Here the cohort signed a month-indexed formula and today's card indexes
    its feed-in per hour: the walk credits the signed formula on the month
    mean, exactly as it does when today's leg has that shape too."""
    freezer.move_to("2026-08-05 12:00:00+02:00")
    july = [datetime(2026, 7, 1, tzinfo=UTC) + timedelta(hours=i) for i in range(744)]
    noon = datetime(2026, 7, 10, 10, tzinfo=UTC)
    spots = {hour: 0.10 for hour in july} | {noon: 0.04}
    entry = SimpleNamespace(
        data={
            "supplier": "test",
            "contract": "test",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
        }
    )
    signed_leg = InjectionRates(factor=0.9, base=-0.01, month_indexed=True)
    signed = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.02), injection=signed_leg
    )

    async def _hours(
        _h: object, entity_id: str, _s: date, _e: date
    ) -> dict[datetime, float]:
        return {noon: 2.0 if entity_id == "sensor.inj" else 0.5}

    def _cache(*_a: object, **_k: object) -> Any:
        async def _for(_month: date) -> SupplierSnapshot:
            return signed

        return _for

    costs = []
    for today_leg in (InjectionRates(factor=0.97, base=-0.021), signed_leg):
        with (
            patch.object(energy_meters, "_recorder_hourly_kwh", new=_hours),
            patch.object(ytd_energy, "_month_snapshot_cache", new=_cache),
            patch.object(ytd_energy, "_top_up_today_hourly", new=AsyncMock()),
        ):
            costs.append(
                await ytd_energy._ytd_hourly_energy(
                    None,  # type: ignore[arg-type]
                    None,  # type: ignore[arg-type]
                    None,  # type: ignore[arg-type]
                    make_snapshot(
                        energy=VariableRates(current=0.19), injection=today_leg
                    ),
                    entry,  # type: ignore[arg-type]
                    date(2026, 8, 5),
                    window_start=date(2026, 7, 1),
                    meter="mono",
                    historical_spots=spots,
                    monthly_mean=True,
                )
            )
    assert costs[0] is not None
    assert costs[0] == pytest.approx(costs[1])


async def test_today_is_not_billed_on_a_pair_one_half_of_which_stopped(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A register whose statistics stopped still reads live. Billed off the
    two live readings, today counted during the day and dropped at midnight
    with the days the stopped half never reports: a sawtooth in the running
    cost. Today now goes the way of those days, on both sides."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    entry = SimpleNamespace(
        data={
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
            "injection_kwh": "sensor.inj",
        }
    )
    rows, live = _pair_through_the_recorder(
        {"sensor.day": year, "sensor.night": year[:250], "sensor.inj": year},
        {"sensor.day": 5.0, "sensor.night": 2.0, "sensor.inj": 3.0},
    )
    with rows, live:
        daily = await meter_daily._resolve_daily_kwh(
            hass,
            entry,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        measured = await meter_daily._measured_kwh(
            hass,
            entry,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    assert daily is not None
    assert today not in daily
    assert len(daily) == 250
    assert measured.days_with_data == 250
    assert measured.pair_fault == "sensor.night"


async def test_a_pair_is_not_topped_up_off_one_half(hass: HomeAssistant) -> None:
    """The top-up summed whichever sensors read live, so a pair with one half
    unreadable added the other band's whole day to the current hour."""
    from custom_components.be_electricity_prices.meter_hourly import (
        _top_up_today_hourly,
    )

    readings = {"sensor.day": 5.0, "sensor.night": None}

    async def _live(_hass: object, entity_id: str, _today: date) -> float | None:
        return readings[entity_id]

    per_hour: dict[datetime, float] = {}
    with patch.object(energy_meters, "_live_today_kwh", new=_live):
        await _top_up_today_hourly(
            hass, ["sensor.day", "sensor.night"], per_hour, date(2026, 7, 16)
        )
    assert per_hour == {}


async def test_a_stopped_pair_leaves_today_out_of_the_hourly_walk(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With the night register stopped, the hourly walk's top-up billed today
    off the live meters and the next midnight took it back. Whatever they read
    today, the year cost must not move."""
    freezer.move_to("2026-01-05 12:00:00+01:00")
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=DynamicRates(factor=1.0, base=0.01),
        injection=InjectionRates(factor=0.9, base=-0.01, current=None),
    )
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="injection",
        meter="dynamic",
        day_consumption_kwh="sensor.day",
        night_consumption_kwh="sensor.night",
        injection_kwh="sensor.inj",
    )
    hours = [
        dt_util.start_of_local_day(datetime(2026, 1, 1)).astimezone(UTC)
        + timedelta(hours=i)
        for i in range(24 * 4 + 11)
    ]
    series = {"sensor.day": hours, "sensor.night": hours[:24], "sensor.inj": hours}

    async def _hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {h: 0.5 for h in series.get(entity_id, [])}

    async def _daily(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {}

    costs = []
    for reading in (None, 9.0):

        async def _live(
            _hass: object, _entity_id: str, _today: date, value: Any = reading
        ) -> float | None:
            return value

        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
            patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
            patch.object(energy_meters, "_live_today_kwh", new=_live),
        ):
            costs.append(
                await _compute_current_year_cost(
                    hass,
                    None,  # type: ignore[arg-type]
                    make_stub_extractor(),
                    snap,
                    entry,
                    historical_spots={h: 0.08 for h in hours},
                )
            )
    assert costs[0] == pytest.approx(costs[1])


async def test_ytd_credits_a_register_pair_per_register(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card can print one feed-in rate per meter register (Trevion Vast),
    and the day walk holds the day and night kWh apart, so each must be
    credited at its own.

    The walk asked the shared helper for a rate without telling it the energy
    leg, the hour, the meter or the region, and those four are what reach the
    register branch at all. So the whole year was credited the flat printed
    rate while the injection_price sensor beside it credited per register: on
    this card 6,3329 c/kWh by day against 5,7615 printed, a contradiction the
    user can see hour by hour.

    A fixed card never takes the hourly path, so this walk is the only one a
    Trevion Vast entry ever runs. The default Walloon entry is used because
    its schedule has been uniform every day since 2026-01-01, so each of the
    three walked days splits the same way and the arithmetic stays readable.
    """
    freezer.move_to("2026-01-04 12:00:00+01:00")
    snap = make_snapshot(
        energy=FixedRates(single=0.10, peak=0.11, offpeak=0.09),
        injection=InjectionRates(
            current=0.057615, peak=0.063329, offpeak=0.043330, bi_hourly=True
        ),
    )
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="injection",
        meter="bi",
        consumption_kwh="sensor.cons_total",
        day_injection_kwh="sensor.inj_day",
        night_injection_kwh="sensor.inj_night",
    )
    days = [date(2026, 1, day) for day in (1, 2, 3)]

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.inj_day":
            return {day: 6.0 for day in days}
        if entity_id == "sensor.inj_night":
            return {day: 4.0 for day in days}
        # A consumption meter that recorded and did not move: one with no
        # rows at all is silent, and the year would not be billed.
        return {day: 0.0 for day in days}

    with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
        )

    # Nothing consumed, so the bill is the credit alone. Each register at its
    # own rate, not 30 kWh at the printed 0,057615.
    per_register = -3 * (6.0 * 0.063329 + 4.0 * 0.043330)
    flat = -30 * 0.057615
    assert cost == pytest.approx(per_register, abs=1e-6)
    assert cost != pytest.approx(flat, abs=1e-6)


async def test_ytd_credit_is_unchanged_for_a_card_with_no_register_pair(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Asking per register must collapse to one rate for every other card, or
    the fix above would move every static contract's feed-in credit."""
    freezer.move_to("2026-01-04 12:00:00+01:00")
    snap = make_snapshot(
        energy=FixedRates(single=0.10, peak=0.11, offpeak=0.09),
        injection=InjectionRates(current=0.05),
    )
    entry = _entry(
        supplier="test",
        contract="test",
        solar_regime="injection",
        meter="bi",
        consumption_kwh="sensor.cons_total",
        day_injection_kwh="sensor.inj_day",
        night_injection_kwh="sensor.inj_night",
    )
    days = [date(2026, 1, day) for day in (1, 2, 3)]

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.inj_day":
            return {day: 6.0 for day in days}
        if entity_id == "sensor.inj_night":
            return {day: 4.0 for day in days}
        # A consumption meter that recorded and did not move: one with no
        # rows at all is silent, and the year would not be billed.
        return {day: 0.0 for day in days}

    with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
        )
    assert cost == pytest.approx(-30 * 0.05, abs=1e-6)


async def test_ytd_spot_injection_credit_reads_each_month_shape_not_todays(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The early return judged the CURRENT card's shape while the loop judges
    each month's own. A month whose archived card replays the spot was then
    credited by neither walk once the newest card printed only an indicative:
    the per-day walk refuses the illustration and this term never looked."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = dt_util.now().date()
    august = InjectionRates(factor=0.94, base=-0.01133, current=0.05, slot_indexed=True)
    september = InjectionRates(factor=None, base=None, current=0.05)

    def _snap_with(inj: InjectionRates) -> Any:
        return _snapshot(
            prosumer=None,
            capacity=None,
            energy=VariableRates(current=0.16),
            injection=inj,
        )

    entry = _entry(solar_regime="injection", injection_kwh="sensor.inj_total")
    aug_h = dt_util.start_of_local_day(datetime(2026, 8, 6)).astimezone(
        UTC
    ) + timedelta(hours=11)
    spots = {aug_h: 0.06}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {aug_h: 2.0} if entity_id == "sensor.inj_total" else {}

    async def _snap_for(month_first: date) -> Any:
        return _snap_with(august if month_first.month == 8 else september)

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        credit = await _ytd_spot_injection_credit(
            hass,
            _snap_with(september),
            entry,
            today,
            spots,
            _snap_for,
            window_start=date(2026, 1, 1),
        )
    assert credit == pytest.approx(2 * (0.94 * 0.06 - 0.01133))

    # Without a resolver the current card is every month's card, and a flat
    # one still credits nothing here: the walk this is added to has it.
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        credit = await _ytd_spot_injection_credit(
            hass,
            _snap_with(september),
            entry,
            today,
            spots,
            None,
            window_start=date(2026, 1, 1),
        )
    assert credit == 0.0


async def test_ytd_spot_injection_credit_asks_the_months_before_the_recorder(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With a resolver the per-month judgement lived in the hour loop only, so
    a card printing an indicative every month (Eneco Fix, EBEM Variabel, every
    SPP-indexed card) paid the recorder's statistics query on every tick for a
    credit that is always zero. The months are asked first, and nothing is
    read when none of them replays the spot."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = dt_util.now().date()
    flat = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(
            current=0.05, factor=0.9, base=-0.01, month_indexed=True
        ),
    )
    entry = _entry(solar_regime="injection", injection_kwh="sensor.inj_total")
    hour = dt_util.start_of_local_day(datetime(2026, 8, 6)).astimezone(UTC) + timedelta(
        hours=11
    )
    reads: list[str] = []
    months: list[date] = []

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        reads.append(entity_id)
        return {hour: 2.0}

    async def _snap_for(month_first: date) -> Any:
        months.append(month_first)
        return flat

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        credit = await _ytd_spot_injection_credit(
            hass,
            flat,
            entry,
            today,
            {hour: 0.06},
            _snap_for,
            window_start=date(2026, 1, 1),
        )
    assert credit == 0.0
    assert reads == []
    assert months == [date(2026, m, 1) for m in range(1, 10)]


async def test_ytd_spot_injection_credit_uses_each_month_own_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A feed-in formula that moved during the year must be replayed at the
    terms each month actually carried.

    This term took today's coefficients and applied them to every hour since
    1 January, while the backfill resolved each month's own archived card, so
    the two disagreed on the same history. A month whose card printed an
    indicative is skipped here instead, because the walk this term is added to
    already credited that month off it."""
    freezer.move_to("2026-05-15 12:00:00+02:00")
    today = dt_util.now().date()
    march = InjectionRates(factor=1.0, base=-0.03, current=None)
    january = InjectionRates(factor=1.0, base=0.02, current=None)
    february = InjectionRates(factor=1.0, base=-0.03, current=0.05)

    def _snap_with(inj: InjectionRates) -> Any:
        return _snapshot(
            prosumer=None,
            capacity=None,
            energy=VariableRates(current=0.16),
            injection=inj,
        )

    entry = _entry(solar_regime="injection", injection_kwh="sensor.inj_total")
    jan_h = dt_util.start_of_local_day(datetime(2026, 1, 6)).astimezone(
        UTC
    ) + timedelta(hours=11)
    feb_h = dt_util.start_of_local_day(datetime(2026, 2, 6)).astimezone(
        UTC
    ) + timedelta(hours=11)
    spots = {jan_h: 0.10, feb_h: 0.10}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj_total":
            return {jan_h: 2.0, feb_h: 2.0}
        return {}

    async def _snap_for(month_first: date) -> Any:
        return _snap_with({1: january, 2: february}.get(month_first.month, march))

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        credit = await _ytd_spot_injection_credit(
            hass,
            _snap_with(march),
            entry,
            today,
            spots,
            _snap_for,
            window_start=date(2026, 1, 1),
        )
    # January at its own base (+0.02), and February skipped: its card printed
    # an indicative, so the walk this is added to already credited it.
    assert credit == pytest.approx(2 * (1.0 * 0.10 + 0.02))

    # Without a resolver every hour keeps taking today's card, which is what
    # the backfill disagreed with.
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        flat = await _ytd_spot_injection_credit(
            hass, _snap_with(march), entry, today, spots, window_start=date(2026, 1, 1)
        )
    assert flat == pytest.approx(4 * (1.0 * 0.10 - 0.03))


async def test_band_ratio_refuses_a_once_a_day_sensor(hass: HomeAssistant) -> None:
    """All of a day's energy in one hour is a reading, not a load profile.

    A totals sensor READ once a day (supplier-portal poller, nightly fetch)
    still gets an hourly row every hour from Home Assistant, so the daily
    total is right while every kWh lands in the hour the reading arrived.
    Splitting on that gives (1, 0) or (0, 1) for that day, every day, all
    year. Measured on a 2415 kWh year against a true off-peak share of 0,457:
    a 04:00 poll billed the distribution leg 31,7% low and a 13:00 poll 26,7%
    high, and the bi-hourly energy rate splits on the same ratio."""
    from custom_components.be_electricity_prices.meter_daily import (
        _recorder_daily_band_ratio,
    )

    day = date(2026, 3, 10)
    midnight = dt_util.start_of_local_day(day).astimezone(UTC)

    async def _one_hour(*_a: object, **_k: object) -> list[tuple[datetime, float]]:
        # 20 kWh, all of it deposited at 04:00 local, which is off-peak.
        return [
            (midnight + timedelta(hours=h), 20.0 if h == 3 else 0.0) for h in range(24)
        ]

    async def _spread(*_a: object, **_k: object) -> list[tuple[datetime, float]]:
        return [(midnight + timedelta(hours=h), 1.0) for h in range(24)]

    with patch.object(energy_meters, "_recorder_deltas", new=_one_hour):
        once = await _recorder_daily_band_ratio(
            hass, "sensor.total", day, day, "wallonia"
        )
    with patch.object(energy_meters, "_recorder_deltas", new=_spread):
        spread = await _recorder_daily_band_ratio(
            hass, "sensor.total", day, day, "wallonia"
        )

    # A real profile is measured and splits somewhere in between.
    assert 0.0 < spread[day][1] < 1.0
    # The once-a-day reading must NOT come back as 100% off-peak.
    assert once[day] != (0.0, 1.0)
    assert once[day] == meter_daily._default_band_ratio_for(day, "wallonia")


async def test_float_noise_does_not_make_a_once_a_day_sensor_move_twice(
    hass: HomeAssistant,
) -> None:
    """A still hour an adjusted sum leaves a float step above zero (issue
    #205) is no second moving hour: the reading is still refused as a
    profile, read off the recorder rows as the band ratio reads them."""
    from custom_components.be_electricity_prices.meter_daily import (
        _recorder_daily_band_ratio,
    )

    day = date(2026, 3, 10)
    midnight = dt_util.start_of_local_day(day).astimezone(UTC)
    total = 5_000.0
    rows = [{"start": (midnight - timedelta(hours=1)).timestamp(), "change": 0.0}]
    for hour in range(24):
        change = 20.0 if hour == 3 else 2.0**-39 if hour == 15 else 0.0
        start = (midnight + timedelta(hours=hour)).timestamp()
        rows.append({"start": start, "change": change})
    for row in rows:
        total += row["change"]
        row["sum"] = total

    async def _rows(*_a: object, **_k: object) -> list[dict[str, float]]:
        return rows

    with patch.object(energy_meters, "_recorder_rows", new=_rows):
        got = await _recorder_daily_band_ratio(
            hass, "sensor.total", day, day, "wallonia"
        )
    assert got[day] == meter_daily._default_band_ratio_for(day, "wallonia")


async def test_ytd_reports_coverage_against_elapsed_not_against_priced(
    hass: HomeAssistant, freezer: Any
) -> None:
    """hours_priced over hours_seen cannot see a missing bucket.

    hours_seen counts only what the recorder returned, so a gap shrinks it and
    hours_priced shrinks with it: the ratio reads a confident 100% while
    hundreds of hours are absent. Only comparing against the hours actually
    elapsed since 1 January makes that visible."""

    freezer.move_to("2026-03-01 12:00:00+01:00")
    snap = replace(_yearly_snapshot(), energy=DynamicRates(factor=1.0, base=0.0))
    # ORES, matching the overlay _yearly_snapshot carries; a DSO the snapshot
    # does not publish makes compute_breakdown raise and the hour is skipped.
    entry = _entry(
        region="wallonia",
        dso="ores",
        solar_regime="none",
        supplier="test",
        contract="test",
        consumption_kwh="sensor.cons",
    )
    # Two hours of data in a window that has run for weeks.
    h = dt_util.start_of_local_day(date(2026, 2, 1)).astimezone(UTC)
    per_hour = {h: 1.0, h + timedelta(hours=1): 1.0}

    async def _fake(_h: object, eid: str, _s: date, _e: date) -> dict[datetime, float]:
        return dict(per_hour) if eid == "sensor.cons" else {}

    diag: dict[str, float] = {}
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake):
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots={h: 0.10, h + timedelta(hours=1): 0.10},
            breakdown=diag,
        )

    # The old pair says everything is fine.
    assert diag["hours_priced"] == diag["hours_seen"] == 2.0
    # The window has actually run for the best part of two months.
    assert diag["hours_elapsed"] > 1400


@pytest.mark.parametrize(
    "when", ["2026-03-01 12:30:00+01:00", "2026-07-15 12:30:00+02:00"]
)
async def test_ytd_hours_elapsed_counts_real_hours_in_summer_time(
    hass: HomeAssistant, freezer: Any, when: str
) -> None:
    """A fully recorded year reads hours_seen == hours_elapsed in any season.

    Subtracting two Brussels datetimes on the wall clock counted the hour the
    spring change skipped, so every summer reading showed a one-hour gap the
    recorder did not have."""
    freezer.move_to(when)
    snap = replace(_yearly_snapshot(), energy=DynamicRates(factor=1.0, base=0.0))
    entry = _entry(
        region="wallonia",
        dso="ores",
        solar_regime="none",
        supplier="test",
        contract="test",
        consumption_kwh="sensor.cons",
    )
    # Every completed hour since 1 January, as the recorder holds them.
    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    per_hour = {
        start + timedelta(hours=i): 1.0
        for i in range(int((now - start).total_seconds() // 3600))
    }

    async def _fake(_h: object, eid: str, _s: date, _e: date) -> dict[datetime, float]:
        return dict(per_hour) if eid == "sensor.cons" else {}

    diag: dict[str, float] = {}
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake):
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=dict.fromkeys(per_hour, 0.10),
            breakdown=diag,
        )

    assert diag["hours_seen"] == float(len(per_hour))
    assert diag["hours_elapsed"] == diag["hours_seen"]


async def test_recorder_deltas_drops_a_first_bucket_that_reaches_back(
    hass: HomeAssistant, caplog: Any
) -> None:
    """The 1 January bucket must not carry last year's energy.

    Home Assistant seeds the first bucket's change from the last statistic
    strictly EARLIER than the window, with no lookback limit. When the run-up
    to the window is missing, that bucket absorbs everything consumed during
    the gap: measured at 536 kWh charged to a day that used 24. It over-bills,
    unlike every misattribution fault it never self-corrects, and hours_seen
    reads full coverage while it happens."""
    from custom_components.be_electricity_prices.energy_meters import (
        _recorder_deltas,
    )

    jan1 = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    contaminated = [
        # No bucket before the window, and a running total far above this
        # bucket's own change: a cumulative figure already existed.
        {"start": jan1.timestamp(), "sum": 50_536.0, "change": 536.0},
        {
            "start": (jan1 + timedelta(days=1)).timestamp(),
            "sum": 50_560.0,
            "change": 24.0,
        },
    ]

    async def _fake(*_a: object, **_k: object) -> list[Any]:
        return contaminated

    with (
        patch.object(energy_meters, "_recorder_rows", new=_fake),
        caplog.at_level("WARNING"),
    ):
        got = await _recorder_deltas(
            hass, "sensor.meter", date(2026, 1, 1), date(2026, 1, 2), "day"
        )
    assert [v for _, v in got] == [24.0]
    assert "accumulated before the window" in caplog.text

    # A sensor whose history BEGINS inside the window is seeded from zero, so
    # its first change is genuinely its own energy and must be kept.
    fresh = [
        {"start": jan1.timestamp(), "sum": 30.0, "change": 30.0},
        {"start": (jan1 + timedelta(days=1)).timestamp(), "sum": 54.0, "change": 24.0},
    ]

    async def _fake_fresh(*_a: object, **_k: object) -> list[Any]:
        return fresh

    with patch.object(energy_meters, "_recorder_rows", new=_fake_fresh):
        got = await _recorder_deltas(
            hass, "sensor.meter", date(2026, 1, 1), date(2026, 1, 2), "day"
        )
    assert [v for _, v in got] == [30.0, 24.0]


async def test_measured_kwh_refuses_a_dead_half_of_a_register_pair(
    hass: HomeAssistant, caplog: Any
) -> None:
    """A wired register that produces nothing is a broken pair, not a zero band.

    Coverage is the union of the pair's days, so the surviving half alone kept
    days_with_data at a full year and a half-total came back labelled
    "measured (365 days)". Every caller believed it: measured at 30 to 37% of
    the real bill. A register can be wired, valid and silent, because
    device_class=energy with no state_class compiles no statistics at all and
    nothing upstream rejects it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
        },
    )
    entry.add_to_hass(hass)
    d0 = date(2026, 1, 1)

    async def _dead_night(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.day":
            return {d0 + timedelta(days=i): 4.0 for i in range(60)}
        return {}

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_dead_night),
        caplog.at_level("WARNING"),
    ):
        got = await meter_daily._measured_kwh(
            hass,
            entry,
            d0,
            d0 + timedelta(days=59),
            warn=True,
        )
    # Refused outright rather than billed at half, and said out loud. The log
    # names the meter by its setting; the Repairs card names the sensor.
    assert got == meter_daily.MeasuredKwh(0.0, 0, pair_fault="sensor.night")
    assert "the night_consumption_kwh meter returned no statistics" in caplog.text
    assert "sensor.night" not in caplog.text


async def test_measured_kwh_falls_back_to_the_overlap_when_a_half_stops(
    hass: HomeAssistant, caplog: Any
) -> None:
    """One register stopping mid-window needs no misconfiguration at all.

    A rename, an integration swap or a meter replacement is enough. Both halves
    still report, so the dead-half check above does not fire, and the union
    would carry the survivor's coverage and present a partial total as a whole
    one. Billing the overlap makes the figure short enough to be labelled
    scaled, which the user is told, rather than silently wrong."""
    entry = SimpleNamespace(
        data={
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
        }
    )
    d0 = date(2026, 1, 1)

    async def _night_stops(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.day":
            return {d0 + timedelta(days=i): 4.0 for i in range(60)}
        return {d0 + timedelta(days=i): 1.0 for i in range(10)}

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_night_stops),
        caplog.at_level("WARNING"),
    ):
        got = await meter_daily._measured_kwh(
            hass,
            entry,  # type: ignore[arg-type]
            d0,
            d0 + timedelta(days=59),
            warn=True,
        )
    # The union would have said 60 days and called a partial total measured.
    assert got.days_with_data == 10
    # And only the overlap's kWh: 60 days of the surviving register over a
    # 10-day count scaled a year up 1,6 to 2,8 times once the overlap reached
    # the 90 days the projection accepts.
    assert got.kwh == pytest.approx(10 * (4.0 + 1.0))
    assert "diverged" in caplog.text


async def test_recorder_deltas_drops_a_negative_change(
    hass: HomeAssistant, caplog: Any
) -> None:
    """A meter cannot run backwards, so a negative bucket is an artefact.

    Home Assistant restarts its cumulative sum chain when the short-term
    anchor is purged, which happens after an outage longer than
    purge_keep_days. The restart lands as one large negative bucket that
    cancels real energy elsewhere in the window: measured on a real chain
    restart, the window billed 57% of what the meter actually moved, with
    nothing anywhere to distinguish it from genuinely low consumption."""
    from custom_components.be_electricity_prices.energy_meters import (
        _recorder_deltas,
    )

    MockConfigEntry(
        domain=DOMAIN, data={"consumption_kwh": "sensor.meter"}
    ).add_to_hass(hass)
    base = datetime(2026, 3, 1, tzinfo=UTC)
    rows = [
        {"start": (base + timedelta(hours=h)).timestamp(), "change": v}
        for h, v in ((0, 4.0), (1, 5.0), (2, -297.5), (3, 6.0))
    ]

    async def _fake_rows(*_a: object, **_k: object) -> list[Any]:
        return rows

    with (
        patch.object(energy_meters, "_recorder_rows", new=_fake_rows),
        caplog.at_level("WARNING"),
    ):
        got = await _recorder_deltas(
            hass, "sensor.meter", date(2026, 3, 1), date(2026, 3, 2), "hour"
        )

    # The three real buckets survive; the impossible one is not billed.
    assert [v for _, v in got] == [4.0, 5.0, 6.0]
    # And it is said out loud rather than rendered as a small bill, naming the
    # meter by its setting: the entity id is the household's own.
    assert "the consumption_kwh meter reported -297.5 kWh" in caplog.text
    assert "sensor.meter" not in caplog.text


async def test_ytd_breakdown_splits_the_capacity_leg_out_of_fees(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The fee lump hid the leg most able to move the bill.

    The Flanders capacity tariff is charged per kW of monthly peak per year,
    52 to 60 EUR/kW across the Fluvius areas, so two entries reading the same
    meter and the same card still differ by hundreds of euro when they resolve
    different peaks. None of that appears on the price graph, which is per kWh,
    so a user comparing two entries had no way to see where the money went."""

    freezer.move_to("2026-08-22 12:00:00+02:00")
    snap = replace(
        _yearly_snapshot(),
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                capacity_eur_per_kw_year=52.37,
            )
        },
    )
    entry = _entry(
        region="flanders",
        dso="fluvius_antwerpen",
        solar_regime="none",
        supplier="test",
        contract="test",
    )

    async def _run(peak: float) -> dict[str, float]:
        diag: dict[str, float] = {}
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            billed_peak_kw=peak,
            breakdown=diag,
        )
        return diag

    floor = await _run(2.5)
    high = await _run(12.0)

    # The capacity leg is reported on its own, and the peak it was billed on
    # alongside it, so the two can be compared without a diagnostics download.
    assert floor["billed_peak_kw"] == 2.5
    assert high["billed_peak_kw"] == 12.0
    assert high["capacity_ytd_eur"] > floor["capacity_ytd_eur"]
    # 9.5 kW at 52.37 EUR/kW/year, prorated over the elapsed year.
    elapsed = (date(2026, 8, 22) - date(2026, 1, 1)).days + 1
    expected = 9.5 * 52.37 * elapsed / 365
    assert high["capacity_ytd_eur"] - floor["capacity_ytd_eur"] == pytest.approx(
        expected, rel=0.02
    )
    # And the legs still add up to the lump they were split out of.
    for diag in (floor, high):
        assert diag["fees_ytd_eur"] == pytest.approx(
            diag["capacity_ytd_eur"]
            + diag["prosumer_ytd_eur"]
            + diag["standing_charges_ytd_eur"]
        )


async def test_ytd_spot_injection_credit_tops_up_today_from_the_meter(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Today's feed-in credit must read the same source today's charge does.

    The consumption leg has read the live meter for today since 0.11.9, and
    the hourly branch tops both of its sides up. This isolated credit stopped
    at compiled statistics, so within one current_year_cost the charge was
    live to the minute while the offsetting credit trailed the last compiled
    hour. That over-states the bill by the uncompiled part of today's
    injection, and does not heal while compilation is stalled, which is the
    failure the live read was added for."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    today = dt_util.now().date()
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=VariableRates(current=0.16),
        injection=InjectionRates(factor=1.0, base=0.0, current=None),
    )
    # Beside a consumption meter compiling the same hours: a feed-in meter
    # alone has nothing to be credited against.
    entry = _entry(
        solar_regime="injection",
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    # Statistics have compiled the first two hours of today; the meter says
    # 4 kWh more has been injected since.
    hour = dt_util.start_of_local_day(today).astimezone(UTC) + timedelta(hours=10)
    spots = {hour + timedelta(hours=h): 0.10 for h in range(4)}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {hour: 4.0, hour + timedelta(hours=1): 4.0} if entity_id else {}

    hass.states.async_set("sensor.inj_total", "112.0", _meter_attrs("kWh"))
    inst = _midnight_instance(
        {"sensor.inj_total": [State("sensor.inj_total", "100.0")]}
    )
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        patch("homeassistant.components.recorder.get_instance", return_value=inst),
    ):
        credit = await _ytd_spot_injection_credit(
            hass, snap, entry, today, spots, window_start=date(2026, 1, 1)
        )
    # The meter reports 12 kWh injected today, statistics carry 8. All 12 are
    # credited at 0.10; stopping at the compiled 8 would credit 0.80.
    assert credit == pytest.approx(1.20)


def test_brussels_sibelga_charges_no_prosumer_or_capacity() -> None:
    # Sibelga has no per-kVA prosumer fee and no per-kW capacity fee.
    # A Brussels prosumer (smart meter on injection regime) must therefore
    # pay nothing on those lines, regardless of inverter capacity or peak.
    sibelga = DsoOverlay(
        distribution_single=0.0996,
        distribution_peak=0.0996,
        distribution_offpeak=0.0753,
        transport=0.0227,
    )
    snap = make_snapshot(
        dsos={"sibelga": sibelga},
        taxes=TaxOverlay(
            federal_excise=0.05, energy_contribution=0.002, brussels_renewables=0.0265
        ),
        injection=InjectionRates(current=0.0476),
    )
    brussels_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "dso": "sibelga",
            "solar_kva": 5.0,
            "solar_regime": "injection",
        },
    )
    assert _compute_prosumer(snap, brussels_entry) == 0.0
    assert _compute_capacity(snap, brussels_entry, 4.0) == 0.0
    # Supplier-side injection tariff applies uniformly across regions.
    assert _compute_injection_price(snap, brussels_entry, {}) == pytest.approx(0.0476)


# ---- _recorder_daily_kwh ------------------------------------------------------


def _stat_row(year: int, month: int, day: int, kwh: float) -> dict[str, float]:
    """Build a fake StatisticsRow whose ``start`` is the UTC equivalent
    of local midnight on the given date -- the way HA's recorder
    actually surfaces daily buckets after timezone conversion. The
    helper reads ``change`` (per-period delta), not ``sum`` (cumulative)."""
    local_start = dt_util.start_of_local_day(datetime(year, month, day))
    return {"start": local_start.astimezone(UTC).timestamp(), "change": kwh}


async def test_recorder_daily_kwh_returns_per_day_sums(
    hass: HomeAssistant,
) -> None:
    """The helper unwraps the recorder's StatisticsRow list into a
    {local_day: kWh} dict the year-cost loop can iterate."""
    fake_stats = {
        "sensor.day_cons": [
            _stat_row(2026, 1, 1, 12.0),
            _stat_row(2026, 1, 2, 11.0),
            _stat_row(2026, 1, 3, 9.5),
        ]
    }
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value=fake_stats)
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        out = await _recorder_daily_kwh(
            hass, "sensor.day_cons", date(2026, 1, 1), date(2026, 1, 3)
        )
    assert out == {
        date(2026, 1, 1): 12.0,
        date(2026, 1, 2): 11.0,
        date(2026, 1, 3): 9.5,
    }


async def test_recorder_requests_change_normalised_to_kwh(
    hass: HomeAssistant,
) -> None:
    """The recorder must be asked for the change in kWh so a Wh / MWh
    meter sensor is normalised by HA's EnergyConverter rather than read
    as raw kWh and bill the user 1000x off."""
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value={})
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        await _recorder_daily_kwh(
            hass, "sensor.day_cons", date(2026, 1, 1), date(2026, 1, 3)
        )
    # statistics_during_period is positional: (..., period, units, types).
    call = instance.async_add_executor_job.call_args
    assert call.args[-2] == {"energy": "kWh"}
    # ``sum`` rides along so the first bucket's provenance can be checked: a
    # change smaller than the running total means a cumulative figure already
    # existed before the window. ``state`` tells a first row that is a
    # register imported as its sum.
    assert call.args[-1] == {"change", "sum", "state"}


async def test_recorder_daily_kwh_uses_change_not_sum(
    hass: HomeAssistant,
) -> None:
    """Regression: ``sum`` is the cumulative running total since the
    recorder started; reading it as a per-day delta multiplies the
    bill by however many years of meter history exist. The helper must
    only read ``change`` (the within-period delta)."""
    fake_stats = {
        "sensor.day_cons": [
            {
                # The day before the window. A meter carrying 50 MWh of history
                # always has one, and without it the first in-window bucket is
                # indistinguishable from one that absorbed a gap.
                "start": dt_util.start_of_local_day(datetime(2025, 12, 31))
                .astimezone(UTC)
                .timestamp(),
                "sum": 49_988.0,
                "change": 9.0,
            },
            {
                "start": dt_util.start_of_local_day(datetime(2026, 1, 1))
                .astimezone(UTC)
                .timestamp(),
                "sum": 50_000.0,
                "change": 12.0,
            },
            {
                "start": dt_util.start_of_local_day(datetime(2026, 1, 2))
                .astimezone(UTC)
                .timestamp(),
                "sum": 50_012.0,
                "change": 11.0,
            },
        ]
    }
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value=fake_stats)
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        out = await _recorder_daily_kwh(
            hass, "sensor.day_cons", date(2026, 1, 1), date(2026, 1, 2)
        )
    assert out == {date(2026, 1, 1): 12.0, date(2026, 1, 2): 11.0}


async def test_recorder_daily_kwh_handles_dst_transitions(
    hass: HomeAssistant,
) -> None:
    """Brussels DST seams: spring forward (2026-03-29: 23-hour local
    day) and fall back (2026-10-25: 25-hour local day) must surface
    as one-row-per-local-day in the recorder helper. _recorder_rows
    walks +1 calendar day off start_of_local_day; the local-day
    binning at line 1348 (datetime.fromtimestamp(ts, UTC).as_local())
    is what guarantees the bucket lands on the right date even
    when UTC and local diverge by 1 hour mid-day."""
    spring_row = _stat_row(2026, 3, 29, 18.0)
    fall_row = _stat_row(2026, 10, 25, 22.0)
    fake_stats = {"sensor.day_cons": [spring_row, fall_row]}
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value=fake_stats)
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        out = await _recorder_daily_kwh(
            hass, "sensor.day_cons", date(2026, 3, 29), date(2026, 10, 25)
        )
    # Each day of the DST transition still maps to its own local date
    # in the output dict; the 23-hour and 25-hour anomalies don't
    # collapse two days onto one or split one day across two.
    assert out == {date(2026, 3, 29): 18.0, date(2026, 10, 25): 22.0}


async def test_recorder_daily_kwh_unknown_entity_returns_empty(
    hass: HomeAssistant,
) -> None:
    """An entity that the recorder doesn't track surfaces as an empty
    dict; the caller falls back to a fees-only floor instead of
    raising."""
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value={})
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        out = await _recorder_daily_kwh(
            hass, "sensor.does_not_exist", date(2026, 1, 1), date(2026, 5, 1)
        )
    assert out == {}


async def test_recorder_daily_kwh_swallows_recorder_errors(
    hass: HomeAssistant,
) -> None:
    """If the recorder isn't ready or the DB query raises, the helper
    returns an empty dict rather than propagating the exception. The
    coordinator's update can still complete from cached snapshots."""
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(side_effect=RuntimeError("db down"))
    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=instance,
    ):
        out = await _recorder_daily_kwh(
            hass, "sensor.day_cons", date(2026, 1, 1), date(2026, 5, 1)
        )
    assert out == {}


# ---- _measured_kwh (metered total plus how much of the window it covers) -----


async def test_measured_kwh_names_a_register_that_stopped_or_never_recorded(
    hass: HomeAssistant,
) -> None:
    """The Repairs card names the sensor to look at: one that records nothing,
    or stopped while its twin carries on. A register that only STARTED late
    reports to date, which is where a fixed rename leaves the pair, but the
    pair still bills only since then, so it is named while that is clearly
    less of the window than its twin covers; the card is read over the window
    the bill reads, so it does not outlive the year."""
    entry = SimpleNamespace(
        data={
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
        }
    )
    d0 = date(2026, 1, 1)
    end = d0 + timedelta(days=59)
    spans: dict[str, range] = {}

    async def _rows(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {d0 + timedelta(days=i): 1.0 for i in spans[entity_id]}

    async def _fault(day: range, night: range) -> str:
        spans.update({"sensor.day": day, "sensor.night": night})
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_rows):
            got = await meter_daily._measured_kwh(hass, entry, d0, end)  # type: ignore[arg-type]
        return got.pair_fault

    assert await _fault(range(60), range(60)) == ""
    assert await _fault(range(60), range(0)) == "sensor.night"
    assert await _fault(range(60), range(10)) == "sensor.night"
    assert await _fault(range(60), range(30, 60)) == "sensor.night"
    assert await _fault(range(60), range(4, 60)) == ""
    # A day behind is statistics catching up, not a stopped register.
    assert await _fault(range(60), range(59)) == ""


def _pair_through_the_recorder(
    stats: Mapping[str, list[date] | dict[date, float]], live: dict[str, float]
) -> Any:
    """Patch the two readers under _recorder_daily_kwh rather than the helper
    itself: daily statistics rows per register, and today's live reading.
    A register's rows change by 1 kWh a day, or by what its dict says.

    A register with no state_class compiles no statistics but still has a
    state history, and the live reading comes off that history, so the real
    reader returns a live value for it (checked against a real recorder
    database). Patching _recorder_daily_kwh to return {} for such a register
    is what hid the defect from every earlier test.
    """

    async def _rows(
        _hass: object,
        entity_id: str,
        _start: date,
        _end: date,
        _period: str,
        _fields: object = None,
    ) -> list[dict[str, float]]:
        readings = stats[entity_id]
        values = (
            readings if isinstance(readings, dict) else dict.fromkeys(readings, 1.0)
        )
        return [_stat_row(d.year, d.month, d.day, kwh) for d, kwh in values.items()]

    async def _live(_hass: object, entity_id: str, _today: date) -> float | None:
        return live.get(entity_id)

    return (
        patch.object(energy_meters, "_recorder_rows", new=_rows),
        patch.object(energy_meters, "_live_today_kwh", new=_live),
    )


_PAIR_ENTRY = SimpleNamespace(
    data={
        "day_consumption_kwh": "sensor.day",
        "night_consumption_kwh": "sensor.night",
    }
)


async def test_a_register_with_only_a_live_reading_is_a_dead_half(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A night register with no statistics reads live for today, and paired
    with today in it looked alive: the year to date was billed on today alone
    (7 kWh for the whole year here) and no register was named, so the Repairs
    card that exists for this wiring never appeared."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    rows, live = _pair_through_the_recorder(
        {"sensor.day": year, "sensor.night": []},
        {"sensor.day": 5.0, "sensor.night": 2.0},
    )
    with rows, live:
        daily = await meter_daily._resolve_daily_kwh(
            hass,
            _PAIR_ENTRY,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        measured = await meter_daily._measured_kwh(
            hass,
            _PAIR_ENTRY,  # type: ignore[arg-type]
            today - timedelta(days=364),
            today,
        )
    assert daily is None
    assert measured == meter_daily.MeasuredKwh(0.0, 0, pair_fault="sensor.night")


@pytest.mark.parametrize(
    ("data", "named"),
    [
        pytest.param(
            {"consumption_kwh": "sensor.total"}, "sensor.total", id="lone-total"
        ),
        pytest.param(
            {
                "day_consumption_kwh": "sensor.day",
                "night_consumption_kwh": "sensor.night",
            },
            "sensor.day, sensor.night",
            id="both-halves",
        ),
    ],
)
async def test_a_meter_with_only_a_live_reading_is_named(
    hass: HomeAssistant, freezer: Any, data: dict[str, str], named: str
) -> None:
    """A consumption meter compiling no statistics still reads live, so the
    year to date was billed on today alone, and with no solar regime nothing
    named it. It is named for the Repairs card now, and not on a window that
    opens today, where no meter has a day before it."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    entry = SimpleNamespace(data=data)
    rows, live = _pair_through_the_recorder(
        {"sensor.total": [], "sensor.day": [], "sensor.night": []},
        {"sensor.total": 7.0, "sensor.day": 5.0, "sensor.night": 2.0},
    )
    with rows, live:
        year = await meter_daily._measured_kwh(
            hass,
            entry,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
        opening = await meter_daily._measured_kwh(
            hass,
            entry,  # type: ignore[arg-type]
            today,
            today,
        )
    assert year == meter_daily.MeasuredKwh(7.0, 1, pair_fault=named)
    assert opening == meter_daily.MeasuredKwh(7.0, 1)


async def test_a_register_that_stopped_is_named_though_it_reads_live_today(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Statistics stop while the entity lives on after a unit change or a
    removed state_class. Its live reading for today kept it from being named
    as stopped."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    rows, live = _pair_through_the_recorder(
        {"sensor.day": year, "sensor.night": year[:250]},
        {"sensor.day": 5.0, "sensor.night": 2.0},
    )
    with rows, live:
        measured = await meter_daily._measured_kwh(
            hass,
            _PAIR_ENTRY,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    assert measured.pair_fault == "sensor.night"


@pytest.mark.parametrize(
    ("first", "named"),
    [
        pytest.param(258, "sensor.night", id="rewired-last-week"),
        pytest.param(2, "", id="a-day-or-two-late"),
        pytest.param(20, "", id="most-of-the-window"),
    ],
)
async def test_a_register_rewired_late_stays_named(
    hass: HomeAssistant, freezer: Any, first: int, named: str
) -> None:
    """The user rewires a replaced night register, as the Repairs card
    advises. The pair then bills only the days both report, 7 of 269 on the
    audit's harness, and the card cleared because a register that started
    late was never named. It stays named until the pair covers most of the
    window; one that started a day or two after its twin is not."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    rows, live = _pair_through_the_recorder(
        {"sensor.day": year, "sensor.night": year[first:]},
        {"sensor.day": 5.0, "sensor.night": 2.0},
    )
    with rows, live:
        measured = await meter_daily._measured_kwh(
            hass,
            _PAIR_ENTRY,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    assert measured.days_with_data == 265 - first + 1
    assert measured.pair_fault == named


async def test_a_healthy_pair_still_bills_today_off_the_live_meter(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The control: with both registers recording, today joins the billed
    days on the live readings, as the running year cost always did."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    rows, live = _pair_through_the_recorder(
        {"sensor.day": year, "sensor.night": year},
        {"sensor.day": 5.0, "sensor.night": 2.0},
    )
    with rows, live:
        daily = await meter_daily._resolve_daily_kwh(
            hass,
            _PAIR_ENTRY,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        measured = await meter_daily._measured_kwh(
            hass,
            _PAIR_ENTRY,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    assert daily is not None
    assert len(daily) == 266
    assert daily[today] == (5.0, 2.0, 0.0, 0.0)
    assert measured == meter_daily.MeasuredKwh(265 * 2.0 + 7.0, 266)


_PAIR_AND_TOTAL = SimpleNamespace(
    data={
        "day_consumption_kwh": "sensor.day",
        "night_consumption_kwh": "sensor.night",
        "consumption_kwh": "sensor.total",
    }
)


@pytest.mark.parametrize(
    ("night", "fault"),
    [
        pytest.param(0, "sensor.night", id="dead-half"),
        pytest.param(250, "sensor.night", id="stopped-half"),
    ],
)
async def test_a_wired_total_stands_in_for_a_pair_that_cannot_be_billed(
    hass: HomeAssistant, freezer: Any, night: int, fault: str
) -> None:
    """The meters form takes a pair and a total side by side (P1 dongles
    expose tariff 1, tariff 2 and the total), and the pair wins. When one
    half went silent the round refused the whole side, so the year to date
    fell to the fees while the total held every kWh. The total now bills the
    side, and the pair is still named so the register gets fixed."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    rows, live = _pair_through_the_recorder(
        {
            "sensor.day": year,
            "sensor.night": year[:night],
            "sensor.total": dict.fromkeys(year, 2.0),
        },
        {"sensor.day": 5.0, "sensor.night": 2.0, "sensor.total": 7.0},
    )
    with rows, live:
        daily = await meter_daily._resolve_daily_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        hourly = await meter_hourly._metered_hourly_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            "consumption",
            date(2026, 1, 1),
            today,
        )
        measured = await meter_daily._measured_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    assert daily is not None
    assert len(daily) == 266
    assert sum(r[0] + r[1] for r in daily.values()) == pytest.approx(530.0 + 7.0)
    assert hourly is not None
    assert hourly.sensors == ("sensor.total",)
    assert len(hourly.kwh) == 265
    assert measured == meter_daily.MeasuredKwh(
        530.0 + 7.0, 266, pair_fault=fault, covered=True
    )


@pytest.mark.parametrize("recorded", [0, 100], ids=["no-statistics", "late-start"])
async def test_a_total_recording_less_than_the_pair_does_not_stand_in(
    hass: HomeAssistant, freezer: Any, recorded: int
) -> None:
    """Discussion #66: the registers disagreed on one day, a negative bucket
    skipped on one half, and the wired total was a "current year" sensor with
    no statistics. Switching to it billed the year at nothing and left the
    fees. A total counting fewer days than the pair can bill keeps the pair."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    rows, live = _pair_through_the_recorder(
        {
            "sensor.day": year[:100] + year[101:],
            "sensor.night": year,
            "sensor.total": dict.fromkeys(year[len(year) - recorded :], 2.0),
        },
        {"sensor.day": 5.0, "sensor.night": 2.0},
    )
    with rows, live:
        daily = await meter_daily._resolve_daily_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        hourly = await meter_hourly._metered_hourly_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            "consumption",
            date(2026, 1, 1),
            today,
        )
        measured = await meter_daily._measured_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    assert daily is not None
    assert len(daily) == 265
    assert sum(r[0] + r[1] for r in daily.values()) == pytest.approx(264 * 2.0 + 7.0)
    assert hourly is not None
    assert hourly.sensors == ("sensor.day", "sensor.night")
    assert len(hourly.kwh) == 264
    assert measured == meter_daily.MeasuredKwh(264 * 2.0 + 7.0, 265)


async def _pair_and_total(
    hass: HomeAssistant, stats: Mapping[str, dict[date, float]], today: date
) -> tuple[Any, Any, Any]:
    """The per-day walk, the hourly walk and the yearly volume of the pair and
    total in ``stats``, with the live readings of a healthy meter today."""
    rows, live = _pair_through_the_recorder(
        stats, {"sensor.day": 5.0, "sensor.night": 2.0, "sensor.total": 7.0}
    )
    with rows, live:
        daily = await meter_daily._resolve_daily_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        hourly = await meter_hourly._metered_hourly_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            "consumption",
            date(2026, 1, 1),
            today,
        )
        measured = await meter_daily._measured_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    return daily, hourly, measured


async def test_a_frozen_total_does_not_stand_in(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A totals sensor frozen at its last reading writes a row of zero every
    day, so it counted as many days as the pair and billed a pair that
    disagreed on one day at nothing. One stuck since June billed half the
    year. The energy over the days the pair bills decides now."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    for frozen_from in (0, 181):
        daily, hourly, measured = await _pair_and_total(
            hass,
            {
                "sensor.day": dict.fromkeys(year[:100] + year[101:], 1.2),
                "sensor.night": dict.fromkeys(year, 0.8),
                "sensor.total": {
                    d: 2.0 if i < frozen_from else 0.0 for i, d in enumerate(year)
                },
            },
            today,
        )
        assert daily is not None
        assert sum(r[0] + r[1] for r in daily.values()) == pytest.approx(
            264 * 2.0 + 7.0
        )
        assert hourly is not None
        assert hourly.sensors == ("sensor.day", "sensor.night")
        assert measured.kwh == pytest.approx(264 * 2.0 + 7.0)


@pytest.mark.parametrize(
    ("day", "night", "fault"),
    [
        pytest.param(
            {"to": 265, "kwh": 1.2},
            {"to": 150, "kwh": 0.8, "then": 0.0},
            "sensor.day, sensor.night",
            id="frozen-half",
        ),
        pytest.param(
            {"to": 0, "kwh": 1.2},
            {"to": 0, "kwh": 0.8},
            "sensor.day, sensor.night",
            id="both-empty",
        ),
        pytest.param(
            {"to": 150, "kwh": 1.2},
            {"to": 150, "kwh": 0.8},
            "sensor.day, sensor.night",
            id="both-stopped",
        ),
    ],
)
async def test_a_total_stands_in_for_a_pair_short_of_it(
    hass: HomeAssistant,
    freezer: Any,
    day: dict[str, float],
    night: dict[str, float],
    fault: str,
) -> None:
    """The total was asked only when the halves disagreed. A night register
    frozen at its last reading keeps writing rows of zero, so the pair looked
    whole and billed the rest of the year without its night band; two halves
    that both recorded nothing, or both stopped, agree with each other too.
    Each time the total held every kWh. It bills the side now, and the
    registers are named."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]

    def _half(spec: dict[str, float]) -> dict[date, float]:
        cut = int(spec["to"])
        if "then" in spec:
            return {
                d: spec["kwh"] if i < cut else spec["then"] for i, d in enumerate(year)
            }
        return dict.fromkeys(year[:cut], spec["kwh"])

    daily, hourly, measured = await _pair_and_total(
        hass,
        {
            "sensor.day": _half(day),
            "sensor.night": _half(night),
            "sensor.total": dict.fromkeys(year, 2.0),
        },
        today,
    )
    assert daily is not None
    assert sum(r[0] + r[1] for r in daily.values()) == pytest.approx(530.0 + 7.0)
    assert hourly is not None
    assert hourly.sensors == ("sensor.total",)
    assert measured == meter_daily.MeasuredKwh(
        530.0 + 7.0, 266, pair_fault=fault, covered=True
    )


async def test_a_late_total_stands_in_for_a_pair_that_stopped_earlier(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A totals sensor that started in February against a night register that
    stopped in July: it covers more of the window than the pair can bill, and
    over the days both report it records as much, so it bills the side."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    daily, hourly, measured = await _pair_and_total(
        hass,
        {
            "sensor.day": dict.fromkeys(year, 1.2),
            "sensor.night": dict.fromkeys(year[:181], 0.8),
            "sensor.total": dict.fromkeys(year[31:], 2.0),
        },
        today,
    )
    assert daily is not None
    assert sum(r[0] + r[1] for r in daily.values()) == pytest.approx(468.0 + 7.0)
    assert hourly is not None
    assert hourly.sensors == ("sensor.total",)
    assert measured == meter_daily.MeasuredKwh(
        468.0 + 7.0, 235, pair_fault="sensor.night", covered=True
    )


async def test_a_healthy_pair_keeps_billing_beside_a_healthy_total(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The control: a pair and a total that agree within the margin keep the
    pair, so a user with both wired is not moved to the total."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    daily, hourly, measured = await _pair_and_total(
        hass,
        {
            "sensor.day": dict.fromkeys(year, 1.2),
            "sensor.night": dict.fromkeys(year, 0.8),
            "sensor.total": dict.fromkeys(year, 2.1),
        },
        today,
    )
    assert daily is not None
    assert sum(r[0] + r[1] for r in daily.values()) == pytest.approx(530.0 + 7.0)
    assert hourly is not None
    assert hourly.sensors == ("sensor.day", "sensor.night")
    assert measured == meter_daily.MeasuredKwh(530.0 + 7.0, 266)


def _away(days: list[date], gone: range, kwh: float) -> dict[date, float]:
    """A meter of ``kwh`` a day with no rows on the days in ``gone``, whose
    energy Home Assistant books on the first day back."""
    out = dict.fromkeys(days, kwh)
    for n in gone:
        del out[days[n]]
    out[days[gone.stop]] = kwh * (len(gone) + 1)
    return out


@pytest.mark.parametrize(
    "gone",
    [range(4, 9), range(9, 11), range(0, 3)],
    ids=["five-days", "back-yesterday", "from-1-january"],
)
async def test_a_total_that_was_away_does_not_displace_a_healthy_pair(
    hass: HomeAssistant, freezer: Any, gone: range
) -> None:
    """The totals sensor of another device was away while the pair carried on.
    Its first day back holds the days it missed, so over the days both report
    the pair fell under 90% of it and was taken for frozen: the outage's
    energy was billed on the one day the total came back."""
    freezer.move_to("2026-01-13 15:00:00+01:00")
    today = date(2026, 1, 13)
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(12)]
    daily, hourly, measured = await _pair_and_total(
        hass,
        {
            "sensor.day": dict.fromkeys(days, 1.2),
            "sensor.night": dict.fromkeys(days, 0.8),
            "sensor.total": _away(days, gone, 2.0),
        },
        today,
    )
    assert daily == {
        **dict.fromkeys(days, (1.2, 0.8, 0.0, 0.0)),
        today: (5.0, 2.0, 0.0, 0.0),
    }
    assert hourly is not None
    assert hourly.sensors == ("sensor.day", "sensor.night")
    assert measured.kwh == pytest.approx(24.0 + 7.0)
    assert measured.days_with_data == 13
    assert not measured.covered


@pytest.mark.parametrize("weekly", [False, True], ids=["away", "read-weekly"])
async def test_a_total_that_was_away_still_stands_in_for_a_frozen_half(
    hass: HomeAssistant, freezer: Any, weekly: bool
) -> None:
    """The control: the night register is frozen, and the total holds its
    energy, on the first day back where it was away and on one day a week
    where that is all it reports."""
    freezer.move_to("2026-01-13 15:00:00+01:00")
    today = date(2026, 1, 13)
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(12)]
    daily, hourly, measured = await _pair_and_total(
        hass,
        {
            "sensor.day": dict.fromkeys(days, 1.2),
            "sensor.night": dict.fromkeys(days, 0.0),
            "sensor.total": {days[0]: 2.0, days[7]: 14.0, days[11]: 8.0}
            if weekly
            else _away(days, range(4, 9), 2.0),
        },
        today,
    )
    assert daily is not None
    assert sum(r[0] + r[1] for r in daily.values()) == pytest.approx(24.0 + 7.0)
    assert hourly is not None
    assert hourly.sensors == ("sensor.total",)
    assert measured.pair_fault == "sensor.day, sensor.night"
    assert measured.covered


def _polled_once_a_day(days: list[date], kwh: float) -> dict[datetime, float]:
    """A totals sensor a portal poller updates at local 07:00: a row every
    hour, and the whole day's kWh in one of them."""
    out: dict[datetime, float] = {}
    for day in days:
        first = dt_util.start_of_local_day(day).astimezone(UTC)
        last = dt_util.start_of_local_day(day + timedelta(days=1)).astimezone(UTC)
        hour = first
        while hour < last:
            out[hour] = kwh if dt_util.as_local(hour).hour == 7 else 0.0
            hour += timedelta(hours=1)
    return out


async def test_a_meter_read_once_a_day_is_spread_over_its_hours(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A meter polled once a day writes 23 rows of zero and one holding the
    day, so every walk priced by the hour billed the day at the poll hour.
    The days are spread evenly over their hours now, 23 on the spring DST
    day, today is left alone, and the side says it was read once a day."""
    freezer.move_to("2026-03-31 12:00:00+02:00")
    days = [date(2026, 3, 21) + timedelta(days=i) for i in range(11)]
    per_hour = _polled_once_a_day(days, 12.0)
    entry = _entry(consumption_kwh="sensor.cons", meter="mono")

    async def _fake_hourly(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return dict(per_hour)

    meter_hourly._READ_DAILY_LOGGED.clear()
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        metered = await meter_hourly._metered_hourly_kwh(
            hass, entry, "consumption", days[0], days[-1]
        )
    assert metered is not None
    assert metered.read_daily
    by_day: dict[date, list[float]] = {}
    for hour, kwh in metered.kwh.items():
        by_day.setdefault(dt_util.as_local(hour).date(), []).append(kwh)
    assert by_day[date(2026, 3, 28)] == [0.5] * 24
    assert by_day[date(2026, 3, 29)] == pytest.approx([12.0 / 23] * 23)
    assert sorted(by_day[date(2026, 3, 31)]) == [0.0] * 23 + [12.0]


async def test_a_dynamic_contract_bills_a_daily_poll_at_the_day_average(
    hass: HomeAssistant, freezer: Any
) -> None:
    """End to end: the same ten days of 10 kWh, metered evenly or polled once
    a day at 07:00, cost the same on a dynamic contract. The poll billed every
    day at its 07:00 price."""
    freezer.move_to("2026-06-11 12:00:00+02:00")
    days = [date(2026, 6, 1) + timedelta(days=i) for i in range(10)]
    hours = list(_polled_once_a_day(days, 0.0))
    spots = {h: 0.30 if dt_util.as_local(h).hour == 7 else 0.08 for h in hours}
    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.01),
        dsos={"ores": DsoOverlay(distribution_single=0.10, transport=0.0145)},
    )
    entry = _entry(
        supplier="test",
        contract="test",
        consumption_kwh="sensor.cons",
        meter="mono",
        solar_regime="none",
    )

    async def _cost(per_hour: dict[datetime, float]) -> float:
        async def _fake_hourly(
            _hass: object, _entity_id: str, _start: date, _end: date
        ) -> dict[datetime, float]:
            return dict(per_hour)

        with (
            patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
            patch.object(
                energy_meters, "_live_today_kwh", AsyncMock(return_value=None)
            ),
        ):
            cost = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                historical_spots=spots,
            )
        assert cost is not None
        return cost

    even = await _cost(dict.fromkeys(hours, 10.0 / 24))
    polled = await _cost(_polled_once_a_day(days, 10.0))
    assert polled == pytest.approx(even)


async def test_a_meter_that_moved_in_one_hour_on_a_dull_day_is_left_alone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The control: a real feed-in meter moves in many hours a day, and one
    dull day in which it moved in a single hour is not a daily poll."""
    freezer.move_to("2026-03-31 12:00:00+02:00")
    days = [date(2026, 3, 1) + timedelta(days=i) for i in range(20)]
    per_hour = {
        hour: (0.5 if 10 <= dt_util.as_local(hour).hour <= 15 else 0.0)
        for hour in _polled_once_a_day(days, 0.0)
    }
    dull = dt_util.start_of_local_day(days[4]).astimezone(UTC) + timedelta(hours=11)
    for hour in list(per_hour):
        if dt_util.as_local(hour).date() == days[4]:
            per_hour[hour] = 0.2 if hour == dull else 0.0
    entry = _entry(consumption_kwh="sensor.cons", meter="mono")

    async def _fake_hourly(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return dict(per_hour)

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        metered = await meter_hourly._metered_hourly_kwh(
            hass, entry, "consumption", days[0], days[-1]
        )
    assert metered is not None
    assert not metered.read_daily
    assert metered.kwh == per_hour


async def test_a_meter_read_once_a_day_is_judged_on_the_days_before_the_window(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Judged on the window alone, a meter read once a day was priced at its
    reading hour for the first six days of every year, and of every contract
    after a switch, then spread on the seventh, which moved a cost already
    shown, and a closed contract shorter than a week was never spread. The
    days before the window say what it is from the first day, read once."""
    freezer.move_to("2026-01-02 15:30:00+01:00")
    days = [date(2025, 11, 1) + timedelta(days=i) for i in range(63)]
    per_hour = _polled_once_a_day(days, 12.0)
    entry = _entry(consumption_kwh="sensor.cons", meter="mono")
    reads: list[date] = []

    async def _fake_hourly(
        _hass: object, _entity_id: str, start: date, end: date
    ) -> dict[datetime, float]:
        reads.append(start)
        return {
            hour: kwh
            for hour, kwh in per_hour.items()
            if start <= dt_util.as_local(hour).date() <= end
        }

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        for start, end in (
            (date(2026, 1, 1), date(2026, 1, 2)),
            (date(2026, 1, 1), date(2026, 1, 2)),
            (date(2025, 12, 1), date(2025, 12, 5)),
        ):
            metered = await meter_hourly._metered_hourly_kwh(
                hass, entry, "consumption", start, end
            )
            assert metered is not None
            assert metered.read_daily
            spread = [
                kwh
                for hour, kwh in metered.kwh.items()
                if dt_util.as_local(hour).date() == start
            ]
            assert spread == [0.5] * 24
    # The window twice, and the days before each window once.
    assert sorted(reads) == [
        date(2025, 11, 3),
        date(2025, 12, 1),
        date(2025, 12, 4),
        date(2026, 1, 1),
        date(2026, 1, 1),
    ]


async def test_a_meter_turned_poller_before_the_window_is_judged_on_the_window(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A meter read hour by hour until 31 December and once a day from
    1 January. Its hourly weeks before the window counted beside the window's
    own days, and outvoted a whole month of polled ones, so January was
    priced at the reading hour. Once the window has a week of its own days,
    they decide."""
    freezer.move_to("2026-01-31 15:30:00+01:00")
    hourly_days = [date(2025, 12, 4) + timedelta(days=i) for i in range(28)]
    polled_days = [date(2026, 1, 1) + timedelta(days=i) for i in range(30)]
    per_hour = _polled_once_a_day(polled_days, 12.0)
    for day in hourly_days:
        hour = dt_util.start_of_local_day(day).astimezone(UTC)
        last = dt_util.start_of_local_day(day + timedelta(days=1)).astimezone(UTC)
        while hour < last:
            per_hour[hour] = 0.5
            hour += timedelta(hours=1)
    entry = _entry(consumption_kwh="sensor.cons", meter="mono")

    async def _fake_hourly(
        _hass: object, _entity_id: str, start: date, end: date
    ) -> dict[datetime, float]:
        return {
            hour: kwh
            for hour, kwh in per_hour.items()
            if start <= dt_util.as_local(hour).date() <= end
        }

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        metered = await meter_hourly._metered_hourly_kwh(
            hass, entry, "consumption", date(2026, 1, 1), date(2026, 1, 31)
        )
    assert metered is not None
    assert metered.read_daily
    spread = [
        kwh
        for hour, kwh in metered.kwh.items()
        if dt_util.as_local(hour).date() == date(2026, 1, 15)
    ]
    assert spread == [0.5] * 24


async def test_a_poller_turned_hourly_is_not_spread_on_its_old_shape(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Read once a day through December and hour by hour from 1 January, with
    one dull 2 January that exported in a single hour. The polled weeks
    before the window called that day a poll and spread it over the night;
    the window's own days now have to look polled first."""
    freezer.move_to("2026-01-03 15:30:00+01:00")
    per_hour = _polled_once_a_day(
        [date(2025, 12, 4) + timedelta(days=i) for i in range(28)], 12.0
    )
    for day, moving in ((date(2026, 1, 1), range(9, 17)), (date(2026, 1, 2), (12,))):
        hour = dt_util.start_of_local_day(day).astimezone(UTC)
        last = dt_util.start_of_local_day(day + timedelta(days=1)).astimezone(UTC)
        while hour < last:
            per_hour[hour] = 0.3 if dt_util.as_local(hour).hour in moving else 0.0
            hour += timedelta(hours=1)
    entry = _entry(consumption_kwh="sensor.cons", meter="mono")

    async def _fake_hourly(
        _hass: object, _entity_id: str, start: date, end: date
    ) -> dict[datetime, float]:
        return {
            hour: kwh
            for hour, kwh in per_hour.items()
            if start <= dt_util.as_local(hour).date() <= end
        }

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        metered = await meter_hourly._metered_hourly_kwh(
            hass, entry, "consumption", date(2026, 1, 1), date(2026, 1, 3)
        )
    assert metered is not None
    assert not metered.read_daily
    noon = dt_util.start_of_local_day(date(2026, 1, 2)) + timedelta(hours=12)
    assert metered.kwh[noon.astimezone(UTC)] == pytest.approx(0.3)


async def test_an_hourly_pair_missing_rows_keeps_billing_over_a_late_total(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The day register misses its 09:00 to 14:00 rows for twelve days while
    the night register reports every hour, and the totals sensor started on
    3 January. Counted on the hours both registers report, the total had
    more of them and billed the side, losing two days the pair bills in full.
    Judged on local days, as the per-day walk judges it, the pair keeps it."""
    freezer.move_to("2026-02-01 12:00:00+01:00")
    first = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    hours = [first + timedelta(hours=i) for i in range(31 * 24)]

    def _gap(hour: datetime) -> bool:
        local = dt_util.as_local(hour)
        return local.day >= 20 and 9 <= local.hour < 15

    series = {
        "sensor.day": {h: 0.4 for h in hours if not _gap(h)},
        "sensor.night": dict.fromkeys(hours, 0.3),
        "sensor.total": {
            h: 0.7 for h in hours if dt_util.as_local(h).date() >= date(2026, 1, 3)
        },
    }

    async def _fake_hourly(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[datetime, float]:
        return {
            h: kwh
            for h, kwh in series[entity_id].items()
            if start <= dt_util.as_local(h).date() <= end
        }

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        metered = await meter_hourly._metered_hourly_kwh(
            hass,
            _PAIR_AND_TOTAL,  # type: ignore[arg-type]
            "consumption",
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
    assert metered is not None
    assert metered.sensors == ("sensor.day", "sensor.night")


async def test_a_day_or_two_of_single_hour_feed_in_is_not_a_daily_poll(
    hass: HomeAssistant, freezer: Any, caplog: Any
) -> None:
    """On 2 January the window holds one past day, and a real hourly feed-in
    meter that exported in a single hour on it was called read once a day:
    its export was spread over the night and the warning logged. It takes a
    week of such days now."""
    freezer.move_to("2026-01-02 15:30:00+01:00")
    days = [date(2026, 1, 1), date(2026, 1, 2)]
    per_hour = _polled_once_a_day(days, 0.0)
    noon = dt_util.start_of_local_day(days[0]).astimezone(UTC) + timedelta(hours=12)
    per_hour[noon] = 1.0
    entry = _entry(injection_kwh="sensor.inj", meter="mono")

    async def _fake_hourly(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return dict(per_hour)

    meter_hourly._READ_DAILY_LOGGED.clear()
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        metered = await meter_hourly._metered_hourly_kwh(
            hass, entry, "injection", days[0], days[-1]
        )
    assert metered is not None
    assert not metered.read_daily
    assert metered.kwh == per_hour
    assert "once a day" not in caplog.text


_TOTALS_BOTH_SIDES = SimpleNamespace(
    data={
        "consumption_kwh": "sensor.cons",
        "injection_kwh": "sensor.inj",
        "solar_regime": "injection",
    }
)


async def _both_sides(
    cons: list[date] | dict[date, float],
    inj: list[date],
    live: dict[str, float],
    today: date,
    hass: HomeAssistant | None = None,
) -> tuple[Any, Any]:
    """``hass`` only where a reading makes the walk log a warning, which
    names the meter by its setting."""
    rows, live_patch = _pair_through_the_recorder(
        {"sensor.cons": cons, "sensor.inj": inj}, live
    )
    with rows, live_patch:
        daily = await meter_daily._resolve_daily_kwh(
            hass,  # type: ignore[arg-type]
            _TOTALS_BOTH_SIDES,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        sides = await meter_hourly._metered_sides(
            hass,  # type: ignore[arg-type]
            _TOTALS_BOTH_SIDES,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    return daily, sides


async def test_a_consumption_meter_that_stopped_leaves_both_sides(
    freezer: Any,
) -> None:
    """Nothing compared consumption with injection, so a consumption meter
    renamed away in June billed every later day at zero consumption against
    the full feed-in credit, with every day counted as seen. The days after
    it stopped now leave both sides, today included, and the sensor is named."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    daily, sides = await _both_sides(year[:150], year, {"sensor.inj": 3.0}, today)
    assert daily is not None
    assert sorted(daily) == year[:150]
    assert sum(r[2] + r[3] for r in daily.values()) == pytest.approx(150.0)
    assert sides is not None
    assert sides.silent == ("sensor.cons",)
    assert len(sides.consumption.kwh) == len(sides.injection.kwh) == 150
    assert not sides.injection.today_ok


async def test_a_consumption_meter_that_never_recorded_bills_nothing(
    freezer: Any,
) -> None:
    """A wired consumption sensor with no statistics read as a household that
    used nothing all year while its feed-in was credited. A live meter writes
    a row every hour, so no rows at all is missing data. Its live reading of
    today does not make it look alive."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    daily, sides = await _both_sides(
        [], year, {"sensor.cons": 5.0, "sensor.inj": 3.0}, today
    )
    assert daily is None
    assert sides is not None
    assert sides.silent == ("sensor.cons",)
    assert not sides.consumption.kwh
    assert not sides.injection.kwh


def _no_solar(**extra: str) -> SimpleNamespace:
    return SimpleNamespace(
        data={
            "consumption_kwh": "sensor.cons",
            "day_injection_kwh": "sensor.inj_day",
            "night_injection_kwh": "sensor.inj_night",
            "solar_regime": "none",
            **extra,
        }
    )


async def _read(entry: SimpleNamespace, today: date) -> tuple[Any, Any]:
    daily = await meter_daily._resolve_daily_kwh(
        None,  # type: ignore[arg-type]
        entry,  # type: ignore[arg-type]
        today,
        date(2026, 1, 1),
    )
    sides = await meter_hourly._metered_sides(
        None,  # type: ignore[arg-type]
        entry,  # type: ignore[arg-type]
        date(2026, 1, 1),
        today,
    )
    return daily, sides


async def test_without_a_solar_regime_the_injection_meters_are_not_read(
    freezer: Any,
) -> None:
    """Discussion #66: a household with no panels had its P1 injection pair
    wired, one register of it compiling no statistics. A pair with a silent
    half refuses its side, and that refused the whole year, so the bill fell
    to the fees though injection is never billed without a regime. A stopped
    injection meter must not cut consumption days either. With a regime the
    pair is still refused, as it was."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    for inj_day in (year, year[:100]):
        rows, live = _pair_through_the_recorder(
            {"sensor.cons": year, "sensor.inj_day": inj_day, "sensor.inj_night": []},
            {"sensor.cons": 5.0},
        )
        with rows, live:
            daily, sides = await _read(_no_solar(), today)
            billed = await _read(_no_solar(solar_regime="injection"), today)
        assert daily is not None
        assert len(daily) == 266
        assert sum(r[2] + r[3] for r in daily.values()) == 0.0
        assert sides is not None
        assert sides.injection.sensors == ()
        assert sides.silent == ()
        assert len(sides.consumption.kwh) == 265
        assert billed == (None, None)


async def test_the_daily_memo_keeps_the_regimes_apart(freezer: Any) -> None:
    """A compare what-if quoting a regime shares the household's meter keys,
    so a memo keyed on them alone served the household's refusal to the
    what-if row, or the other way round."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    rows, live = _pair_through_the_recorder(
        {"sensor.cons": year, "sensor.inj_day": year, "sensor.inj_night": []},
        {"sensor.cons": 5.0},
    )
    with rows, live, energy_meters.memoise_meter_reads({}):
        own = await meter_daily._resolve_daily_kwh(
            None,  # type: ignore[arg-type]
            _no_solar(),  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        what_if = await meter_daily._resolve_daily_kwh(
            None,  # type: ignore[arg-type]
            _no_solar(solar_regime="injection"),  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
    assert own is not None
    assert what_if is None


async def test_feed_in_that_starts_late_cuts_nothing(freezer: Any) -> None:
    """Panels installed in June: consumption before them is real and billed,
    and a feed-in meter that has not recorded yet is not a silent one."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    daily, sides = await _both_sides(
        year, year[150:], {"sensor.cons": 5.0, "sensor.inj": 3.0}, today
    )
    assert daily is not None
    assert len(daily) == 266
    assert sides is not None
    assert sides.silent == ()
    assert len(sides.consumption.kwh) == 265


@pytest.mark.parametrize("recorded", [150, 0], ids=["stopped", "nothing"])
async def test_a_silent_feed_in_bills_the_consumption_without_it(
    freezer: Any, recorded: int
) -> None:
    """A feed-in meter that stopped in June took every later day out of both
    sides, so a dead injection meter threw away the rest of the year's
    consumption (870 kWh on the audit's harness). Those days are billed on
    their consumption now, with the feed-in left out, today's live feed-in
    included, and the injection meter is named, since the bill reads high.
    One that recorded nothing in the window is named the same way."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    daily, sides = await _both_sides(
        year, year[:recorded], {"sensor.cons": 5.0, "sensor.inj": 3.0}, today
    )
    assert daily is not None
    assert len(daily) == 266
    assert sum(r[0] + r[1] for r in daily.values()) == pytest.approx(265.0 + 5.0)
    assert sum(r[2] + r[3] for r in daily.values()) == pytest.approx(recorded)
    assert sides is not None
    assert sides.silent == ("sensor.inj",)
    assert len(sides.consumption.kwh) == 265
    assert len(sides.injection.kwh) == recorded
    assert not sides.injection.today_ok


async def test_the_first_day_of_the_window_is_billed_on_its_live_reading(
    freezer: Any,
) -> None:
    """On 1 January neither meter has a day before today, and the rule that
    leaves out what consumption did not report cut today too: a solar entry
    billed its fees alone all day. Nothing is compared until one side has."""
    freezer.move_to("2026-01-01 18:00:00+01:00")
    daily, _sides = await _both_sides(
        [], [], {"sensor.cons": 5.0, "sensor.inj": 3.0}, date(2026, 1, 1)
    )
    assert daily == {date(2026, 1, 1): (5.0, 0.0, 3.0, 0.0)}


async def test_the_first_day_reads_the_silent_side_off_todays_hours(
    freezer: Any,
) -> None:
    """On the first day of the window a meter compiling no statistics still
    reads live, so with no day before today to compare the per-day walk
    credited a dead feed-in meter all day, or billed a dead consumption
    meter, while the hourly walks already knew from today's compiled hours,
    and midnight took it back. Both walks now read the same hours."""
    freezer.move_to("2026-01-01 18:00:00+01:00")
    today = date(2026, 1, 1)
    live = {"sensor.cons": 5.0, "sensor.inj": 3.0}
    daily, sides = await _both_sides([today], [], live, today)
    assert daily == {today: (5.0, 0.0, 0.0, 0.0)}
    assert sides is not None
    assert sides.silent == ("sensor.inj",)
    daily, sides = await _both_sides([], [today], live, today)
    assert daily is None
    assert sides is not None
    assert sides.silent == ("sensor.cons",)
    # A register pair one half of which compiles no statistics is refused
    # from the first day, as it is on every later one.
    rows, live_patch = _pair_through_the_recorder(
        {"sensor.day": [today], "sensor.night": []},
        {"sensor.day": 5.0, "sensor.night": 2.0},
    )
    with rows, live_patch:
        daily = await meter_daily._resolve_daily_kwh(
            None,  # type: ignore[arg-type]
            _PAIR_ENTRY,  # type: ignore[arg-type]
            today,
            today,
        )
    assert daily is None


async def test_a_meter_whose_statistics_start_today_is_read_off_todays_hours(
    freezer: Any,
) -> None:
    """Today's compiled hours were read only when neither side had a day
    before today. A feed-in meter whose statistics start today beside a
    consumption meter with a past was called silent by the per-day walk,
    and a consumption meter starting today took the day to the fees floor,
    while the hourly walks billed both."""
    freezer.move_to("2026-09-16 15:30:00+02:00")
    today = date(2026, 9, 16)
    past = [date(2026, 9, 1) + timedelta(days=i) for i in range(15)]
    live = {"sensor.cons": 5.0, "sensor.inj": 3.0}
    daily, sides = await _both_sides([*past, today], [today], live, today)
    assert daily is not None
    assert daily[today] == (5.0, 0.0, 3.0, 0.0)
    assert sides is not None
    assert sides.silent == ()
    daily, sides = await _both_sides([today], [*past, today], live, today)
    assert daily == {today: (5.0, 0.0, 3.0, 0.0)}
    assert sides is not None
    assert sides.silent == ()


async def test_feed_in_before_the_consumption_meter_started_is_left_out(
    freezer: Any,
) -> None:
    """A consumption meter renamed in April: the feed-in of January to March
    was credited against no consumption at all. Those days leave both sides,
    and a meter that merely started late is not named."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    daily, sides = await _both_sides(
        year[90:], year, {"sensor.cons": 5.0, "sensor.inj": 3.0}, today
    )
    assert daily is not None
    assert min(daily) == year[90]
    assert len(daily) == 176
    assert sum(r[2] + r[3] for r in daily.values()) == pytest.approx(175.0 + 3.0)
    assert sides is not None
    assert sides.silent == ()
    assert min(sides.injection.kwh) == min(sides.consumption.kwh)
    assert len(sides.injection.kwh) == 175


async def test_a_dropped_consumption_bucket_leaves_the_feed_in_too(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A sum chain restart lands as a negative bucket, which is dropped. On a
    register pair that day already left both sides; on a consumption totals
    sensor its feed-in was still credited against no consumption."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    cons = {d: -50.0 if i == 100 else 1.0 for i, d in enumerate(year)}
    daily, sides = await _both_sides(
        cons, year, {"sensor.cons": 5.0, "sensor.inj": 3.0}, today, hass
    )
    assert daily is not None
    assert year[100] not in daily
    assert len(daily) == 265
    assert sides is not None
    assert sides.silent == ()
    assert len(sides.consumption.kwh) == len(sides.injection.kwh) == 264


async def test_an_injection_register_gap_keeps_the_consumption(
    freezer: Any,
) -> None:
    """A day one half of the INJECTION pair did not report is billed on its
    consumption with the feed-in left out, where it used to leave both
    sides."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    entry = SimpleNamespace(
        data={
            "consumption_kwh": "sensor.cons",
            "day_injection_kwh": "sensor.inj_day",
            "night_injection_kwh": "sensor.inj_night",
            "solar_regime": "injection",
        }
    )
    rows, live_patch = _pair_through_the_recorder(
        {
            "sensor.cons": year,
            "sensor.inj_day": year,
            "sensor.inj_night": year[:100] + year[101:],
        },
        {"sensor.cons": 5.0},
    )
    with rows, live_patch:
        daily = await meter_daily._resolve_daily_kwh(
            None,  # type: ignore[arg-type]
            entry,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
        )
        sides = await meter_hourly._metered_sides(
            None,  # type: ignore[arg-type]
            entry,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    assert daily is not None
    assert len(daily) == 266
    assert daily[year[100]] == (1.0, 0.0, 0.0, 0.0)
    assert sides is not None
    assert len(sides.consumption.kwh) == 265
    assert len(sides.injection.kwh) == 264


@pytest.mark.parametrize(
    ("stats", "named"),
    [
        pytest.param(
            {"sensor.cons": 265, "sensor.inj_day": 150, "sensor.inj_night": 265},
            ("sensor.inj_day",),
            id="injection-half",
        ),
        pytest.param(
            {"sensor.day": 150, "sensor.night": 265, "sensor.inj": 265},
            ("sensor.day",),
            id="consumption-half",
        ),
        pytest.param(
            {"sensor.day": 150, "sensor.night": 150, "sensor.inj": 265},
            ("sensor.day", "sensor.night"),
            id="both-halves",
        ),
    ],
)
async def test_a_silent_side_names_only_the_register_that_stopped(
    freezer: Any, stats: dict[str, int], named: tuple[str, ...]
) -> None:
    """One register of a pair stopped in June while its twin and the other
    side carried on. The side went silent under the other, and the Repairs
    card named both registers, the healthy one too. It now names the one that
    stopped, as the pair check does, and both when both did."""
    freezer.move_to("2026-09-23 15:00:00+02:00")
    today = date(2026, 9, 23)
    year = [date(2026, 1, 1) + timedelta(days=i) for i in range(265)]
    wired = {
        "sensor.cons": "consumption_kwh",
        "sensor.day": "day_consumption_kwh",
        "sensor.night": "night_consumption_kwh",
        "sensor.inj": "injection_kwh",
        "sensor.inj_day": "day_injection_kwh",
        "sensor.inj_night": "night_injection_kwh",
    }
    entry = SimpleNamespace(
        data={
            "solar_regime": "injection",
            **{wired[sensor]: sensor for sensor in stats},
        }
    )
    rows, live_patch = _pair_through_the_recorder(
        {sensor: year[:days] for sensor, days in stats.items()}, {}
    )
    billed: dict[str, tuple[str, ...]] = {}
    with rows, live_patch:
        await meter_daily._resolve_daily_kwh(
            None,  # type: ignore[arg-type]
            entry,  # type: ignore[arg-type]
            today,
            date(2026, 1, 1),
            billed=billed,
        )
        sides = await meter_hourly._metered_sides(
            None,  # type: ignore[arg-type]
            entry,  # type: ignore[arg-type]
            date(2026, 1, 1),
            today,
        )
    assert billed["silent"] == named
    assert sides is not None
    assert sides.silent == named


async def test_measured_kwh_counts_days_across_a_register_pair(
    hass: HomeAssistant,
) -> None:
    """A day/night pair contributes a day when BOTH bands report it.

    The pair is two independent recorder series. Counting them separately and
    adding would double-count a day both bands cover. A day only one band saw
    is not a covered day either: a live register writes a row for every day,
    moved or not, so the other band's energy for that day is missing rather
    than zero, and counting the day billed that band at nothing."""
    from types import SimpleNamespace

    entry = SimpleNamespace(
        data={
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
        }
    )
    d0 = date(2026, 1, 1)

    async def _fake(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.day":
            return {d0: 4.0, d0 + timedelta(days=1): 4.0}
        # Overlaps the first day, adds a third.
        return {d0: 1.0, d0 + timedelta(days=2): 1.0}

    with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake):
        got = await meter_daily._measured_kwh(hass, entry, d0, d0 + timedelta(days=2))  # type: ignore[arg-type]
    assert got.kwh == pytest.approx(5.0)
    assert got.days_with_data == 1


async def test_measured_kwh_counts_days_for_a_totals_sensor(
    hass: HomeAssistant,
) -> None:
    """The single cumulative wiring reports its own bucket count."""
    from types import SimpleNamespace

    entry = SimpleNamespace(data={"consumption_kwh": "sensor.total"})
    d0 = date(2026, 1, 1)

    async def _fake(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {d0 + timedelta(days=i): 2.0 for i in range(5)}

    with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake):
        got = await meter_daily._measured_kwh(hass, entry, d0, d0 + timedelta(days=4))  # type: ignore[arg-type]
    assert got.kwh == pytest.approx(10.0)
    assert got.days_with_data == 5


async def test_measured_kwh_refuses_a_half_wired_register_pair(
    hass: HomeAssistant,
) -> None:
    """One half of a pair with no totals sensor reads nothing.

    Billing the wired band alone silently drops the other band's kWh. The old
    reader landed on the same answer by falling off the end of its if-chain;
    going through _partial_register_pair makes the refusal deliberate and keeps
    it aligned with the daily and hourly paths."""
    from types import SimpleNamespace

    entry = SimpleNamespace(data={"day_consumption_kwh": "sensor.day"})
    d0 = date(2026, 1, 1)

    async def _fake(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {d0: 99.0}

    with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake):
        got = await meter_daily._measured_kwh(hass, entry, d0, d0)  # type: ignore[arg-type]
    assert got.kwh == 0.0
    assert got.days_with_data == 0


async def test_measured_kwh_separates_no_wiring_from_a_zero_reading(
    hass: HomeAssistant,
) -> None:
    """Zero kWh and no meter both sum to 0,0, and callers must tell them apart.

    A net-metered consumption register whose window nets to zero is a real
    reading; an entry with nothing wired is not. The day count is the only
    thing that separates them."""
    from types import SimpleNamespace

    d0 = date(2026, 1, 1)

    async def _zeros(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {d0 + timedelta(days=i): 0.0 for i in range(3)}

    wired_entry = SimpleNamespace(data={"consumption_kwh": "sensor.total"})
    bare_entry = SimpleNamespace(data={})
    with patch.object(energy_meters, "_recorder_daily_kwh", new=_zeros):
        wired = await meter_daily._measured_kwh(hass, wired_entry, d0, d0)  # type: ignore[arg-type]
        bare = await meter_daily._measured_kwh(hass, bare_entry, d0, d0)  # type: ignore[arg-type]
    assert wired.kwh == 0.0 and wired.days_with_data == 3
    assert bare.kwh == 0.0 and bare.days_with_data == 0


# ---- _live_today_kwh (running-day read straight off the meter) ---------------


def _midnight_instance(history: dict[str, list[State]]) -> MagicMock:
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value=history)
    return instance


def _meter_attrs(unit: str) -> dict[str, str]:
    return {
        "unit_of_measurement": unit,
        "device_class": "energy",
        "state_class": "total_increasing",
    }


async def test_live_today_kwh_returns_state_delta(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Today's kWh is the live cumulative reading minus the reading at
    local midnight."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set("sensor.meter", "150.0", _meter_attrs("kWh"))
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "100.0")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh == 50.0


async def test_live_today_kwh_converts_wh_to_kwh(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A Wh meter is normalised to kWh, not read 1000x too high."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set("sensor.meter", "150000.0", _meter_attrs("Wh"))
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "100000.0")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh == 50.0


async def test_live_today_kwh_handles_meter_reset(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A total_increasing meter that reset since midnight bills everything
    it has counted since the reset, not a negative delta."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set("sensor.meter", "5.0", _meter_attrs("kWh"))
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "100.0")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh == 5.0


async def test_live_today_kwh_a_small_dip_is_not_a_reset(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A total_increasing meter that dips a little below its midnight reading
    has not reset, and today reads the dip as zero.

    Home Assistant itself only calls a fall a reset below 0.9 x the previous
    reading (sensor/recorder.py reset_detected) and logs a smaller one as a
    dip. Reading every fall as a reset billed a 0,01 kWh dip of a 12345,60
    register as 12345,59 kWh for the day."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set("sensor.meter", "12345.59", _meter_attrs("kWh"))
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "12345.60")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh == 0.0


async def test_live_today_kwh_a_falling_total_meter_reads_zero(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A ``total`` register that falls is not a counter reset, and today reads
    it as zero, the answer the past days get.

    The picker accepts any device_class=energy sensor, so a utility_meter with
    net_consumption or a bidirectional register can be wired. Reading its
    decrease as a reset billed the meter's whole lifetime total as one day's
    consumption: a 12350 kWh register that exported 4.5 kWh reported
    12345.6 kWh, roughly 4300 EUR onto current_year_cost. Billing it signed
    disagreed with the statistics, which drop a negative change, so the day
    moved at midnight (tests/recorder/test_net_meter.py)."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set(
        "sensor.meter",
        "12345.6",
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total",
        },
    )
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "12350.1")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh == 0.0


async def test_live_today_kwh_reset_substitution_needs_total_increasing(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A meter that publishes no state class reads a fall as zero too: the
    reset reading is only safe for the one class that cannot decrease."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set(
        "sensor.meter",
        "5.0",
        {"unit_of_measurement": "kWh", "device_class": "energy"},
    )
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "100.0")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh == 0.0


async def test_live_today_kwh_honours_a_cycle_reset_on_a_total_meter(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A utility_meter with net_consumption reports state_class TOTAL (HA
    returns one class or the other on exactly that option) and still cycles.

    On the rollover day its state at midnight is the whole previous cycle, so
    a plain delta returns minus that cycle as today's kWh. The published
    last_reset is what says a new cycle started, and it is the signal that
    survives both classes."""
    freezer.move_to("2026-08-01 10:00:00+02:00")
    hass.states.async_set(
        "sensor.meter",
        "4.2",
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total",
            "last_reset": "2026-08-01T00:00:00+02:00",
        },
    )
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "312.4")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 8, 1))
    assert kwh == pytest.approx(4.2)


async def test_live_today_kwh_a_cycle_that_restarted_negative_reads_zero(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A net_consumption utility_meter that reset today and has exported more
    than it drew since reads below zero. The reset branch took that reading as
    today's kWh, signed, which the statistics drop at midnight like any other
    negative change: today reads zero, as it does for any other fall."""
    freezer.move_to("2026-08-01 14:00:00+02:00")
    hass.states.async_set(
        "sensor.meter",
        "-2.5",
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total",
            "last_reset": "2026-08-01T00:00:00+02:00",
        },
    )
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "312.4")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 8, 1))
    assert kwh == 0.0


async def test_live_today_kwh_ignores_a_stale_last_reset(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A last_reset from a previous cycle must not turn an ordinary net
    export into the whole meter reading."""
    freezer.move_to("2026-08-16 14:00:00+02:00")
    hass.states.async_set(
        "sensor.meter",
        "12345.6",
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total",
            "last_reset": "2026-08-01T00:00:00+02:00",
        },
    )
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "12350.1")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 8, 16))
    assert kwh == 0.0


def _cycle_attrs(last_reset: str) -> dict[str, str]:
    return {
        "unit_of_measurement": "kWh",
        "device_class": "energy",
        "state_class": "total",
        "last_reset": last_reset,
    }


async def test_live_today_kwh_counts_a_daily_cycle_past_yesterdays_total(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A daily utility_meter resets a moment after midnight, so the reading
    in force at midnight is yesterday's closing total. Once today's count
    passes it, current minus that reading lost yesterday's whole total; the
    statistics count the new cycle from zero, and so does today."""
    freezer.move_to("2026-08-16 20:00:00+02:00")
    today = "2026-08-16T00:00:00.200000+02:00"
    hass.states.async_set("sensor.meter", "11.0", _cycle_attrs(today))
    history = {
        "sensor.meter": [
            State("sensor.meter", "10.0", _cycle_attrs("2026-08-15T00:00:00+02:00")),
            State("sensor.meter", "0.0", _cycle_attrs(today)),
            State("sensor.meter", "5.0", _cycle_attrs(today)),
        ]
    }
    inst = _midnight_instance(history)
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 8, 16))
    assert kwh == pytest.approx(11.0)
    # The rows' attributes are what tell the cycles apart, so they are read.
    read = inst.async_add_executor_job.await_args.args[0]
    assert read.keywords["no_attributes"] is False
    assert read.keywords["minimal_response"] is False


async def test_live_today_kwh_sums_the_cycles_of_an_hourly_meter(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A meter cycling every hour reads every cycle completed today, not the
    running one alone."""
    freezer.move_to("2026-08-16 02:30:00+02:00")
    hours = [f"2026-08-16T0{h}:00:00+02:00" for h in range(3)]
    hass.states.async_set("sensor.meter", "0.2", _cycle_attrs(hours[2]))
    history = {
        "sensor.meter": [
            State("sensor.meter", "0.4", _cycle_attrs("2026-08-15T23:00:00+02:00")),
            State("sensor.meter", "0.0", _cycle_attrs(hours[0])),
            State("sensor.meter", "0.3", _cycle_attrs(hours[0])),
            State("sensor.meter", "0.5", _cycle_attrs(hours[0])),
            State("sensor.meter", "0.1", _cycle_attrs(hours[1])),
            State("sensor.meter", "0.6", _cycle_attrs(hours[1])),
            State("sensor.meter", "0.0", _cycle_attrs(hours[2])),
        ]
    }
    inst = _midnight_instance(history)
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 8, 16))
    # 0.5 + 0.6 + 0.2: what each cycle counted from zero.
    assert kwh == pytest.approx(1.3)


@pytest.mark.parametrize(
    ("midnight", "between", "now", "kwh"),
    [
        # Today's states in the unit each was written in.
        (("100000", "Wh"), ("102000", "Wh"), ("105.0", "kWh"), 5.0),
        # A state in no energy unit is skipped, as the statistics skip it.
        (("100.0", "kWh"), ("4", "m³"), ("105.0", "kWh"), 5.0),
        # The two ends have to be energy: the day's statistic stands.
        (("4", "m³"), ("102.0", "kWh"), ("105.0", "kWh"), None),
        (("100.0", "kWh"), ("102.0", "kWh"), ("4", "m³"), None),
    ],
)
async def test_live_today_kwh_reads_each_state_in_its_own_unit(
    hass: HomeAssistant,
    freezer: Any,
    midnight: tuple[str, str],
    between: tuple[str, str],
    now: tuple[str, str],
    kwh: float | None,
) -> None:
    """The unit of a sensor can be changed in its settings, or by its
    integration, in the middle of a day."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set("sensor.meter", now[0], _meter_attrs(now[1]))
    history = [
        State("sensor.meter", value, _meter_attrs(unit))
        for value, unit in (midnight, between)
    ]
    inst = _midnight_instance({"sensor.meter": history})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        got = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert got == (None if kwh is None else pytest.approx(kwh))
    # The rows' attributes are what name the unit, so they are read.
    read = inst.async_add_executor_job.await_args.args[0]
    assert read.keywords["no_attributes"] is False


async def test_top_up_today_hourly_adds_the_uncompiled_remainder(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The hourly branch reads compiled statistics only, so every
    hourly-billed contract stepped once an hour at best and froze when
    compilation stalled. Top today up from the live meter, attributing the
    shortfall to the current hour, where the missing energy actually was."""
    from custom_components.be_electricity_prices.meter_hourly import (
        _top_up_today_hourly,
    )

    freezer.move_to("2026-07-16 14:30:00+02:00")
    hass.states.async_set(
        "sensor.meter",
        "160.0",
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
        },
    )
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "100.0")]})
    midnight = datetime(2026, 7, 15, 22, 0, tzinfo=UTC)  # 2026-07-16 local
    per_hour = {
        datetime(2026, 7, 14, 10, tzinfo=UTC): 5.0,  # yesterday, untouched
        midnight: 40.0,  # today, already compiled
    }
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        await _top_up_today_hourly(hass, ["sensor.meter"], per_hour, date(2026, 7, 16))
    # live today = 160 - 100 = 60; statistics carry 40; the missing 20 lands
    # on the current hour.
    current = datetime(2026, 7, 16, 12, tzinfo=UTC)
    assert per_hour[current] == pytest.approx(20.0)
    assert per_hour[midnight] == pytest.approx(40.0)
    assert per_hour[datetime(2026, 7, 14, 10, tzinfo=UTC)] == pytest.approx(5.0)


async def test_top_up_today_hourly_leaves_caught_up_statistics_alone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When statistics already carry today's whole total there is nothing to
    add, and a meter that ran backwards must not invent a negative hour."""
    from custom_components.be_electricity_prices.meter_hourly import (
        _top_up_today_hourly,
    )

    freezer.move_to("2026-07-16 14:30:00+02:00")
    hass.states.async_set(
        "sensor.meter",
        "150.0",
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
        },
    )
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "100.0")]})
    midnight = datetime(2026, 7, 15, 22, 0, tzinfo=UTC)
    per_hour = {midnight: 50.0}
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        await _top_up_today_hourly(hass, ["sensor.meter"], per_hour, date(2026, 7, 16))
    assert per_hour == {midnight: pytest.approx(50.0)}


async def test_top_up_today_hourly_without_a_live_reading_is_a_no_op(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An unavailable meter leaves the statistics figure standing, exactly as
    the per-day path degrades."""
    from custom_components.be_electricity_prices.meter_hourly import (
        _top_up_today_hourly,
    )

    freezer.move_to("2026-07-16 14:30:00+02:00")
    hass.states.async_set("sensor.meter", "unavailable", _meter_attrs("kWh"))
    midnight = datetime(2026, 7, 15, 22, 0, tzinfo=UTC)
    per_hour = {midnight: 12.0}
    await _top_up_today_hourly(hass, ["sensor.meter"], per_hour, date(2026, 7, 16))
    assert per_hour == {midnight: pytest.approx(12.0)}


@pytest.mark.parametrize("feed_in", [True, False], ids=["recording", "silent"])
async def test_hourly_walk_tops_consumption_up_past_a_silent_feed_in(
    freezer: Any, feed_in: bool
) -> None:
    """The hourly walk topped today up only when both sides could bill it,
    so a feed-in meter compiling no statistics froze the consumption it no
    longer takes out of the bill whenever compilation stalled. Consumption
    is topped up on its own now, and the silent feed-in still is not."""
    freezer.move_to("2026-09-26 15:30:00+02:00")
    today = date(2026, 9, 26)
    stall = datetime(2026, 9, 26, 6, 0, tzinfo=UTC)
    hours = [
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
        + timedelta(hours=h)
        for h in range(24 * 268)
    ]

    async def _hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj" and not feed_in:
            return {}
        return {h: 0.5 for h in hours if h < stall}

    class _Stop(Exception):
        pass

    def _stop(*_a: object, **_k: object) -> Any:
        raise _Stop

    top_up = AsyncMock()
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        patch.object(ytd_energy, "_top_up_today_hourly", new=top_up),
        patch.object(ytd_energy, "_month_snapshot_cache", new=_stop),
        pytest.raises(_Stop),
    ):
        await ytd_energy._ytd_hourly_energy(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            _TOTALS_BOTH_SIDES,  # type: ignore[arg-type]
            today,
            window_start=date(2026, 1, 1),
            contract="c",
        )
    topped = [call.args[1] for call in top_up.await_args_list]
    assert topped == (
        [("sensor.cons",), ("sensor.inj",)] if feed_in else [("sensor.cons",)]
    )


async def test_live_today_kwh_none_when_unavailable(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An unavailable meter yields None so the caller keeps the statistic."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set("sensor.meter", "unavailable", _meter_attrs("kWh"))
    kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh is None


async def test_live_today_kwh_none_on_unconvertible_unit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An unknown unit falls back (None) rather than risk a wrong figure."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set("sensor.meter", "150.0", _meter_attrs("widgets"))
    inst = _midnight_instance({"sensor.meter": [State("sensor.meter", "100.0")]})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh is None


async def test_live_today_kwh_none_without_midnight_reading(
    hass: HomeAssistant, freezer: Any
) -> None:
    """No recorded reading at midnight yet -> None (fall back)."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    hass.states.async_set("sensor.meter", "150.0", _meter_attrs("kWh"))
    inst = _midnight_instance({})
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        kwh = await _live_today_kwh(hass, "sensor.meter", date(2026, 7, 16))
    assert kwh is None


async def test_recorder_daily_kwh_overrides_today_with_live(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Today is billed from the live meter delta, not the (lagging) daily
    statistic, so the running cost tracks today's usage in real time."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    today = date(2026, 7, 16)
    stats = {"sensor.meter": [_stat_row(2026, 7, 15, 8.0), _stat_row(2026, 7, 16, 2.0)]}
    hass.states.async_set("sensor.meter", "150.0", _meter_attrs("kWh"))
    inst = MagicMock()
    inst.async_add_executor_job = AsyncMock(
        side_effect=[stats, {"sensor.meter": [State("sensor.meter", "100.0")]}]
    )
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        out = await _recorder_daily_kwh(hass, "sensor.meter", date(2026, 1, 1), today)
    assert out[date(2026, 7, 15)] == 8.0  # settled past day from the statistic
    assert out[today] == 50.0  # today from the live 150 - 100 delta, not 2.0


async def test_recorder_daily_kwh_keeps_statistic_when_live_none(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When the live read is unavailable, today falls back to the daily
    statistic rather than dropping to zero."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    today = date(2026, 7, 16)
    stats = {"sensor.meter": [_stat_row(2026, 7, 16, 2.0)]}
    hass.states.async_set("sensor.meter", "unavailable", _meter_attrs("kWh"))
    inst = MagicMock()
    inst.async_add_executor_job = AsyncMock(return_value=stats)
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        out = await _recorder_daily_kwh(hass, "sensor.meter", date(2026, 1, 1), today)
    assert out[today] == 2.0


async def test_recorder_daily_kwh_no_live_override_for_past_end(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A window that doesn't end today never reads the live meter (the
    compare / diagnostics callers pass historical ranges)."""
    freezer.move_to("2026-07-16 10:00:00+02:00")
    stats = {"sensor.meter": [_stat_row(2026, 5, 1, 3.0)]}
    hass.states.async_set("sensor.meter", "150.0", _meter_attrs("kWh"))
    inst = MagicMock()
    inst.async_add_executor_job = AsyncMock(return_value=stats)
    with patch("homeassistant.components.recorder.get_instance", return_value=inst):
        out = await _recorder_daily_kwh(
            hass, "sensor.meter", date(2026, 1, 1), date(2026, 5, 1)
        )
    assert out == {date(2026, 5, 1): 3.0}
    assert inst.async_add_executor_job.call_count == 1  # no second (history) call


# ---- _snapshot_for_month -----------------------------------------------------


def _archive_snapshot(label: str) -> SupplierSnapshot:
    return make_snapshot(
        energy=FixedRates(single=0.20),
        source_url=f"test://{label}",
        publication_label=label,
    )


def _archive_row(snapshot: SupplierSnapshot | None) -> ArchivedCard | None:
    """What the archive reader hands back: the row, which carries the card's
    snapshot and whether that month had to be read off the card's pixels."""
    return (
        None if snapshot is None else ArchivedCard(snapshot=snapshot, read_by_ocr=False)
    )


@pytest.mark.parametrize(
    ("mark", "expected"),
    [
        # The mark sits on the SOURCE that names the document, because that is
        # what it describes. A row reading two documents says which was which:
        # 137 of the archive's rows read two, and marking the row instead made
        # a readable card look unreadable for as long as it was read beside one.
        ({"_sources": [{"pdf": "a", "ocr": "1"}]}, True),
        ({"_sources": [{"pdf": "a"}]}, False),
        ({"_sources": [{"pdf": "a"}, {"pdf": "b", "ocr": "1"}]}, True),
        ({"_sources": [{"pdf": "a"}, {"pdf": "b"}]}, False),
        ({"_sources": []}, False),
        ({}, False),
        # The row-level copy the archive used to carry is not read any more,
        # and never reached a single installation: it was never once written.
        ({"_ocr": True, "_sources": [{"pdf": "a"}]}, False),
        # Junk where the sources should be must not raise.
        ({"_sources": "not a list"}, False),
        ({"_sources": ["not a dict"]}, False),
    ],
)
async def test_an_archive_row_says_whether_its_card_was_read_by_ocr(
    mark: dict[str, object], expected: bool
) -> None:
    """The archive walk marks the document a row read off its pixels. Reading
    that back is all an installation does about OCR: the decoding happened in
    CI, this is JSON."""
    row = _snapshot_to_dict(_archive_snapshot("2026-09"), dt_util.utcnow())
    row.update(mark)

    async def _body(*_args: object, **_kw: object) -> str:
        return json.dumps(row)

    with patch.object(snapshot_months, "fetch_text", _body):
        card = await _archived_card_from_github(
            MagicMock(), "ecofix", "ecofix_flexy", "flanders", date(2026, 9, 1)
        )
    assert card is not None
    assert card.read_by_ocr is expected
    assert card.snapshot.publication_label == "2026-09"


async def test_an_archive_row_from_an_older_parser_is_not_kept() -> None:
    """The card archive re-parses its rows on the first daily run after a
    parser change, and until then serves each row as the old parser read it.
    Read at the degraded floor that is still the best card for a past month,
    but it was cached as settled and persisted under the RUNNING schema, so
    an entry that upgraded before the archive's run kept the misread for good:
    a January 2026 OCTA+ Dynamic cohort billed on the AMR clause's formulas,
    about 157 EUR a year too favourable, until the next schema bump. A row
    older than the running schema is billed, re-asked, and never stored as
    settled."""
    from custom_components.be_electricity_prices.snapshot_codec import (
        _SNAPSHOT_SCHEMA_VERSION,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _month_row_is_provisional,
    )

    snap = _archive_snapshot("2026-01")
    for schema, kept in (
        (_SNAPSHOT_SCHEMA_VERSION - 1, False),
        (_SNAPSHOT_SCHEMA_VERSION, True),
    ):
        row = _snapshot_to_dict(snap, dt_util.utcnow(), schema_version=schema)

        async def _body(*_args: object, _row: object = row, **_kw: object) -> str:
            return json.dumps(_row)

        with patch.object(snapshot_months, "fetch_text", _body):
            card = await _archived_card_from_github(
                MagicMock(),
                "octaplus",
                "octaplus_dynamic",
                "flanders",
                date(2026, 1, 1),
            )
        assert card is not None
        assert card.snapshot.provisional is not kept
        # Provisional is what keeps it from being settled and re-asks it daily.
        assert (
            _month_row_is_provisional(card.snapshot, date(2026, 1, 1), date(2026, 9, 1))
            is not kept
        )


@pytest.mark.parametrize(
    ("via", "live"),
    [({"_via": "live"}, True), ({"_via": "archive"}, False), ({}, True)],
)
async def test_an_archive_row_says_whether_it_was_caught_live(
    via: dict[str, str], live: bool
) -> None:
    """The archive files a card it caught while current as ``live`` and one
    the supplier's own archive answered for a closed month as ``archive``. A
    row with neither is a live one: the walk wrote no mark before it had a
    second way in."""
    row = _snapshot_to_dict(_archive_snapshot("2026-09"), dt_util.utcnow())
    row.update(via)

    async def _body(*_args: object, **_kw: object) -> str:
        return json.dumps(row)

    with patch.object(snapshot_months, "fetch_text", _body):
        card = await _archived_card_from_github(
            MagicMock(), "eneco", "power_flex", "flanders", date(2026, 9, 1)
        )
    assert card is not None
    assert card.captured_live is live


@pytest.mark.parametrize(
    ("label", "via", "valid_until", "taken"),
    [
        ("november 2026", {"_via": "live"}, None, False),
        ("november 2026", {}, None, False),
        ("oktober 2026", {"_via": "live"}, None, True),
        # A card mirrored from a supplier's archive answers for the month it
        # was asked for: Ecopower's dynamic card stays in force across months.
        ("november 2026", {"_via": "archive"}, None, True),
        # A title naming no month says nothing either way.
        ("Q4 2026", {"_via": "live"}, None, True),
        # An earlier month's card with no end date, which the archive files
        # under each month it was seen in force in: Bolt's variable card of
        # June 2026 was current through July. Not one with an end date.
        ("september 2026", {"_via": "live"}, None, True),
        ("september 2026", {"_via": "live"}, date(2026, 9, 30), False),
    ],
)
async def test_an_archive_row_naming_another_month_is_not_taken(
    label: str, via: dict[str, str], valid_until: date | None, taken: bool
) -> None:
    """The archive files a live card under the month its title names, so a
    live row naming another month was written over, and would bill its month
    on that month's card: the replay of 3 November 2026 put Elegant's
    November card, 21,90 c€/kWh, in its October rows, where October's card
    printed 19,87 (issue #156). Such a row reads as one never written, so
    the supplier's own archive answers for the month instead. An earlier
    month's card with no end date was in force in the month it is filed
    under, and is taken."""
    snapshot = replace(_archive_snapshot(label), valid_until=valid_until)
    row = _snapshot_to_dict(snapshot, dt_util.utcnow())
    row.update(via)

    async def _body(*_args: object, **_kw: object) -> str:
        return json.dumps(row)

    with patch.object(snapshot_months, "fetch_text", _body):
        card = await _archived_card_from_github(
            MagicMock(), "elegant", "elegant_flex", "flanders", date(2026, 10, 1)
        )
    assert (card is not None) is taken


def _month_indexed_card(current: float, label: str) -> SupplierSnapshot:
    return make_snapshot(
        energy=VariableRates(
            current=current, formula_factor=1.0, formula_base=0.0, month_indexed=True
        ),
        source_url=f"test://{label}",
        publication_label=label,
    )


async def _september_from_a_live_row(
    hass: HomeAssistant,
    caught: SupplierSnapshot,
    supplier_answer: Any,
    *,
    captured_live: bool = True,
    settles_on_next_card: bool = True,
    parsed_before: bool = False,
) -> tuple[SupplierSnapshot, int]:
    """September asked on 1 October, the archive holding ``caught``."""
    asked = 0

    async def _fetch_for_month(*_a: object) -> SupplierSnapshot | None:
        nonlocal asked
        asked += 1
        if isinstance(supplier_answer, Exception):
            raise supplier_answer
        return cast("SupplierSnapshot | None", supplier_answer)

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fetch_for_month,
        settles_on_next_card=settles_on_next_card,
    )
    github = AsyncMock(
        return_value=ArchivedCard(
            snapshot=caught,
            read_by_ocr=False,
            captured_live=captured_live,
            parsed_before=parsed_before,
        )
    )
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            "test",
            "flanders",
            date(2026, 9, 1),
            _month_indexed_card(0.30, "2026-10"),
        )
    return snap, asked


async def test_a_month_no_one_holds_is_asked_again_after_a_day(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Not on every tick of the day: the archive captures a month late, and a
    supplier publishing in arrears has it days later, so a month neither
    holds is asked again the next day."""
    freezer.move_to("2026-09-15 10:00:00+02:00")
    asked = 0

    async def _fetch_for_month(*_a: object) -> SupplierSnapshot | None:
        nonlocal asked
        asked += 1
        return None

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fetch_for_month,
    )
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    current = _month_indexed_card(0.30, "2026-09")
    for step, expected in (
        (timedelta(0), 1),
        (timedelta(hours=23, minutes=59), 1),
        (timedelta(minutes=1), 2),
    ):
        freezer.tick(step)
        snap = await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "flanders", date(2026, 7, 1), current
        )
        assert snap is current
        assert asked == expected, step


async def test_a_supplier_settling_in_place_keeps_the_card_the_archive_holds(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Luminus's own archive serves a month without its campaign and kept
    serving a first edition after the live card was corrected, so for it the
    held card is re-priced in place on the index the next card names, never
    replaced by that answer: the campaign stays, the month-indexed rate
    moves, and the settled row is kept. A failure to settle bills the held
    card and asks again; a row already settled is not asked."""
    freezer.move_to("2026-10-01 10:00:00+02:00")
    caught = replace(
        _month_indexed_card(0.1761, "septembre 2026"), welcome_credit_kwh=675.0
    )
    settled_at: list[SupplierSnapshot] = []

    async def settle_month(
        _s: object, _c: str, _r: str, _m: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        settled_at.append(held)
        energy = held.energy
        assert isinstance(energy, VariableRates)
        return replace(
            held, energy=replace(energy, current=0.2079, index_realised=0.2079)
        )

    async def _fetch_for_month(*_a: object) -> SupplierSnapshot | None:
        raise AssertionError("the supplier's archive must not replace the card")

    def _extractor(settle: Any) -> SupplierExtractor:
        return SupplierExtractor(
            id="test",
            label="Test",
            contracts=(),
            fetch=AsyncMock(),
            fetch_for_month=_fetch_for_month,
            settles_on_next_card=True,
            settle_month=settle,
        )

    async def _september(extractor: SupplierExtractor, row: SupplierSnapshot) -> Any:
        github = AsyncMock(
            return_value=ArchivedCard(
                snapshot=row, read_by_ocr=False, captured_live=True
            )
        )
        _monthly_snapshots(hass).clear()
        _monthly_fetched_at(hass).clear()
        with patch.object(snapshot_months, "_archived_card_from_github", github):
            return await _snapshot_for_month(
                hass,
                MagicMock(),
                extractor,
                "test",
                "flanders",
                date(2026, 9, 1),
                _month_indexed_card(0.30, "octobre 2026"),
            )

    snap = await _september(_extractor(settle_month), caught)
    assert snap.welcome_credit_kwh == 675.0
    assert snap.publication_label == "septembre 2026"
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.2079)
    assert not snap.provisional
    assert settled_at == [caught]

    settled_at.clear()
    again = await _september(_extractor(settle_month), snap)
    assert again is snap and settled_at == []

    async def _down(*_a: object) -> SupplierSnapshot:
        raise ExtractorError("HTTP 503 fetching the next card")

    failed = await _september(_extractor(_down), caught)
    assert failed.energy == caught.energy and failed.provisional

    # The live card the coordinator holds is still September's: the next
    # card is not out, and nothing is downloaded to learn it. TotalEnergies'
    # layout read costs 10 to 13 s of CPU on a Raspberry Pi per ask.
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_snapshots,
        _SharedSnapshot,
    )

    shared = _shared_snapshots(hass)
    shared[("test", "test", "flanders")] = _SharedSnapshot(
        snapshot=_month_indexed_card(0.1761, "septembre 2026"),
        fetched_at=dt_util.utcnow(),
    )
    settled_at.clear()
    waiting = await _september(_extractor(settle_month), caught)
    assert waiting == replace(caught, provisional=True) and settled_at == []
    shared[("test", "test", "flanders")] = _SharedSnapshot(
        snapshot=_month_indexed_card(0.2079, "octobre 2026"),
        fetched_at=dt_util.utcnow(),
    )
    out = await _september(_extractor(settle_month), caught)
    assert not out.provisional and settled_at == [caught]
    shared.clear()


async def test_a_live_row_of_a_month_indexed_card_is_settled_by_the_supplier(
    hass: HomeAssistant, freezer: Any
) -> None:
    """From September 2026 the archive holds every closed month as the card
    the walk caught while it ran. On a card indexed on its own month that is
    the estimate printed from the month before, and Eneco, EBEM, Trevion and
    Mega settle the month on the card after it, which only their own archive
    path reads. Read first and kept as settled, the row billed a keyless
    September 0,032 to 0,035 EUR/kWh under what was invoiced, for good."""
    freezer.move_to("2026-10-01 10:00:00+02:00")
    caught = _month_indexed_card(0.1761, "2026-09 as printed")
    settled = _month_indexed_card(0.2079, "2026-09 settled")
    snap, asked = await _september_from_a_live_row(hass, caught, settled)
    assert snap is settled
    assert asked == 1
    row = _monthly_snapshots(hass)[("test", "test", "flanders", "2026-09")]
    assert not _month_row_is_provisional(row, date(2026, 9, 1), date(2026, 10, 1))

    # The next card not out yet: the estimate bills, but only until it is.
    waiting = replace(caught, provisional=True)
    snap, _ = await _september_from_a_live_row(hass, caught, waiting)
    assert snap.energy == caught.energy
    assert snap.provisional

    # The supplier could not be asked: the same, rather than the current card.
    snap, _ = await _september_from_a_live_row(hass, caught, ExtractorError("timeout"))
    assert snap.energy == caught.energy
    assert snap.provisional

    # No card for the month on its site while the month after runs: it may
    # still show September as the running month, as Mega's listing can on the
    # 1st, and filed as settled the estimate billed September for good.
    snap, _ = await _september_from_a_live_row(hass, caught, None)
    assert snap == replace(caught, provisional=True)
    freezer.move_to("2026-10-31 23:00:00+01:00")
    snap, _ = await _september_from_a_live_row(hass, caught, None)
    assert snap == replace(caught, provisional=True)

    # Still none with that month closed too: the row is all there is.
    freezer.move_to("2026-11-01 01:00:00+01:00")
    snap, _ = await _september_from_a_live_row(hass, caught, None)
    assert snap is caught


@pytest.mark.parametrize("captured_live", [True, False])
async def test_an_archive_row_needing_no_settlement_does_not_ask_the_supplier(
    hass: HomeAssistant, freezer: Any, captured_live: bool
) -> None:
    """A card priced on no monthly index bills the month at what it printed,
    and a row the supplier's archive already answered is the settled one: the
    archive's row is the month, at no PDF download."""
    freezer.move_to("2026-10-01 10:00:00+02:00")
    fixed = _archive_snapshot("2026-09")
    snap, asked = await _september_from_a_live_row(hass, fixed, None)
    assert snap is fixed
    assert asked == 0
    settled = _month_indexed_card(0.2079, "2026-09 settled")
    snap, asked = await _september_from_a_live_row(
        hass, settled, None, captured_live=captured_live
    )
    assert asked == (1 if captured_live else 0)
    # A supplier whose month lookup answers with the same card has nothing to
    # settle. Luminus and two dozen others index a leg on the month too,
    # and asking each cost the compare page a supplier fetch per
    # candidate after every restart, up to two minutes apiece.
    snap, asked = await _september_from_a_live_row(
        hass,
        settled,
        None,
        captured_live=captured_live,
        settles_on_next_card=False,
    )
    assert snap is settled
    assert asked == 0


async def test_a_month_no_archive_covers_is_asked_of_neither(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A supplier archive that covers some contracts from some month on only
    (``archive_covers``: TotalEnergies keeps each product's cards from its
    own first month) is asked for those, and the repository's archive, which
    before its first month holds only what was mirrored from there, is not
    asked for the rest: either would answer nothing, every day."""
    freezer.move_to("2026-10-01 10:00:00+02:00")
    asked: list[tuple[str, date]] = []
    mirrored: list[tuple[str, date]] = []

    async def fetch_for_month(
        _session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append((contract, month))
        return None

    async def archive(
        _session: Any, _supplier: str, contract: str, _region: str, month: date
    ) -> None:
        mirrored.append((contract, month))

    extractor = replace(
        make_stub_extractor(),
        fetch_for_month=fetch_for_month,
        archive_covers=lambda contract, _region, month: (
            contract == "kept" and month >= date(2026, 2, 1)
        ),
    )
    entry = make_entry(card_archive=True)
    with patch.object(snapshot_months, "_archived_card_from_github", new=archive):
        for contract, month in (
            ("kept", date(2026, 1, 1)),
            ("other", date(2026, 3, 1)),
            ("kept", date(2026, 3, 1)),
        ):
            await snapshot_months.month_row(
                hass,
                None,  # type: ignore[arg-type]
                extractor,
                contract,
                "flanders",
                month,
                entry,
            )
    assert asked == [("kept", date(2026, 3, 1))]
    assert mirrored == [("kept", date(2026, 3, 1))]
    today = date(2026, 10, 1)
    for contract, month, may in (
        ("kept", date(2026, 1, 1), False),
        ("other", date(2026, 3, 1), False),
        ("kept", date(2026, 3, 1), True),
    ):
        assert (
            snapshot_months._card_archive_may_hold(
                extractor, contract, "flanders", month, today, None
            )
            is may
        )
        assert (
            snapshot_months._month_card_retrievable(
                hass, extractor, contract, "flanders", month, today, None
            )
            is may
        )


async def test_a_mirrored_row_from_an_older_parser_is_settled_by_the_supplier(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The archive mirrored Eneco Fix's feed-in months from the supplier's
    archive before the credit was settled, and its replay could not settle
    them, so they stayed at the schema they were parsed under. Mirrored
    rather than caught live, the month lookup billed each as it was: August
    2026's credit at the printed 6,38 c/kWh against the 8,06 it settled at,
    for every keyless entry. Such a row is now asked about like a live one.
    A row of that schema that already carries its settled index is not."""
    from custom_components.be_electricity_prices.snapshot_codec import (
        _SNAPSHOT_SCHEMA_VERSION,
    )

    freezer.move_to("2026-10-01 10:00:00+02:00")
    credit = InjectionRates(
        current=0.0638, factor=0.84, base=-0.028, month_indexed=True
    )
    printed = make_snapshot(
        energy=FixedRates(single=0.2028),
        injection=credit,
        publication_label="as printed",
    )
    settled = replace(
        printed,
        injection=replace(credit, current=0.0806, index_realised=0.1293),
        publication_label="settled",
    )

    async def _read(row_snap: SupplierSnapshot, schema: int) -> ArchivedCard:
        row = _snapshot_to_dict(row_snap, dt_util.utcnow(), schema_version=schema)
        row["_via"] = "archive"

        async def _body(*_args: object, **_kw: object) -> str:
            return json.dumps(row)

        with patch.object(snapshot_months, "fetch_text", _body):
            card = await _archived_card_from_github(
                MagicMock(), "test", "test", "flanders", date(2026, 9, 1)
            )
        assert card is not None
        return card

    async def _september(card: ArchivedCard, answer: Any) -> tuple[Any, int]:
        return await _september_from_a_live_row(
            hass,
            card.snapshot,
            answer,
            captured_live=card.captured_live,
            parsed_before=card.parsed_before,
        )

    stale = await _read(printed, _SNAPSHOT_SCHEMA_VERSION - 1)
    snap, asked = await _september(stale, settled)
    assert snap is settled and asked == 1
    row = _monthly_snapshots(hass)[("test", "test", "flanders", "2026-09")]
    assert not _month_row_is_provisional(row, date(2026, 9, 1), date(2026, 10, 1))

    # The supplier could not be asked: the row bills and is asked again.
    snap, _ = await _september(stale, ExtractorError("timeout"))
    assert snap.injection == printed.injection and snap.provisional

    # Mirrored at the running schema, the row is what the supplier settled.
    current = await _read(settled, _SNAPSHOT_SCHEMA_VERSION)
    snap, asked = await _september(current, None)
    assert asked == 0 and snap.injection == settled.injection

    # Settled under an older schema: it waits for the archive to re-read it,
    # not for the supplier.
    settled_before = await _read(settled, _SNAPSHOT_SCHEMA_VERSION - 1)
    snap, asked = await _september(settled_before, None)
    assert asked == 0 and snap.provisional


def test_every_supplier_that_settles_a_month_on_the_next_card_says_so() -> None:
    """The flag is what lets the month lookup ask a supplier about a month
    the archive caught while it ran, so a provider whose month lookup flags a
    month provisional and leaves it unset would bill the estimate for good.
    Read off the provider sources: a provisional month is what settling on
    the next card looks like, flagged outright or by what is unsettled."""
    import inspect
    import re

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    for extractor in EXTRACTORS.values():
        module = inspect.getmodule(extractor.fetch)
        assert module is not None
        source = inspect.getsource(module)
        flags = re.search(r"provisional=(?:True|has_unsettled_index\()", source)
        assert extractor.settles_on_next_card == (flags is not None), extractor.id


async def test_snapshot_for_month_uses_archive_when_available(
    hass: HomeAssistant,
) -> None:
    """When an extractor exposes fetch_for_month and it returns a real
    snapshot, _snapshot_for_month must surface that snapshot and cache
    it - subsequent calls for the same month do not refetch."""

    archived = _archive_snapshot("2026-01")
    current = _archive_snapshot("2026-04")
    fetch_calls = 0

    async def _fake_fetch_for_month(*_args: object, **_kw: object) -> SupplierSnapshot:
        nonlocal fetch_calls
        fetch_calls += 1
        return archived

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),  # unused
        fetch_for_month=_fake_fetch_for_month,
    )
    _monthly_snapshots(hass).clear()
    snap = await _snapshot_for_month(
        hass, MagicMock(), extractor, "test", "wallonia", date(2026, 1, 1), current
    )
    assert snap is archived
    # Second call: cache hit, no extra fetch.
    snap = await _snapshot_for_month(
        hass, MagicMock(), extractor, "test", "wallonia", date(2026, 1, 1), current
    )
    assert snap is archived
    assert fetch_calls == 1


async def test_snapshot_for_month_reasks_a_row_that_can_still_move(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A cached month that is not yet a historical fact must expire.

    Two rows can still change after they are cached. The running month's card
    can be republished or corrected mid-month, which this repo treats as
    normal. And a cached "no archive here" only means the card was not out at
    the moment it was asked: a supplier publishing in arrears turns that into
    a real card days later. Neither had a TTL, so the live price moved within
    a day while the year-to-date and every backfilled row kept billing the
    vintage first cached at startup, for the life of the HA process.

    A parsed card for a month that has CLOSED is a historical fact and must
    stay cached, which is what the archive cache exists for."""

    current = _archive_snapshot("current")
    published: list[SupplierSnapshot | None] = [None]
    fetch_calls = 0

    async def _fake_fetch(*_a: object, **_kw: object) -> SupplierSnapshot | None:
        nonlocal fetch_calls
        fetch_calls += 1
        return published[0]

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fake_fetch,
    )

    async def _ask(month: date) -> SupplierSnapshot:
        return await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "wallonia", month, current
        )

    # 1. Not published yet -> falls back to the current card and caches that.
    freezer.move_to("2026-06-02 09:00:00+02:00")
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    assert await _ask(date(2026, 5, 1)) is current
    assert await _ask(date(2026, 5, 1)) is current
    assert fetch_calls == 1  # held inside the TTL

    # The definitive card lands a few days later, as Ecopower's do.
    published[0] = _archive_snapshot("2026-05")
    freezer.move_to("2026-06-04 09:00:00+02:00")
    assert await _ask(date(2026, 5, 1)) is published[0]
    assert fetch_calls == 2

    # 2. And once that month is closed and parsed, it never moves again.
    freezer.move_to("2026-06-20 09:00:00+02:00")
    assert await _ask(date(2026, 5, 1)) is published[0]
    assert fetch_calls == 2

    # 3. The RUNNING month is re-asked, because its card can be corrected.
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    fetch_calls = 0
    published[0] = _archive_snapshot("2026-06-draft")
    freezer.move_to("2026-06-20 09:00:00+02:00")
    assert await _ask(date(2026, 6, 1)) is published[0]
    corrected = _archive_snapshot("2026-06-corrected")
    published[0] = corrected
    freezer.move_to("2026-06-22 09:00:00+02:00")
    assert await _ask(date(2026, 6, 1)) is corrected
    assert fetch_calls == 2


async def test_a_provisional_row_whose_re_ask_fails_still_bills_its_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A provisional closed month was dropped from the cache before it was
    asked again, so one 503 from the archive billed it on the current card
    until the failure marker ran out, on a supplier with no archive of its
    own (Dots, Ecofix). The row held is that month's own card:
    it bills while the re-ask waits on the marker, and an answer replaces it."""
    november = replace(_archive_snapshot("2026-11"), provisional=True)
    settled = _archive_snapshot("2026-11-settled")
    current = _archive_snapshot("current")
    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock()
    )
    github = AsyncMock(
        side_effect=[
            _archive_row(november),
            ExtractorError("HTTP 503 fetching the row"),
            _archive_row(settled),
        ]
    )
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    _monthly_failed_fetches(hass).clear()

    async def _ask() -> SupplierSnapshot:
        return await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "flanders", date(2026, 11, 1), current
        )

    with patch.object(snapshot_months, "_archived_card_from_github", github):
        freezer.move_to("2026-12-02 12:00:00+01:00")
        assert await _ask() is november
        # Past its TTL the archive answers 503 once.
        freezer.move_to("2026-12-03 13:00:00+01:00")
        assert await _ask() is november
        assert github.await_count == 2
        freezer.move_to("2026-12-03 13:10:00+01:00")
        assert await _ask() is november
        assert github.await_count == 2
        freezer.move_to("2026-12-03 14:00:00+01:00")
        assert await _ask() is settled
        assert github.await_count == 3


async def test_a_month_card_stays_held_while_it_is_asked_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The card was taken out of the cache for as long as the archive took to
    answer: another entry on the contract found no card for the month, and an
    update cancelled meanwhile, by a reload, lost it for good. Two entries
    asking at once still read it once."""
    november = replace(_archive_snapshot("2026-11"), provisional=True)
    settled = _archive_snapshot("2026-11-settled")
    current = _archive_snapshot("current")
    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock()
    )
    asked = asyncio.Event()
    answer = asyncio.Event()
    calls = 0

    async def _slow(*_a: object, **_kw: object) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _archive_row(november)
        asked.set()
        await answer.wait()
        return _archive_row(settled)

    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    _monthly_failed_fetches(hass).clear()
    month = date(2026, 11, 1)

    async def _ask() -> SupplierSnapshot:
        return await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "flanders", month, current
        )

    def _held() -> SupplierSnapshot | None:
        return cached_month_card(hass, "test", "test", "flanders", month)

    with patch.object(snapshot_months, "_archived_card_from_github", _slow):
        freezer.move_to("2026-12-02 12:00:00+01:00")
        assert await _ask() is november
        freezer.move_to("2026-12-03 13:00:00+01:00")
        first = asyncio.create_task(_ask())
        await asked.wait()
        assert _held() is november
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first
        assert _held() is november
        asked.clear()
        both = [asyncio.create_task(_ask()) for _ in range(2)]
        await asked.wait()
        answer.set()
        assert await asyncio.gather(*both) == [settled, settled]
        assert _held() is settled
        assert calls == 3


@pytest.mark.parametrize("refreshed", [False, True])
async def test_a_no_card_answer_stands_while_it_is_asked_again(
    hass: HomeAssistant, freezer: Any, refreshed: bool
) -> None:
    """A month no archive holds is asked again every day and after a refresh,
    or two, and stays answered while that read fails, a failed read all the
    same for a caller that keeps what it prices. A "no card" given while the
    month still ran says nothing of the closed month, and goes, asked again by
    a refresh in between or not."""
    from custom_components.be_electricity_prices.snapshot_months import (
        month_card_cached,
        month_card_failed,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        recall_monthly_rows,
    )

    tup = ("test", "test", "flanders")
    fetch_for_month = AsyncMock(return_value=None)
    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=fetch_for_month,
    )
    october = _archive_snapshot("2026-10")
    archive = AsyncMock(return_value=None)

    async def _ask(month: date) -> SupplierSnapshot | None:
        return await snapshot_months.month_card(
            hass, MagicMock(), extractor, "test", "flanders", month
        )

    def _state(month: date) -> tuple[bool, bool]:
        return month_card_cached(hass, *tup, month), month_card_failed(
            hass, *tup, month
        )

    closed, running = date(2026, 10, 1), date(2026, 11, 1)
    with patch.object(snapshot_months, "_archived_card_from_github", archive):
        freezer.move_to("2026-11-30 23:00:00+01:00")
        assert await _ask(closed) is None
        assert await _ask(running) is None
        assert _state(closed) == _state(running) == (True, False)

        archive.side_effect = TimeoutError
        if refreshed:
            fetch_for_month.side_effect = TimeoutError
            recall_monthly_rows(hass, tup)
            assert await _ask(running) is None
            assert await _ask(closed) is None
        freezer.move_to("2026-12-02 00:30:00+01:00")
        assert await _ask(closed) is None
        assert await _ask(running) is None
        assert _state(closed) == (True, True)
        assert _state(running) == (False, True)

        # A refresh asks at once, and its read fails as well.
        for _ in range(2):
            recall_monthly_rows(hass, tup)
            asked = archive.await_count
            assert await _ask(closed) is None
            assert archive.await_count == asked + 1
            assert _state(closed) == (True, True)

        archive.side_effect = None
        archive.return_value = _archive_row(october)
        freezer.tick(timedelta(minutes=31))
        assert await _ask(closed) is october
        assert _state(closed) == (True, False)


async def test_a_page_in_an_archive_row_s_place_is_a_failed_read(
    hass: HomeAssistant, freezer: Any
) -> None:
    """It counted as a month without a card, not asked for again for a day
    while the month was billed on the current card. It is asked for again on
    the failure marker, as where the archive is down."""
    freezer.move_to("2026-12-15 12:00:00+01:00")
    november = date(2026, 11, 1)
    extractor = SupplierExtractor(id="test", label="Test", contracts=(), fetch=ANY)
    fetch = AsyncMock(return_value="<!DOCTYPE html><title>Log in</title>")

    async def _ask() -> SupplierSnapshot | None:
        return await snapshot_months.month_card(
            hass, MagicMock(), extractor, "test", "flanders", november
        )

    with (
        patch.object(
            snapshot_months, "_archived_card_from_github", _archived_card_from_github
        ),
        patch.object(snapshot_months, "fetch_text", fetch),
    ):
        assert await _ask() is None
        assert snapshot_months.month_card_failed(
            hass, "test", "test", "flanders", november
        )
        assert not snapshot_months.month_card_cached(
            hass, "test", "test", "flanders", november
        )
        fetch.return_value = json_dumps(
            _snapshot_to_dict(_archive_snapshot("2026-11"), dt_util.utcnow())
        )
        freezer.tick(timedelta(minutes=31))
        card = await _ask()
    assert card is not None
    assert card.publication_label == "2026-11"
    assert fetch.await_count == 2


async def test_a_row_asked_while_its_month_ran_is_asked_again_once_it_closed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Bolt's variable folder cannot address a month by date, so the running
    month is cached as "no card" and billed on the current card. At midnight
    on the 1st that row was still inside its TTL, the live card moved to the
    new month's, and the closed month was billed on it for up to a day while
    the archive, which held the month, was not asked: a Bolt Variable
    September 0,0487 EUR/kWh over for most of 1 October, and for good where a
    backfill ran meanwhile or the marker was written to disk and restored."""
    september = _archive_snapshot("2026-09")
    october = _archive_snapshot("2026-10")

    async def _none(*_a: object, **_kw: object) -> SupplierSnapshot | None:
        return None

    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock(), fetch_for_month=_none
    )
    github = AsyncMock(return_value=_archive_row(september))
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    month = date(2026, 9, 1)
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        freezer.move_to("2026-09-30 22:30:00+02:00")
        assert (
            await _snapshot_for_month(
                hass, MagicMock(), extractor, "test", "flanders", month, september
            )
            is september
        )
        assert github.await_count == 0
        freezer.move_to("2026-10-01 00:30:00+02:00")
        # Neither written to disk nor restored from it.
        assert monthly_rows_to_store(hass, "test", "test", "flanders", [month]) == {}
        stamp = datetime(2026, 9, 30, 20, 30, tzinfo=UTC).isoformat()
        _monthly_snapshots(hass).clear()
        _monthly_fetched_at(hass).clear()
        marker = {
            "2026-09": {
                "_cached_at": stamp,
                "_absent": True,
                "_schema_version": _SNAPSHOT_SCHEMA_VERSION,
            }
        }
        assert restore_monthly_rows(hass, "test", "test", "flanders", marker) == 0
        _monthly_snapshots(hass)[("test", "test", "flanders", "2026-09")] = None
        _monthly_fetched_at(hass)[("test", "test", "flanders", "2026-09")] = (
            datetime.fromisoformat(stamp)
        )
        # Read, it is asked again, and the archive answers for the month.
        assert (
            await _snapshot_for_month(
                hass, MagicMock(), extractor, "test", "flanders", month, october
            )
            is september
        )
        assert github.await_count == 1
        # A cached-only read keeps what it holds, as before.
        _monthly_snapshots(hass)[("test", "test", "flanders", "2026-09")] = None
        _monthly_fetched_at(hass)[("test", "test", "flanders", "2026-09")] = (
            datetime.fromisoformat(stamp)
        )
        assert (
            await _snapshot_for_month(
                hass,
                MagicMock(),
                extractor,
                "test",
                "flanders",
                month,
                october,
                cached_only=True,
            )
            is october
        )


async def test_snapshot_for_month_falls_back_to_current_when_no_archive(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An extractor without fetch_for_month, or one whose fetch_for_month
    returns None for the requested month, asks the repository's card archive
    and, when that has nothing either, falls back to the current snapshot as
    a proxy."""

    freezer.move_to("2026-11-05 09:00:00+01:00")
    current = _archive_snapshot("2026-11")
    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=None,  # non-archive supplier
    )
    _monthly_snapshots(hass).clear()
    github = AsyncMock(return_value=None)
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "wallonia", date(2026, 9, 1), current
        )
        assert snap is current
        github.assert_awaited_once_with(
            ANY, "test", "test", "wallonia", date(2026, 9, 1)
        )

        async def _none_fetch(*_args: object, **_kw: object) -> SupplierSnapshot | None:
            return None

        extractor2 = SupplierExtractor(
            id="test2",
            label="Test2",
            contracts=(),
            fetch=AsyncMock(),
            fetch_for_month=_none_fetch,
        )
        snap = await _snapshot_for_month(
            hass,
            MagicMock(),
            extractor2,
            "test",
            "wallonia",
            date(2026, 10, 1),
            current,
        )
        assert snap is current
    assert github.await_count == 2
    # Neither archive has the month: cached as such, and re-asked on the
    # provisional TTL like any other "not out yet" answer.
    assert _monthly_snapshots(hass)[("test2", "test", "wallonia", "2026-10")] is None


async def test_snapshot_for_month_reads_the_repository_archive(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A supplier with no archive of its own is billed on the card the
    repository stored for the month, cached like any archived row."""

    freezer.move_to("2026-11-05 09:00:00+01:00")
    current = _archive_snapshot("2026-11")
    stored = _archive_snapshot("2026-09")
    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock(), fetch_for_month=None
    )
    _monthly_snapshots(hass).clear()
    github = AsyncMock(return_value=_archive_row(stored))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        for _ in range(2):
            snap = await _snapshot_for_month(
                hass,
                MagicMock(),
                extractor,
                "test",
                "wallonia",
                date(2026, 9, 1),
                current,
            )
            assert snap is stored
    assert github.await_count == 1
    assert _monthly_snapshots(hass)[("test", "test", "wallonia", "2026-09")] is stored


async def test_a_cohort_locks_to_the_repository_card_of_a_supplier_without_an_archive(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Ecofix keeps no archive, and the repository holds its cards from
    August 2026. The year-to-date walk already read them
    there, but the signing card was asked of the supplier alone, so a
    contract signed from August was never locked to its own card: billed on
    each month's instead, and credited today's welcome credit."""
    from custom_components.be_electricity_prices.cohort import (
        _cohort_legs,
        signing_month_snapshot,
    )

    freezer.move_to("2026-11-05 09:00:00+01:00")
    current = make_snapshot(energy=FixedRates(single=0.30))
    august = make_snapshot(energy=FixedRates(single=0.20), publication_label="08/2026")
    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock(), fetch_for_month=None
    )
    entry = _entry(contract="test", contract_start_date="2026-08-20")
    _monthly_snapshots(hass).clear()
    github = AsyncMock(return_value=_archive_row(august))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        legs = await _cohort_legs(
            hass, MagicMock(), extractor, "test", "wallonia", entry, current
        )
        signed = await signing_month_snapshot(
            hass, MagicMock(), extractor, "test", "wallonia", entry, current
        )
    assert isinstance(legs.energy, FixedRates)
    assert legs.energy.single == pytest.approx(0.20)
    assert signed.publication_label == "08/2026"
    github.assert_awaited_once_with(ANY, "test", "test", "wallonia", date(2026, 8, 1))


async def test_the_branch_is_asked_first_and_the_supplier_for_what_it_lacks(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A closed month comes from the branch when it holds it, one small JSON
    against a PDF and a parse; the supplier's own archive answers only for
    a month the branch does not hold."""

    freezer.move_to("2026-11-05 09:00:00+01:00")
    current = _archive_snapshot("2026-11")
    own = _archive_snapshot("own")
    stored = _archive_snapshot("stored")
    asked: list[date] = []

    async def _fetch_for_month(
        _session: object, _contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        return own

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fetch_for_month,
    )
    _monthly_snapshots(hass).clear()
    held = {date(2026, 9, 1): stored}
    github = AsyncMock(side_effect=lambda *a: _archive_row(held.get(a[4])))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "wallonia", date(2026, 9, 1), current
        )
        assert snap is stored
        assert asked == []
        snap = await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "wallonia", date(2026, 10, 1), current
        )
        assert snap is own
        assert asked == [date(2026, 10, 1)]
    assert github.await_count == 2


async def test_a_blip_on_the_branch_still_asks_the_supplier(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A transient failure reading the branch costs nothing: the supplier's
    archive is asked and its answer cached; and when the supplier has
    nothing either, the month is retried on the failure marker rather than
    cached as "no card", since the branch may well hold it."""

    freezer.move_to("2026-11-05 09:00:00+01:00")
    current = _archive_snapshot("2026-11")
    own = _archive_snapshot("own")

    async def _fetch_for_month(
        _session: object, _contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        return own if month.month == 9 else None

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fetch_for_month,
    )
    _monthly_snapshots(hass).clear()
    _monthly_failed_fetches(hass).clear()
    github = AsyncMock(side_effect=ExtractorError("network error fetching x: reset"))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "wallonia", date(2026, 9, 1), current
        )
        # For a day, since the branch may hold more than the supplier does.
        assert snap == replace(own, provisional=True)
        assert _monthly_snapshots(hass)[("test", "test", "wallonia", "2026-09")] is snap
        snap = await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "wallonia", date(2026, 10, 1), current
        )
        assert snap is current
    key = ("test", "test", "wallonia", "2026-10")
    assert key not in _monthly_snapshots(hass)
    assert key in _monthly_failed_fetches(hass)


async def test_repository_archive_failure_is_retried_not_cached(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A transient failure reading the repository is not "no card": no row
    is written, the failure marker holds the retry, and the current card
    stands in meanwhile."""

    freezer.move_to("2026-11-05 09:00:00+01:00")
    current = _archive_snapshot("2026-11")
    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock(), fetch_for_month=None
    )
    _monthly_snapshots(hass).clear()
    _monthly_failed_fetches(hass).clear()
    github = AsyncMock(side_effect=ExtractorError("network error fetching x: reset"))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        for _ in range(2):
            snap = await _snapshot_for_month(
                hass,
                MagicMock(),
                extractor,
                "test",
                "wallonia",
                date(2026, 9, 1),
                current,
            )
            assert snap is current
    assert github.await_count == 1
    key = ("test", "test", "wallonia", "2026-09")
    assert key not in _monthly_snapshots(hass)
    assert key in _monthly_failed_fetches(hass)


async def test_the_running_month_never_reaches_the_repository_archive(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The running month's card is the one served live, which is what the
    current snapshot holds; the repository's copy is a day behind at best,
    so only a closed month is looked up there."""

    freezer.move_to("2026-10-20 09:00:00+02:00")
    current = _archive_snapshot("2026-10")
    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock(), fetch_for_month=None
    )
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    github = AsyncMock(return_value=_archive_row(_archive_snapshot("stored")))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "wallonia", date(2026, 10, 1), current
        )
        assert snap is current
        github.assert_not_awaited()
        snap = await _snapshot_for_month(
            hass, MagicMock(), extractor, "test", "wallonia", date(2026, 9, 1), current
        )
        assert snap is github.return_value.snapshot
        github.assert_awaited_once_with(
            ANY, "test", "test", "wallonia", date(2026, 9, 1)
        )


async def test_months_before_the_captures_began_are_not_asked_for(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A supplier with no archive of its own has nothing in the archive from
    before the first month filed for it, so those months are never fetched; a
    supplier with an archive may have been backfilled and is still asked.
    That first month is May 2026, whose Ecofix cards were filed by hand: gated
    at August, May was billed on the October card."""

    freezer.move_to("2026-10-05 09:00:00+02:00")
    current = _archive_snapshot("2026-10")
    without = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock(), fetch_for_month=None
    )

    async def _none(*_a: object, **_kw: object) -> SupplierSnapshot | None:
        return None

    with_archive = SupplierExtractor(
        id="test2",
        label="Test2",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_none,
    )
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    github = AsyncMock(return_value=_archive_row(_archive_snapshot("stored")))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass, MagicMock(), without, "test", "wallonia", date(2026, 4, 1), current
        )
        assert snap is current
        github.assert_not_awaited()
        assert _monthly_snapshots(hass)[("test", "test", "wallonia", "2026-04")] is None
        snap = await _snapshot_for_month(
            hass, MagicMock(), without, "test", "wallonia", date(2026, 5, 1), current
        )
        assert snap is github.return_value.snapshot
        github.assert_awaited_once_with(
            ANY, "test", "test", "wallonia", date(2026, 5, 1)
        )
        github.reset_mock()
        snap = await _snapshot_for_month(
            hass,
            MagicMock(),
            with_archive,
            "test",
            "wallonia",
            date(2026, 8, 1),
            current,
        )
        assert snap is github.return_value.snapshot
        github.assert_awaited_once_with(
            ANY, "test2", "test", "wallonia", date(2026, 8, 1)
        )


async def test_an_entry_can_switch_the_repository_archive_off(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The box is the household's way of keeping the integration off GitHub:
    with it off the branch is never asked, the month settles as "no card"
    and the current card stands in, exactly as before the archive existed."""

    freezer.move_to("2026-11-05 09:00:00+01:00")
    current = _archive_snapshot("2026-11")
    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock(), fetch_for_month=None
    )
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CARD_ARCHIVE: False})
    _monthly_snapshots(hass).clear()
    github = AsyncMock(return_value=_archive_row(_archive_snapshot("stored")))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            "test",
            "wallonia",
            date(2026, 9, 1),
            current,
            entry,
        )
    assert snap is current
    github.assert_not_awaited()
    assert _monthly_snapshots(hass)[("test", "test", "wallonia", "2026-09")] is None


async def test_cached_only_never_asks_the_repository_archive(
    hass: HomeAssistant,
) -> None:
    """The first tick runs inside setup and may not reach the network, and
    the repository is network like any other archive."""

    current = _archive_snapshot("2026-04")
    extractor = SupplierExtractor(
        id="test", label="Test", contracts=(), fetch=AsyncMock(), fetch_for_month=None
    )
    _monthly_snapshots(hass).clear()
    github = AsyncMock(return_value=_archive_row(_archive_snapshot("stored")))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            "test",
            "wallonia",
            date(2026, 1, 1),
            current,
            cached_only=True,
        )
    assert snap is current
    github.assert_not_awaited()
    assert ("test", "test", "wallonia", "2026-01") not in _monthly_snapshots(hass)


async def test_custom_supplier_asks_no_archive(hass: HomeAssistant) -> None:
    """A custom-formula snapshot is assembled from the entry; nothing ever
    published it, so no archive is asked and the row settles as None."""

    current = _archive_snapshot("2026-04")
    extractor = SupplierExtractor(
        id=SUPPLIER_CUSTOM,
        label="Custom",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=None,
    )
    _monthly_snapshots(hass).clear()
    github = AsyncMock(return_value=_archive_row(_archive_snapshot("stored")))
    with patch.object(snapshot_months, "_archived_card_from_github", github):
        snap = await _snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            "custom_fixed",
            "wallonia",
            date(2026, 1, 1),
            current,
        )
    assert snap is current
    github.assert_not_awaited()
    assert (
        _monthly_snapshots(hass)[
            (SUPPLIER_CUSTOM, "custom_fixed", "wallonia", "2026-01")
        ]
        is None
    )


@pytest.mark.parametrize(
    ("error", "raises"),
    [
        pytest.param("HTTP 404 fetching u", False, id="absent"),
        pytest.param("HTTP 410 fetching u", False, id="gone"),
        pytest.param("HTTP 451 fetching u", True, id="blocked"),
        pytest.param(
            "refusing u: its redirect is not a public address", True, id="portal"
        ),
        pytest.param("HTTP 503 fetching u", True, id="server-error"),
        pytest.param("network error fetching u: reset", True, id="network"),
    ],
)
async def test_archived_card_from_github_tells_absent_from_transient(
    error: str, raises: bool
) -> None:
    """A 404 is a month the archive does not hold and answers None; any
    other failure says nothing of the month and propagates so the caller's
    negative cache retries it: a network that sends the request on to its
    login page read as a month without a card."""

    fetch = AsyncMock(side_effect=ExtractorError(error))
    with patch.object(snapshot_months, "fetch_text", fetch):
        if raises:
            with pytest.raises(ExtractorError):
                await _archived_card_from_github(
                    MagicMock(), "acme", "acme_fix", "wallonia", date(2026, 1, 1)
                )
        else:
            assert (
                await _archived_card_from_github(
                    MagicMock(), "acme", "acme_fix", "wallonia", date(2026, 1, 1)
                )
                is None
            )
    fetch.assert_awaited_once_with(
        ANY,
        f"{CARD_ARCHIVE_URL}/acme/acme_fix/wallonia/2026-01.json",
        limit=snapshot_months.CARD_ARCHIVE_MAX_ROW_BYTES,
    )


async def test_archived_card_from_github_reads_down_to_the_degraded_schema() -> None:
    """A row is parsed by the extractor of its day and nothing re-parses it,
    so it is read at the degraded floor rather than the running schema, and
    anything below that or not a snapshot at all is treated as absent."""

    snap = _archive_snapshot("2026-01")
    when = datetime(2026, 1, 15, tzinfo=UTC)

    async def _read(body: str) -> SupplierSnapshot | None:
        with patch.object(snapshot_months, "fetch_text", AsyncMock(return_value=body)):
            card = await _archived_card_from_github(
                MagicMock(), "acme", "acme_fix", "wallonia", date(2026, 1, 1)
            )
        return card.snapshot if card is not None else None

    floor = json_dumps(
        _snapshot_to_dict(snap, when, schema_version=_DEGRADED_MIN_SCHEMA_VERSION)
    )
    got = await _read(floor)
    assert got is not None
    assert got.publication_label == "2026-01"
    assert got.energy == snap.energy
    below = json_dumps(
        _snapshot_to_dict(snap, when, schema_version=_DEGRADED_MIN_SCHEMA_VERSION - 1)
    )
    assert await _read(below) is None
    assert await _read(json_dumps({"_schema_version": 99, "supplier": "acme"})) is None


async def test_a_stand_in_row_must_print_the_entrys_area() -> None:
    """The page-image and withdrawn-product stand-ins answer None for a row
    lacking the entry's network area, which would leave the entry with no
    network figures; one with no entry in hand, or no area, takes the row."""
    from custom_components.be_electricity_prices import snapshot_stand_ins

    card = make_snapshot(
        dsos={"resa": DsoOverlay(distribution_single=0.1, transport=0.0)}
    )
    read = AsyncMock(return_value=snapshot_months.ArchivedCard(card, read_by_ocr=False))
    day = date(2026, 10, 20)
    with patch.object(snapshot_months, "_archived_card_from_github", read):
        for stand_in in (
            snapshot_stand_ins.card_for_unreadable_month,
            snapshot_stand_ins.card_of_last_month_sold,
        ):
            args = (MagicMock(), "acme", "acme_fix", "wallonia", day)
            assert await stand_in(*args, make_entry(dso="ores")) is None
            found = await stand_in(*args, make_entry(dso="resa"))
            assert found is not None and found.snapshot is card
            assert await stand_in(*args, None) is not None
            assert await stand_in(*args, make_entry(dso="")) is not None


async def test_the_stand_in_reads_the_last_card_sold_not_the_month_before() -> None:
    """Eneco withdrew Zon & Wind Vast on 30 October 2026, after its October
    card, as Mega did its two Off-peak products. The archive's stand-in for
    a card taken down read the month before the withdrawal day's, September,
    while the product's last card is October's (``last_card_month``)."""
    from custom_components.be_electricity_prices import snapshot_stand_ins
    from custom_components.be_electricity_prices.providers import withdrawn_on

    read = AsyncMock(return_value=None)
    with patch.object(snapshot_months, "_archived_card_from_github", read):
        for supplier, contract in (
            ("eneco", "power_fix"),
            ("mega", "mega_offpeak_fixed"),
            ("dats24", "dats24_groen_variabel"),
        ):
            withdrawn = withdrawn_on(supplier, contract)
            assert withdrawn is not None
            await snapshot_stand_ins.card_of_last_month_sold(
                MagicMock(), supplier, contract, "flanders", withdrawn, None
            )
    assert [call.args[4] for call in read.await_args_list] == [
        date(2026, 10, 1),
        date(2026, 10, 1),
        date(2026, 7, 1),
    ]


async def test_a_stand_in_row_carries_no_settlement_of_its_month(
    freezer: Any,
) -> None:
    """A row adopted as the entry's card for a later month stands in for
    every month after its own, so the index its month closed at and the mark
    that its figures are the settled ones come off it. Carried across, a
    withdrawn Trevion LifePowr entry priced off its September 2026 row billed
    October on September's index in the year to date while the live tick
    billed October's own mean. The running month's own row keeps them: a
    card indexed on a forward price names that month's value from the day it
    is out."""
    from custom_components.be_electricity_prices import snapshot_stand_ins

    freezer.move_to("2026-10-20 12:00:00+02:00")
    card = make_snapshot(
        dsos={"ores": DsoOverlay(distribution_single=0.1, transport=0.0)},
        energy=VariableRates(
            current=0.20,
            month_indexed=True,
            formula_factor=1.0,
            formula_base=0.03,
            index_realised=0.16547,
            settled_as_stated=True,
        ),
        injection=InjectionRates(
            current=0.07,
            factor=0.8,
            base=-0.005,
            month_indexed=True,
            index_realised=0.10053,
            settled_as_stated=True,
        ),
    )
    october = date(2026, 10, 1)

    async def _september_only(
        _s: object, _sup: str, _con: str, _reg: str, month: date
    ) -> snapshot_months.ArchivedCard | None:
        if month == october:
            return None
        return snapshot_months.ArchivedCard(card, read_by_ocr=True)

    day = date(2026, 10, 20)
    args = (MagicMock(), "trevion", "lifepowr", "wallonia", day, make_entry(dso="ores"))
    with patch.object(snapshot_months, "_archived_card_from_github", _september_only):
        newest = await snapshot_stand_ins.newest_archived_card(*args)
        assert newest is not None and newest[0] == date(2026, 9, 1)
        # LifePowr was withdrawn on 1 October, after its September card.
        last = await snapshot_stand_ins.card_of_last_month_sold(
            *args[:4], date(2026, 10, 1), args[5]
        )
        rows = [newest[1], last]
    for row in rows:
        assert row is not None and row.read_by_ocr
        snap = row.snapshot
        assert snap.injection is not None
        assert snap.energy.index_realised is None  # type: ignore[union-attr]
        assert not snap.energy.settled_as_stated  # type: ignore[union-attr]
        assert snap.injection.index_realised is None
        assert not snap.injection.settled_as_stated
        # Nothing else of the card moves.
        assert snap.energy.current == 0.20  # type: ignore[union-attr]
        assert snap.injection.current == 0.07
        assert snap.dsos == card.dsos

    # The running month's own row prices its own month and keeps them.
    read = AsyncMock(return_value=snapshot_months.ArchivedCard(card, read_by_ocr=False))
    with patch.object(snapshot_months, "_archived_card_from_github", read):
        own = await snapshot_stand_ins.card_for_unreadable_month(*args)
        newest = await snapshot_stand_ins.newest_archived_card(*args)
    assert own is not None and own.snapshot is card
    assert newest == (october, own, False)


@pytest.mark.parametrize(
    ("october", "rows", "want"),
    [
        # An answer that is no row says nothing of September's.
        ("no card archive row at x: it holds none", {9, 8}, 9),
        ("refusing x: more than 65536 bytes", {8}, 8),
        # Nor is it a month without a card where no other has one.
        ("no card archive row at x: it holds none", set(), "no card archive row"),
        # An archive that does not answer may still hold October's.
        ("network error fetching x: TimeoutError", {9}, "network error"),
        ("HTTP 503 fetching x", {9}, "HTTP 503"),
    ],
)
async def test_the_walk_back_over_the_archive_goes_past_an_answer_that_is_no_row(
    october: str, rows: set[int], want: int | str
) -> None:
    from custom_components.be_electricity_prices import snapshot_stand_ins

    asked: list[int] = []

    async def archive(
        _s: object, _sup: str, _con: str, _reg: str, month: date
    ) -> snapshot_months.ArchivedCard | None:
        asked.append(month.month)
        if month.month == 10:
            raise ExtractorError(october)
        if month.year < 2026 or month.month not in rows:
            return None
        return snapshot_months.ArchivedCard(make_snapshot(), read_by_ocr=False)

    day = date(2026, 10, 20)
    args = (MagicMock(), "trevion", "lifepowr", "wallonia", day, None)
    with patch.object(snapshot_months, "_archived_card_from_github", archive):
        if isinstance(want, str):
            with pytest.raises(ExtractorError, match=want):
                await snapshot_stand_ins.newest_archived_card(*args)
            # Every month was looked at, or the first one alone.
            assert len(asked) == (1 if rows else 12)
            return
        newest = await snapshot_stand_ins.newest_archived_card(*args)
    assert newest is not None and newest[0] == date(2026, want, 1)
    # The month passed over may hold a nearer card: whoever asked is told.
    assert newest[2]
    assert asked == list(range(10, want - 1, -1))


@pytest.mark.parametrize("kind", ["static", "dynamic"])
async def test_year_cost_cached_only_reaches_no_archive(
    hass: HomeAssistant, freezer: Any, kind: str
) -> None:
    """``cached_only`` has to hold for the WHOLE walk, not just the leg that
    happens to be read first.

    The year-to-date resolves months in four places -- the fee, prosumer and
    capacity accumulators, the hourly replay's month cache, the spot-injection
    credit's, and the static per-day branch's own resolver. Each is a separate
    call site, and one that forgets to forward the flag puts a PDF fetch per
    elapsed month back inside config-entry setup, which is issue #88 all over
    again and would show up as nothing worse than a slow start.

    So run the real engine on both dispatch paths and require that the
    extractor is never asked for a month."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    today = dt_util.now().date()
    jan_first = date(today.year, 1, 1)
    asked: list[date] = []

    async def _fetch_for_month(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot | None:
        asked.append(year_month)
        return make_snapshot(source_url="test://archived")

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fetch_for_month,
    )
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()

    if kind == "static":
        snap = make_snapshot(
            energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
            source_url="test://current",
        )
        entry = _yearly_entry(meter="mono", solar_regime="none")
        cons = {d: 5.0 for d in _days_through(jan_first, today)}
        with _patch_recorder_per_entity({"sensor.day_cons": cons}):
            cost = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                extractor,
                snap,
                entry,
                cached_only=True,
            )
    else:
        snap = make_snapshot(
            contract="test_dynamic",
            energy=DynamicRates(factor=1.0, base=0.0),
            source_url="test://current",
        )
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "supplier": "test",
                "contract": "test_dynamic",
                "region": "wallonia",
                "dso": "ores",
                "meter": "dynamic",
                "solar_regime": "none",
                "consumption_kwh": "sensor.cons_total",
                "dso_tariff_mode": "bi_horaire",
            },
        )
        spot_hour = datetime(2026, 1, 6, 13, 0, tzinfo=UTC)

        async def _fake_hourly(
            _hass: object, entity_id: str, _start: date, _end: date
        ) -> dict[datetime, float]:
            return {spot_hour: 1.0} if entity_id == "sensor.cons_total" else {}

        with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
            cost = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                extractor,
                snap,
                entry,
                historical_spots={spot_hour: 0.20},
                cached_only=True,
            )

    assert asked == [], "setup must not wait on an archived card"
    # And it is still a real bill, priced off the current card as the proxy.
    assert cost is not None and cost > 0.0


async def test_snapshot_for_month_cached_only_never_fetches(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The first coordinator tick runs inside config-entry setup, where one
    archived PDF per elapsed month does not fit in Home Assistant's bootstrap
    budget (issue #88). ``cached_only`` answers that walk from the cache: a
    month it does not hold falls back to the current card, the same proxy a
    supplier with no archive gets, and nothing is written so the warm-up
    still asks the supplier for it.

    A row it DOES hold is handed back even when it has expired: a caller that
    cannot fetch keeps what it has rather than forfeiting a month it is
    already holding."""

    current = _archive_snapshot("current")
    archived = _archive_snapshot("2026-06")
    fetch_calls = 0

    async def _fake_fetch(*_a: object, **_kw: object) -> SupplierSnapshot | None:
        nonlocal fetch_calls
        fetch_calls += 1
        return archived

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fake_fetch,
    )

    async def _ask(month: date, *, cached_only: bool) -> SupplierSnapshot:
        return await _snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            "test",
            "wallonia",
            month,
            current,
            cached_only=cached_only,
        )

    freezer.move_to("2026-06-15 09:00:00+02:00")
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()

    assert await _ask(date(2026, 5, 1), cached_only=True) is current
    assert fetch_calls == 0, "setup must not wait on an archived card"
    # Nothing was cached either, so the warm-up that follows still fetches it.
    assert await _ask(date(2026, 5, 1), cached_only=False) is archived
    assert fetch_calls == 1
    assert await _ask(date(2026, 5, 1), cached_only=True) is archived

    # The running month's row can still move, and a day later a fetching
    # caller re-asks for it. A cached_only caller keeps the row it has.
    assert await _ask(date(2026, 6, 1), cached_only=False) is archived
    assert fetch_calls == 2
    freezer.move_to("2026-06-17 09:00:00+02:00")
    assert await _ask(date(2026, 6, 1), cached_only=True) is archived
    assert fetch_calls == 2
    assert await _ask(date(2026, 6, 1), cached_only=False) is archived
    assert fetch_calls == 3


async def test_snapshot_for_month_caches_negative_results(
    hass: HomeAssistant,
) -> None:
    """A None response from fetch_for_month must be cached so we don't
    refetch the same missing month every coordinator tick."""

    current = _archive_snapshot("2026-04")
    fetch_calls = 0

    async def _none_fetch(*_args: object, **_kw: object) -> SupplierSnapshot | None:
        nonlocal fetch_calls
        fetch_calls += 1
        return None

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_none_fetch,
    )
    _monthly_snapshots(hass).clear()
    await _snapshot_for_month(
        hass, MagicMock(), extractor, "test", "wallonia", date(2024, 6, 1), current
    )
    await _snapshot_for_month(
        hass, MagicMock(), extractor, "test", "wallonia", date(2024, 6, 1), current
    )
    assert fetch_calls == 1


async def test_snapshot_for_month_does_not_cache_transient_failures(
    hass: HomeAssistant,
) -> None:
    """A raised exception during fetch_for_month must NOT poison the
    positive cache: caching the failure as None would mean the same
    wording as 'supplier doesn't archive this month' and the entry
    would serve uncredited rates for that month until the next reload.
    Once the negative-cache TTL elapses the next refresh retries and
    a successful retry populates the positive cache normally."""
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_failed_fetches,
    )

    current = _archive_snapshot("2026-04")
    archived = _archive_snapshot("2024-06")
    call = 0

    async def _flaky(*_args: object, **_kw: object) -> SupplierSnapshot:
        nonlocal call
        call += 1
        if call == 1:
            raise RuntimeError("transient network blip")
        return archived

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_flaky,
    )
    _monthly_snapshots(hass).clear()
    _monthly_failed_fetches(hass).clear()
    snap = await _snapshot_for_month(
        hass, MagicMock(), extractor, "test", "wallonia", date(2024, 6, 1), current
    )
    # First call raised: falls back to current snapshot, but the
    # positive cache must NOT have been populated.
    assert snap is current
    cache_key = ("test", "test", "wallonia", "2024-06")
    assert cache_key not in _monthly_snapshots(hass)
    # Failure marker WAS recorded; the next call returns the proxy
    # without re-attempting the fetch (avoids the hourly fan-out
    # against a flaky supplier).
    assert cache_key in _monthly_failed_fetches(hass)
    snap = await _snapshot_for_month(
        hass, MagicMock(), extractor, "test", "wallonia", date(2024, 6, 1), current
    )
    assert snap is current
    assert call == 1
    # Clear the failure marker (TTL elapsed) and the next call
    # succeeds and is cached.
    _monthly_failed_fetches(hass).clear()
    snap = await _snapshot_for_month(
        hass, MagicMock(), extractor, "test", "wallonia", date(2024, 6, 1), current
    )
    assert snap is archived
    assert call == 2
    assert _monthly_snapshots(hass)[cache_key] is archived


# ---- _compute_current_year_cost (recorder-driven) -----------------------------


def _yearly_snapshot() -> SupplierSnapshot:
    """Snapshot with single=0.18 + dist=0.10 + transport=0.0145 + WAL taxes."""
    return make_snapshot(
        energy=FixedRates(single=0.18, peak=0.20, offpeak=0.16),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.11,
                distribution_offpeak=0.09,
                transport=0.0145,
            )
        },
        taxes=TaxOverlay(
            federal_excise=0.05,
            energy_contribution=0.002,
            wallonia_renewables=0.03,
        ),
    )


def _yearly_entry(**overrides: object) -> MockConfigEntry:
    base: dict[str, object] = {
        "supplier": "test",
        "contract": "test",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "solar_regime": "none",
        "day_consumption_kwh": "sensor.day_cons",
        "night_consumption_kwh": "sensor.night_cons",
        "day_injection_kwh": "sensor.day_inj",
        "night_injection_kwh": "sensor.night_inj",
    }
    base.update(overrides)
    return MockConfigEntry(domain=DOMAIN, data=base)


def _year_fraction(today: date) -> float:
    """Mirror the production proration formula so tests don't have to
    re-derive it."""
    days_in_year = 366 if calendar.isleap(today.year) else 365
    elapsed_days = (today - date(today.year, 1, 1)).days + 1
    return elapsed_days / days_in_year


def _expected_prosumer_ytd(monthly_fee: float, today: date) -> float:
    """Mirror _ytd_prosumer's per-month sum so tests can assert it."""
    total = 0.0
    cur = date(today.year, 1, 1)
    while cur <= today:
        if cur.month == 12:
            next_first = date(cur.year + 1, 1, 1)
        else:
            next_first = date(cur.year, cur.month + 1, 1)
        days_in_full_month = (next_first - date(cur.year, cur.month, 1)).days
        month_end_in_ytd = min(next_first - timedelta(days=1), today)
        days_in_ytd = (month_end_in_ytd - cur).days + 1
        total += monthly_fee * (days_in_ytd / days_in_full_month)
        cur = next_first
    return total


def _stub_extractor() -> SupplierExtractor:
    return make_stub_extractor()


def _patch_recorder_per_entity(
    per_entity_per_day: dict[str, dict[date, float]],
) -> Any:
    """Patch _recorder_daily_kwh to return the configured per-day
    sums per entity_id; raise via empty dict for unmapped entities."""

    async def _fake(
        hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        return dict(per_entity_per_day.get(entity_id, {}))

    return patch.object(energy_meters, "_recorder_daily_kwh", new=_fake)


async def test_year_cost_recorder_driven_mono_no_solar(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Recorder returns 5 kWh / day from Jan 1 to today; mono no-solar
    bills it at the single all-in rate. Total = 5 * elapsed_days * 0.3765."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = _yearly_snapshot()
    entry = _yearly_entry(meter="mono", solar_regime="none")
    today = dt_util.now().date()
    days = _days_through(date(today.year, 1, 1), today)
    per_day = {d: 5.0 for d in days}
    with _patch_recorder_per_entity(
        {
            "sensor.day_cons": per_day,
            # A live night register writes a row a day even with nothing on it.
            "sensor.night_cons": dict.fromkeys(per_day, 0.0),
            "sensor.day_inj": {},
            "sensor.night_inj": {},
        }
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
        )
    expected = 5.0 * len(days) * 0.3765
    assert cost == pytest.approx(expected)


async def test_year_cost_meter_override_splits_a_totals_sensor_into_bands(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A bi-hourly what-if over a mono household bills the day/night blend.

    The comparison page quotes a target contract on a meter the household
    need not have, so the pricing branch follows meter_override. The band
    split has to follow it too: read on the mono branch, a totals sensor puts
    the whole day in d_cons, and the bi branch then charges the peak rate for
    every kWh of the year instead of the blend.
    """

    freezer.move_to("2026-01-03 12:00:00+01:00")
    snap = _yearly_snapshot()  # single 0.18, peak 0.20, offpeak 0.16
    entry = _yearly_entry(
        meter="mono",
        solar_regime="none",
        consumption_kwh="sensor.cons",
        day_consumption_kwh=None,
        night_consumption_kwh=None,
        day_injection_kwh=None,
        night_injection_kwh=None,
    )
    today = dt_util.now().date()
    days = _days_through(date(today.year, 1, 1), today)
    with _patch_recorder_per_entity({"sensor.cons": {d: 10.0 for d in days}}):
        as_mono = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
        )
        as_bi = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            meter_override="bi",
        )
    assert as_mono is not None and as_bi is not None
    # Fees are identical across the two runs, so the gap is pure energy.
    peak_all_in, offpeak_all_in, single_all_in = 0.4065, 0.3465, 0.3765
    blend = 0.0
    for day in days:
        d_ratio, n_ratio = meter_daily._default_band_ratio_for(day, "wallonia")
        blend += 10.0 * (d_ratio * peak_all_in + n_ratio * offpeak_all_in)
    mono_energy = 10.0 * len(days) * single_all_in
    assert as_bi - as_mono == pytest.approx(blend - mono_energy)
    # And specifically NOT the whole year at the peak rate, which is what a
    # mono split billed through the bi branch produces.
    all_peak = 10.0 * len(days) * peak_all_in
    assert as_bi - as_mono != pytest.approx(all_peak - mono_energy)


async def test_year_cost_compensation_clamps_when_inj_exceeds_cons(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Compensation regime with day-by-day over-injection: YTD energy
    cost clamps at zero (no negative bill), so only the fees remain.
    The fixed yearly + energy-fund pieces pro-rate to the elapsed
    fraction of the year; the prosumer fee is summed per archived
    month."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=65.0),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                prosumer_eur_per_kva_year=24.0,
            )
        },
        taxes=TaxOverlay(
            federal_excise=0.0, energy_contribution=0.0, energy_fund_eur_per_month=2.5
        ),
    )
    entry = _yearly_entry(meter="mono", solar_regime="compensation", solar_kva=2.0)
    today = dt_util.now().date()
    days = _days_through(date(today.year, 1, 1), today)
    cons_per_day = {d: 5.0 for d in days}
    inj_per_day = {d: 25.0 for d in days}  # over-produces every day
    with _patch_recorder_per_entity(
        {
            "sensor.day_cons": cons_per_day,
            "sensor.night_cons": dict.fromkeys(cons_per_day, 0.0),
            "sensor.day_inj": inj_per_day,
            "sensor.night_inj": dict.fromkeys(inj_per_day, 0.0),
        }
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
        )
    # YTD energy cost = max(Σ(5 - 25) * X, 0) = 0. Fees only.
    fraction = _year_fraction(today)
    monthly_prosumer = 2.0 * 24.0 / 12.0  # = 4 EUR/month
    expected_prosumer = _expected_prosumer_ytd(monthly_prosumer, today)
    assert cost == pytest.approx((65.0 + 12 * 2.5) * fraction + expected_prosumer)


async def test_year_cost_breakdown_exposes_clamped_energy(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The optional ``breakdown`` out-dict records the YTD/today kWh, the
    pre-clamp raw energy term and the fees floor, so a flat sensor sitting on
    the compensation zero-floor can be told apart from a stalled meter: the
    raw energy is negative (hidden by the clamp) while the value equals fees."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=65.0),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                prosumer_eur_per_kva_year=24.0,
            )
        },
        taxes=TaxOverlay(
            federal_excise=0.0, energy_contribution=0.0, energy_fund_eur_per_month=2.5
        ),
    )
    entry = _yearly_entry(meter="mono", solar_regime="compensation", solar_kva=2.0)
    today = dt_util.now().date()
    days = _days_through(date(today.year, 1, 1), today)
    cons_per_day = {d: 5.0 for d in days}
    inj_per_day = {d: 25.0 for d in days}  # over-produces every day
    breakdown: dict[str, float] = {}
    with _patch_recorder_per_entity(
        {
            "sensor.day_cons": cons_per_day,
            "sensor.night_cons": dict.fromkeys(cons_per_day, 0.0),
            "sensor.day_inj": inj_per_day,
            "sensor.night_inj": dict.fromkeys(inj_per_day, 0.0),
        }
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            breakdown=breakdown,
        )
    assert breakdown["consumption_ytd_kwh"] == pytest.approx(5.0 * len(days))
    assert breakdown["injection_ytd_kwh"] == pytest.approx(25.0 * len(days))
    assert breakdown["consumption_today_kwh"] == pytest.approx(5.0)
    assert breakdown["injection_today_kwh"] == pytest.approx(25.0)
    # Raw energy is negative (25 kWh injected vs 5 kWh drawn each day); the
    # clamp hides it, so the billed value is the fees floor.
    assert breakdown["energy_ytd_raw_eur"] < 0.0
    assert breakdown["fees_ytd_eur"] == pytest.approx(cost)


async def test_year_cost_uses_per_month_snapshot_when_archive_available(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When fetch_for_month returns a different snapshot for a past
    month, the year-cost loop must apply that month's rate to **its**
    days -- not today's snapshot rate to everything."""

    # Pin a mid-year Brussels date so the test always covers at least
    # four past months regardless of when the suite is run; the
    # previous skip-on-January meant the per-month archive replay
    # branch was uncovered for an entire calendar month every year.
    freezer.move_to("2026-05-15 12:00:00+02:00")
    today = dt_util.now().date()

    cheap = make_snapshot(energy=FixedRates(single=0.10), source_url="test://cheap")
    expensive = make_snapshot(
        energy=FixedRates(single=0.30), source_url="test://expensive"
    )
    jan_first = date(today.year, 1, 1)

    async def _fake_fetch_for_month(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot:
        # January gets the cheap card, every later month falls back to
        # the proxy snapshot (the "expensive" one passed to the helper).
        return cheap if year_month == jan_first else None  # type: ignore[return-value]

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fake_fetch_for_month,
    )
    _monthly_snapshots(hass).clear()
    entry = _yearly_entry(meter="mono", solar_regime="none")
    days = _days_through(jan_first, today)
    cons_per_day = {d: 5.0 for d in days}
    with _patch_recorder_per_entity(
        {
            "sensor.day_cons": cons_per_day,
            "sensor.night_cons": dict.fromkeys(cons_per_day, 0.0),
        }
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            expensive,
            entry,
        )
    cheap_all_in = 0.10 + 0.10 + 0.0145 + 0.05 + 0.002
    expensive_all_in = 0.30 + 0.10 + 0.0145 + 0.05 + 0.002
    jan_days = sum(1 for d in days if d.month == 1)
    other_days = len(days) - jan_days
    expected = 5.0 * cheap_all_in * jan_days + 5.0 * expensive_all_in * other_days
    assert cost == pytest.approx(expected)


async def test_year_cost_falls_back_to_fees_when_no_meters_configured(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A config without any meter sensors surfaces the fees-only
    floor instead of zero - the user has to wire up at least one
    consumption sensor for the recorder path to produce a number."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=65.0),
        taxes=TaxOverlay(
            federal_excise=0.0, energy_contribution=0.0, energy_fund_eur_per_month=2.5
        ),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
        },
    )
    cost = await _compute_current_year_cost(
        hass,
        None,  # type: ignore[arg-type]
        _stub_extractor(),
        snap,
        entry,
    )
    # Fees-only: (65 + 12*2.5) * elapsed-year-fraction.
    fraction = _year_fraction(dt_util.now().date())
    assert cost == pytest.approx(95.0 * fraction)


async def test_year_cost_skips_month_when_archived_snapshot_lacks_dso(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An archived month-snapshot whose DSO row regex missed for the
    user's DSO must not crash the YTD tick. The month falls back to
    "no rate to apply" (like dynamic/TOU) and the loop keeps going."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    today = dt_util.now().date()
    jan_first = date(today.year, 1, 1)

    # Archived snapshot for January is missing the user's DSO key
    # entirely, simulating a regex drift on the historical card.
    bad_archive = make_snapshot(
        energy=FixedRates(single=0.10),
        dsos={},  # no DSO at all
        source_url="test://bad",
    )
    current = make_snapshot(energy=FixedRates(single=0.30), source_url="test://current")

    async def _fake_fetch_for_month(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot:
        return bad_archive if year_month == jan_first else None  # type: ignore[return-value]

    extractor = SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fake_fetch_for_month,
    )
    _monthly_snapshots(hass).clear()
    entry = _yearly_entry(meter="mono", solar_regime="none")
    days = _days_through(jan_first, today)
    cons_per_day = {d: 5.0 for d in days}
    with _patch_recorder_per_entity(
        {
            "sensor.day_cons": cons_per_day,
            "sensor.night_cons": dict.fromkeys(cons_per_day, 0.0),
        }
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            current,
            entry,
        )
    # January's days are skipped (no DSO in bad archive), the rest
    # bills at the current snapshot's rate.
    current_all_in = 0.30 + 0.10 + 0.0145 + 0.05 + 0.002
    other_days = sum(1 for d in days if d.month != 1)
    expected = 5.0 * current_all_in * other_days
    assert cost == pytest.approx(expected)


async def test_year_cost_tou_bills_per_hourly_slot(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Time-of-Use contracts must read hourly recorder data and apply
    the supplier's slot rate per hour, not the fees-only floor (which
    is what the per-day path returned before)."""

    # Pin a date well past the 2026-01-06 peak hour the test injects so
    # the YTD window always covers it (early-January runs would
    # otherwise put today before that hour and the recorder data would
    # fall outside the [Jan 1, today] window).
    freezer.move_to("2026-05-15 12:00:00+02:00")
    today = dt_util.now().date()

    snap = make_snapshot(
        contract="test_tou",
        energy=TimeOfUseRates(peak=0.30, transition=0.20, offpeak=0.10),
        source_url="test://tou",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_tou",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons_total",
            "dso_tariff_mode": "bi_horaire",
        },
    )

    # One hour at 09:00 local Tuesday (Jan 6 2026 is a Tuesday): TOU peak.
    peak_hour = dt_util.start_of_local_day(datetime(2026, 1, 6)) + timedelta(hours=9)

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return {peak_hour.astimezone(UTC): 1.0}
        return {}

    expected_all_in = (0.30 + 0.10 + 0.0145 + 0.05 + 0.002) * 1.0  # vat_factor 1.0

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
        )
    fraction = _year_fraction(today)
    # Energy = 1 kWh × all-in (peak slot); fees pro-rated (zero here).
    assert cost == pytest.approx(expected_all_in + 0.0 * fraction)


async def test_year_cost_exclusive_night_uses_exclusive_night_rate(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An exclusive_night meter on a static contract must bill the YTD at
    the dedicated exclusive-night energy + distribution rates (via the
    hourly path), not the higher day/single rate the static per-day
    branch would apply. The live current_price sensor already uses the
    exclusive-night rate, so the year-cost must match it."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        contract="test_excl",
        energy=FixedRates(single=0.18, exclusive_night=0.12),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_exclusive_night=0.06,
                transport=0.0145,
            )
        },
        source_url="test://excl",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_excl",
            "region": "wallonia",
            "dso": "ores",
            "meter": "exclusive_night",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons_total",
        },
    )
    some_hour = dt_util.start_of_local_day(datetime(2026, 1, 6)) + timedelta(hours=3)

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return {some_hour.astimezone(UTC): 1.0}
        return {}

    # exclusive-night all-in: energy 0.12 + (dist_excl 0.06 + transport
    # 0.0145) + taxes (0.05 + 0.002) = 0.2465, well below the 0.3465 a
    # mono meter on the same card would bill.
    excl_all_in = 0.12 + 0.06 + 0.0145 + 0.05 + 0.002
    mono_all_in = 0.18 + 0.10 + 0.0145 + 0.05 + 0.002
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
        )
    assert cost == pytest.approx(excl_all_in)
    assert excl_all_in < mono_all_in


@pytest.mark.parametrize(
    "energy",
    [
        FixedRates(single=0.18, yearly_fixed_fee=36.5),
        TimeOfUseRates(peak=0.30, transition=0.20, offpeak=0.10, yearly_fixed_fee=36.5),
        DynamicRates(factor=1.0, base=0.0, yearly_fixed_fee=36.5),
    ],
    ids=["per day", "time of use", "dynamic"],
)
async def test_a_feed_in_meter_alone_bills_the_fees_floor(
    hass: HomeAssistant, freezer: Any, energy: EnergyRates
) -> None:
    """An injection entry that wired its feed-in meter and no consumption
    meter (an inverter exposing its export, or the Energy dashboard prefill
    leaving the consumption blank) was credited that feed-in against no
    consumption at all: the year ran under the fees an entry with no meter
    is billed. There is nothing to credit it against, on the per-day walk,
    on the hourly ones and in the hours the backfill reads; beside a
    consumption meter the same feed-in is credited."""
    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(energy=energy, injection=InjectionRates(current=0.05))
    # 8 kWh exported at 13:00 on Tuesday 6 January 2026, nothing drawn.
    hour = (
        dt_util.start_of_local_day(datetime(2026, 1, 6)) + timedelta(hours=13)
    ).astimezone(UTC)
    kwh = {"sensor.inj_total": 8.0, "sensor.cons_total": 0.0}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {hour: kwh[entity_id]} if entity_id in kwh else {}

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {date(2026, 1, 6): kwh[entity_id]} if entity_id in kwh else {}

    meters = {"injection_kwh": "sensor.inj_total"}
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        costs = {}
        breakdowns: dict[str, dict[str, float]] = {}
        for name, wired in (
            ("none", {}),
            ("alone", meters),
            ("both", meters | {"consumption_kwh": "sensor.cons_total"}),
        ):
            entry = _entry(
                supplier="test",
                contract="test",
                meter="dynamic" if isinstance(energy, DynamicRates) else "mono",
                solar_regime="injection",
                **wired,
            )
            breakdowns[name] = {}
            costs[name] = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                _stub_extractor(),
                snap,
                entry,
                historical_spots={hour: 0.10},
                breakdown=breakdowns[name],
            )
            if name == "alone":
                sides = await meter_hourly._metered_sides(
                    hass, entry, date(2026, 1, 1), date(2026, 5, 15)
                )
                daily = await meter_daily._resolve_daily_kwh(
                    hass, entry, date(2026, 5, 15)
                )
    floor = costs["none"]
    assert floor is not None
    assert floor == pytest.approx(36.5 * 135 / 365)
    assert costs["alone"] == pytest.approx(floor)
    # Billed as no meter is, with no day or hour read as seen.
    assert breakdowns["alone"] == breakdowns["none"]
    assert costs["both"] == pytest.approx(floor - 8.0 * 0.05)
    assert sides is not None
    assert sides.consumption.kwh == sides.injection.kwh == {}
    assert daily is None


async def test_year_cost_dynamic_replays_historical_spots(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Dynamic contracts must replay historical hourly ENTSO-E spots
    via the coordinator's persistent cache. With one consumed kWh at
    a known UTC hour and a known spot for that hour, the YTD cost
    must equal the ``factor*spot+base`` rate * 1 kWh + the DSO/tax
    overlay -- no longer the fees-only floor that v1 returned."""

    # Pin past the 2026-01-06 spot hour the fixture injects.
    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        contract="test_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0),
        source_url="test://dyn",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons_total",
            "dso_tariff_mode": "bi_horaire",
        },
    )
    spot_hour = datetime(2026, 1, 6, 13, 0, tzinfo=UTC)
    historical_spots = {spot_hour: 0.20}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return {spot_hour: 1.0}
        return {}

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=historical_spots,
        )
    # factor*spot + base = 1.0*0.20 + 0 = 0.20 EUR/kWh energy
    # + 0.10 distribution + 0.0145 transport + 0.05 + 0.002 taxes
    # = 0.3665 EUR/kWh on 1 kWh; no fees on the stub snapshot.
    assert cost == pytest.approx(0.20 + 0.10 + 0.0145 + 0.052)


async def test_year_cost_credits_the_mean_of_floored_quarters(
    hass: HomeAssistant, freezer: Any
) -> None:
    """End to end: the running bill must credit the hour the way the contract
    settles it.

    The hour's four quarters mean -0,005, so flooring the formula once at that
    mean credits nothing, while the two positive quarters are worth 0,015
    EUR/kWh, which is what the live injection_price array already pays. On the
    3 kWh hour measured when this was written down that is 4,5 cents the
    year-to-date used to keep."""
    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        contract="test_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0, quarter_hourly=True),
        injection=InjectionRates(
            factor=1.0, base=0.0, current=None, floor_at_zero=True
        ),
        source_url="test://dyn",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "injection",
            "consumption_kwh": "sensor.cons_total",
            "injection_kwh": "sensor.inj_total",
            "dso_tariff_mode": "bi_horaire",
        },
    )
    hour = datetime(2026, 1, 6, 13, 0, tzinfo=UTC)
    quarters = [-0.060, -0.020, 0.010, 0.050]

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj_total":
            return {hour: 3.0}
        if entity_id == "sensor.cons_total":
            return {hour: 0.0}
        return {}

    async def _cost(spot_quarters: dict[datetime, list[float]] | None) -> float | None:
        with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
            return await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                _stub_extractor(),
                snap,
                entry,
                historical_spots={hour: sum(quarters) / 4},
                spot_quarters=spot_quarters,
            )

    # Nothing drawn, so the bill IS the negated credit.
    assert await _cost({hour: quarters}) == pytest.approx(-3.0 * 0.015)
    assert await _cost(None) == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("energy", "injection", "meter", "rate"),
    [
        (FixedRates(single=0.18), InjectionRates(current=0.05), "mono", 0.05),
        (
            FixedRates(single=0.18, peak=0.20, offpeak=0.16),
            InjectionRates(current=0.05),
            "bi",
            0.05,
        ),
        (
            VariableRates(current=0.16),
            InjectionRates(factor=0.9, base=-0.01, current=None),
            "mono",
            0.9 * 0.10 - 0.01,
        ),
        (
            TimeOfUseRates(peak=0.30, transition=0.20, offpeak=0.10),
            InjectionRates(current=0.05),
            "mono",
            0.05,
        ),
        (
            DynamicRates(factor=1.0, base=0.0),
            InjectionRates(factor=0.9, base=-0.01),
            "dynamic",
            0.9 * 0.10 - 0.01,
        ),
    ],
    ids=["per day", "per day bi", "per day spot credit", "time of use", "dynamic"],
)
async def test_the_breakdown_names_the_feed_in_credit(
    hass: HomeAssistant,
    freezer: Any,
    energy: EnergyRates,
    injection: InjectionRates,
    meter: str,
    rate: float,
) -> None:
    """``injection_credit_ytd_eur`` is what the feed-in took off the bill, so
    a bill can be held against its feed-in line (#203): the year less the
    same year with nothing exported, on the per-day walk, its per-hour spot
    credit and the hourly walks."""
    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(energy=energy, injection=injection)
    # 3 kWh drawn and 8 kWh exported at 13:00 on Tuesday 6 January 2026, the
    # export split 5 and 3 over the registers of a bi meter.
    hour = (
        dt_util.start_of_local_day(datetime(2026, 1, 6)) + timedelta(hours=13)
    ).astimezone(UTC)
    kwh: dict[str, float] = {}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {hour: kwh[entity_id]} if entity_id in kwh else {}

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {date(2026, 1, 6): kwh[entity_id]} if entity_id in kwh else {}

    costs: dict[float, float | None] = {}
    breakdowns: dict[float, dict[str, float]] = {}
    for exported in (8.0, 0.0):
        kwh.update(
            {
                "sensor.cons_total": 3.0,
                "sensor.inj_total": exported,
                "sensor.day_cons": 3.0,
                "sensor.night_cons": 0.0,
                "sensor.day_inj": exported * 5.0 / 8.0,
                "sensor.night_inj": exported * 3.0 / 8.0,
            }
        )
        wired = (
            {
                "day_consumption_kwh": "sensor.day_cons",
                "night_consumption_kwh": "sensor.night_cons",
                "day_injection_kwh": "sensor.day_inj",
                "night_injection_kwh": "sensor.night_inj",
            }
            if meter == "bi"
            else {
                "consumption_kwh": "sensor.cons_total",
                "injection_kwh": "sensor.inj_total",
            }
        )
        entry = _entry(
            supplier="test",
            contract="test",
            meter=meter,
            solar_regime="injection",
            **wired,
        )
        breakdowns[exported] = {}
        with (
            patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
            patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
            patch.object(
                energy_meters, "_live_today_kwh", AsyncMock(return_value=None)
            ),
        ):
            costs[exported] = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                _stub_extractor(),
                snap,
                entry,
                historical_spots={hour: 0.10},
                breakdown=breakdowns[exported],
            )
    with_feed_in, without = costs[8.0], costs[0.0]
    assert with_feed_in is not None and without is not None
    credit = breakdowns[8.0]["injection_credit_ytd_eur"]
    assert credit == pytest.approx(8.0 * rate)
    assert without - with_feed_in == pytest.approx(credit)
    assert breakdowns[0.0]["injection_credit_ytd_eur"] == 0.0


@pytest.mark.parametrize("regime", ["compensation", "none"])
@pytest.mark.parametrize(
    "energy",
    [FixedRates(single=0.18), DynamicRates(factor=1.0, base=0.0)],
    ids=["per day", "dynamic"],
)
async def test_no_feed_in_credit_off_the_injection_regime(
    hass: HomeAssistant, freezer: Any, energy: EnergyRates, regime: str
) -> None:
    """A compensation net credits no feed-in line of its own, and an entry
    with no solar regime credits none at all: neither names one."""
    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(energy=energy, injection=InjectionRates(current=0.05))
    hour = (
        dt_util.start_of_local_day(datetime(2026, 1, 6)) + timedelta(hours=13)
    ).astimezone(UTC)
    kwh = {"sensor.cons_total": 3.0, "sensor.inj_total": 8.0}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {hour: kwh[entity_id]} if entity_id in kwh else {}

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {date(2026, 1, 6): kwh[entity_id]} if entity_id in kwh else {}

    entry = _entry(
        supplier="test",
        contract="test",
        meter="dynamic" if isinstance(energy, DynamicRates) else "mono",
        solar_regime=regime,
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    breakdown: dict[str, float] = {}
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots={hour: 0.10},
            breakdown=breakdown,
        )
    assert cost is not None
    assert breakdown["consumption_ytd_kwh"] == pytest.approx(3.0)
    assert "injection_credit_ytd_eur" not in breakdown


async def test_year_cost_spot_injection_credited_on_needs_hourly_path(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A spot-indexed-injection contract (Cociter Variable) that also
    takes the needs_hourly path -- here via DSO Impact mode -- must still
    get its per-hour spot-replayed injection credit, not silently drop it
    as the daily-only credit would."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        contract="cociter_variable",
        energy=VariableRates(current=0.16),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                distribution_pic=0.10,
                distribution_medium=0.07,
                distribution_eco=0.03,
            )
        },
        injection=InjectionRates(factor=0.9, base=-0.01, current=None),
        source_url="test://cv",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "dso_tariff_mode": "impact",  # -> needs_hourly path
            "solar_regime": "injection",
            "consumption_kwh": "sensor.cons_total",
            "injection_kwh": "sensor.inj_total",
        },
    )
    inj_hour = dt_util.start_of_local_day(datetime(2026, 1, 6)).astimezone(
        UTC
    ) + timedelta(hours=13)

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return {inj_hour: 0.0}
        return {inj_hour: 4.0} if entity_id == "sensor.inj_total" else {}

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots={inj_hour: 0.10},
        )
    # Nothing drawn; pure injection credit 4 * (0.9*0.10 - 0.01) = 0.32,
    # so the YTD is -0.32 (a net credit). Without the needs_hourly fix it
    # would be 0.0 (credit dropped).
    assert cost == pytest.approx(-(4.0 * (0.9 * 0.10 - 0.01)))


async def test_year_cost_dynamic_falls_back_to_fees_when_no_spots(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When the historical-spots cache is empty (cold start, ENTSO-E
    fetch failed entirely), the dynamic YTD must still produce the
    fees-only floor rather than crashing or returning None."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        contract="test_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0, yearly_fixed_fee=120.0),
        source_url="test://dyn",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons_total",
        },
    )

    async def _fake_hourly(
        _hass: object, _entity: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return {}

    today = dt_util.now().date()
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots={},
        )
    # Fees-only floor: yearly_fixed_fee=120 pro-rated by elapsed
    # fraction of year. Within a EUR rounding tolerance.
    assert cost is not None
    assert cost == pytest.approx(120.0 * _year_fraction(today), abs=0.01)


async def test_year_cost_bills_network_and_taxes_for_an_hour_with_no_spot(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An hour the spot cache cannot price keeps its network and tax legs.

    Those two are known from the month's snapshot and do not depend on the
    day-ahead price, so dropping the hour whole understated the bill by far
    more than the energy it could not resolve: on the stub overlay the
    non-energy legs are 0,1665 of a 0,3665 EUR/kWh all-in rate."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        contract="test_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0),
        source_url="test://dyn",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons_total",
            "dso_tariff_mode": "bi_horaire",
        },
    )
    priced = datetime(2026, 1, 6, 13, 0, tzinfo=UTC)
    unpriced = datetime(2026, 1, 7, 13, 0, tzinfo=UTC)

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return {priced: 1.0, unpriced: 1.0}
        return {}

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots={priced: 0.20},
        )
    overlay = 0.10 + 0.0145 + 0.052  # distribution + transport + taxes
    # The priced hour bills energy + overlay; the unpriced one bills the
    # overlay alone rather than nothing at all.
    assert cost == pytest.approx((0.20 + overlay) + overlay)


async def test_year_cost_spot_monthly_bills_overlay_for_an_uncached_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Same rule on the spot-monthly path, where a whole month goes at once.

    ``_month_mean`` returns None for a month with no cached hours, which used
    to discard every hour of it. energie.be Variabel and the Mega groepsaankoop
    both bill this way, and a fresh entry fetching a year of ENTSO-E hits it."""

    freezer.move_to("2026-03-15 12:00:00+01:00")
    snap = make_snapshot(
        contract="test_spot_monthly",
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        source_url="test://sm",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_spot_monthly",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons_total",
            "dso_tariff_mode": "bi_horaire",
        },
    )
    jan = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    feb = datetime(2026, 2, 15, 12, 0, tzinfo=UTC)

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return {jan: 1.0, feb: 1.0}
        return {}

    # February fully cached (the coverage gate must be satisfied for its mean
    # to be billable); January absent entirely.
    feb_spots = {
        datetime(2026, 2, 1, 0, 0, tzinfo=UTC) + timedelta(hours=h): 0.20
        for h in range(28 * 24)
    }
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=feb_spots,
        )
    overlay = 0.10 + 0.0145 + 0.052
    assert cost == pytest.approx((0.20 + overlay) + overlay)


async def test_year_cost_hourly_path_reports_spot_coverage(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The hourly path must say how much of the window it could price.

    A YTD that is low because the spot cache is thin is indistinguishable
    from a correct low one, and this path used to publish no diagnostics at
    all -- so the contracts that CAN under-report were the ones with nothing
    to inspect."""

    freezer.move_to("2026-05-15 12:00:00+02:00")
    snap = make_snapshot(
        contract="test_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0),
        source_url="test://dyn",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons_total",
            "dso_tariff_mode": "bi_horaire",
        },
    )
    priced = datetime(2026, 1, 6, 13, 0, tzinfo=UTC)
    unpriced = datetime(2026, 1, 7, 13, 0, tzinfo=UTC)

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return {priced: 1.0, unpriced: 2.0}
        return {}

    diag: dict[str, float] = {}
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots={priced: 0.20},
            breakdown=diag,
        )
    assert diag["hours_seen"] == 2.0
    assert diag["hours_priced"] == 1.0
    assert diag["consumption_ytd_kwh"] == pytest.approx(3.0)
    # Reported on this path too, not just the static one.
    assert "fees_ytd_eur" in diag


@pytest.mark.parametrize("billed", ["energy", "feed-in"])
async def test_a_year_walked_by_the_hour_hands_the_event_loop_its_turns(
    hass: HomeAssistant, freezer: Any, billed: str
) -> None:
    """Once the months' cards are cached the walk waits for nothing, and held
    Home Assistant still for a year of hours: 0,5 to 0,9 s on a Raspberry Pi
    on every tick, and once per contract billed on the spot in a ranking."""
    import asyncio

    freezer.move_to("2026-02-10 12:00:00+01:00")
    snap = make_snapshot(
        contract="test_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0)
        if billed == "energy"
        else FixedRates(single=0.1),
        injection=InjectionRates(factor=0.9, base=-0.01, current=None),
    )
    entry = _entry(
        contract="test_dynamic",
        solar_regime="injection",
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    first = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    hours = [first + timedelta(hours=h) for h in range(40 * 24)]
    days = [date(2026, 1, 1) + timedelta(days=d) for d in range(40)]
    turns = 0

    async def ticking() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    task = hass.async_create_task(ticking())
    with (
        patch.object(
            energy_meters,
            "_recorder_hourly_kwh",
            AsyncMock(side_effect=lambda *_a: dict.fromkeys(hours, 0.5)),
        ),
        patch.object(
            energy_meters,
            "_recorder_daily_kwh",
            AsyncMock(side_effect=lambda *_a: dict.fromkeys(days, 12.0)),
        ),
    ):
        before = turns
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=dict.fromkeys(hours, 0.1),
        )
    task.cancel()
    assert turns - before >= 39


async def test_the_two_metered_sides_are_sorted_on_turns_of_their_own(
    hass: HomeAssistant,
) -> None:
    """Each sorts a year of hours into days, which waits on nothing."""
    import asyncio

    events: list[str] = []

    async def read(
        _hass: Any, _entry: Any, side: str, *_a: Any
    ) -> meter_hourly.MeteredHours:
        events.append(side)
        return meter_hourly.MeteredHours({}, ())

    async def other() -> None:
        events.append("home assistant")

    entry = _entry(solar_regime="injection")
    with patch.object(meter_hourly, "_metered_hourly_kwh", read):
        task = asyncio.ensure_future(other())
        await meter_hourly._metered_sides(
            hass, entry, date(2026, 1, 1), date(2026, 1, 2)
        )
        await task
    assert events == ["consumption", "home assistant", "injection"]


@pytest.mark.parametrize(
    ("injection", "index", "days"),
    [
        # A typed formula of the month's index and no day-ahead to work it at.
        ({"month_indexed": True}, False, 2.0),
        ({"month_indexed": True}, True, None),
        # A figure to fall back on, no formula to bill, or a price per hour,
        # which the hours count.
        ({"month_indexed": True, "current": 0.04}, False, None),
        (None, False, None),
        ({}, False, None),
    ],
)
async def test_the_day_walk_counts_the_days_exported_for_nothing(
    hass: HomeAssistant,
    freezer: Any,
    injection: dict[str, Any] | None,
    index: bool,
    days: float | None,
) -> None:
    """A custom fixed contract with a monthly feed-in formula billed its whole
    export at nothing without a day-ahead source, and no count said so."""
    freezer.move_to("2026-01-04 12:00:00+01:00")
    leg = None
    if injection is not None:
        leg = InjectionRates(
            **{"factor": 0.8, "base": -0.005, "current": None} | injection
        )
    snap = make_snapshot(energy=FixedRates(single=0.1), injection=leg)
    entry = _entry(
        contract=snap.contract,
        solar_regime="injection",
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    metered = {
        "sensor.cons_total": {date(2026, 1, d): 10.0 for d in (1, 2, 3)},
        # Nothing exported on the second day.
        "sensor.inj_total": {date(2026, 1, d): 4.0 * (d != 2) for d in (1, 2, 3)},
    }
    first = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    hours = {first + timedelta(hours=h): 0.1 for h in range(4 * 24)}
    walked: dict[str, float] = {}
    with (
        patch.object(
            energy_meters,
            "_recorder_daily_kwh",
            AsyncMock(side_effect=lambda _h, sensor, *_a: dict(metered[sensor])),
        ),
        patch.object(energy_meters, "_recorder_hourly_kwh", AsyncMock(return_value={})),
    ):
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=hours if index else {},
            breakdown=walked,
        )
    assert walked["days_priced"] == 3.0
    assert walked.get("injection_days_uncredited") == days


async def test_year_cost_rejects_a_thinly_cached_closed_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A closed month cached too thinly must not price its every hour.

    ``_month_mean`` applies the mean of whatever is cached to the whole month,
    so one cheap January hour used to bill all of January at that rate -- a
    confident wrong number. Below the coverage floor the month falls through
    to the network-and-taxes path instead, which bills what is known."""

    freezer.move_to("2026-03-15 12:00:00+01:00")
    snap = make_snapshot(
        contract="test_spot_monthly",
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        source_url="test://sm",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test_spot_monthly",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons_total",
            "dso_tariff_mode": "bi_horaire",
        },
    )
    billed = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return {billed: 1.0}
        return {}

    # One cached January hour, far below 0.8 * 31 * 24.
    thin = {datetime(2026, 1, 2, 3, 0, tzinfo=UTC): 0.01}
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=thin,
        )
    overlay = 0.10 + 0.0145 + 0.052
    # Not 0.01 + overlay: the sparse mean is refused rather than believed.
    assert cost == pytest.approx(overlay)


def test_covered_month_mean_trusts_the_running_month(freezer: Any) -> None:
    """The current month is partial by definition, so it keeps its mean.

    Gating it on coverage would leave a fresh entry with no energy price at
    all for the month it is actually living in."""

    freezer.move_to("2026-03-15 12:00:00+01:00")
    today = dt_util.now().date()
    bucket = _bucket_by_local_month({datetime(2026, 3, 2, 3, 0, tzinfo=UTC): 0.05})
    # One hour of March, the running month: trusted.
    assert _covered_month_mean(bucket, 2026, 3, today) == pytest.approx(0.05)
    # The same sparseness in closed February: refused.
    feb = _bucket_by_local_month({datetime(2026, 2, 2, 3, 0, tzinfo=UTC): 0.05})
    assert _covered_month_mean(feb, 2026, 2, today) is None


def test_energy_kind_handles_tou() -> None:
    """Regression for Round-2 Bug 1: TimeOfUseRates was missing from the
    energy-kind classifier so persistence raised TypeError on TOU."""
    assert (
        _energy_kind(TimeOfUseRates(peak=0.30, transition=0.20, offpeak=0.10)) == "tou"
    )


def test_snapshot_round_trip_for_tou_contract() -> None:
    """A TOU snapshot must serialize and deserialize without raising,
    so HA's Store can persist last-known prices for SmartFlex /
    Empower Flextime users."""
    snap = make_snapshot(
        supplier="luminus",
        contract="smartflex",
        energy=TimeOfUseRates(peak=0.30, transition=0.20, offpeak=0.10),
        source_url="test://tou",
    )
    fetched_at = datetime(2026, 4, 29, 12, 0, tzinfo=UTC)
    payload = _snapshot_to_dict(snap, fetched_at, probe_key="abc")
    restored = _snapshot_from_dict(payload)
    assert isinstance(restored.energy, TimeOfUseRates)
    assert restored.energy.peak == pytest.approx(0.30)
    assert restored.energy.transition == pytest.approx(0.20)
    assert restored.energy.offpeak == pytest.approx(0.10)


def test_a_cache_from_an_older_schema_is_discarded() -> None:
    """The persisted snapshot holds the card AS PARSED, and the probe path has
    no TTL, so an extractor fix reaches an existing entry only when its
    supplier republishes -- up to a month later -- unless the schema version
    moves with it.

    This is the trap 0.11.37 fell into: three extractor value fixes shipped
    against an unchanged version 17, so Ecopower / Mega / Bolt entries kept
    serving the pre-fix figures after upgrading. Any change to what an
    extractor produces must bump the constant; a change to how a stored card
    is priced (apply_vat, resolve_excise_band) need not, since those run on
    load."""
    snap = make_snapshot(supplier="ecopower", contract="ecopower_burgerstroom")
    payload = _snapshot_to_dict(
        snap, datetime(2026, 8, 1, tzinfo=UTC), probe_key="unchanged"
    )
    assert payload["_schema_version"] == _SNAPSHOT_SCHEMA_VERSION

    stale = {**payload, "_schema_version": _SNAPSHOT_SCHEMA_VERSION - 1}
    with pytest.raises(ValueError, match="older than the running integration"):
        _snapshot_from_dict(stale)

    # The current version must of course still round-trip.
    assert _snapshot_from_dict(payload).supplier == "ecopower"


def test_a_cache_written_before_the_trevion_unit_fix_is_discarded() -> None:
    """0.22.1 put the missing factor of ten back into Trevion's dynamic and
    monthly formulas and left the schema at 59, so an entry set up on 0.21.0
    or 0.22.0 kept serving the tenth-of-the-card price out of its own store:
    Trevion's probe is a HEAD on its listing page, which a release does not
    move, and the gate refuses only an older schema. Those blobs carry 59."""
    payload = _snapshot_to_dict(
        make_snapshot(supplier="trevion", contract="groene_energie_dynamisch"),
        datetime(2026, 9, 14, tzinfo=UTC),
        probe_key="listing-unchanged",
    )
    stale = {**payload, "_schema_version": 59}
    with pytest.raises(ValueError, match="older than the running integration"):
        _snapshot_from_dict(stale)


async def test_ytd_static_fees_honours_meter_override(hass: HomeAssistant) -> None:
    # The compare flow can override the meter; the YTD fixed fee must then
    # be billed at the override meter, not the entry meter, so an
    # exclusive-night override picks the exclusive-night yearly fee.
    snap = make_snapshot(
        energy=VariableRates(
            current=0.16,
            yearly_fixed_fee=85.0,
            yearly_fixed_fee_exclusive_night=35.04,
        ),
        dsos={},
    )
    entry = MockConfigEntry(domain=DOMAIN, data={"meter": "mono", "dso": ""})

    async def _fake_walk(*_a: Any, **_k: Any):
        # One full-year month-equivalent: days_in_ytd == days_in_year, so
        # the fee accrues in full.
        yield snap, date(2026, 1, 1), 365, 365

    with patch(
        "custom_components.be_electricity_prices.ytd_legs._walk_ytd_months",
        new=_fake_walk,
    ):
        fee_entry = await _ytd_static_fees(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            entry,
            date(2026, 12, 31),
            window_start=date(2026, 1, 1),
        )
        fee_override = await _ytd_static_fees(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            entry,
            date(2026, 12, 31),
            meter="exclusive_night",
            window_start=date(2026, 1, 1),
        )
    assert fee_entry.total == pytest.approx(85.0)
    assert fee_override.total == pytest.approx(35.04)
    # The supplier's share follows the same meter. A welcome credit is capped
    # against it, so an exclusive-night override that kept the standard
    # abonnement here would cap the credit against a charge the entry is not
    # billed. This snapshot carries no energy fund or network fixed term, so
    # the two figures coincide; what is pinned is that they move together.
    assert fee_entry.supplier_fee == pytest.approx(85.0)
    assert fee_override.supplier_fee == pytest.approx(35.04)


# ---- ytd_window_start (issue #84) ---------------------------------------------


def test_ytd_window_starts_at_jan_1_unless_the_entry_opted_out() -> None:
    """The option is off for every entry that predates it, and the key is
    simply absent there, so the default has to be 1 January without the entry
    carrying anything at all. A start date on its own must not move the window
    either: it is read for the signing-month card, and re-pricing a year on the
    strength of it would move the bill for people who never asked."""
    from custom_components.be_electricity_prices.cohort import ytd_window_start

    today = date(2026, 9, 3)
    jan1 = date(2026, 1, 1)

    assert ytd_window_start(MockConfigEntry(domain=DOMAIN, data={}), today) == jan1
    dated = MockConfigEntry(domain=DOMAIN, data={"contract_start_date": "2026-06-30"})
    assert ytd_window_start(dated, today) == jan1
    flag_only = MockConfigEntry(domain=DOMAIN, data={"ytd_from_contract_start": True})
    assert ytd_window_start(flag_only, today) == jan1


def test_ytd_window_starts_at_the_contract_date_but_never_leaves_the_year() -> None:
    """Opted in, the window starts at the contract start date.

    Clamped to 1 January though: the sensor is a TOTAL whose last_reset the
    recorder uses to bucket one period per calendar year, and a window reaching
    into a previous year would have the compiler see a reset that never
    happened and add a year's reading on top. So a contract signed in an
    earlier year bills from 1 January exactly as it does today, and the option
    only ever changes the contract's first calendar year.
    """
    from custom_components.be_electricity_prices.cohort import ytd_window_start

    opted_in = MockConfigEntry(
        domain=DOMAIN,
        data={"contract_start_date": "2026-06-30", "ytd_from_contract_start": True},
    )
    assert ytd_window_start(opted_in, date(2026, 9, 3)) == date(2026, 6, 30)
    # Same entry, next year: back to 1 January.
    assert ytd_window_start(opted_in, date(2027, 2, 1)) == date(2027, 1, 1)

    # A date in an earlier year never reaches back either.
    old = MockConfigEntry(
        domain=DOMAIN,
        data={"contract_start_date": "2019-03-04", "ytd_from_contract_start": True},
    )
    assert ytd_window_start(old, date(2026, 9, 3)) == date(2026, 1, 1)


async def test_ytd_fees_prorate_over_the_contract_window(hass: HomeAssistant) -> None:
    """A contract signed on 30 June must not bill twelve months of standing
    charges against six months of energy. The month walk starts at the window,
    so the first month counts only the days from the start date onwards and
    every fee this feeds prorates over the days the contract actually covers.
    """
    snap = make_snapshot(
        energy=VariableRates(current=0.16, yearly_fixed_fee=365.0), dsos={}
    )
    base = {"meter": "mono", "dso": "", "contract": "x", "region": ""}
    from_jan = MockConfigEntry(domain=DOMAIN, data=dict(base))
    from_contract = MockConfigEntry(
        domain=DOMAIN,
        data={
            **base,
            "contract_start_date": "2026-07-01",
            "ytd_from_contract_start": True,
        },
    )

    async def _snap_for_month(*_a: Any, **_k: Any) -> Any:
        return snap

    # Each entry bills from its OWN window, which is the whole point here: the
    # second one opted into billing from its contract start date, so a blanket
    # 1 January would prorate twelve months of standing charges over six months
    # of energy, the very thing the option exists to stop.
    from custom_components.be_electricity_prices.cohort import ytd_window_start

    end = date(2026, 12, 31)
    with patch(
        "custom_components.be_electricity_prices.ytd_legs"
        "._effective_snapshot_for_month",
        new=_snap_for_month,
    ):
        whole_year = await _ytd_static_fees(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            from_jan,
            end,
            window_start=ytd_window_start(from_jan, end),
        )
        half_year = await _ytd_static_fees(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            from_contract,
            end,
            window_start=ytd_window_start(from_contract, end),
        )
    # 365 EUR/year at 1 EUR/day: the full year, then 1 July to 31 December.
    assert whole_year.total == pytest.approx(365.0)
    assert half_year.total == pytest.approx(184.0)


async def test_a_leap_years_fees_add_up_to_one_year(hass: HomeAssistant) -> None:
    """2028 billed whole: its 366 days come to one year of the 366 EUR fee,
    not a day more."""
    snap = make_snapshot(
        energy=VariableRates(current=0.16, yearly_fixed_fee=366.0), dsos={}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data={"meter": "mono", "dso": "", "contract": "x", "region": ""}
    )

    async def _snap_for_month(*_a: Any, **_k: Any) -> Any:
        return snap

    end = date(2028, 12, 31)
    with patch(
        "custom_components.be_electricity_prices.ytd_legs"
        "._effective_snapshot_for_month",
        new=_snap_for_month,
    ):
        fees = await _ytd_static_fees(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            entry,
            end,
            window_start=date(2028, 1, 1),
        )
    assert fees.total == pytest.approx(366.0)


async def test_fees_across_new_year_take_each_years_length(
    hass: HomeAssistant,
) -> None:
    """A bill from February 2024 to January 2025: 2024's months on its
    366 days, January 2025 on 365, the same as each year billed apart."""
    snap = make_snapshot(
        energy=VariableRates(current=0.16, yearly_fixed_fee=366.0), dsos={}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data={"meter": "mono", "dso": "", "contract": "x", "region": ""}
    )

    async def _snap_for_month(*_a: Any, **_k: Any) -> Any:
        return snap

    async def fees(first: date, last: date) -> float:
        got = await _ytd_static_fees(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            entry,
            last,
            window_start=first,
        )
        return got.total

    with patch(
        "custom_components.be_electricity_prices.ytd_legs"
        "._effective_snapshot_for_month",
        new=_snap_for_month,
    ):
        whole = await fees(date(2024, 2, 1), date(2025, 1, 31))
        split = await fees(date(2024, 2, 1), date(2024, 12, 31)) + await fees(
            date(2025, 1, 1), date(2025, 1, 31)
        )
    assert split == pytest.approx(335.0 + 31.0 * 366.0 / 365.0)
    assert whole == pytest.approx(split)


async def test_the_ytd_attributes_describe_the_window_they_bill(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The coverage pair and the kWh totals have to span the billed window.

    Both anchors stayed on 1 January when the window became configurable, and
    they fail in opposite directions. The static branch read the meter from
    1 January and summed all of it into consumption_ytd_kwh beside a cost that
    covered only the window, so the sensor implied 0,147 EUR/kWh on a card
    charging 0,18. The hourly branch counted hours_seen over the window and
    hours_elapsed over the year, which the README tells the reader means the
    recorder has lost hundreds of hours and will not heal on its own.

    The invariant that catches both: cost and consumption must describe the
    same period, so the rate they imply cannot move with the window.
    """
    freezer.move_to("2026-09-03 12:00:00+02:00")
    snap = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=65.0),
        taxes=TaxOverlay(
            federal_excise=0.0, energy_contribution=0.0, energy_fund_eur_per_month=2.5
        ),
    )
    base = {
        "supplier": "test",
        "contract": "test",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "solar_regime": "none",
        "consumption_kwh": "sensor.cons",
    }

    async def _one_kwh_a_day(
        _hass: Any, _eid: str, start: date, end: date
    ) -> dict[date, float]:
        out: dict[date, float] = {}
        day = start
        while day <= end:
            out[day] = 1.0
            day = date.fromordinal(day.toordinal() + 1)
        return out

    rates: list[float] = []
    for extra in (
        {},
        {"contract_start_date": "2026-07-01", "ytd_from_contract_start": True},
    ):
        bd: dict[str, float] = {}
        with patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
            _one_kwh_a_day,
        ):
            cost = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                _stub_extractor(),
                snap,
                MockConfigEntry(domain=DOMAIN, data={**base, **extra}),
                breakdown=bd,
            )
        # Every figure spans the same window as the cost.
        assert cost is not None
        assert bd["days_seen"] == bd["days_elapsed"]
        assert bd["consumption_ytd_kwh"] == bd["days_seen"]
        rates.append(cost / bd["consumption_ytd_kwh"])

    assert rates[0] == pytest.approx(rates[1]), (
        "the rate the attributes imply must not move with the billing window"
    )
    # And the two windows really are different, or the check above is vacuous.
    assert rates[0] > 0


def test_a_running_cost_keeps_its_period_across_the_boundary() -> None:
    """At 00:00:00 on the 1st the hourly push rewrites the last tick's
    figure, and the refresh that recomputes it comes up to a minute later.
    last_reset was read off the clock when the state was written, so for that
    minute last month's total was published under this month's reset, and if
    the refresh then failed that was the new period's only reading. It is now
    the reset the figure was computed with."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices import sensor
    from custom_components.be_electricity_prices.coordinator_data import (
        CoordinatorData,
    )
    from custom_components.be_electricity_prices.sensor import BePriceSensor

    brussels = ZoneInfo("Europe/Brussels")
    september = datetime(2026, 9, 1, tzinfo=brussels)
    coordinator = MagicMock()
    coordinator.entry = MockConfigEntry(domain=DOMAIN, data={})
    coordinator.data = CoordinatorData(
        current_month_cost_eur=118.73, current_month_cost_reset=september
    )
    coordinator.last_update_success = True
    every = (
        *sensor.SENSORS,
        *sensor.PROSUMER_SENSORS,
        *sensor.INJECTION_SENSORS,
        *sensor.FEE_SENSORS,
        *sensor.CAPACITY_SENSORS,
    )
    entity = BePriceSensor(
        coordinator, next(d for d in every if d.key == "current_month_cost")
    )
    with patch(
        "homeassistant.util.dt.now",
        return_value=datetime(2026, 10, 1, 0, 0, tzinfo=brussels),
    ):
        assert entity.native_value == pytest.approx(118.73)
        assert entity.last_reset == september


def test_the_sensor_and_the_backfill_resolve_the_same_reset() -> None:
    """The load-bearing invariant of the whole option.

    The backfill tells a recorded row of this cycle from one of the cycle
    before by a reset, and the sensor publishes one, which the cost compiler
    reads: if they disagree, a row of one cycle is joined as one of the other
    and the imported year lands a whole bill off the live chain. That was
    already true when both were 1 January; making the instant per-entry is
    exactly the kind of change that lets them drift, so pin that both sides
    go through the one function.
    """
    import inspect

    from custom_components.be_electricity_prices import backfill, sensor
    from custom_components.be_electricity_prices.coordinator_data import (
        ytd_window_reset,
    )

    every = (
        *sensor.SENSORS,
        *sensor.PROSUMER_SENSORS,
        *sensor.INJECTION_SENSORS,
        *sensor.FEE_SENSORS,
        *sensor.CAPACITY_SENSORS,
    )
    desc = next(d for d in every if d.key == "current_year_cost")
    # The sensor publishes the reset the tick baked beside the figure, and the
    # tick bakes it through the window helper, as the backfill does
    # (test_the_tick_bakes_each_cost_sensor_its_own_reset runs the tick).
    from custom_components.be_electricity_prices.coordinator_data import (
        CoordinatorData,
    )

    baked = datetime(2026, 1, 1, tzinfo=ZoneInfo("Europe/Brussels"))
    assert desc.last_reset_fn is not None
    assert desc.last_reset_fn(CoordinatorData(current_year_cost_reset=baked)) == baked
    source = inspect.getsource(backfill._backfill_cost_sensor)
    assert "ytd_window_reset(entry," in source, (
        "the backfill must resolve the reset through the same helper"
    )

    # And the answer moves with the entry, which is the part that is new.
    opted_out = MockConfigEntry(domain=DOMAIN, data={})
    opted_in = MockConfigEntry(
        domain=DOMAIN,
        data={"contract_start_date": "2026-06-30", "ytd_from_contract_start": True},
    )
    brussels = ZoneInfo("Europe/Brussels")
    when = datetime(2026, 9, 3, 14, 30, tzinfo=brussels)
    assert ytd_window_reset(opted_out, when) == datetime(
        2026, 1, 1, 0, 0, tzinfo=brussels
    )
    assert ytd_window_reset(opted_in, when) == datetime(
        2026, 6, 30, 0, 0, tzinfo=brussels
    )


def test_brussels_osp_fee_selects_configured_tier() -> None:
    from custom_components.be_electricity_prices.fees import (
        _brussels_osp_fee,
    )
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    overlay = DsoOverlay(
        distribution_single=0.10,
        transport=0.02,
        brussels_osp_by_tier={
            "le1_44": 0.0,
            "le6": 13.36,
            "le9_6": 21.37,
            "le13": 26.71,
        },
    )

    def _entry(tier: str | None = None) -> MockConfigEntry:
        return MockConfigEntry(
            domain=DOMAIN, data={"connection_kva_tier": tier} if tier else {}
        )

    assert _brussels_osp_fee(overlay, _entry("le9_6")) == pytest.approx(21.37)
    # Existing entries without the field bill the default 1.44-6.00 kVA tier.
    assert _brussels_osp_fee(overlay, _entry()) == pytest.approx(13.36)
    # An overlay with no OSP table (non-Brussels) bills nothing.
    plain = DsoOverlay(distribution_single=0.1, transport=0.0)
    assert _brussels_osp_fee(plain, _entry("le13")) == 0.0


# ---- quarter-hourly spot caches in the YTD replay ---------------------------


def _projection_entry(**overrides: object) -> MockConfigEntry:
    base: dict[str, object] = {
        "supplier": "test",
        "contract": "test",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "solar_regime": "none",
        "consumption_kwh": "sensor.cons",
    }
    base.update(overrides)
    # A None override drops the key: entry.data is a mappingproxy on a real
    # entry, so "no meter wired" has to be built rather than deleted.
    return MockConfigEntry(
        domain=DOMAIN, data={k: v for k, v in base.items() if v is not None}
    )


def _daily(per_day: float, inj_per_day: float = 0.0) -> Any:
    """Recorder fake returning a flat kWh/day over whatever window is asked."""

    async def _fake(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        per = {"sensor.cons": per_day, "sensor.inj": inj_per_day}.get(entity_id)
        if per is None:
            return {}
        days = (end - start).days + 1
        return {start + timedelta(days=i): per for i in range(days)}

    return _fake


async def _project(hass: HomeAssistant, entry: Any, fake: Any, **kw: Any) -> Any:
    diag: dict[str, Any] = {}
    hourly = kw.pop("hourly", None)
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=fake),
        patch.object(
            energy_meters,
            "_recorder_hourly_kwh",
            new=hourly or energy_meters._recorder_hourly_kwh,
        ),
    ):
        got = await _compute_projected_year_cost(
            hass,
            entry,
            kw.pop("snapshot", None) or _yearly_snapshot(),
            kw.pop("priced", None) or _yearly_snapshot(),
            billed_peak_kw=0.0,
            today=dt_util.now().date(),
            breakdown=diag,
            **kw,
        )
    return got, diag


async def test_projection_bills_the_cohort_yearly_fee_not_todays(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A signing-cohort entry must be projected entirely on its own card.

    The supplier's yearly fixed fee rides on the energy leg, which is exactly
    what the cohort splice replaces, so taking the per-kWh rate from the
    spliced card and the fee from today's put this figure half on one vintage
    and half on the other. It was the only full-year path doing that: the
    year-to-date walk and the compare page both bill the cohort fee, so the
    same entry showed two full-year numbers that disagreed by the difference
    between what the user signed and what a new customer is offered."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    signed = replace(
        _yearly_snapshot(),
        energy=FixedRates(single=0.18, peak=0.20, offpeak=0.16, yearly_fixed_fee=0.0),
    )
    todays = replace(
        _yearly_snapshot(),
        energy=FixedRates(single=0.18, peak=0.20, offpeak=0.16, yearly_fixed_fee=100.0),
    )
    got, _ = await _project(
        hass,
        _projection_entry(),
        _daily(10.0),
        snapshot=todays,
        priced=signed,
    )
    control, _ = await _project(
        hass,
        _projection_entry(),
        _daily(10.0),
        snapshot=signed,
        priced=signed,
    )
    assert got is not None and control is not None
    # Both bill the signed 0 EUR fee. Reading it off today's card instead
    # added its 100 EUR to a contract the user is not on.
    assert got == pytest.approx(control)


async def test_projection_prices_a_full_year_at_todays_tariffs(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A measured year is billed as a whole year, not as elapsed plus rest."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    got, diag = await _project(hass, _projection_entry(), _daily(10.0))
    assert got is not None
    assert diag["annual_kwh"] == pytest.approx(3650.0, abs=1.0)
    # 3650 kWh at the stub's 0.3665 all-in, no fees on the stub snapshot.
    assert got == pytest.approx(3650.0 * 0.3765, rel=0.01)


async def test_projection_does_not_decay_across_the_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The headline figure must not fall as the year runs.

    Composing this as current_year_cost plus a priced remainder did exactly
    that whenever the two legs did not measure the same thing. With no meter
    wired, the running bill is the fees-only floor while the remainder was
    priced off the household default, so the sensor slid from a plausible
    January figure to the bare fees floor in December. Pricing a whole year in
    one pass is what makes it stable."""

    entry = _projection_entry(consumption_kwh=None)
    seen = []
    for when in ("2026-02-01", "2026-07-01", "2026-12-20"):
        freezer.move_to(f"{when} 12:00:00+01:00")
        got, diag = await _project(hass, entry, _daily(10.0))
        seen.append(got)
        assert "default" in diag["volume_basis"]
    assert seen[0] is not None
    # Same number on every date, to the cent.
    assert seen[1] == pytest.approx(seen[0], abs=0.01)
    assert seen[2] == pytest.approx(seen[0], abs=0.01)

    # And on the METERED path, which the earlier version of this test never
    # exercised. A blended implementation decays here too, just less sharply,
    # because the elapsed leg is real while the remainder is annualised.
    metered = _projection_entry()
    seen_m = []
    for when in ("2026-02-01", "2026-07-01", "2026-12-20"):
        freezer.move_to(f"{when} 12:00:00+01:00")
        got, diag = await _project(hass, metered, _daily(10.0))
        seen_m.append(got)
        assert "measured" in diag["volume_basis"]
    assert seen_m[0] is not None
    assert seen_m[1] == pytest.approx(seen_m[0], abs=0.01)
    assert seen_m[2] == pytest.approx(seen_m[0], abs=0.01)


async def test_projection_uses_the_default_volume_without_a_meter(
    hass: HomeAssistant, freezer: Any
) -> None:
    """No meter wired still yields a typical-household figure, labelled."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    entry = _projection_entry(consumption_kwh=None)
    got, diag = await _project(hass, entry, _daily(10.0))
    assert diag["annual_kwh"] == pytest.approx(3500.0)
    assert "wire a kWh sensor" in diag["volume_basis"]
    assert got == pytest.approx(3500.0 * 0.3765, rel=0.01)


@pytest.mark.parametrize(
    "energy",
    [DynamicRates(factor=1.0, base=0.0), SpotMonthlyRates(factor=1.0, base=0.0)],
)
async def test_projection_refuses_a_spot_priced_contract(
    hass: HomeAssistant, freezer: Any, energy: Any
) -> None:
    """A leg carried as a formula over an index nobody has yet reports no value.

    Both snapshots carry the same energy here, so this is a genuinely
    spot-priced card rather than a signing-cohort re-price."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    snap = replace(_yearly_snapshot(), energy=energy)
    got, diag = await _project(
        hass, _projection_entry(), _daily(10.0), snapshot=snap, priced=snap
    )
    assert got is None
    assert diag["energy_basis"].endswith(
        "no forward price exists"
        if isinstance(energy, DynamicRates)
        else "this month's is not known yet"
    )


@pytest.mark.parametrize("spliced", [False, True])
async def test_projection_holds_this_months_index_on_a_month_indexed_leg(
    hass: HomeAssistant, freezer: Any, spliced: bool
) -> None:
    """The running month's index, held for the year the way a variable card's
    printed rate is: the card as priced, the ENTSO-E key's re-price and the
    signing cohort's alike. Each extra unit of index costs the year's kWh at
    the leg's factor."""
    freezer.move_to("2026-07-01 12:00:00+02:00")
    leg = replace(_yearly_snapshot(), energy=SpotMonthlyRates(factor=1.1, base=0.02))
    card = (
        replace(_yearly_snapshot(), energy=VariableRates(current=0.18))
        if spliced
        else leg
    )

    async def at(index: float | None) -> tuple[float | None, dict[str, Any]]:
        return await _project(
            hass,
            _projection_entry(api_key="KEY"),
            _daily(10.0),
            snapshot=card,
            priced=leg,
            energy_index=index,
        )

    low, diag = await at(0.05)
    high, _ = await at(0.15)
    assert low is not None and high is not None
    assert diag["energy_basis"] == "this month's index, held for a full year"
    assert high - low == pytest.approx(3650.0 * 1.1 * 0.10)
    none, diag = await at(None)
    assert none is None
    assert diag["energy_basis"].endswith("this month's is not known yet")


async def test_projection_names_the_quarter_on_a_quarter_indexed_leg(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Bolt's variable cards are re-priced on the delivery quarter's index, so
    the basis names the quarter where it names the month on every other."""
    freezer.move_to("2026-07-01 12:00:00+02:00")
    card = replace(_yearly_snapshot(), energy=VariableRates(current=0.18))
    leg = replace(
        _yearly_snapshot(),
        energy=SpotMonthlyRates(factor=1.1, base=0.02, quarter_indexed=True),
    )

    async def at(index: float | None) -> dict[str, Any]:
        _, diag = await _project(
            hass,
            _projection_entry(api_key="KEY"),
            _daily(10.0),
            snapshot=card,
            priced=leg,
            energy_index=index,
        )
        return diag

    assert (await at(0.05))["energy_basis"] == (
        "this quarter's index, held for a full year"
    )
    assert (await at(None))["energy_basis"].endswith(
        "each quarter's Belpex index, as the supplier bills it, and this "
        "quarter's is not known yet"
    )


def test_a_leg_settled_on_its_index_is_priced_without_a_spot() -> None:
    """The month's settled index is that month's price; a spot handed in still
    wins, and a leg with neither has no price."""
    when = datetime(2026, 7, 1, 12, tzinfo=UTC)
    leg = SpotMonthlyRates(factor=1.1, base=0.02, index_realised=0.09)
    assert energy_eur_per_kwh(leg, when, None) == pytest.approx(1.1 * 0.09 + 0.02)
    assert energy_eur_per_kwh(leg, when, 0.05) == pytest.approx(1.1 * 0.05 + 0.02)
    with pytest.raises(ValueError):
        energy_eur_per_kwh(replace(leg, index_realised=None), when, None)


async def test_projection_blames_the_cohort_splice_when_that_is_the_cause(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A start date can move a Variable card onto a spot axis, and the reason
    the sensor went quiet has to name that.

    ``cohort_legs._cohort_energy_from_archived`` rewrites a Variable card with
    parsed coefficients into SpotMonthlyRates, so filling in an optional
    renewal-reminder field turns the sensor off. Telling that user their card
    settles on a Belpex index reads as simply wrong: their card does not."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    card = replace(_yearly_snapshot(), energy=VariableRates(current=0.18))
    spliced = replace(_yearly_snapshot(), energy=SpotMonthlyRates(factor=1.0, base=0.0))
    got, diag = await _project(
        hass,
        _projection_entry(contract_start_date="2025-03-01"),
        _daily(10.0),
        snapshot=card,
        priced=spliced,
    )
    assert got is None
    assert "contract start date" in diag["energy_basis"]


async def test_projection_names_the_month_re_price_without_a_start_date(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry with no start date is re-priced onto the month's index too,
    once it holds an ENTSO-E key on a month-indexed card. Blaming a start
    date the user never entered sent them looking for the wrong setting."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    card = replace(_yearly_snapshot(), energy=VariableRates(current=0.18))
    spliced = replace(_yearly_snapshot(), energy=SpotMonthlyRates(factor=1.0, base=0.0))
    got, diag = await _project(
        hass,
        _projection_entry(api_key="KEY"),
        _daily(10.0),
        snapshot=card,
        priced=spliced,
    )
    assert got is None
    assert "contract start date" not in diag["energy_basis"]
    assert "ENTSO-E key" in diag["energy_basis"]


async def test_projection_names_the_signing_cohort_for_a_tariff_card_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The signing cohort is keyed on the tariff card month first and the
    start date only as its fallback, so an entry that set the card month and
    no start date is re-priced by its cohort. It was told the key alone did
    it, which is true of every splice but does not name the setting that
    chose the card."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    card = replace(_yearly_snapshot(), energy=VariableRates(current=0.18))
    spliced = replace(_yearly_snapshot(), energy=SpotMonthlyRates(factor=1.0, base=0.0))
    got, diag = await _project(
        hass,
        _projection_entry(api_key="KEY", tariff_card_date="2026-03-01"),
        _daily(10.0),
        snapshot=card,
        priced=spliced,
    )
    assert got is None
    assert "signing cohort" in diag["energy_basis"]
    assert "tariff card month" in diag["energy_basis"]


async def test_projection_prices_a_resolved_monthly_indexed_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A Variable or Impact card is monthly-indexed in the market sense, but
    its extractor has already resolved this month's rate, and holding a
    resolved rate flat is the assumption the whole sensor rests on. The gate
    tests the shape the rate is stored in, not the product's marketing."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    card = replace(_yearly_snapshot(), energy=VariableRates(current=0.18))
    got, diag = await _project(
        hass, _projection_entry(), _daily(10.0), snapshot=card, priced=card
    )
    assert got is not None
    assert "today's published rate" in diag["energy_basis"]


async def test_projection_scales_a_short_history_and_says_so(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Under a full year the volume is annualised and labelled as scaled."""

    freezer.move_to("2026-07-01 12:00:00+02:00")

    async def _short(
        _hass: object, entity_id: str, _start: date, end: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons":
            return {}
        return {end - timedelta(days=i): 10.0 for i in range(120)}

    _got, diag = await _project(hass, _projection_entry(), _short)
    assert "scaled from 120 days" in diag["volume_basis"]


async def test_projection_never_folds_in_a_partial_injection_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Feed-in counts only against a full trailing year of ITS OWN history.

    Gating on the consumption side's coverage credited a 45-day measurement as
    a year for a household that wired panels part-way through a metered
    year."""

    freezer.move_to("2026-07-01 12:00:00+02:00")

    async def _cons_year_inj_short(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.cons":
            days = (end - start).days + 1
            return {start + timedelta(days=i): 10.0 for i in range(days)}
        if entity_id == "sensor.inj":
            return {end - timedelta(days=i): 5.0 for i in range(45)}
        return {}

    entry = _projection_entry(solar_regime="injection", injection_kwh="sensor.inj")
    _got, diag = await _project(hass, entry, _cons_year_inj_short)
    assert diag["annual_injection_kwh"] == 0.0
    assert "needs a full year of feed-in history" in diag["injection_basis"]


async def test_projection_clamps_the_compensation_net_once(
    hass: HomeAssistant, freezer: Any
) -> None:
    """One clamp over the whole year, not one per half of it.

    This has to use a SEASONAL profile. Under a flat one the elapsed span and
    the remaining span net the same sign, so clamping each separately lands on
    the same number as clamping once and the test cannot see the difference:
    an implementation that split the year in two and clamped both halves passed
    the earlier version of this test while diverging by 75% on real data.

    Here the year nets positive overall (a bill is owed) while the summer half
    alone nets negative, so a per-half clamp would discard the banked surplus
    and quote materially more."""

    freezer.move_to("2026-10-01 12:00:00+02:00")
    entry = _projection_entry(solar_regime="compensation", injection_kwh="sensor.inj")

    async def _seasonal(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        days = (end - start).days + 1
        out: dict[date, float] = {}
        for i in range(days):
            day = start + timedelta(days=i)
            summer = 4 <= day.month <= 9
            if entity_id == "sensor.cons":
                out[day] = 10.0
            elif entity_id == "sensor.inj":
                out[day] = 18.0 if summer else 0.0
        return out

    got, diag = await _project(hass, entry, _seasonal)
    assert got is not None
    # 3650 kWh drawn, 3294 injected over the summer half: the year nets 356 kWh
    # billable. Clamping each half separately would forfeit the summer surplus
    # and bill the winter half gross, several times this.
    billable = diag["annual_kwh"] - diag["annual_injection_kwh"]
    assert billable > 0.0
    assert got == pytest.approx(billable * 0.3765, rel=0.02)


async def test_projection_tolerates_a_gap_in_the_feed_in_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A few missing recorder days must not move the figure.

    Requiring all 365 made the feed-in leg binary on a quantity that is
    routinely a day short (a restart, an inverter unavailable overnight, the
    hours before today's statistics compile). Under the netting regime that
    flipped a netted bill to a gross one: measured at ten times the correct
    figure on a single absent bucket."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    entry = _projection_entry(solar_regime="compensation", injection_kwh="sensor.inj")
    seen = []
    for gap in (0, 1, 3, 14):

        async def _gapped(
            _hass: object, entity_id: str, start: date, end: date, gap: int = gap
        ) -> dict[date, float]:
            days = (end - start).days + 1
            if entity_id == "sensor.cons":
                return {start + timedelta(days=i): 10.0 for i in range(days)}
            if entity_id == "sensor.inj":
                return {start + timedelta(days=i): 9.0 for i in range(days - gap)}
            return {}

        got, _diag = await _project(hass, entry, _gapped)
        seen.append(got)
    assert all(v is not None for v in seen)
    for v in seen[1:]:
        assert v == pytest.approx(seen[0], abs=0.01)


async def test_projection_refuses_an_unnettable_compensation_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Past the tolerance a netted meter reports nothing, not a gross bill.

    Zeroing the feed-in leg under compensation is not a missing credit, it is
    the wrong bill by an order of magnitude, and a partial window cannot be
    scaled because PV is seasonal enough that a summer sample nets the year to
    the zero clamp. So it refuses, the way a spot-priced contract does."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    entry = _projection_entry(solar_regime="compensation", injection_kwh="sensor.inj")

    async def _short_inj(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        days = (end - start).days + 1
        if entity_id == "sensor.cons":
            return {start + timedelta(days=i): 10.0 for i in range(days)}
        if entity_id == "sensor.inj":
            return {end - timedelta(days=i): 9.0 for i in range(60)}
        return {}

    got, diag = await _project(hass, entry, _short_inj)
    assert got is None
    assert "netted against its own feed-in" in diag["injection_basis"]


async def test_projection_bills_gross_with_no_feed_in_meter_wired(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The meters step does not ask for a feed-in meter under compensation.
    With none wired there is no feed-in history to wait for: the year is
    billed gross, as the year to date and the year-end cost bill it, not
    refused for lack of a history no meter could record."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    entry = _projection_entry(solar_regime="compensation", solar_kva=4.0)
    got, diag = await _project(hass, entry, _daily(10.0))
    assert got is not None, diag
    assert diag["injection_basis"] == "not folded in: no feed-in meter is wired"
    assert diag["annual_injection_kwh"] == 0.0
    assert diag["energy_basis"] == "today's published rate, held for a full year"


async def test_projection_says_when_a_measured_year_earns_no_credit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A spot-indexed feed-in cannot be priced without a forward spot.

    The volume is measured but no credit is applied, and the basis has to say
    so rather than reporting 'measured' next to a bill that ignored it."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    snap = replace(
        _yearly_snapshot(),
        injection=InjectionRates(current=None, factor=1.0, base=-0.02),
    )
    entry = _projection_entry(solar_regime="injection", injection_kwh="sensor.inj")
    _got, diag = await _project(
        hass, entry, _daily(10.0, inj_per_day=8.0), snapshot=snap, priced=snap
    )
    assert "not credited" in diag["injection_basis"]


def _closed_days(first: date, last: date, price: float) -> dict[datetime, float]:
    """Hourly day-ahead at one price for every local day from first to last."""
    out: dict[datetime, float] = {}
    day = first
    while day <= last:
        start = dt_util.start_of_local_day(day).astimezone(UTC)
        out.update({start + timedelta(hours=h): price for h in range(24)})
        day += timedelta(days=1)
    return out


def _seasonal_days(first: date, last: date) -> dict[datetime, float]:
    """Hourly day-ahead for every local day from first to last: 0,20 from
    October to March and 0,05 from April to September, the shape that makes a
    season-blind export weighting over-credit."""
    out: dict[datetime, float] = {}
    day = first
    while day <= last:
        price = 0.05 if 4 <= day.month <= 9 else 0.20
        out.update(_closed_days(day, day, price))
        day += timedelta(days=1)
    return out


def _export_hours(summer: float, winter: float) -> Any:
    """Recorder fake for the hourly reader: the panels export from 10:00 to
    15:59 local, ``summer`` kWh an hour from April to September and ``winter``
    otherwise, and every other hour reads 0 as Home Assistant records it."""

    async def _fake(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[datetime, float]:
        if entity_id != "sensor.inj":
            return {}
        out: dict[datetime, float] = {}
        day = start
        while day <= end:
            kwh = summer if 4 <= day.month <= 9 else winter
            for when, _ in _closed_days(day, day, 0.0).items():
                out[when] = kwh if 10 <= dt_util.as_local(when).hour <= 15 else 0.0
            day += timedelta(days=1)
        return out

    return _fake


def _exact_credit(
    spots: dict[datetime, float], export: dict[datetime, float], today: date
) -> float:
    """The past year's feed-in credit of a ``1 x spot - 0,02`` card, each hour
    weighted by what the household exported in it."""
    first = today - timedelta(days=365)
    hours = [
        h for h in spots if first <= dt_util.as_local(h).date() < today and h in export
    ]
    total = sum(export[h] for h in hours)
    return sum((spots[h] - 0.02) * export[h] for h in hours) / total


async def _export_of(fake: Any, today: date) -> dict[datetime, float]:
    """The export the projection reads: the trailing year through today."""
    return cast(
        dict[datetime, float],
        await fake(None, "sensor.inj", today - timedelta(days=364), today),
    )


async def test_projection_credits_a_spot_indexed_feed_in_on_the_year_held(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A spot-indexed feed-in is credited on the past year of day-ahead the
    coordinator holds, each hour weighted by what the household exported in
    that very hour. Weighted by the hour of the day alone, a winter hour
    counted as much as a summer one, and on a curve dear in winter and cheap
    in summer the credit came out about 5 c/kWh generous. Today's and
    tomorrow's curves move nothing: priced on them, the projection of a Bolt
    Fix prosumer in Wallonia moved by a median 76 EUR a day."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    snap = replace(
        _yearly_snapshot(),
        injection=InjectionRates(current=None, factor=1.0, base=-0.02),
    )
    entry = _projection_entry(solar_regime="injection", injection_kwh="sensor.inj")
    today = dt_util.now().date()
    held = _seasonal_days(today - timedelta(days=400), today - timedelta(days=1))
    live = _closed_days(today, today + timedelta(days=1), 0.90)
    swung = _closed_days(today, today + timedelta(days=1), -0.30)
    fake = _daily(10.0, inj_per_day=8.0)
    hourly = _export_hours(summer=1.0, winter=0.2)
    exact = _exact_credit(held, await _export_of(hourly, today), today)
    without, _ = await _project(
        hass, entry, fake, snapshot=snap, priced=snap, hourly=hourly
    )
    got, diag = await _project(
        hass,
        entry,
        fake,
        snapshot=snap,
        priced=snap,
        spots={**held, **live},
        hourly=hourly,
    )
    other, _ = await _project(
        hass,
        entry,
        fake,
        snapshot=snap,
        priced=snap,
        spots={**held, **swung},
        hourly=hourly,
    )
    assert without is not None and got is not None
    assert other == pytest.approx(got)
    assert without - got == pytest.approx(exact * diag["annual_injection_kwh"])
    # Well under the season-blind 0,105 the hour-of-day weighting gave.
    assert exact < 0.07
    assert "day-ahead" in diag["injection_basis"]


async def test_projection_keeps_its_credit_across_new_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """On 2 January the credit is still priced: the tick prunes the day-ahead
    to the trailing year rather than to 1 January, so the window the credit
    reads stays whole. Cut at 1 January it held one day, and the projection
    dropped the credit for a month every new year."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )

    freezer.move_to("2026-01-02 12:00:00+01:00")
    snap = replace(
        _yearly_snapshot(),
        injection=InjectionRates(current=None, factor=1.0, base=-0.02),
    )
    entry = _projection_entry(solar_regime="injection", injection_kwh="sensor.inj")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    today = dt_util.now().date()
    coord._historical_spots.update(_seasonal_days(today - timedelta(days=400), today))
    coord._prune_historical_spots()
    fake = _daily(10.0, inj_per_day=8.0)
    hourly = _export_hours(summer=1.0, winter=0.2)
    exact = _exact_credit(
        coord._historical_spots, await _export_of(hourly, today), today
    )
    without, _ = await _project(
        hass, entry, fake, snapshot=snap, priced=snap, hourly=hourly
    )
    got, diag = await _project(
        hass,
        entry,
        fake,
        snapshot=snap,
        priced=snap,
        spots=coord._historical_spots,
        hourly=hourly,
    )
    assert without is not None and got is not None
    assert "credited on" in diag["injection_basis"]
    assert without - got == pytest.approx(exact * diag["annual_injection_kwh"])


async def test_projection_leaves_the_credit_out_without_a_full_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A part of the year prices the credit on that part's season: six winter
    months of a curve dear in winter credited about 5 c/kWh more than the
    year. So it is left out, and the basis says why, until a full year of
    both the day-ahead and the household's own export is held."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    snap = replace(
        _yearly_snapshot(),
        injection=InjectionRates(current=None, factor=1.0, base=-0.02),
    )
    entry = _projection_entry(solar_regime="injection", injection_kwh="sensor.inj")
    today = dt_util.now().date()
    fake = _daily(10.0, inj_per_day=8.0)
    hourly = _export_hours(summer=1.0, winter=0.2)
    without, _ = await _project(
        hass, entry, fake, snapshot=snap, priced=snap, hourly=hourly
    )
    # Half a year of day-ahead.
    half = _seasonal_days(date(2026, 1, 1), today - timedelta(days=1))
    got, diag = await _project(
        hass, entry, fake, snapshot=snap, priced=snap, spots=half, hourly=hourly
    )
    assert got == pytest.approx(without)
    assert "not credited" in diag["injection_basis"]
    assert "full year" in diag["injection_basis"]

    # A full year of day-ahead, but export recorded for 200 days only.
    held = _seasonal_days(today - timedelta(days=400), today - timedelta(days=1))

    async def recent(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[datetime, float]:
        rows = await hourly(_hass, entity_id, start, end)
        cut = today - timedelta(days=200)
        return {h: v for h, v in rows.items() if dt_util.as_local(h).date() >= cut}

    got, diag = await _project(
        hass, entry, fake, snapshot=snap, priced=snap, spots=held, hourly=recent
    )
    assert got == pytest.approx(without)
    assert "not credited" in diag["injection_basis"]


async def test_projection_discloses_a_contract_ending_inside_the_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An end date inside the projected year is disclosed, not priced.

    The projection holds today's rate for a full year. When the contract runs
    out before that year does, the later months are priced on a card the user
    will not be on. Nothing better exists to price them with, so the figure
    stands and the basis says how much of it is actually contracted: measured
    against the 365 days priced, not the days left in the calendar year."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    entry = _projection_entry(contract_end_date="2026-09-30")
    got, diag = await _project(hass, entry, _daily(10.0))
    assert got is not None  # still produces a number
    assert "91 of the 365 days priced (25%)" in diag["contract_basis"]
    assert "not signed yet" in diag["contract_basis"]

    # Past 31 December, but well inside the year priced.
    entry = _projection_entry(contract_end_date="2027-02-01")
    _got, diag = await _project(hass, entry, _daily(10.0))
    assert "215 of the 365 days priced (59%)" in diag["contract_basis"]


async def test_projection_says_when_the_contract_outlives_the_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An end date a year or more away leaves the whole projection
    contracted."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    entry = _projection_entry(contract_end_date="2027-07-01")
    _got, diag = await _project(hass, entry, _daily(10.0))
    assert "runs past the year priced" in diag["contract_basis"]
    assert "not signed yet" not in diag["contract_basis"]


async def test_projection_tolerates_a_stale_or_absent_end_date(
    hass: HomeAssistant, freezer: Any
) -> None:
    """No end date, a past one, and a bad one all still produce a figure.

    The field was collected as an inert renewal reminder, so stored values are
    approximate and some have already expired. Making it load-bearing must
    never turn a working sensor into no value."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    for value, expected in (
        (None, "no end date set"),
        ("2026-01-15", "has passed"),
        ("not-a-date", "no end date set"),
    ):
        kw = {} if value is None else {"contract_end_date": value}
        got, diag = await _project(hass, _projection_entry(**kw), _daily(10.0))
        assert got is not None, value
        assert expected in diag["contract_basis"], value


async def test_projection_takes_an_end_date_without_a_start_date(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The two contract dates are independently optional.

    ``flow_switch._validate_contract_dates`` only cross-checks them when both
    are present, so an end date with no start date is a valid stored state and
    must not need the cohort path to resolve."""

    freezer.move_to("2026-07-01 12:00:00+02:00")
    entry = _projection_entry(contract_end_date="2026-10-31")
    assert "contract_start_date" not in entry.data
    got, diag = await _project(hass, entry, _daily(10.0))
    assert got is not None
    assert "ends 2026-10-31" in diag["contract_basis"]


def test_projected_year_cost_sensor_metadata() -> None:
    """The projection is MEASUREMENT with no device class, on purpose.

    ``MONETARY`` admits only ``TOTAL``, which compiles a cumulative sum from
    state deltas. This figure is revised up and down as the year runs, so that
    sum would record the drift of the projection rather than money. The cost
    is that the Energy dashboard will not auto-suggest it, which is the right
    outcome for an estimate.

    The key is also permanent from first release: unique_id is derived from
    it, so renaming later orphans the entity and drops its history."""
    from homeassistant.components.sensor import SensorStateClass

    from custom_components.be_electricity_prices.sensor import FEE_SENSORS

    (desc,) = [d for d in FEE_SENSORS if d.key == "projected_year_cost"]
    assert desc.device_class is None
    assert desc.state_class == SensorStateClass.MEASUREMENT
    assert desc.native_unit_of_measurement == "EUR"
    assert desc.translation_key == "projected_year_cost"
    # A projection must never be compiled into a cumulative statistic.
    assert getattr(desc, "last_reset_fn", None) is None


def test_the_diagnostic_breakdowns_are_not_recorded() -> None:
    """Every key the year-to-date walk and the projection publish stays out
    of the recorder.

    They climb or are re-emitted on every tick, so recording any one of them
    writes a fresh attributes row an hour for no query anyone runs. The list
    this used to hold named the projection's keys by hand and missed its
    welcome credit, and ten of the year-to-date keys were never excluded at
    all, so the keys are read off every store into a breakdown in the package
    instead. The billed peak is the one exception: the capacity sensor
    publishes it as history, and it moves only when a peak does.
    """
    import ast
    import pathlib

    from custom_components.be_electricity_prices.sensor import BePriceSensor

    pkg = pathlib.Path(__file__).resolve().parent.parent / (
        "custom_components/be_electricity_prices"
    )
    keys: set[str] = set()
    unresolved: list[str] = []

    def _dict_keys(value: ast.expr, where: str) -> None:
        # A dict literal names its keys; anything else (a variable, dict(),
        # a comprehension) hides them from the scan, which then fails rather
        # than pass a key it never saw.
        if not isinstance(value, ast.Dict):
            unresolved.append(where)
            return
        for k in value.keys:
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                keys.add(k.value)
            else:
                unresolved.append(where)

    for path in pkg.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # Every way of writing a key: a subscript, update() with a dict or
        # keywords, |=, setdefault(), and any plain alias of the two dicts.
        # The scan read the subscript alone, so a key written any other way
        # was recorded with the test green, and a write it cannot read the
        # key off fails it.
        # And the tick's own name for the year-to-date breakdown, which it adds
        # the earlier contracts' share to after a recorded supplier switch.
        stores = {"breakdown", "stats", "ytd_breakdown"}
        grew = True
        while grew:
            grew = False
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in stores
                ):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in stores:
                            stores.add(target.id)
                            grew = True
        for node in ast.walk(tree):
            where = f"{path.name} line {getattr(node, 'lineno', 0)}"
            if (
                isinstance(node, ast.AugAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id in stores
            ):
                _dict_keys(node.value, where)
            elif isinstance(node, ast.Assign | ast.AugAssign):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Name)
                        and target.value.id in stores
                    ):
                        if isinstance(target.slice, ast.Constant) and isinstance(
                            target.slice.value, str
                        ):
                            keys.add(target.slice.value)
                        else:
                            unresolved.append(where)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in stores
            ):
                if node.func.attr == "update":
                    for kw in node.keywords:
                        if kw.arg:
                            keys.add(kw.arg)
                        else:
                            unresolved.append(where)
                    for arg in node.args:
                        _dict_keys(arg, where)
                elif node.func.attr == "setdefault":
                    if (
                        node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                    ):
                        keys.add(node.args[0].value)
                    else:
                        unresolved.append(where)
    assert not unresolved, unresolved
    # The scan reads both families, or it proves nothing.
    assert {"hours_elapsed", "days_seen", "energy_basis"} <= keys
    recorded = keys - BePriceSensor._unrecorded_attributes - {"billed_peak_kw"}
    assert not recorded, sorted(recorded)


def test_the_federal_contribution_is_dropped_from_the_months_it_is_not_levied() -> None:
    """The federal energy contribution was abolished as a line of its own on
    2026-08-01 and folded into the special excise. It is a levy on
    consumption, not a contract term, so the delivery month decides whether it
    is owed and a card that goes on printing it bills a levy nobody charges:
    Cociter, Ecofix and TotalEnergies still printed it in September 2026,
    about 7 EUR a year at 3.500 kWh.

    A business owed it until the law of 25 October 2026 struck it from its
    bill too, from 1 November 2026: Bolt, Engie and Mega printed 0,0019261
    ex-VAT on their professional cards through October. A business on the
    custom supplier is billed what it typed.
    """
    from dataclasses import replace as _replace

    from custom_components.be_electricity_prices.const import SUPPLIER_CUSTOM
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_federal_contribution,
    )

    card = make_snapshot()
    card = _replace(
        card,
        taxes=_replace(
            card.taxes, federal_excise=0.04876, energy_contribution=0.0020417
        ),
    )
    owed = resolve_federal_contribution(
        card, date(2026, 7, 31), professional=False
    ).taxes
    assert owed.energy_contribution == pytest.approx(0.0020417)
    assert owed.federal_excise == pytest.approx(0.04876)
    for month in (date(2026, 8, 1), date(2026, 9, 16), date(2027, 1, 1)):
        gone = resolve_federal_contribution(card, month, professional=False).taxes
        assert gone.energy_contribution == 0.0, month
        # Only that line: the excise is the card's own figure either way.
        assert gone.federal_excise == pytest.approx(0.04876), month
    for month in (date(2026, 9, 16), date(2026, 10, 31)):
        kept = resolve_federal_contribution(card, month, professional=True).taxes
        assert kept.energy_contribution == pytest.approx(0.0020417), month
    for month in (date(2026, 11, 1), date(2027, 1, 1)):
        gone = resolve_federal_contribution(card, month, professional=True).taxes
        assert gone.energy_contribution == 0.0, month
        assert gone.federal_excise == pytest.approx(0.04876), month
    typed = _replace(card, supplier=SUPPLIER_CUSTOM)
    assert (
        resolve_federal_contribution(typed, date(2026, 11, 1), professional=True)
        is typed
    )
    # A household's typed figure is the law's all the same.
    assert (
        resolve_federal_contribution(
            typed, date(2026, 9, 16), professional=False
        ).taxes.energy_contribution
        == 0.0
    )


def test_a_professional_card_printing_the_contribution_is_not_billed_it() -> None:
    """Engie's November 2026 professional cards print "Cotisation sur
    l'énergie 0,19261" beside the 1,110 excise tranche the law of 25 October
    2026 set from 1 November, the law that struck the contribution from a
    business's bill, and it was billed: 0,233 c/kWh with VAT. Bolt's, Mega's
    and TotalEnergies' November cards print 0. The card keeps what it printed,
    and October, which owed it, is still billed it on that card."""
    from custom_components.be_electricity_prices.const import (
        DOMAIN,
        DSO_ORES,
        REGION_WALLONIA,
    )
    from custom_components.be_electricity_prices.providers.engie import (
        parse_snapshot,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import fixture_text

    card = parse_snapshot(
        "engie_pro_easy_fixed",
        {REGION_WALLONIA: fixture_text("engie_pro_easy_fixed_w_2026-11.pdf")},
    )
    assert card.taxes.energy_contribution == pytest.approx(0.0019261)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "engie",
            "contract": "engie_pro_easy_fixed",
            "region": REGION_WALLONIA,
            "dso": DSO_ORES,
            "meter": "mono",
            "annual_consumption_kwh": 20000.0,
        },
    )

    def billed(month: date) -> float:
        resolved = _resolve_snapshot(entry, card, delivery_month=month)
        return resolved.taxes.energy_contribution

    assert billed(date(2026, 10, 1)) == pytest.approx(0.0019261)
    assert billed(date(2026, 11, 1)) == 0.0
    assert billed(date(2026, 12, 1)) == 0.0
    assert card.taxes.energy_contribution == pytest.approx(0.0019261)


def test_a_stale_card_is_billed_the_excise_the_law_sets() -> None:
    """The special excise is a federal levy on consumption: one residential
    rate for the whole country in a month, so two cards disagreeing is one of
    them being out of date. Ecofix prints July's 5,03288 on its September card
    because that card is a picture of July's, which no parser change can read
    differently, and billing it costs 5,49 EUR a year at 3.500 kWh.

    On the card's own VAT basis, not one number for everyone: most print the
    levy including VAT, Ecopower prints it excluding and the engine grosses it
    later. The professional scheme bands the levy by annual volume and is left
    alone. The rate is the law's, steps included: January 2027 owes the
    39,20 EUR/MWh the law of 25 October 2026 set for it. A residential card
    still printing the
    degressive table takes it too from August 2026, when the measure
    flattened the household scheme, and keeps its table before.
    """
    from dataclasses import replace as _replace

    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_federal_excise,
    )

    def card(
        excise: float,
        vat: float = 0.0,
        bands: tuple[tuple[float, float], ...] | None = None,
    ) -> SupplierSnapshot:
        base = make_snapshot()
        return _replace(
            base,
            taxes=_replace(
                base.taxes,
                federal_excise=excise,
                vat_rate=vat,
                federal_excise_bands=bands,
            ),
        )

    stale = card(0.0503288)
    billed = resolve_federal_excise(stale, date(2026, 9, 1), professional=False)
    assert billed.taxes.federal_excise == pytest.approx(0.04876)
    # A July bill owes July's rate, whatever a later card prints.
    july = resolve_federal_excise(stale, date(2026, 7, 1), professional=False)
    assert july.taxes.federal_excise == pytest.approx(0.0503288)
    # An ex-VAT card keeps its basis: 4,876 c/kWh incl. VAT is 4,60 without.
    ecopower = resolve_federal_excise(
        card(0.04748, vat=0.06), date(2026, 8, 1), professional=False
    )
    assert ecopower.taxes.federal_excise == pytest.approx(0.046)
    january = resolve_federal_excise(stale, date(2027, 1, 1), professional=False)
    assert january.taxes.federal_excise == pytest.approx(0.0392 * 1.06)
    # Untouched: the professional scheme, and a banded card before the law.
    banded = card(0.0503288, bands=((20000.0, 0.0503288), (50000.0, 0.0481876)))
    for snap, month, pro in (
        (card(0.0503288), date(2026, 9, 1), True),
        (banded, date(2026, 7, 1), False),
    ):
        left = resolve_federal_excise(snap, month, professional=pro)
        assert left is snap, (month, pro)
    flattened = resolve_federal_excise(banded, date(2026, 9, 1), professional=False)
    assert flattened.taxes.federal_excise == pytest.approx(0.04876)
    assert flattened.taxes.federal_excise_bands is None


def test_a_priced_card_loses_the_contribution_on_the_month_it_is_billed_for(
    hass: HomeAssistant,
) -> None:
    """Baked once where a stored card becomes a priced one, so every path
    that rebuilds a bill inherits it and the archive keeps what the card
    printed. The month rows pass their own delivery month; everything else
    prices the running one."""
    from dataclasses import replace as _replace

    from tests import make_entry

    entry = make_entry(supplier="cociter", contract="cociter_variable")
    entry.add_to_hass(hass)
    card = make_snapshot(supplier="cociter", contract="cociter_variable")
    card = _replace(
        card,
        taxes=_replace(
            card.taxes, federal_excise=0.04876, energy_contribution=0.0020417
        ),
    )
    running = snapshot_resolve._resolve_snapshot(entry, card)  # type: ignore[arg-type]
    assert running.taxes.energy_contribution == 0.0
    june = snapshot_resolve._resolve_snapshot(  # type: ignore[arg-type]
        entry, card, delivery_month=date(2026, 6, 1)
    )
    assert june.taxes.energy_contribution == pytest.approx(0.0020417)


def test_the_transfer_card_says_what_to_do_when_the_product_is_missing() -> None:
    """Naming a successor is not the same as naming THEIR product, and the
    card cannot check the difference: a withdrawal announces a supplier, not
    the product each customer lands on. DATS 24's Flemish customers were moved
    to a product EnergyVision publishes nowhere, so the card sent them to a
    picker with nothing in it they could choose (issue #100).

    Both successor variants therefore have to carry the escape route, in every
    language, or the advice dead-ends for the next withdrawal too.
    """
    import pathlib as _pathlib

    base = _pathlib.Path(__file__).resolve().parent.parent / (
        "custom_components/be_electricity_prices"
    )
    files = ["strings.json"] + [
        f"translations/{lang}.json" for lang in ("en", "fr", "nl", "de")
    ]
    for name in files:
        data = json.loads(base.joinpath(name).read_text(encoding="utf-8"))
        for key in ("supplier_deprecated", "supplier_deprecated_ended"):
            node = data["issues"][key]
            flow = node.get("fix_flow", {}).get("step", {}).get("confirm", {})
            text = flow.get("description") or node.get("description", "")
            # The two halves of the escape route: what to pick, and what to do
            # when it is not there. Matched on the supplier's own name, which
            # is the one token that survives translation.
            assert "Expert" in text, (name, key)
            assert "GitHub" in text, (name, key)


def test_strings_json_reads_the_same_as_the_english_translation() -> None:
    """Every literal in strings.json must match `translations/en.json`, and
    every key the translation carries must exist in strings.json.

    Home Assistant serves `translations/<lang>.json`, so a correction typed
    into the language files reaches users while strings.json keeps the
    sentence it replaced, and strings.json is what a regenerated language
    would be derived from. Both directions have drifted: the ENTSO-E key step
    promised no injection price at all without a key, months after the
    fallback to the card's printed figure landed, the compare picker went on
    omitting that you can quote your own contract, and the
    ytd_from_contract_start field was never given a source string at all, in
    either the config or the options step.

    The missing-key half is why this walks both dictionaries. Walking only
    strings.json never visits a key it does not have, which is exactly the
    shape four of those six took.
    """
    import json
    import pathlib

    base = pathlib.Path(__file__).resolve().parent.parent / (
        "custom_components/be_electricity_prices"
    )
    src = json.loads(base.joinpath("strings.json").read_text(encoding="utf-8"))
    english = json.loads(
        base.joinpath("translations/en.json").read_text(encoding="utf-8")
    )
    drift: list[str] = []
    missing: list[str] = []

    def walk(source: object, target: object, path: str) -> None:
        if isinstance(source, dict) and isinstance(target, dict):
            for key, value in source.items():
                if key in target:
                    walk(value, target[key], f"{path}.{key}" if path else key)
            for key in target:
                if key not in source:
                    missing.append(f"{path}.{key}" if path else key)
        # A "[%key:...%]" value resolves to another entry rather than carrying
        # text of its own, so it never has an English twin to differ from.
        elif isinstance(source, str) and not source.startswith("[%key:"):
            if source != target:
                drift.append(path)

    walk(src, english, "")
    assert not drift, f"strings.json differs from translations/en.json at {drift}"
    assert not missing, f"strings.json has no source string for {missing}"


def test_every_key_reference_in_strings_json_resolves() -> None:
    """A "[%key:component::be_electricity_prices::...%]" must name a literal.

    The test above skips references, so the options copy of the Eneco bill
    error went on pointing at a config error removed with the meters step's
    bill picker. The translations carried the text, so users saw nothing,
    but strings.json had lost the English sentence for good.
    """
    import json
    import pathlib
    import re

    base = pathlib.Path("custom_components/be_electricity_prices")
    src = json.loads(base.joinpath("strings.json").read_text(encoding="utf-8"))
    prefix = "component::be_electricity_prices::"

    def leaves(node: Any, path: str = "") -> dict[str, str]:
        if isinstance(node, dict):
            out: dict[str, str] = {}
            for key, value in node.items():
                out |= leaves(value, f"{path}.{key}" if path else key)
            return out
        return {path: str(node)}

    # Home Assistant shows the translation files, which spell each reference
    # out: the two copies of a text drifted there with the reference intact.
    words = leaves(src)
    for lang in ("en", "nl", "fr", "de"):
        shown = leaves(
            json.loads(base.joinpath(f"translations/{lang}.json").read_text("utf-8"))
        )
        for path, text in words.items():
            named = re.fullmatch(r"\[%key:([^%]+)%\]", text)
            if named:
                target = named[1].removeprefix(prefix).replace("::", ".")
                assert shown[path] == shown[target], f"{lang}: {path}"

    dangling: list[str] = []
    for path, text in leaves(src).items():
        for ref in re.findall(r"\[%key:([^%]+)%\]", text):
            if not ref.startswith(prefix):
                continue
            node: Any = src
            for part in ref[len(prefix) :].split("::"):
                node = node.get(part) if isinstance(node, dict) else None
            if not isinstance(node, str) or node.startswith("[%key:"):
                dangling.append(f"{path} -> {ref}")
    assert not dangling, f"strings.json references no literal at {dangling}"


# Errors only an options step raises: the supplier switch's date checks, the
# Eneco bill picker, the what-if volumes, the Mijn Fluvius file, a start before
# a recorded switch and a card month carried over from the contract an edit
# replaces. A setup has no
# stored entry, so none of them can reach config.error.
_OPTIONS_ONLY_ERRORS = frozenset(
    {
        "card_date_of_other_contract",
        "eneco_bill_not_a_bill",
        "eneco_bill_other_energy",
        "peak_export_conflict",
        "peak_export_connections",
        "peak_export_unreadable",
        "peak_export_upload",
        "start_date_before_switch",
        "switch_date_before_last",
        "switch_date_before_start",
        "switch_date_outside_year",
        "whatif_volumes_required",
    }
)


def test_every_error_the_shared_steps_raise_has_text_in_both_flows() -> None:
    """The setup and Edit settings walk the same wizard steps, so an error one
    of them raises is looked up under config.error at setup and options.error
    on an edit. The analog meter's replacement day was asked at setup of every
    Flemish entry for weeks while its error sat under options.error alone, and
    a future date showed the bare key.
    """
    import json
    import pathlib

    base = pathlib.Path("custom_components/be_electricity_prices")
    files = [
        base / "strings.json",
        *sorted(base.joinpath("translations").glob("*.json")),
    ]
    for path in files:
        doc = json.loads(path.read_text(encoding="utf-8"))
        setup = set(doc["config"]["error"])
        edit = set(doc["options"]["error"])
        assert not setup - edit, (
            f"{path.name} options.error lacks {sorted(setup - edit)}"
        )
        assert edit - setup == _OPTIONS_ONLY_ERRORS, (
            f"{path.name}: errors under options.error alone "
            f"{sorted(edit - setup)} against {sorted(_OPTIONS_ONLY_ERRORS)}"
        )


def test_every_selector_translation_key_names_a_selector_block() -> None:
    """A `translation_key` on a select selector makes the frontend look the
    option labels up under `selector.<key>.options` in strings.json, falling
    back to the label carried on the option and then to the raw value. A key
    with no block is inert at best, and a picker that relies on it for its
    labels shows users the raw enum values. The compare supplier picker named
    `supplier` for a year while no such block existed, and the docs listed it
    among the keys that resolve.

    Read off every SelectSelectorConfig in the package rather than three named
    modules: the 0.27.5 split moved one into flow_schemas_custom.py, out of
    the list's sight.
    """
    import ast

    from tests import PACKAGE

    blocks = json.loads((PACKAGE / "strings.json").read_text(encoding="utf-8"))[
        "selector"
    ]
    named: set[str] = set()
    unread: list[str] = []
    for path in PACKAGE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # A key held in a module constant resolves like a literal one.
        constants = {
            target.id: node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", getattr(node.func, "attr", None))
                == "SelectSelectorConfig"
            ):
                continue
            values = [kw.value for kw in node.keywords if kw.arg == "translation_key"]
            # And one passed in a dict, through ** or as the config itself. A
            # dict held in a variable, or a key that is not a literal, hides
            # whether a translation key is set at all, so it fails the scan.
            dicts = [kw.value for kw in node.keywords if kw.arg is None]
            for config in [*node.args, *dicts]:
                if not isinstance(config, ast.Dict):
                    unread.append(f"{path.name}: {ast.unparse(config)}")
                    continue
                for key, value in zip(config.keys, config.values, strict=True):
                    if not isinstance(key, ast.Constant):
                        unread.append(f"{path.name}: {ast.unparse(config)}")
                    elif key.value == "translation_key":
                        values.append(value)
            for value in values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    named.add(value.value)
                elif isinstance(value, ast.Name) and value.id in constants:
                    named.add(constants[value.id])
                else:
                    # A key this cannot read is a key it cannot check.
                    unread.append(f"{path.name}: {ast.unparse(value)}")
    assert not unread, unread
    assert named, "no select selector names a translation key any more"
    assert named <= set(blocks), sorted(named - set(blocks))


def test_the_meters_step_explains_every_field() -> None:
    """The meters step must carry per-field help, not just labels.

    It is the step users get wrong. Six entity pickers with bare labels and one
    long paragraph above them led a user to wire a "this year" total, which
    resets every 1 January, into a field that bills the day-to-day change in
    the reading, and to fill the two totals fields that the four registers
    already override.
    """
    import json
    import pathlib

    base = pathlib.Path("custom_components/be_electricity_prices")
    src = json.loads(base.joinpath("strings.json").read_text(encoding="utf-8"))
    meters = src["config"]["step"]["meters"]
    fields = set(meters["data"])
    described = set(meters.get("data_description", {}))
    assert fields - described == set(), f"no help for {sorted(fields - described)}"
    # The two facts that were missing and cost a user an evening.
    joined = " ".join(meters["data_description"].values()).lower()
    assert "climb" in joined, "the cumulative requirement is not stated"
    assert "registers are empty" in joined, "the precedence is not stated"
    # And that a total also bills in place of a broken pair, which the
    # register-pair Repairs card says and the help used to deny.
    assert "in place of a pair" in joined, "the stand-in is not stated"


def test_every_sensor_name_exists_in_all_translations() -> None:
    """strings.json's entity names must exist in all four translation files.

    Nothing in CI compares them, and a missing key does not surface as a raw
    slug. With ``_attr_has_entity_name`` and no ``name`` on the description,
    the entity becomes the device's main feature and its friendly name
    collapses to the config entry title, while its entity_id is fixed at
    registration from that title. That is permanent and invisible."""
    import json
    import pathlib

    base = pathlib.Path("custom_components/be_electricity_prices")
    ref = set(json.loads(base.joinpath("strings.json").read_text())["entity"]["sensor"])
    assert ref, "strings.json declares no sensor names"
    # Every description actually created must have a name. Comparing the four
    # translation files against strings.json alone would pass a sensor that is
    # missing from all five.
    from custom_components.be_electricity_prices import sensor as sensor_mod

    declared = {
        d.translation_key
        for group in (
            sensor_mod.SENSORS,
            sensor_mod.FEE_SENSORS,
            sensor_mod.CAPACITY_SENSORS,
            sensor_mod.PROSUMER_SENSORS,
            sensor_mod.INJECTION_SENSORS,
        )
        for d in group
        if d.translation_key
    }
    assert declared - ref == set(), f"no name for {sorted(declared - ref)}"
    for path in sorted(base.joinpath("translations").glob("*.json")):
        got = set(json.loads(path.read_text())["entity"]["sensor"])
        assert ref - got == set(), f"{path.name} is missing {sorted(ref - got)}"
        assert got - ref == set(), f"{path.name} has stray {sorted(got - ref)}"


def test_every_wizard_step_is_translated_on_both_flows() -> None:
    """The wizard steps are one mixin shared by the config flow and the
    options flow, and Home Assistant looks a step up under the section of the
    flow that shows it, with no fallback from options to config. The
    "ENTSO-E could not be reached" menu had a config entry only, so an entry
    edited while ENTSO-E was down showed two blank menu rows."""
    import inspect
    import json
    import pathlib
    import re

    from custom_components.be_electricity_prices.flow_wizard import _WizardStepsMixin

    shown = set(
        re.findall(r'step_id="([a-z_]+)"', inspect.getsource(_WizardStepsMixin))
    )
    assert "api_key_unreachable" in shown
    strings = json.loads(
        pathlib.Path("custom_components/be_electricity_prices/strings.json").read_text()
    )
    for section in ("config", "options"):
        missing = sorted(shown - set(strings[section]["step"]))
        assert missing == [], f"{section}.step lacks {missing}"


def test_every_string_exists_in_every_translation() -> None:
    """Whole-file key parity, not one section at a time.

    Three tests above check parity, and each checks a section: the config and
    options steps, strings.json against the English file, and the entity names.
    Between them they left `issues`, `selector`, `services` and `exceptions`
    unguarded, which is 96 of the 425 strings. That is how the OCR Repairs card
    shipped in English only: its two keys were the only ones of the 425 missing
    from fr, nl and de, and nothing compared them. Home Assistant falls back to
    English for a missing key, so it renders, just not in the reader's language,
    and no test or log ever says so.

    Placeholders too, in both directions. A translation that drops a {name} the
    code supplies loses the value silently, and one that invents a {name} the
    code does not supply raises KeyError when the card is rendered.

    This replaces a narrower check over the config and options steps alone. The
    reason that one existed still holds and is now covered here: the
    translations carry resolved literals where strings.json may carry a
    ``[%key:...%]`` reference, so a field added to one path can reach users
    untranslated on the other. That happened to the contract end date, whose
    options-flow copy kept telling users the date did not affect pricing for a
    commit after it started to.
    """
    import json
    import pathlib
    import re

    base = pathlib.Path("custom_components/be_electricity_prices")

    def leaves(node: Any, prefix: str = "") -> dict[str, str]:
        if isinstance(node, dict):
            out: dict[str, str] = {}
            for key, value in node.items():
                out |= leaves(value, f"{prefix}.{key}" if prefix else key)
            return out
        return {prefix: str(node)}

    ref = leaves(json.loads(base.joinpath("strings.json").read_text(encoding="utf-8")))
    assert len(ref) > 400, "strings.json looks truncated"
    for path in sorted(base.joinpath("translations").glob("*.json")):
        got = leaves(json.loads(path.read_text(encoding="utf-8")))
        assert not set(ref) - set(got), (
            f"{path.name} is missing {sorted(set(ref) - set(got))}"
        )
        assert not set(got) - set(ref), (
            f"{path.name} has stray {sorted(set(got) - set(ref))}"
        )
        for key, text in ref.items():
            want = set(re.findall(r"\{(\w+)\}", text))
            have = set(re.findall(r"\{(\w+)\}", got[key]))
            assert want == have, (
                f"{path.name} {key}: placeholders {sorted(have)} against {sorted(want)}"
            )


def test_no_user_facing_string_stands_a_dash_on_two_hyphens() -> None:
    """A double hyphen renders as two hyphens, not as a dash.

    The sweep that took these out of the comments and docstrings read the .py
    files only, so four Repairs messages kept theirs in all four languages.
    """
    import pathlib

    base = pathlib.Path("custom_components/be_electricity_prices")
    files = [
        base / "strings.json",
        *sorted(base.joinpath("translations").glob("*.json")),
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "--" not in text, f"{path.name} spells a dash as two hyphens"
        assert "\u2014" not in text, f"{path.name} carries an em dash"


def test_the_compare_quote_helpers_read_only_entry_data() -> None:
    """The compare flow hands these helpers a stand-in ConfigEntry.

    ``compare_inputs._QuoteEntry`` is a frozen dataclass carrying a single
    ``data`` mapping, cast to ConfigEntry. Any helper on that path that grows
    a read of ``entry.entry_id``, ``.options``, ``.runtime_data`` or ``.title``
    breaks the compare page from a distance, and nothing guarded it. The
    projection reuses the same helpers, which is what makes it worth pinning
    now rather than after the next AttributeError."""

    from custom_components.be_electricity_prices import compare_quote

    class _OnlyData:
        """Raises on any attribute except ``data``, the way the proxy would
        if someone reached past it."""

        def __init__(self, data: dict[str, object]) -> None:
            self.data = data

        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"compare helper read entry.{name}")

    entry = _OnlyData(
        {
            "region": "wallonia",
            "solar_regime": "none",
            "annual_consumption_kwh": 4200.0,
        }
    )
    snap = _yearly_snapshot()
    # The three helpers the projection and the compare page share.
    assert compare_quote._annual_fees(snap, entry, 0.0, "mono") >= 0.0  # type: ignore[arg-type]
    assert (
        compare_quote._annual_bill(snap, entry, 0.0, 0.30, 1000.0) > 0.0  # type: ignore[arg-type]
    )
    assert (
        compare_quote._tou_weighted_per_kwh(
            snap, "ores", "wallonia", dt_util.now(), None, "mono", "bi_horaire"
        )
        is not None
    )
    # And the async resolvers, which the earlier version of this test never
    # reached: _annual_volume reads entry.data for its typed-volume fallback,
    # and _measured_kwh reads it for every sensor id.
    import asyncio

    from homeassistant.config_entries import ConfigEntry

    from custom_components.be_electricity_prices import energy_meters

    async def _no_rows(
        _hass: object, _entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return {}

    async def _drive() -> None:
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_no_rows):
            # cast rather than a per-line ignore: the stand-in deliberately is
            # not a ConfigEntry, which is the whole point of the guard.
            proxy = cast("ConfigEntry[Any]", entry)
            no_hass = cast("HomeAssistant", None)
            vol = await compare_quote._annual_volume(
                no_hass, proxy, date(2026, 1, 1), date(2026, 7, 1)
            )
            # The typed volume was read off entry.data, not defaulted.
            assert vol.kwh == pytest.approx(4200.0)
            await meter_daily._measured_kwh(
                no_hass, proxy, date(2026, 1, 1), date(2026, 7, 1)
            )

    asyncio.run(_drive())


# ---- contract start-date cohort pricing (discussion #38) ---------------------


def _fixed_extractor(fetch_for_month: Any) -> SupplierExtractor:
    return SupplierExtractor(
        id="test",
        label="Test",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=fetch_for_month,
    )


def test_tariff_card_month_parses_to_first_of_month() -> None:
    assert _tariff_card_month(_entry()) is None
    assert _tariff_card_month(_entry(contract_start_date="2025-11-15")) == date(
        2025, 11, 1
    )
    assert _tariff_card_month(_entry(contract_start_date="")) is None
    assert _tariff_card_month(_entry(contract_start_date="not-a-date")) is None


def test_tariff_card_month_prefers_its_own_field() -> None:
    """The card month is the one the archive is addressed by.

    A contract signed in June and supplied from July is on June's card, and
    the start date is the month supply began, so reading it as the card month
    billed a switcher one card late (issue #96). The start date stays the
    fallback, so every entry that sets no card month keeps what it had.
    """
    entry = _entry(contract_start_date="2026-07-01", tariff_card_date="2026-06-18")
    assert _tariff_card_month(entry) == date(2026, 6, 1)
    # A renewal is the other direction: a supply years old re-signed onto a
    # recent card. Nothing orders the two dates, so nothing may assume one.
    entry = _entry(contract_start_date="2024-03-01", tariff_card_date="2026-08-04")
    assert _tariff_card_month(entry) == date(2026, 8, 1)
    # Unparseable card date falls back rather than taking the entry off cohort
    # pricing altogether.
    entry = _entry(contract_start_date="2026-07-01", tariff_card_date="not-a-date")
    assert _tariff_card_month(entry) == date(2026, 7, 1)
    assert _tariff_card_month(_entry(tariff_card_date="2026-06-18")) == date(2026, 6, 1)


async def test_cohort_energy_leg_fixed_uses_signing_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A fixed contract signed months ago bills at the signing-month rate,
    not today's card."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30))
    archived = make_snapshot(energy=FixedRates(single=0.20))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-11-10")
    leg = await _cohort_energy_leg(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert leg == FixedRates(single=0.20)


async def test_cohort_energy_leg_dynamic_uses_signing_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=DynamicRates(factor=1.10, base=0.02))
    archived = make_snapshot(energy=DynamicRates(factor=1.02, base=0.01))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-11-10")
    leg = await _cohort_energy_leg(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert leg == DynamicRates(factor=1.02, base=0.01)


async def test_a_dynamic_cohort_settles_on_the_grid_of_the_month_billed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Ecopower settled Dynamische burgerstroom per hour until September 2025
    and per quarter-hour since. Every signing month before the switch reads
    the January 2025 card, which says "elk uur", and the leg carried that
    grid onto today's card: 24 slots a day instead of 96. The cohort locks
    the coefficients; the grid is the delivery month's."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs
    from custom_components.be_electricity_prices.providers.ecopower import (
        parse_dbs_snapshot,
    )
    from tests import fixture_text

    freezer.move_to("2026-09-15 12:00:00+02:00")
    hourly = parse_dbs_snapshot(
        fixture_text("ecopower_dynamische_burgerstroom_2025-09.pdf", layout=True),
        "t://202501b",
        "2025-01",
    )
    quarters = parse_dbs_snapshot(
        fixture_text("ecopower_dynamische_burgerstroom_jan.pdf", layout=True),
        "t://202601",
        "2026-01",
    )
    assert isinstance(hourly.energy, DynamicRates)
    assert isinstance(quarters.energy, DynamicRates)
    assert not hourly.energy.quarter_hourly and quarters.energy.quarter_hourly
    # A signing card with other coefficients, to see them locked.
    signed = replace(hourly, energy=replace(hourly.energy, factor=1.11))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return signed

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-03-01")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, quarters
    )
    priced = legs.splice(quarters).energy
    assert isinstance(priced, DynamicRates)
    assert priced.factor == pytest.approx(1.11)
    assert priced.quarter_hourly is True
    # A month still settled per hour is billed on the hour.
    old = legs.energy_on(hourly, date(2025, 6, 1))
    assert isinstance(old, DynamicRates) and old.quarter_hourly is False


@pytest.mark.parametrize("keyed", [False, True], ids=["keyless", "keyed"])
async def test_a_fee_signed_at_21_percent_bills_at_the_month_s_rate(
    hass: HomeAssistant, freezer: Any, keyed: bool
) -> None:
    """Eneco's Flex card of February 2022 prints its fee at 60,00 including 21%
    VAT, March's 52,56 including 6%: the same fee before VAT. The formula was
    moved onto the rate of the month billed and the fee was not, 7,44 EUR a
    year too much with an ENTSO-E key and without."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-10-28 12:00:00+01:00")
    taxes = make_snapshot().taxes
    signed = make_snapshot(
        energy=SpotMonthlyRates(factor=1.21, base=0.0363, yearly_fixed_fee=60.0),
        taxes=replace(taxes, card_vat_rate=0.21),
    )
    current = make_snapshot(
        energy=SpotMonthlyRates(factor=1.06, base=0.0318, yearly_fixed_fee=61.32),
        taxes=replace(taxes, card_vat_rate=0.06),
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return signed

    _monthly_snapshots(hass).clear()
    key = {"api_key": "k"} if keyed else {"keyless_spots": False}
    entry = _entry(contract="test", contract_start_date="2022-02-10", **key)
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    priced = legs.splice(current).energy
    assert isinstance(priced, SpotMonthlyRates)
    assert priced.yearly_fixed_fee == pytest.approx(60.0 / 1.21 * 1.06)
    assert priced.factor == pytest.approx(1.06)


async def test_a_cohort_follows_the_impact_rule_of_the_month_billed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """How a Tarif Impact connection pays the day/night pair is a rule of the
    month billed. Eneco printed it from January 2026 and Engie's Walloon cards
    from April, so a contract signed on an earlier card carried none of it,
    and its mono answer kept the single rate in every band where the same
    contract signed later was banded: 27,20 EUR a year on an Eneco Zon & Wind
    Vast signed in October 2025. Either card stating the rule binds, on the
    live tick and on the month walks of the year to date and the backfill
    alike, and TotalEnergies' converse the same way."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs
    from custom_components.be_electricity_prices.pricing import compute_breakdown

    freezer.move_to("2026-10-28 12:00:00+01:00")
    signed = make_snapshot(energy=FixedRates(single=0.1573, peak=0.179, offpeak=0.1392))
    october = make_snapshot(
        energy=FixedRates(
            single=0.221, peak=0.251, offpeak=0.1949, day_night_under_impact=True
        )
    )
    silent = make_snapshot(energy=FixedRates(single=0.2, peak=0.23, offpeak=0.18))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return signed

    async def _for_month(*_a: object, **_k: object) -> SupplierSnapshot:
        return signed if _a[5] == date(2025, 10, 1) else october

    _monthly_snapshots(hass).clear()
    entry = _entry(
        contract="test",
        contract_start_date="2025-10-20",
        meter="mono",
        dso_tariff_mode="impact",
    )
    extractor = _fixed_extractor(_ffm)
    legs = await _cohort_legs(
        hass, MagicMock(), extractor, "test", "wallonia", entry, october
    )
    with patch(
        "custom_components.be_electricity_prices.cohort._snapshot_for_month",
        _for_month,
    ):
        walked = await _effective_snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            "test",
            "wallonia",
            date(2026, 10, 1),
            october,
            entry,
        )
    brussels = ZoneInfo("Europe/Brussels")
    eco = datetime(2026, 10, 28, 13, tzinfo=brussels)
    pic = datetime(2026, 10, 28, 19, tzinfo=brussels)
    for snap in (legs.splice(october), walked):
        assert isinstance(snap.energy, FixedRates)
        assert snap.energy.single == pytest.approx(0.1573)
        for when, rate in ((eco, 0.1392), (pic, 0.179)):
            assert compute_breakdown(
                snap, "ores", "wallonia", when, None, "mono", "impact"
            ).energy == pytest.approx(rate), when
    # A month whose card says nothing keeps the meter's routing.
    quiet = legs.energy_on(silent, date(2026, 3, 1))
    assert isinstance(quiet, FixedRates)
    assert not quiet.day_night_under_impact
    # TotalEnergies' converse binds the same way, whichever card states it.
    te = make_snapshot(
        energy=FixedRates(
            single=0.1841, peak=0.1966, offpeak=0.1732, single_under_impact=True
        )
    )
    single = legs.energy_on(te, date(2026, 10, 1))
    assert isinstance(single, FixedRates)
    assert single.single_under_impact


async def test_cohort_freezes_the_feed_in_coefficients(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A contract that locks its offtake formula locks the feed-in one too.

    Issue #85: the customer confirmed from his own bill that he is held to the
    signing month's coefficients on BOTH legs for twelve months, while the
    integration re-priced only the offtake and credited his feed-in at the
    current card's. On his contract that is 0,94 x spot - 11 EUR/MWh against
    1 x spot - 12, which over-credits at any spot above about 16,7 EUR/MWh.

    The coefficients move and the printed indicative does not on a formula read
    per slot: ``current`` is an illustration there, and no month's index.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(
        energy=DynamicRates(factor=1.06, base=0.01272),
        injection=InjectionRates(factor=1.0, base=-0.012, current=0.058),
    )
    archived = make_snapshot(
        energy=DynamicRates(factor=1.1342, base=0.00742),
        injection=InjectionRates(factor=0.94, base=-0.011, current=0.0548),
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-06-30")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert legs.energy == DynamicRates(factor=1.1342, base=0.00742)
    assert legs.injection is not None
    assert legs.injection.factor == 0.94
    assert legs.injection.base == -0.011
    assert legs.injection.current == 0.058


async def test_the_cohort_source_is_logged_once_per_answer(
    hass: HomeAssistant, freezer: Any, caplog: Any
) -> None:
    """Which card a cohort is priced from is logged when the answer changes.

    The legs are resolved once per month a walk prices, and the line went to
    the debug log about forty times a tick on a year to date (issue #107),
    burying the lines a reporter's log was asked for.
    """
    from custom_components.be_electricity_prices import cohort
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(energy=DynamicRates(factor=1.06, base=0.01272))
    archived = make_snapshot(energy=DynamicRates(factor=1.1342, base=0.00742))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    cohort._LOGGED_SOURCE.clear()
    _monthly_snapshots(hass).clear()
    extractor = _fixed_extractor(_ffm)

    async def resolve(start: str) -> None:
        entry = _entry(contract="test", contract_start_date=start)
        await _cohort_legs(
            hass, MagicMock(), extractor, "test", "wallonia", entry, current
        )

    def logged() -> int:
        return sum("energy priced from" in r.getMessage() for r in caplog.records)

    with caplog.at_level(logging.DEBUG, logger=cohort.__name__):
        for _ in range(3):
            await resolve("2026-06-30")
        assert logged() == 1
        # Another start date is another answer.
        await resolve("2026-05-01")
        assert logged() == 2


async def test_a_keyless_cohort_logs_its_source_once_across_ticks(
    hass: HomeAssistant, freezer: Any, caplog: Any
) -> None:
    """A keyless cohort bills a settled month on the signing card and the
    running month and the live tick on the printed rate, so one remembered
    answer per contract flipped on every month of the walk and the line was
    logged every tick."""
    from custom_components.be_electricity_prices import cohort
    from custom_components.be_electricity_prices.cohort import (
        _cohort_legs,
        _effective_snapshot_for_month,
    )

    freezer.move_to("2026-10-15 12:00:00+02:00")

    def card(**rates: Any) -> SupplierSnapshot:
        return make_snapshot(energy=VariableRates(month_indexed=True, **rates))

    may = card(current=0.15, formula_factor=1.1, formula_base=0.036)
    september = card(
        current=0.16, formula_factor=1.2, formula_base=0.04, index_realised=0.10
    )
    october = card(current=0.17, formula_factor=1.2, formula_base=0.04)
    cards = {date(2026, 9, 1): september, date(2026, 10, 1): october}

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return may

    async def _for_month(*_a: object, **_k: object) -> SupplierSnapshot:
        return cards[cast(date, _a[5])]

    cohort._LOGGED_SOURCE.clear()
    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-05-10")
    extractor = _fixed_extractor(_ffm)

    def logged() -> int:
        return sum("energy priced from" in r.getMessage() for r in caplog.records)

    with (
        caplog.at_level(logging.DEBUG, logger=cohort.__name__),
        patch(
            "custom_components.be_electricity_prices.cohort._snapshot_for_month",
            _for_month,
        ),
    ):
        for _ in range(3):
            await _cohort_legs(
                hass, MagicMock(), extractor, "test", "wallonia", entry, october
            )
            for month in cards:
                await _effective_snapshot_for_month(
                    hass,
                    MagicMock(),
                    extractor,
                    "test",
                    "wallonia",
                    month,
                    october,
                    entry,
                )
        assert logged() == 2


async def test_the_cohort_credit_keeps_the_delivery_month_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A signing cohort locks the feed-in COEFFICIENTS, never the index.

    The energy leg beside it already re-splices the delivery month's settled
    index: the signing card says what the contract pays per unit of index and
    the month says what the index settled at. The injection leg carried the
    signing month's index across instead, so a cohort's credit swung on
    whether the Synergrid profile happened to be loaded, 62 EUR on a Trevion
    LifePowr entry signed in the spring, where the contract's own formula
    answers the same either way.
    """
    from custom_components.be_electricity_prices.cohort import (
        _effective_snapshot_for_month,
    )

    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = make_snapshot(
        energy=DynamicRates(factor=1.06, base=0.01272),
        injection=InjectionRates(
            factor=0.50,
            base=-0.05,
            current=0.07,
            index_realised=0.222,
            spp_indexed=True,
        ),
    )
    signing = make_snapshot(
        energy=DynamicRates(factor=1.1342, base=0.00742),
        injection=InjectionRates(
            factor=0.10,
            base=-0.013,
            current=0.05,
            index_realised=0.111,
            spp_indexed=True,
        ),
    )
    june = make_snapshot(
        energy=DynamicRates(factor=1.06, base=0.01272),
        injection=InjectionRates(
            factor=0.99,
            base=-0.99,
            current=0.06,
            index_realised=0.0545,
            spp_indexed=True,
        ),
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return signing

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-03-10")

    async def _for_month(*_a: object, **_k: object) -> SupplierSnapshot:
        # The signing month resolves to the signing card, the delivery month
        # to June's; identity with the current card is what says "no archive".
        return signing if _a[5] == date(2026, 3, 1) else june

    with patch(
        "custom_components.be_electricity_prices.cohort._snapshot_for_month",
        _for_month,
    ):
        eff = await _effective_snapshot_for_month(
            hass,
            MagicMock(),
            _fixed_extractor(_ffm),
            "test",
            "wallonia",
            date(2026, 6, 1),
            today,
            entry,
        )
    assert eff.injection is not None
    # The contract's own coefficients, from the signing card...
    assert eff.injection.factor == pytest.approx(0.10)
    assert eff.injection.base == pytest.approx(-0.013)
    # ...against June's settled index, not March's.
    assert eff.injection.index_realised == pytest.approx(0.0545)


async def test_a_keyless_cohort_bills_a_settled_month_on_its_own_formula(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A settled month carries the index it closed at, which bills a cohort's
    formula with no spot at all, so a keyless entry signed in May bills
    September on May's coefficients at September's index. It was billed
    September's stated figure, the next card's formula, while its feed-in
    was credited on May's. The running month has no index yet and keeps the
    printed rate, and the per-day walk the keyless entry takes bills the
    settled month rather than dropping it for want of a mean."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-10-15 12:00:00+02:00")

    def card(**rates: Any) -> SupplierSnapshot:
        return replace(
            _yearly_snapshot(), energy=VariableRates(month_indexed=True, **rates)
        )

    may = card(current=0.15, formula_factor=1.1, formula_base=0.036)
    september = card(
        current=0.16, formula_factor=1.2, formula_base=0.04, index_realised=0.10
    )
    october = card(current=0.17, formula_factor=1.2, formula_base=0.04)
    cards = {date(2026, 5, 1): may, date(2026, 9, 1): september}

    async def _ffm(
        _session: object, _contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        return cards.get(month)

    extractor = _fixed_extractor(_ffm)
    entry = _yearly_entry(contract_start_date="2026-05-10")
    days = _days_through(date(2026, 9, 1), date(2026, 9, 30))
    stats: dict[str, float] = {}
    _monthly_snapshots(hass).clear()
    with (
        _patch_recorder_per_entity(
            {
                "sensor.day_cons": {d: 10.0 for d in days},
                "sensor.night_cons": dict.fromkeys(days, 0.0),
                "sensor.day_inj": {},
                "sensor.night_inj": {},
            }
        ),
        patch.object(
            snapshot_months,
            "_archived_card_from_github",
            AsyncMock(return_value=None),
        ),
    ):
        live = await _cohort_legs(
            hass, MagicMock(), extractor, "test", "wallonia", entry, october
        )
        await _compute_current_year_cost(
            hass, MagicMock(), extractor, october, entry, breakdown=stats
        )
    # May's card asks no solar charge either, which bills as none printed.
    assert live.splice(october) == replace(
        october, supplier_prosumer_eur_per_kva_year=0.0
    )
    assert stats["energy_component_ytd_eur"] == pytest.approx(
        300.0 * (1.1 * 0.10 + 0.036)
    )


async def test_a_keyless_cohort_pays_the_signed_standing_charge_every_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The standing charge does not depend on the index, so a keyless cohort
    pays the signing card's on the running month and on the live tick too,
    as a keyed one does, and only the energy rate stays printed. It paid the
    current card's there and the signing card's on its settled months: a
    Mega Cosy Flex contract signed in January 2026 went from 90,10 to 105,00
    EUR a year on October."""
    from custom_components.be_electricity_prices.cohort import (
        _cohort_legs,
        _effective_snapshot_for_month,
    )

    freezer.move_to("2026-10-15 12:00:00+02:00")

    def card(fee: float, **rates: Any) -> SupplierSnapshot:
        return make_snapshot(
            energy=VariableRates(
                month_indexed=True,
                yearly_fixed_fee=fee,
                yearly_fixed_fee_exclusive_night=fee + 10.0,
                **rates,
            )
        )

    may = card(90.1, current=0.15, formula_factor=1.1, formula_base=0.036)
    october = card(105.0, current=0.17, formula_factor=1.2, formula_base=0.04)

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return may

    async def _for_month(*_a: object, **_k: object) -> SupplierSnapshot:
        return october

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-05-10")
    extractor = _fixed_extractor(_ffm)
    live = await _cohort_legs(
        hass, MagicMock(), extractor, "test", "wallonia", entry, october
    )
    with patch(
        "custom_components.be_electricity_prices.cohort._snapshot_for_month",
        _for_month,
    ):
        running = await _effective_snapshot_for_month(
            hass,
            MagicMock(),
            extractor,
            "test",
            "wallonia",
            date(2026, 10, 1),
            october,
            entry,
        )
    for billed in (live.splice(october).energy, running.energy):
        assert isinstance(billed, VariableRates)
        assert billed.current == pytest.approx(0.17)
        assert yearly_fixed_fee_for_meter(billed, "mono") == pytest.approx(90.1)
        assert yearly_fixed_fee_for_meter(billed, "exclusive_night") == pytest.approx(
            100.1
        )


async def test_the_live_cohort_leg_carries_no_signing_month_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A spot-monthly signing card carries the index its own month settled
    at, and a leg carrying an index bills on it with no mean. On the live
    tick that put the signing month's price on the day and night sensors
    while the running month had no mean yet: a Trevion Groene Stroom Flex
    cohort signed in March showed March's price."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs
    from custom_components.be_electricity_prices.pricing import (
        static_energy_eur_per_kwh,
    )

    freezer.move_to("2026-10-15 12:00:00+02:00")
    march = make_snapshot(
        energy=SpotMonthlyRates(factor=1.1, base=0.02, index_realised=0.0979)
    )
    october = make_snapshot(energy=SpotMonthlyRates(factor=1.2, base=0.03))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return march

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-03-05", api_key="k")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, october
    )
    assert isinstance(legs.energy, SpotMonthlyRates)
    assert legs.energy.factor == pytest.approx(1.1)
    assert legs.energy.index_realised is None
    assert static_energy_eur_per_kwh(legs.energy, "single") is None


@pytest.mark.parametrize("api_key", [None, "k"])
async def test_a_month_before_the_signing_month_bills_its_own_card(
    hass: HomeAssistant, freezer: Any, api_key: str | None
) -> None:
    """A year to date counted from 1 January takes in months the contract
    was not signed for yet, and those bill on their own card, as an entry
    with no start date bills them. They were billed on the signing card's
    formula at their index, keyed or not: an Engie Direct Online contract
    signed in August came out 13 EUR under its own cards over January to
    July. A fixed cohort's earlier months are not on its locked rate either,
    nor its feed-in formula."""
    from custom_components.be_electricity_prices.cohort import (
        _effective_snapshot_for_month,
    )

    freezer.move_to("2026-10-15 12:00:00+02:00")

    def variable(**rates: Any) -> SupplierSnapshot:
        return make_snapshot(energy=VariableRates(month_indexed=True, **rates))

    may = variable(current=0.15, formula_factor=1.1, formula_base=0.036)
    april = variable(
        current=0.14, formula_factor=1.2, formula_base=0.04, index_realised=0.10
    )
    june = variable(
        current=0.16, formula_factor=1.3, formula_base=0.05, index_realised=0.11
    )
    october = variable(current=0.17, formula_factor=1.2, formula_base=0.04)
    cards = {date(2026, 4, 1): april, date(2026, 5, 1): may, date(2026, 6, 1): june}

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return cards[date(2026, 5, 1)]

    async def _for_month(*_a: object, **_k: object) -> SupplierSnapshot:
        return cards[cast(date, _a[5])]

    _monthly_snapshots(hass).clear()
    data: dict[str, object] = {"contract": "test", "contract_start_date": "2026-05-10"}
    if api_key:
        data["api_key"] = api_key
    entry = _entry(**data)

    async def billed(month: date, current: SupplierSnapshot) -> SupplierSnapshot:
        with patch(
            "custom_components.be_electricity_prices.cohort._snapshot_for_month",
            _for_month,
        ):
            return await _effective_snapshot_for_month(
                hass,
                MagicMock(),
                _fixed_extractor(_ffm),
                "test",
                "wallonia",
                month,
                current,
                entry,
            )

    def rate(snap: SupplierSnapshot) -> float:
        energy = snap.energy
        if isinstance(energy, SpotMonthlyRates):
            assert energy.index_realised is not None
            return energy.factor * energy.index_realised + energy.base
        assert isinstance(energy, VariableRates)
        return energy.current

    # April on its own card: printed without a key, its own formula with one.
    assert rate(await billed(date(2026, 4, 1), october)) == pytest.approx(
        0.14 if api_key is None else 1.2 * 0.10 + 0.04
    )
    # From the signing month on, the formula signed.
    assert rate(await billed(date(2026, 6, 1), october)) == pytest.approx(
        1.1 * 0.11 + 0.036
    )

    signing = make_snapshot(
        energy=FixedRates(single=0.20),
        injection=InjectionRates(
            factor=0.80, base=-0.0271, current=0.0412, month_indexed=True
        ),
    )
    march = make_snapshot(
        energy=FixedRates(single=0.25),
        injection=InjectionRates(
            factor=0.84, base=-0.0265, current=0.0398, month_indexed=True
        ),
    )
    cards.clear()
    cards.update({date(2026, 3, 1): march, date(2026, 5, 1): signing})
    _monthly_snapshots(hass).clear()
    assert await billed(date(2026, 3, 1), signing) is march


@pytest.mark.parametrize(
    ("start", "card", "first"),
    [
        # A switcher signs on the card of the month before supply begins:
        # July was billed on June's locked rate for a contract supplied from
        # August.
        ("2026-08-01", "2026-06-15", date(2026, 8, 1)),
        # A renewal re-signs a supply that began years ago onto a later card:
        # January to July were on the terms it renewed, not on August's card.
        ("2020-03-01", "2026-08-10", date(2026, 8, 1)),
    ],
)
async def test_a_month_before_the_cohort_bills_its_own_card(
    hass: HomeAssistant, freezer: Any, start: str, card: str, first: date
) -> None:
    """The signed formula bills from the later of the tariff card month and
    the start date's month, and every month before it on its own card."""
    from custom_components.be_electricity_prices.cohort import (
        _effective_snapshot_for_month,
    )

    freezer.move_to("2026-10-15 12:00:00+02:00")
    signed = make_snapshot(energy=FixedRates(single=0.30))
    cards = {
        date(2026, m, 1): make_snapshot(energy=FixedRates(single=0.10 + m / 100))
        for m in range(1, 11)
    }

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return signed

    async def _for_month(*_a: object, **_k: object) -> SupplierSnapshot:
        return cards[cast(date, _a[5])]

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date=start, tariff_card_date=card)

    async def billed(month: date) -> SupplierSnapshot:
        with patch(
            "custom_components.be_electricity_prices.cohort._snapshot_for_month",
            _for_month,
        ):
            return await _effective_snapshot_for_month(
                hass,
                MagicMock(),
                _fixed_extractor(_ffm),
                "test",
                "wallonia",
                month,
                cards[date(2026, 10, 1)],
                entry,
            )

    for month in sorted(cards)[:-1]:
        snap = await billed(month)
        if month < first:
            assert snap is cards[month], month
        else:
            assert isinstance(snap.energy, FixedRates)
            assert snap.energy.single == pytest.approx(0.30), month


async def test_a_keyless_cohort_credits_each_past_month_at_its_own_cards_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With no ENTSO-E key a past month that has not settled is credited at the
    index its own card was printed at, on the formula signed.

    The frozen leg was built on TODAY's card, so every month of the year to
    date carried today's printed figure. On Eneco Power Fix signed in January
    the cards print 4,12 to 6,38 c/kWh from January to August, and all eight
    months were credited September's 7,86: the running bill came out 63,53 EUR
    too low by late September on 3000 kWh a year exported. The month's own
    figure is no answer either: it is that month's formula, sold to the
    customers who signed then (issue #233).
    """
    from custom_components.be_electricity_prices.cohort import (
        _effective_snapshot_for_month,
    )

    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = make_snapshot(
        energy=FixedRates(single=0.30),
        injection=InjectionRates(
            factor=0.84, base=-0.03, current=0.0786, month_indexed=True
        ),
    )
    signing = make_snapshot(
        energy=FixedRates(single=0.20),
        injection=InjectionRates(
            factor=0.80, base=-0.0271, current=0.0412, month_indexed=True
        ),
    )
    may = make_snapshot(
        energy=FixedRates(single=0.25),
        injection=InjectionRates(
            factor=0.84, base=-0.0265, current=0.0398, month_indexed=True
        ),
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return signing

    async def _for_month(*_a: object, **_k: object) -> SupplierSnapshot:
        return signing if _a[5] == date(2026, 1, 1) else may

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-01-15")
    with patch(
        "custom_components.be_electricity_prices.cohort._snapshot_for_month",
        _for_month,
    ):
        eff = await _effective_snapshot_for_month(
            hass,
            MagicMock(),
            _fixed_extractor(_ffm),
            "test",
            "wallonia",
            date(2026, 5, 1),
            today,
            entry,
        )
    assert eff.injection is not None
    assert eff.injection.factor == pytest.approx(0.80)
    assert eff.injection.base == pytest.approx(-0.0271)
    # May's card prints 3,98 at an index of 78,93, where January's gives 3,60.
    index = (0.0398 + 0.0265) / 0.84
    credited = 0.80 * index - 0.0271
    assert credited == pytest.approx(0.03604, abs=5e-6)
    assert eff.injection.current == pytest.approx(credited)
    assert _historical_injection_rate(eff.injection, None) == pytest.approx(credited)
    # The month has not settled for it.
    assert eff.injection.index_realised is None


async def test_cohort_freezes_a_feed_in_slot_triplet(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Engie Empower Flextime prints one EPEXDAM formula per band on the
    feed-in side, and the card fixes them per signing month like the energy
    formulas beside them ("Les formules de prix sont valables pour tous les
    contrats conclus en ...").

    The freeze only looked at the single ``factor`` / ``base`` pair, which
    these cards leave unset, so an August signer was billed August's energy
    formulas beside September's feed-in triplet: 30,26 EUR a year at 3000 kWh
    exported. Real coefficients, August against September 2026.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = make_snapshot(
        energy=FixedRates(single=0.30),
        injection=InjectionRates(
            current=0.05836,
            peak=0.12975,
            transition=0.05836,
            offpeak=0.00043,
            factor_peak=1.001,
            base_peak=0.0003,
            factor_transition=0.449,
            base_transition=0.0003,
            factor_offpeak=0.001,
            base_offpeak=0.0003,
            month_indexed=True,
        ),
    )
    august = make_snapshot(
        energy=FixedRates(single=0.20),
        injection=InjectionRates(
            current=0.06017,
            peak=0.09994,
            transition=0.06148,
            offpeak=0.01822,
            factor_peak=0.912,
            base_peak=0.0003,
            factor_transition=0.56,
            base_transition=0.0003,
            factor_offpeak=0.164,
            base_offpeak=0.0003,
            month_indexed=True,
        ),
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return august

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-08-10")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, today
    )
    assert legs.injection is not None
    assert (legs.injection.factor_peak, legs.injection.base_peak) == (0.912, 0.0003)
    assert legs.injection.factor_transition == pytest.approx(0.56)
    assert legs.injection.factor_offpeak == pytest.approx(0.164)
    # And the triplet a keyless entry is credited is August's formulas at the
    # index September's was printed at, 129,32 EUR/MWh.
    index = (0.12975 - 0.0003) / 1.001
    assert legs.injection.peak == pytest.approx(0.912 * index + 0.0003)
    assert legs.injection.transition == pytest.approx(0.56 * index + 0.0003)
    assert legs.injection.offpeak == pytest.approx(0.164 * index + 0.0003)


_SIGNED = InjectionRates(factor=0.2, base=-0.006, current=0.012, month_indexed=True)
_LATER = InjectionRates(factor=0.4, base=-0.005, current=0.093, month_indexed=True)


@pytest.mark.parametrize(
    ("signed", "later", "expected"),
    [
        # 0,093 is December's formula at 245 EUR/MWh.
        pytest.param(_SIGNED, _LATER, 0.2 * 0.245 - 0.006, id="running-month"),
        pytest.param(
            replace(_SIGNED, month_indexed=False, spp_indexed=True),
            replace(_LATER, month_indexed=False, spp_indexed=True),
            0.2 * 0.245 - 0.006,
            id="solar-weighted",
        ),
        # A stated figure is no formula of its own card's; the index is.
        pytest.param(
            _SIGNED,
            replace(_LATER, index_realised=0.2, settled_as_stated=True),
            0.2 * 0.2 - 0.006,
            id="settled-month",
        ),
        # The card is on another index, so its figure is no reading of this one:
        # the figure of the card signed stands.
        pytest.param(
            _SIGNED,
            replace(_LATER, month_indexed=False, spp_indexed=True),
            0.012,
            id="another-index",
        ),
        pytest.param(
            replace(_SIGNED, month_indexed=False, current=None),
            replace(_LATER, month_indexed=False, spp_indexed=True, index_realised=0.2),
            None,
            id="signed-per-hour",
        ),
        # Nothing tells the index: the card's figure stands.
        pytest.param(
            _SIGNED,
            replace(_LATER, current=0.01, minimum=0.01),
            0.01,
            id="figure-at-its-minimum",
        ),
        pytest.param(
            _SIGNED,
            replace(_LATER, current=0.0, floor_at_zero=True),
            0.0,
            id="figure-at-zero",
        ),
        # Stated by the next card, on a formula this one does not carry.
        pytest.param(
            _SIGNED,
            replace(_LATER, settled_as_stated=True),
            0.093,
            id="stated-without-its-index",
        ),
        pytest.param(
            _SIGNED, replace(_LATER, factor=None, base=None), 0.093, id="no-formula"
        ),
        pytest.param(_SIGNED, replace(_LATER, factor=0.0), 0.093, id="no-factor"),
        pytest.param(_SIGNED, replace(_LATER, current=None), None, id="no-figure"),
    ],
)
def test_a_signed_feed_in_is_credited_at_the_index_the_card_prints_at(
    signed: InjectionRates, later: InjectionRates, expected: float | None
) -> None:
    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_injection_from_archived,
    )

    leg = _cohort_injection_from_archived(
        make_snapshot(injection=signed), make_snapshot(injection=later)
    )
    assert leg is not None
    assert (leg.factor, leg.base) == (0.2, -0.006)
    assert leg.current == (None if expected is None else pytest.approx(expected))
    same = signed.spp_indexed == later.spp_indexed
    assert leg.index_realised == (later.index_realised if same else None)


@pytest.mark.parametrize(
    ("signed", "kept"),
    [
        pytest.param(_SIGNED, True, id="formula"),
        pytest.param(
            replace(_SIGNED, index_realised=0.1, settled_as_stated=True),
            True,
            id="settled-month",
        ),
        pytest.param(
            InjectionRates(current=0.01, fixed_for_term=True), True, id="fixed"
        ),
        # A figure alone is that month's own terms.
        pytest.param(InjectionRates(current=0.05), False, id="figure"),
    ],
)
def test_a_signed_feed_in_stands_on_a_card_that_prints_none(
    signed: InjectionRates, kept: bool
) -> None:
    """OCTA+'s cards since January 2027 name no feed-in price: a contract signed
    before was credited nothing from then on."""
    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_injection_from_archived,
    )

    leg = _cohort_injection_from_archived(
        make_snapshot(injection=signed), make_snapshot(injection=None)
    )
    assert leg == (
        replace(signed, index_realised=None, settled_as_stated=False) if kept else None
    )


def test_each_register_signed_is_credited_at_the_index_the_card_prints_at() -> None:
    """A Luminus card of early 2025 prints a feed-in formula per register and
    the later ones one for both, whose figure a keyless two-register meter was
    credited on each."""
    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_injection_from_archived,
    )

    signed = InjectionRates(
        current=0.04,
        factor=0.644,
        base=-0.0159,
        month_indexed=True,
        bi_hourly=True,
        peak=0.05,
        offpeak=0.02,
        factor_peak=0.794,
        base_peak=-0.0159,
        factor_offpeak=0.414,
        base_offpeak=-0.0159,
    )
    later = InjectionRates(
        current=0.481 * 0.1 - 0.0114, factor=0.481, base=-0.0114, month_indexed=True
    )
    leg = _cohort_injection_from_archived(
        make_snapshot(injection=signed), make_snapshot(injection=later)
    )
    assert leg is not None and leg.bi_hourly
    assert (leg.current, leg.peak, leg.offpeak) == pytest.approx(
        (0.0485, 0.0635, 0.0255)
    )


async def test_cohort_keeps_the_index_its_feed_in_formula_was_signed_on(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Trevion LifePowr moved its feed-in from the quarter-hour Belpex to the
    month's solar-weighted Belpex_SPP in June 2026. An April signer's card
    reads "0,1 x Belpex 15 MTU - 1,3", September's "0,090 * Belpex_SPP_BE -
    1,5".

    The freeze copied April's coefficients onto September's leg and kept its
    flags, so the April contract was credited 1,0 x SPP month mean - 13
    EUR/MWh: a formula neither card prints, flat all month where the contract
    moves every quarter-hour. The signed formula brings the index it reads.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs
    from custom_components.be_electricity_prices.spot_stats import (
        _injection_on_month_mean,
    )

    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = make_snapshot(
        energy=FixedRates(single=0.30),
        injection=InjectionRates(
            factor=0.90,
            base=-0.015,
            current=0.056199,
            spp_indexed=True,
            index_realised=0.0791,
        ),
    )
    april = make_snapshot(
        energy=FixedRates(single=0.20),
        injection=InjectionRates(factor=1.0, base=-0.013),
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return april

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-04-10")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, today
    )
    assert legs.injection is not None
    assert (legs.injection.factor, legs.injection.base) == (1.0, -0.013)
    assert not legs.injection.spp_indexed
    # A month's settled index belongs to a month formula only.
    assert legs.injection.index_realised is None
    priced = replace(today, injection=legs.injection)
    assert not _injection_on_month_mean(priced)


@pytest.mark.parametrize(
    ("signed", "today_leg", "floor_at_zero", "minimum"),
    [
        pytest.param(
            InjectionRates(factor=0.6, base=-0.015, spp_indexed=True, minimum=0.0),
            InjectionRates(
                factor=0.6, base=-0.015, current=0.0278, spp_indexed=True, minimum=0.01
            ),
            False,
            0.0,
            id="energyvision-guarantee-raised",
        ),
        pytest.param(
            InjectionRates(factor=1.0, base=-0.013, floor_at_zero=True),
            InjectionRates(factor=1.0, base=-0.013, current=0.05),
            True,
            None,
            id="floor-dropped",
        ),
    ],
)
async def test_cohort_keeps_the_floor_its_feed_in_formula_was_signed_with(
    hass: HomeAssistant,
    freezer: Any,
    signed: InjectionRates,
    today_leg: InjectionRates,
    floor_at_zero: bool,
    minimum: float | None,
) -> None:
    """EnergyVision's 3 jaar vast card credits 0,6 x Belpex_SPP - 1,5 all year
    and guarantees the result "in elk geval 0 EURcent/kWh" up to April 2026, 1
    from May. A floor belongs to the formula it guards, as the index it reads
    does, so a January signer keeps the 0 their own card promised and a card
    that drops a floor does not take it from a cohort that signed with it."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = make_snapshot(energy=FixedRates(single=0.30), injection=today_leg)
    january = make_snapshot(energy=FixedRates(single=0.20), injection=signed)

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return january

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-01-15")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, today
    )
    assert legs.injection is not None
    assert legs.injection.floor_at_zero is floor_at_zero
    assert legs.injection.minimum == minimum


async def test_a_past_month_is_re_priced_on_its_own_card_not_todays(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With no signing month named there is no cohort lock, so each delivery
    month is billed on the card that was in force for it.

    The month-indexed leg was always built from the CURRENT card, so a
    year-to-date walk re-priced January on September's coefficients. They move
    every month on these products: Engie's January card reads
    "2,4016 + (0,1200 x EPEXDAM)" against September's "1,8432 + (0,1177 x
    EPEXDAM)". Worth about 12 EUR a year on Direct Online, and it reached only
    entries carrying an ENTSO-E key, so the option sold as making past months
    more accurate made them less.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = make_snapshot(
        energy=VariableRates(
            current=0.20, month_indexed=True, formula_factor=1.177, formula_base=0.0184
        )
    )
    january = make_snapshot(
        energy=VariableRates(
            current=0.15, month_indexed=True, formula_factor=1.200, formula_base=0.0240
        )
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return today

    _monthly_snapshots(hass).clear()
    # No contract_start_date: no cohort, so nothing is locked.
    entry = _entry(contract="test", api_key="k")

    legs = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        entry,
        today,
        month_snapshot=january,
    )
    # A month-indexed variable card re-prices as the monthly-mean leg.
    assert isinstance(legs.energy, SpotMonthlyRates)
    assert legs.energy.factor == pytest.approx(1.200)
    assert legs.energy.base == pytest.approx(0.0240)

    # The live path names no month, and there the current card IS that month's.
    live = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, today
    )
    assert isinstance(live.energy, SpotMonthlyRates)
    assert live.energy.factor == pytest.approx(1.177)


async def test_a_start_date_with_no_signing_card_re_prices_each_month_on_its_own(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A start date no archive holds a card for locks nothing, so each month
    is billed on its own card, as it is with no start date at all. The
    fallback took the current card's leg instead, so a year-to-date walk
    re-priced January on today's coefficients, and moved it onto today's VAT
    rather than leaving it on the month's own."""
    from custom_components.be_electricity_prices import cohort

    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = make_snapshot(
        energy=VariableRates(
            current=0.20, month_indexed=True, formula_factor=1.177, formula_base=0.0184
        )
    )
    january = make_snapshot(
        energy=VariableRates(
            current=0.15, month_indexed=True, formula_factor=1.200, formula_base=0.0240
        )
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return today

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", api_key="k", contract_start_date="2024-03-15")
    with patch.object(cohort, "month_card", AsyncMock(return_value=None)):
        legs = await cohort._cohort_legs(
            hass,
            MagicMock(),
            _fixed_extractor(_ffm),
            "test",
            "wallonia",
            entry,
            today,
            month_snapshot=january,
        )
        live = await cohort._cohort_legs(
            hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, today
        )
    assert isinstance(legs.energy, SpotMonthlyRates)
    assert legs.energy.factor == pytest.approx(1.200)
    assert legs.energy.base == pytest.approx(0.0240)
    assert legs.vat_rate is None
    assert isinstance(live.energy, SpotMonthlyRates)
    assert live.energy.factor == pytest.approx(1.177)


def test_the_month_is_priced_on_its_own_card_at_the_only_site_that_can() -> None:
    """``_cohort_legs`` honours ``month_snapshot``; something has to pass it.

    ``test_a_past_month_is_re_priced_on_its_own_card_not_todays`` calls
    ``_cohort_legs`` directly and proves the parameter is read.
    ``_effective_snapshot_for_month`` is its only caller, and reverting that
    line to ``month_snapshot=None`` left the whole cohort slice green: the
    half nobody was billing on ships untested, which is the half the users
    have. Held on the source, because the wiring is the whole claim.
    """
    import inspect

    from custom_components.be_electricity_prices import cohort

    source = inspect.getsource(cohort._effective_snapshot_for_month)
    assert "month_snapshot=snap_m" in source, (
        "_effective_snapshot_for_month must hand _cohort_legs the month's own "
        "card, or every past month re-prices on today's"
    )


async def test_cohort_leaves_a_printed_only_feed_in_alone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card that publishes only a monthly figure re-prices every month by its
    own terms, so freezing it would invent a lock the contract does not have.
    Nothing to freeze means no override at all."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(
        energy=FixedRates(single=0.30), injection=InjectionRates(current=0.060)
    )
    archived = make_snapshot(
        energy=FixedRates(single=0.20), injection=InjectionRates(current=0.050)
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-11-10")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert legs.energy == FixedRates(single=0.20)
    assert legs.injection is None


@pytest.mark.parametrize(
    ("signing_fixed", "delivery_fixed"),
    [
        pytest.param(True, True, id="every-card-fixes-it"),
        pytest.param(True, False, id="later-cards-drop-the-sentence"),
        pytest.param(False, True, id="later-cards-add-the-sentence"),
    ],
)
async def test_cohort_keeps_a_feed_in_price_fixed_for_the_term(
    hass: HomeAssistant, freezer: Any, signing_fixed: bool, delivery_fixed: bool
) -> None:
    """Mega's fixed cards fix the feed-in price with the consumption price:
    "le prix de rachat de votre energie injectee sur le reseau sera fixe
    egalement pour une duree d'un an". The printed figure IS the contract
    there, so a January Online Fixed signer is credited January's 0,98 c/kWh
    for the term, live and on every past month, where today's card prints
    3,56: 77,40 EUR a year at 3000 kWh exported.

    The sentence binds the contract it was printed on, so the SIGNING card
    decides: a later card dropping it does not release the cohort, and one
    adding it does not lock a cohort whose own card never said so."""
    from custom_components.be_electricity_prices.cohort import (
        _cohort_legs,
        _effective_snapshot_for_month,
    )

    freezer.move_to("2026-09-15 12:00:00+02:00")
    today = make_snapshot(
        energy=FixedRates(single=0.30),
        injection=InjectionRates(current=0.0356, fixed_for_term=delivery_fixed),
    )
    january = make_snapshot(
        energy=FixedRates(single=0.20),
        injection=InjectionRates(current=0.0098, fixed_for_term=signing_fixed),
    )
    may = make_snapshot(
        energy=FixedRates(single=0.25),
        injection=InjectionRates(current=0.0145, fixed_for_term=delivery_fixed),
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return january

    async def _for_month(*_a: object, **_k: object) -> SupplierSnapshot:
        return january if _a[5] == date(2026, 1, 1) else may

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-01-15")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, today
    )
    live = legs.splice(today).injection
    assert live is not None
    assert live.current == pytest.approx(0.0098 if signing_fixed else 0.0356)
    with patch(
        "custom_components.be_electricity_prices.cohort._snapshot_for_month",
        _for_month,
    ):
        eff = await _effective_snapshot_for_month(
            hass,
            MagicMock(),
            _fixed_extractor(_ffm),
            "test",
            "wallonia",
            date(2026, 5, 1),
            today,
            entry,
        )
    assert eff.injection is not None
    assert eff.injection.current == pytest.approx(0.0098 if signing_fixed else 0.0145)


async def test_cohort_card_names_the_card_the_legs_came_off(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Issue #96: the price alone cannot say which card produced it.

    energie.be printed the same formula from May to August 2026, so four
    signing months billed identically and the entry looked stuck on one card.
    The label the cohort resolved to is the only thing that tells those apart
    from the outside.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(
        energy=DynamicRates(factor=1.0812, base=0.005194),
        publication_label="september 2026",
    )
    archived = make_snapshot(
        energy=DynamicRates(factor=1.1024, base=0.0053),
        publication_label="juni 2026",
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-06-01")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert legs.card == "juni 2026"


async def test_cohort_asks_for_the_tariff_card_month_not_the_start_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The archive is addressed by the card month when the entry names one.

    Issue #96: a contract signed in June and supplied from July is billed on
    June's card for the term, so asking the archive for July billed the wrong
    cohort. Measured on Eneco's fixed card, July 2026 is 0,1681 EUR/kWh and
    August 0,2028, so one month late is 121 EUR/yr at 3500 kWh.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(
        energy=FixedRates(single=0.30), publication_label="september 2026"
    )
    cards = {
        date(2026, 6, 1): make_snapshot(
            energy=FixedRates(single=0.1681), publication_label="juni 2026"
        ),
        date(2026, 7, 1): make_snapshot(
            energy=FixedRates(single=0.2028), publication_label="juli 2026"
        ),
    }
    asked: list[date] = []

    async def _ffm(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot | None:
        asked.append(year_month)
        return cards.get(year_month)

    _monthly_snapshots(hass).clear()
    entry = _entry(
        contract="test",
        contract_start_date="2026-07-01",
        tariff_card_date="2026-06-18",
    )
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert asked == [date(2026, 6, 1)]
    assert legs.energy == FixedRates(single=0.1681)
    assert legs.card == "juni 2026"


async def test_cohort_reads_a_card_month_with_no_start_date(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The card month alone puts an entry on a cohort, with no start date.

    The configuration the reporter on issue #96 came back with: tariff card
    month set to June, contract start date left blank, because the month the
    card names is the one thing they knew. The tests written when the field
    shipped all set both dates, so the one combination anybody actually
    reported was the one nothing covered.

    The start date is the FALLBACK, not the gate. Reading it as a gate would
    leave this entry on the current card, which for energie.be in September is
    a different coefficient and a 10 EUR/yr cheaper standing charge.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-13 12:00:00+02:00")
    current = make_snapshot(
        energy=FixedRates(single=0.30), publication_label="september 2026"
    )
    cards = {
        date(2026, 6, 1): make_snapshot(
            energy=FixedRates(single=0.1681), publication_label="juni 2026"
        ),
        date(2026, 8, 1): make_snapshot(
            energy=FixedRates(single=0.2028), publication_label="augustus 2026"
        ),
    }
    asked: list[date] = []

    async def _ffm(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot | None:
        asked.append(year_month)
        return cards.get(year_month)

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", tariff_card_date="2026-06-01")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert asked == [date(2026, 6, 1)]
    assert legs.energy == FixedRates(single=0.1681)
    assert legs.card == "juni 2026"


async def test_cohort_locks_both_legs_from_a_card_month_alone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Issue #96 as reported: a dynamic contract, card month and nothing else.

    energie.be Dynamisch, where the price alone can never show whether the
    field took effect: the May, June, July and August cards all print the same
    1,04 x Belpex + 0,50 and the same 25 EUR/jaar, so a June entry and an
    August entry are obliged to publish the same number. September is the one
    that differs, so landing on June rather than on the current card is what
    has to be asserted, and the feed-in leg has to come from the same card as
    the offtake one (issue #85).
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-13 12:00:00+02:00")
    june_energy = DynamicRates(factor=1.1024, base=0.0053, yearly_fixed_fee=25.0)
    current = make_snapshot(
        energy=DynamicRates(factor=1.0812, base=0.005194, yearly_fixed_fee=15.0),
        publication_label="september 2026",
        injection=InjectionRates(factor=1.01, base=-0.0098),
    )
    june = make_snapshot(
        energy=june_energy,
        publication_label="juni 2026",
        injection=InjectionRates(factor=1.0, base=-0.0098),
    )

    async def _ffm(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot | None:
        return june if year_month == date(2026, 6, 1) else None

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", region="flanders", tariff_card_date="2026-06-01")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "flanders", entry, current
    )
    assert legs.energy == june_energy
    assert legs.card == "juni 2026"
    assert legs.injection is not None
    assert legs.injection.factor == 1.0


async def test_cohort_card_says_which_month_the_archive_could_not_serve(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A start date that retrieved nothing bills the current card.

    Publishing the current card's label on its own would be indistinguishable
    from a cohort that resolved, which is exactly the ambiguity this attribute
    exists to remove, so the month that came up empty is named.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(
        energy=FixedRates(single=0.30), publication_label="september 2026"
    )
    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-06-01")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(None), "test", "wallonia", entry, current
    )
    assert legs.energy is None
    assert legs.card == "september 2026 (no archived card for 2026-06)"


async def test_cohort_card_says_when_the_signing_card_bills_nothing(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A keyless variable cohort retrieves its signing card but cannot
    re-price the running month on it: the re-priced leg needs spots, so
    energy and feed-in bill the current card's printed figures, as with no
    start date. Naming the signing card alone told the user the start date
    was doing something it was not, and saying it was not re-priced at all
    hid that the settled months are. With a key the same card is billed and
    is named."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs
    from custom_components.be_electricity_prices.const import CONF_API_KEY

    freezer.move_to("2026-10-05 12:00:00+02:00")
    current = make_snapshot(
        energy=VariableRates(
            current=0.2291, month_indexed=True, formula_factor=1.2, formula_base=0.04
        ),
        publication_label="octobre 2026",
        injection=InjectionRates(
            current=0.0604, factor=0.9, base=-0.02, month_indexed=True
        ),
    )
    may = make_snapshot(
        energy=VariableRates(
            current=0.1381, month_indexed=True, formula_factor=1.1, formula_base=0.036
        ),
        publication_label="mai 2026",
        injection=InjectionRates(
            current=0.0018, factor=0.85, base=-0.022, month_indexed=True
        ),
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return may

    _monthly_snapshots(hass).clear()
    keyless = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        _entry(contract="test", contract_start_date="2026-05-15"),
        current,
    )
    assert keyless.splice(current).energy == current.energy
    assert keyless.card == (
        "octobre 2026 (signing card mai 2026 not re-priced while the month runs:"
        " no ENTSO-E key)"
    )
    keyed = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        _entry(
            contract="test", contract_start_date="2026-05-15", **{CONF_API_KEY: "k"}
        ),
        current,
    )
    assert keyed.energy is not None
    assert keyed.card == "mai 2026"
    # The keyless setting is a day-ahead source like the key: same legs.
    _monthly_snapshots(hass).clear()
    on_keyless = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        _entry(contract="test", contract_start_date="2026-05-15", keyless_spots=True),
        current,
    )
    assert on_keyless.card == keyed.card
    assert on_keyless.energy == keyed.energy
    assert on_keyless.injection == keyed.injection

    # A card printing resolved TOU bands and no formula has nothing to
    # re-price either, key or not; a feed-in price fixed for the term on it
    # is billed whatever the key, and then the card is named again.
    tou = make_snapshot(
        energy=TimeOfUseRates(peak=0.3, transition=0.25, offpeak=0.2),
        publication_label="mai 2026",
    )

    async def _tou(*_a: object, **_k: object) -> SupplierSnapshot:
        return tou

    _monthly_snapshots(hass).clear()
    legs = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_tou),
        "test",
        "wallonia",
        _entry(
            contract="test", contract_start_date="2026-05-15", **{CONF_API_KEY: "k"}
        ),
        replace(current, injection=None),
    )
    assert legs.card == (
        "octobre 2026 (signing card mai 2026 not re-priced: no formula on it to"
        " re-price)"
    )
    fixed_feed_in = replace(
        tou, injection=InjectionRates(current=0.05, fixed_for_term=True)
    )

    async def _fixed_feed_in(*_a: object, **_k: object) -> SupplierSnapshot:
        return fixed_feed_in

    _monthly_snapshots(hass).clear()
    legs = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_fixed_feed_in),
        "test",
        "wallonia",
        _entry(contract="test", contract_start_date="2026-05-15"),
        current,
    )
    assert legs.injection is not None and legs.injection.fixed_for_term
    assert legs.card == "mai 2026"


async def test_cohort_card_is_the_current_card_for_a_start_this_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Signed this month: the current card IS the signing-month card, so there
    is nothing missing to report."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(
        energy=FixedRates(single=0.30), publication_label="september 2026"
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        raise AssertionError("the running month must not be fetched")

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-09-01")
    legs = await _cohort_legs(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert legs.card == "september 2026"


async def test_cohort_card_empty_without_a_start_date(hass: HomeAssistant) -> None:
    """No start date, nothing to say: the attribute stays off the sensor."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    current = make_snapshot(
        energy=FixedRates(single=0.30), publication_label="september 2026"
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        raise AssertionError("no start date must not reach the archive")

    _monthly_snapshots(hass).clear()
    legs = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        _entry(contract="test"),
        current,
    )
    assert legs.card == ""


async def test_cohort_energy_leg_none_without_start_date(hass: HomeAssistant) -> None:
    current = make_snapshot(energy=FixedRates(single=0.30))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return make_snapshot(energy=FixedRates(single=0.20))

    _monthly_snapshots(hass).clear()
    leg = await _cohort_energy_leg(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        _entry(contract="test"),
        current,
    )
    assert leg is None


async def test_cohort_energy_leg_none_for_this_month_or_future(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return make_snapshot(energy=FixedRates(single=0.20))

    _monthly_snapshots(hass).clear()
    ext = _fixed_extractor(_ffm)
    for start in ("2026-07-01", "2026-08-01"):
        entry = _entry(contract="test", contract_start_date=start)
        leg = await _cohort_energy_leg(
            hass, MagicMock(), ext, "test", "wallonia", entry, current
        )
        assert leg is None, start


async def test_cohort_energy_leg_manual_applies_from_a_start_date_this_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Issue #54: the step accepts any start date up to today, so a contract
    signed earlier this month collected a signing rate that was then ignored
    until the month rolled over -- at which point the price jumped."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        raise AssertionError("this month's card is the current one, do not fetch")

    _monthly_snapshots(hass).clear()
    entry = _entry(
        # A registered fixed contract: the step, and so the rate, is
        # offered only on the kinds it can price.
        supplier="eneco",
        contract="power_fix",
        contract_start_date="2026-07-01",
        **{CONF_MANUAL_ENERGY_SINGLE: 0.21},
    )
    leg = await _cohort_energy_leg(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "power_fix",
        "wallonia",
        entry,
        current,
    )
    assert leg == FixedRates(single=0.21)


async def test_cohort_energy_leg_none_when_no_archive(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A non-archive supplier (_snapshot_for_month returns the current
    snapshot itself) must not pretend to have retrieved a cohort rate.
    Relies on the _snapshot_for_month fallback-returns-same-object contract
    pinned by test_snapshot_for_month_falls_back_to_current_when_no_archive."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30))
    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-11-10")
    leg = await _cohort_energy_leg(
        hass, MagicMock(), _fixed_extractor(None), "test", "wallonia", entry, current
    )
    assert leg is None


async def test_cohort_month_indexed_card_keeps_its_index_without_a_signing_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A Cociter Variable or Eneco Flex card prints last month's index and says
    so, and without a cohort month it is re-priced on the delivery month's
    mean. Naming a month the archive cannot serve used to switch that off and
    bill the printed figure instead, as if the date had frozen a rate nobody
    signed: a contract signed this month, a supplier that keeps no archive,
    and a month older than the archive reaches all did it."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(
        energy=VariableRates(
            current=0.1126,
            formula_factor=1.0,
            formula_base=0.02,
            month_indexed=True,
        )
    )

    async def _no_such_month(*_a: object, **_k: object) -> SupplierSnapshot | None:
        return None

    async def _do_not_fetch(*_a: object, **_k: object) -> SupplierSnapshot:
        raise AssertionError("this month's card is the current one, do not fetch")

    expected = _month_indexed_leg(current, _entry(contract="test", api_key="k"))
    assert isinstance(expected, SpotMonthlyRates)
    cases = (
        ("signed this month", _fixed_extractor(_do_not_fetch), "2026-09-05"),
        ("no archive", _fixed_extractor(None), "2026-03-01"),
        ("month not archived", _fixed_extractor(_no_such_month), "2026-03-01"),
    )
    for label, ext, start in cases:
        _monthly_snapshots(hass).clear()
        entry = _entry(contract="test", contract_start_date=start, api_key="k")
        leg = await _cohort_energy_leg(
            hass, MagicMock(), ext, "test", "wallonia", entry, current
        )
        assert leg == expected, label
    # Without the key there is no mean to resolve against, so the printed
    # figure stands, as it does for an entry with no cohort month.
    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2026-09-05")
    leg = await _cohort_energy_leg(
        hass,
        MagicMock(),
        _fixed_extractor(_do_not_fetch),
        "test",
        "wallonia",
        entry,
        current,
    )
    assert leg is None


async def test_cohort_energy_leg_skips_variable(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A variable card without a formula is not re-priced from: its printed
    rate would freeze the signing month's index."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=VariableRates(current=0.22))
    archived = make_snapshot(energy=VariableRates(current=0.18))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-11-10")
    leg = await _cohort_energy_leg(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert leg == current.energy


async def test_cohort_energy_leg_none_for_compare_contract(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The OptionsFlow compare path walks an alternative contract with no
    signing history, so cohort pricing must not leak onto it."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return make_snapshot(energy=FixedRates(single=0.20))

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="my_real_contract", contract_start_date="2025-11-10")
    leg = await _cohort_energy_leg(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "other_contract",
        "wallonia",
        entry,
        current,
    )
    assert leg is None


async def test_effective_snapshot_splices_cohort_energy_onto_current_overlays(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The energy leg is frozen to the signing month while the DSO / tax
    overlays keep tracking the delivery month."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30))

    def _dso(rate: float) -> dict[str, DsoOverlay]:
        return {"ores": DsoOverlay(distribution_single=rate, transport=0.0145)}

    async def _ffm(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot:
        if (year_month.year, year_month.month) == (2025, 11):
            # Signing-month card: locked energy + that month's network rate.
            return make_snapshot(energy=FixedRates(single=0.20), dsos=_dso(0.05))
        # Delivery-month card: newer energy + newer network rate.
        return make_snapshot(energy=FixedRates(single=0.25), dsos=_dso(0.11))

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-11-10")
    eff = await _effective_snapshot_for_month(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        date(2026, 3, 1),
        current,
        entry,
    )
    # Energy comes from the signing month, network from the delivery month.
    assert eff.energy == FixedRates(single=0.20)
    assert eff.dsos["ores"].distribution_single == 0.11


async def test_effective_snapshot_is_noop_without_start_date(
    hass: HomeAssistant,
) -> None:
    current = make_snapshot(energy=FixedRates(single=0.30))
    delivery = make_snapshot(energy=FixedRates(single=0.25))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return delivery

    _monthly_snapshots(hass).clear()
    eff = await _effective_snapshot_for_month(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        date(2026, 3, 1),
        current,
        _entry(contract="test"),
    )
    # No start date -> plain delivery-month snapshot, untouched.
    assert eff is delivery


# ---- manual signing-rate fallback (discussion #38, commit 4) -----------------


def test_manual_energy_leg_fixed() -> None:
    current = make_snapshot(energy=FixedRates(single=0.30))
    entry = _entry(
        contract="test",
        **{
            CONF_MANUAL_ENERGY_SINGLE: 0.22,
            CONF_MANUAL_ENERGY_PEAK: 0.25,
            CONF_MANUAL_ENERGY_OFFPEAK: 0.18,
            CONF_MANUAL_YEARLY_FEE: 60.0,
        },
    )
    assert _manual_energy_leg(entry, current.energy) == FixedRates(
        single=0.22, peak=0.25, offpeak=0.18, yearly_fixed_fee=60.0
    )


def test_manual_energy_leg_dynamic_keeps_quarter_hourly() -> None:
    current = make_snapshot(
        energy=DynamicRates(factor=1.10, base=0.02, quarter_hourly=True)
    )
    entry = _entry(
        contract="test",
        **{
            CONF_MANUAL_ENERGY_FACTOR: 1.02,
            CONF_MANUAL_ENERGY_BASE: 0.01,
            CONF_MANUAL_YEARLY_FEE: 48.0,
        },
    )
    assert _manual_energy_leg(entry, current.energy) == DynamicRates(
        factor=1.02, base=0.01, yearly_fixed_fee=48.0, quarter_hourly=True
    )


def test_manual_energy_leg_spot_monthly() -> None:
    """A spot-monthly contract signs a coefficient pair, like a dynamic one.

    energie.be Variabel is the first scraped contract of that kind; before it
    existed the manual leg only shaped fixed and dynamic, so a customer who
    negotiated a factor had nowhere to type it and the step was never offered.
    """
    current = make_snapshot(energy=SpotMonthlyRates(factor=1.19, base=0.009))
    entry = _entry(
        contract="test",
        **{
            CONF_MANUAL_ENERGY_FACTOR: 1.08,
            CONF_MANUAL_ENERGY_BASE: 0.004,
            CONF_MANUAL_YEARLY_FEE: 30.0,
        },
    )
    assert _manual_energy_leg(entry, current.energy) == SpotMonthlyRates(
        factor=1.08, base=0.004, yearly_fixed_fee=30.0
    )


def test_manual_energy_leg_spot_monthly_keeps_what_the_step_cannot_collect() -> None:
    """The step offers a factor, a base and a fee, and nothing else.

    This leg is rarely the bare pair the two scraped spot-monthly cards
    produce: _cohort_energy_from_archived converts a month-indexed variable or
    TOU card into it and fills in the bi-hourly bands, the night circuit, the
    TOU schedule and the cohort's ceiling. Rebuilding it from the typed values
    alone dropped all of that. On a Mega Flex bi-hourly cohort, typing only a
    yearly fee billed peak hours at the mono coefficient (1,1095 against
    1,3275, 16% low), off-peak 18% high, and discarded the Mega Cap ceiling.
    """
    card = SpotMonthlyRates(
        factor=1.1095,
        base=0.0036,
        factor_peak=1.3275,
        base_peak=0.0036,
        factor_offpeak=0.94,
        base_offpeak=0.0036,
        factor_exclusive_night=1.061,
        base_exclusive_night=0.0036,
        ceiling_single=0.1623,
        ceiling_peak=0.1665,
        yearly_fixed_fee=100.0,
        yearly_fixed_fee_exclusive_night=55.0,
    )
    entry = _entry(contract="test", **{CONF_MANUAL_YEARLY_FEE: 120.0})
    assert _manual_energy_leg(entry, card) == replace(card, yearly_fixed_fee=120.0)


def test_manual_energy_leg_spot_monthly_typed_pair_reaches_every_meter() -> None:
    """A typed coefficient has to price the meter the entry actually bills on.

    The step offers this kind one factor and one base, so the pairs the card
    printed per meter shadow them: pricing routes a bi-hourly or night-circuit
    entry onto the bands and never looks at the mono pair, and the typed value
    priced nothing at all. Measured on Energy Knights Essentia, a typed 0,95
    moved the mono leg by 0,0202 EUR/kWh and the other three meters by zero.
    Same shadowing the fixed branch clears when a general fee is typed over a
    night-circuit one.
    """
    card = SpotMonthlyRates(
        factor=1.1095,
        base=0.0036,
        factor_peak=1.3275,
        base_peak=0.0036,
        factor_offpeak=0.94,
        base_offpeak=0.0036,
        factor_exclusive_night=1.061,
        base_exclusive_night=0.0036,
        ceiling_single=0.1623,
        yearly_fixed_fee=100.0,
    )
    entry = _entry(
        contract="test",
        **{CONF_MANUAL_ENERGY_FACTOR: 1.05, CONF_MANUAL_ENERGY_BASE: 0.002},
    )
    assert _manual_energy_leg(entry, card) == replace(
        card,
        factor=1.05,
        base=0.002,
        factor_peak=None,
        base_peak=None,
        factor_offpeak=None,
        base_offpeak=None,
        factor_exclusive_night=None,
        base_exclusive_night=None,
    )


def test_manual_energy_leg_spot_monthly_keeps_a_tou_schedule_when_a_pair_is_typed() -> (
    None
):
    """One typed number cannot express three bands.

    Clearing them would not fall back to the mono pair either: pricing decides
    the TOU branch first, so dropping the bands re-bands the contract onto the
    plain bi-hourly clock instead of the schedule it is sold on.
    """
    card = SpotMonthlyRates(
        factor=1.2,
        base=0.003,
        factor_peak=1.2,
        base_peak=0.003,
        factor_transition=1.0,
        base_transition=0.003,
        factor_offpeak=0.8,
        base_offpeak=0.003,
        weekend_rule="smartflex_seasonal",
        yearly_fixed_fee=90.0,
    )
    entry = _entry(contract="test", **{CONF_MANUAL_ENERGY_FACTOR: 0.95})
    assert _manual_energy_leg(entry, card) == replace(card, factor=0.95)


def test_manual_energy_leg_spot_monthly_keeps_a_tou_schedule() -> None:
    """A SmartFlex-shaped cohort carries a third band and a weekend rule.

    Losing weekend_rule silently re-bands every weekend hour, and losing the
    transition pair bills the middle band at the peak coefficient.
    """
    card = SpotMonthlyRates(
        factor=1.2,
        base=0.003,
        factor_peak=1.2,
        base_peak=0.003,
        factor_transition=1.0,
        base_transition=0.003,
        factor_offpeak=0.8,
        base_offpeak=0.003,
        weekend_rule="smartflex_seasonal",
        yearly_fixed_fee=90.0,
    )
    entry = _entry(contract="test", **{CONF_MANUAL_YEARLY_FEE: 99.0})
    assert _manual_energy_leg(entry, card) == replace(card, yearly_fixed_fee=99.0)


def test_manual_energy_leg_spot_monthly_blank_step_is_no_override() -> None:
    """No box filled means "price off the card", not "price off zero"."""
    current = make_snapshot(energy=SpotMonthlyRates(factor=1.19, base=0.009))
    assert _manual_energy_leg(_entry(contract="test"), current.energy) is None


def test_manual_energy_leg_day_night_without_a_mono_rate() -> None:
    """Issue #54: no box on the step is a master switch.

    A bi-hourly customer signs a day rate and a night rate; there is no mono
    rate on their contract to type. Requiring the single box threw away the
    day / night rates AND the fee they did type.
    """
    current = make_snapshot(
        energy=FixedRates(single=0.30, peak=0.33, offpeak=0.27, yearly_fixed_fee=99.0)
    )
    entry = _entry(
        contract="test",
        **{
            CONF_MANUAL_ENERGY_PEAK: 0.25,
            CONF_MANUAL_ENERGY_OFFPEAK: 0.18,
        },
    )
    assert _manual_energy_leg(entry, current.energy) == FixedRates(
        single=0.30, peak=0.25, offpeak=0.18, yearly_fixed_fee=99.0
    )


def test_manual_energy_leg_exclusive_night() -> None:
    """Issue #54: a dedicated night circuit bills its own rate and, on cards
    that print one, its own standing charge. Both used to be copied from the
    card whatever the user typed, so an exclusive-night entry was the one
    meter shape the signing rate could not reach."""
    current = make_snapshot(
        energy=FixedRates(
            single=0.30,
            exclusive_night=0.24,
            yearly_fixed_fee=99.0,
            yearly_fixed_fee_exclusive_night=45.0,
        )
    )
    entry = _entry(
        contract="test",
        **{
            CONF_MANUAL_ENERGY_EXCLUSIVE_NIGHT: 0.19,
            CONF_MANUAL_YEARLY_FEE: 60.0,
        },
    )
    leg = _manual_energy_leg(entry, current.energy)
    assert isinstance(leg, FixedRates)
    assert leg.exclusive_night == pytest.approx(0.19)
    assert energy_eur_per_kwh(
        leg, dt_util.now(), None, "exclusive_night"
    ) == pytest.approx(0.19)
    # The card's separate night standing charge would otherwise be billed
    # instead of the one the user signed for.
    assert yearly_fixed_fee_for_meter(leg, "exclusive_night") == pytest.approx(60.0)


def test_manual_energy_leg_fee_only() -> None:
    """A signed standing charge with an unchanged energy rate is a real case
    (the card rate plus a negotiated fee), and used to be dropped whole."""
    current = make_snapshot(energy=FixedRates(single=0.30, yearly_fixed_fee=99.0))
    entry = _entry(contract="test", **{CONF_MANUAL_YEARLY_FEE: 60.0})
    assert _manual_energy_leg(entry, current.energy) == FixedRates(
        single=0.30, yearly_fixed_fee=60.0
    )

    dyn = make_snapshot(energy=DynamicRates(factor=1.05, base=0.017))
    entry = _entry(contract="test", **{CONF_MANUAL_YEARLY_FEE: 48.0})
    assert _manual_energy_leg(entry, dyn.energy) == DynamicRates(
        factor=1.05, base=0.017, yearly_fixed_fee=48.0
    )


def test_manual_energy_leg_blank_returns_none() -> None:
    current = make_snapshot(energy=FixedRates(single=0.30))
    assert _manual_energy_leg(_entry(contract="test"), current.energy) is None


def test_manual_energy_leg_none_for_variable() -> None:
    # A single manual rate would freeze a monthly-reindexed contract, so the
    # override is not offered for variable and must not be applied.
    current = make_snapshot(energy=VariableRates(current=0.22))
    entry = _entry(contract="test", **{CONF_MANUAL_ENERGY_SINGLE: 0.20})
    assert _manual_energy_leg(entry, current.energy) is None


async def test_cohort_energy_leg_manual_when_no_archive(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30))
    _monthly_snapshots(hass).clear()
    entry = _entry(
        # A registered fixed contract: the step, and so the rate, is
        # offered only on the kinds it can price.
        supplier="eneco",
        contract="power_fix",
        contract_start_date="2025-11-10",
        **{CONF_MANUAL_ENERGY_SINGLE: 0.20},
    )
    leg = await _cohort_energy_leg(
        hass,
        MagicMock(),
        _fixed_extractor(None),
        "power_fix",
        "wallonia",
        entry,
        current,
    )
    assert leg == FixedRates(single=0.20)


async def test_cohort_ignores_a_signing_rate_the_contract_never_asked_for(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry moved onto a variable card before the flow popped the typed
    rate still holds it. A month-indexed variable cohort is re-priced to a
    spot-monthly leg, and the old contract's coefficients and fee landed on
    it: 113 to 130 EUR a year of energy on a Mega Smart Flex household that
    had typed its Mega Dynamic rate. The runtime has to refuse it too, or
    those entries never heal."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2026-09-15 12:00:00+02:00")
    current = make_snapshot(
        energy=VariableRates(
            current=0.20, month_indexed=True, formula_factor=1.177, formula_base=0.0184
        )
    )
    signing = make_snapshot(
        energy=VariableRates(
            current=0.15, month_indexed=True, formula_factor=1.20, formula_base=0.024
        )
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return signing

    _monthly_snapshots(hass).clear()
    entry = _entry(
        supplier="cociter",
        contract="cociter_variable",
        api_key="k",
        contract_start_date="2026-03-10",
        **{
            CONF_MANUAL_ENERGY_FACTOR: 1.05,
            CONF_MANUAL_ENERGY_BASE: 0.0135,
            CONF_MANUAL_YEARLY_FEE: 42.4,
        },
    )
    legs = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "cociter_variable",
        "wallonia",
        entry,
        current,
    )
    assert isinstance(legs.energy, SpotMonthlyRates)
    assert legs.energy.factor == pytest.approx(1.20)
    assert legs.energy.base == pytest.approx(0.024)


async def test_cohort_energy_leg_manual_wins_over_archive(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Issue #54: a signing rate typed by the user must beat the archived card.

    The archive only knows the published card; a promotional, brokered or
    negotiated rate exists nowhere online, and the step that collected it
    promises to price the contract with it. Suppliers that keep an archive
    (Mega, Bolt, Eneco, ...) used to discard it silently, so the same form
    worked on Engie and did nothing on Mega.
    """
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30, peak=0.33, offpeak=0.27))
    archived = make_snapshot(energy=FixedRates(single=0.18, peak=0.20, offpeak=0.16))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(
        # A registered fixed contract: the step, and so the rate, is
        # offered only on the kinds it can price.
        supplier="eneco",
        contract="power_fix",
        contract_start_date="2025-11-10",
        **{CONF_MANUAL_ENERGY_SINGLE: 0.25},
    )
    leg = await _cohort_energy_leg(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "power_fix",
        "wallonia",
        entry,
        current,
    )
    # The typed rate replaces the archived single; the boxes left blank keep
    # the ARCHIVED signing-month values, not today's card.
    assert leg == FixedRates(single=0.25, peak=0.20, offpeak=0.16)


async def test_cohort_energy_leg_archive_still_wins_when_nothing_typed(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(energy=FixedRates(single=0.30))
    archived = make_snapshot(energy=FixedRates(single=0.18))

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-11-10")
    leg = await _cohort_energy_leg(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert leg == FixedRates(single=0.18)


# ---- variable signing-cohort re-price (discussion #38, commit 5) -------------


def test_cohort_energy_from_archived_fixed_and_dynamic() -> None:
    fixed = make_snapshot(energy=FixedRates(single=0.20))
    assert _cohort_energy_from_archived(fixed) == FixedRates(single=0.20)
    dyn = make_snapshot(energy=DynamicRates(factor=1.02, base=0.01))
    assert _cohort_energy_from_archived(dyn) == DynamicRates(factor=1.02, base=0.01)


def test_cohort_energy_from_archived_variable_builds_spot_monthly() -> None:
    """A variable card with parsed coefficients re-prices to a SpotMonthlyRates
    leg (factor * this month's mean + base), not the archived resolved rate."""
    archived = make_snapshot(
        energy=VariableRates(
            current=0.18,
            yearly_fixed_fee=53.0,
            formula_factor=1.05,
            formula_base=-0.005,
        )
    )
    assert _cohort_energy_from_archived(archived) == SpotMonthlyRates(
        factor=1.05, base=-0.005, yearly_fixed_fee=53.0
    )


def test_cohort_energy_from_archived_variable_without_coefficients() -> None:
    # No parsed coefficients -> not re-priceable here, keep the current card.
    archived = make_snapshot(energy=VariableRates(current=0.18))
    assert _cohort_energy_from_archived(archived) is None


def test_cohort_energy_from_archived_tou_not_repriced() -> None:
    archived = make_snapshot(
        energy=TimeOfUseRates(peak=0.30, transition=0.20, offpeak=0.12)
    )
    assert _cohort_energy_from_archived(archived) is None


def test_a_provisional_archived_row_is_re_asked_after_its_ttl() -> None:
    """An extractor that knows a closed month can still change flags the row:
    Eneco settles a month on the index printed on the NEXT card, so August
    fetched on 1 September carries the printed estimate. Such a row is treated
    like the running month's, whatever the calendar says."""
    closed = make_snapshot()
    assert not snapshot_store._month_row_is_provisional(
        closed, date(2026, 8, 1), date(2026, 9, 15)
    )
    assert snapshot_store._month_row_is_provisional(
        replace(closed, provisional=True), date(2026, 8, 1), date(2026, 9, 15)
    )
    # The running month and a cached None stay provisional as before.
    assert snapshot_store._month_row_is_provisional(
        closed, date(2026, 9, 1), date(2026, 9, 15)
    )
    assert snapshot_store._month_row_is_provisional(
        None, date(2026, 3, 1), date(2026, 9, 15)
    )


def test_cohort_energy_from_archived_impact_without_a_monthly_formula() -> None:
    """Resolved bands with coefficients the card does not flag as the
    delivery month's index stay as printed: freezing them would pin the
    signing-month index, which is the bug this function exists to avoid."""
    archived = make_snapshot(
        energy=ImpactRates(
            pic=0.19, medium=0.16, eco=0.13, pic_factor=1.06, pic_base=0.053
        )
    )
    assert _cohort_energy_from_archived(archived) is None


def test_cohort_energy_from_archived_impact_builds_banded_spot_monthly() -> None:
    """A month-indexed Impact card (Cociter trihoraire) becomes the
    three-band monthly leg on the CWaPE schedule, each band keeping its own
    cap, so every existing month-mean gate prices it."""
    archived = make_snapshot(
        energy=ImpactRates(
            pic=0.190079,
            medium=0.162663,
            eco=0.135248,
            yearly_fixed_fee=53.0,
            pic_factor=1.06,
            pic_base=0.053,
            medium_factor=0.848,
            medium_base=0.053,
            eco_factor=0.636,
            eco_base=0.053,
            ceiling_pic=0.265,
            ceiling_medium=0.265,
            ceiling_eco=0.265,
            month_indexed=True,
        )
    )
    assert _cohort_energy_from_archived(archived) == SpotMonthlyRates(
        factor=1.06,
        base=0.053,
        factor_pic=1.06,
        base_pic=0.053,
        factor_medium=0.848,
        base_medium=0.053,
        factor_eco=0.636,
        base_eco=0.053,
        ceiling_pic=0.265,
        ceiling_medium=0.265,
        ceiling_eco=0.265,
        yearly_fixed_fee=53.0,
    )


async def test_cohort_energy_leg_variable_uses_signing_coefficients(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(
        energy=VariableRates(current=0.22, formula_factor=1.20, formula_base=0.03)
    )
    archived = make_snapshot(
        energy=VariableRates(
            current=0.18, yearly_fixed_fee=53.0, formula_factor=1.05, formula_base=0.01
        )
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    # The monthly mean comes from ENTSO-E, so the re-price needs a key.
    entry = _entry(contract="test", contract_start_date="2025-11-10", api_key="k")
    leg = await _cohort_energy_leg(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    # Coefficients from the SIGNING month; the coordinator applies them to the
    # CURRENT month's mean via the SpotMonthlyRates path.
    assert leg == SpotMonthlyRates(factor=1.05, base=0.01, yearly_fixed_fee=53.0)


async def test_cohort_energy_leg_variable_keeps_current_card_without_key(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A variable contract is never asked for an ENTSO-E key, so its cohort
    re-price must degrade to the current card's printed rate rather than hand
    the coordinator a SpotMonthlyRates leg it can only price by failing the
    entry. The standing charge stays the one signed."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    current = make_snapshot(
        energy=VariableRates(current=0.22, formula_factor=1.20, formula_base=0.03)
    )
    archived = make_snapshot(
        energy=VariableRates(
            current=0.18, yearly_fixed_fee=53.0, formula_factor=1.05, formula_base=0.01
        )
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", contract_start_date="2025-11-10")
    assert CONF_API_KEY not in entry.data
    leg = await _cohort_energy_leg(
        hass, MagicMock(), _fixed_extractor(_ffm), "test", "wallonia", entry, current
    )
    assert leg == replace(current.energy, yearly_fixed_fee=53.0)


def test_cohort_energy_from_archived_carries_exclusive_night_fee() -> None:
    """An EBEM variable card prints a dedicated exclusive-night standing fee;
    the SpotMonthly cohort must carry it so an exclusive-night meter is not
    billed the standard abonnement."""
    from custom_components.be_electricity_prices.pricing import (
        yearly_fixed_fee_for_meter,
    )

    archived = make_snapshot(
        energy=VariableRates(
            current=0.18,
            yearly_fixed_fee=85.0,
            yearly_fixed_fee_exclusive_night=35.04,
            formula_factor=1.10,
            formula_base=0.02,
        )
    )
    cohort = _cohort_energy_from_archived(archived)
    assert isinstance(cohort, SpotMonthlyRates)
    assert cohort.yearly_fixed_fee_exclusive_night == pytest.approx(35.04)
    assert yearly_fixed_fee_for_meter(cohort, "exclusive_night") == pytest.approx(35.04)
    assert yearly_fixed_fee_for_meter(cohort, "mono") == pytest.approx(85.0)


def _capacity_entry(region: str = "flanders") -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": region,
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "capacity_mode": "sensor",
        },
    )


def _capacity_snapshot(rate: float | None = 52.37) -> SupplierSnapshot:
    return make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                capacity_eur_per_kw_year=rate,
            )
        }
    )


async def test_ytd_capacity_accrues_the_yearly_charge(hass: HomeAssistant) -> None:
    """The capacity term is a EUR/kW/year rate billed per day on the
    gemiddelde maandpiek, so a full year at 4 kW accrues peak x rate."""
    from custom_components.be_electricity_prices.ytd_legs import _ytd_capacity

    snap = _capacity_snapshot()

    async def _fake_walk(*_a: Any, **_k: Any):
        # Twelve whole months, each fully elapsed.
        for month in range(1, 13):
            days = calendar.monthrange(2026, month)[1]
            yield snap, date(2026, month, 1), days, days

    with patch(
        "custom_components.be_electricity_prices.ytd_legs._walk_ytd_months",
        new=_fake_walk,
    ):
        total = await _ytd_capacity(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            _capacity_entry(),
            date(2026, 12, 31),
            4.0,
            window_start=date(2026, 1, 1),
        )
    # 365 days x (4.0 * 52.37 / 365) == a full year of the annual rate.
    assert total == pytest.approx(4.0 * 52.37)


async def test_ytd_capacity_honours_the_vreg_ceiling(hass: HomeAssistant) -> None:
    """The maximumtarief caps what the year-to-date accrues, not only what
    the compare page quotes.

    The ceiling used to be applied on the quote paths alone, so a card that
    prints one had its cap honoured in the what-if and billed straight
    through by current_year_cost and by every backfilled row, on a connection
    small enough for the capacity term to dominate. The two figures sit side
    by side, and only one of them was the bill.
    """
    from custom_components.be_electricity_prices.fees import (
        _capped_capacity_annual,
    )
    from custom_components.be_electricity_prices.ytd_legs import _ytd_capacity

    snap = make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.0535329,
                transport=0.0,
                capacity_eur_per_kw_year=52.3679,
                network_ceiling_eur_per_kwh=0.3472738,
            )
        }
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "capacity_mode": "sensor",
            # A garage box, which is the connection the ceiling is about.
            "annual_consumption_kwh": 400.0,
        },
    )

    async def _fake_walk(*_a: Any, **_k: Any):
        for month in range(1, 13):
            days = calendar.monthrange(2026, month)[1]
            yield snap, date(2026, month, 1), days, days

    with patch(
        "custom_components.be_electricity_prices.ytd_legs._walk_ytd_months",
        new=_fake_walk,
    ):
        total = await _ytd_capacity(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            entry,
            date(2026, 12, 31),
            8.0,
            window_start=date(2026, 1, 1),
        )
    uncapped = 8.0 * 52.3679
    expected = _capped_capacity_annual(
        snap.dsos["fluvius_antwerpen"], uncapped, 400.0, "mono"
    )
    assert expected < uncapped, "the ceiling has to bite for this to test it"
    assert total == pytest.approx(expected)
    # And the live capacity_cost sensor reads the same capped year.
    assert _compute_capacity(snap, entry, 8.0) == pytest.approx(expected)


async def test_ytd_capacity_is_flanders_only(hass: HomeAssistant) -> None:
    """Wallonia and Brussels do not bill a capacity tariff; a leftover rate on
    the overlay must not accrue there."""
    from custom_components.be_electricity_prices.ytd_legs import _ytd_capacity

    snap = _capacity_snapshot()

    async def _fake_walk(*_a: Any, **_k: Any):
        yield snap, date(2026, 1, 1), 31, 31

    with patch(
        "custom_components.be_electricity_prices.ytd_legs._walk_ytd_months",
        new=_fake_walk,
    ):
        total = await _ytd_capacity(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            _capacity_entry(region="wallonia"),
            date(2026, 1, 31),
            4.0,
            window_start=date(2026, 1, 1),
        )
    assert total == 0.0


async def test_ytd_capacity_skips_months_whose_card_omits_the_rate(
    hass: HomeAssistant,
) -> None:
    """Cards outside Flanders leave capacity_eur_per_kw_year None; such a month
    contributes nothing rather than raising."""
    from custom_components.be_electricity_prices.ytd_legs import _ytd_capacity

    priced, unpriced = _capacity_snapshot(), _capacity_snapshot(rate=None)

    async def _fake_walk(*_a: Any, **_k: Any):
        yield unpriced, date(2026, 1, 1), 31, 31
        yield priced, date(2026, 2, 1), 28, 28

    with patch(
        "custom_components.be_electricity_prices.ytd_legs._walk_ytd_months",
        new=_fake_walk,
    ):
        total = await _ytd_capacity(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            priced,
            _capacity_entry(),
            date(2026, 2, 28),
            4.0,
            window_start=date(2026, 1, 1),
        )
    assert total == pytest.approx(4.0 * 52.37 * 28 / 365)  # February only


async def test_ytd_capacity_prorates_the_running_month(hass: HomeAssistant) -> None:
    """A part-elapsed month accrues its days' share of the year, the same
    proration the backfill accrues per day, so the two meet at the seam."""
    from custom_components.be_electricity_prices.ytd_legs import _ytd_capacity

    snap = _capacity_snapshot()

    async def _fake_walk(*_a: Any, **_k: Any):
        yield snap, date(2026, 1, 1), 31, 31
        yield snap, date(2026, 2, 1), 28, 14  # half of February

    with patch(
        "custom_components.be_electricity_prices.ytd_legs._walk_ytd_months",
        new=_fake_walk,
    ):
        total = await _ytd_capacity(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            _capacity_entry(),
            date(2026, 2, 14),
            4.0,
            window_start=date(2026, 1, 1),
        )
    assert total == pytest.approx(4.0 * 52.37 * (31 + 14) / 365)


async def test_ytd_capacity_bills_a_month_by_its_days(hass: HomeAssistant) -> None:
    """#203: Wase Wind bills November's capacity term as peak x rate x 30/365,
    not a twelfth of the year, and the bill_cost window has to agree with it.
    A leap year spreads the year over 366 days, as the other yearly fees."""
    from custom_components.be_electricity_prices.ytd_legs import _ytd_capacity

    snap = _capacity_snapshot()

    async def _total(month: date) -> float:
        days = calendar.monthrange(month.year, month.month)[1]

        async def _fake_walk(*_a: Any, **_k: Any):
            yield snap, month, days, days

        with patch(
            "custom_components.be_electricity_prices.ytd_legs._walk_ytd_months",
            new=_fake_walk,
        ):
            return await _ytd_capacity(
                hass,
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                snap,
                _capacity_entry(),
                month.replace(day=days),
                3.0,
                window_start=month,
            )

    assert await _total(date(2026, 11, 1)) == pytest.approx(3.0 * 52.37 * 30 / 365)
    assert await _total(date(2026, 12, 1)) == pytest.approx(3.0 * 52.37 * 31 / 365)
    assert await _total(date(2028, 2, 1)) == pytest.approx(3.0 * 52.37 * 29 / 366)


async def test_ytd_capacity_bills_each_month_on_its_own_peak(
    hass: HomeAssistant,
) -> None:
    """#203: a closed month bills the mean Fluvius took at its end, and a
    month the history holds none for, the running one here, the current."""
    from custom_components.be_electricity_prices.ytd_legs import _ytd_capacity

    snap = _capacity_snapshot()
    said: dict[str, float] = {}

    async def _fake_walk(*_a: Any, **_k: Any):
        yield snap, date(2026, 11, 1), 30, 30
        # Split by an analog replacement: its key is still the month's.
        yield snap, date(2026, 12, 1), 31, 10
        yield snap, date(2026, 12, 11), 31, 4

    with patch(
        "custom_components.be_electricity_prices.ytd_legs._walk_ytd_months",
        new=_fake_walk,
    ):
        total = await _ytd_capacity(
            hass,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            snap,
            _capacity_entry(),
            date(2026, 12, 14),
            4.0,
            window_start=date(2026, 11, 1),
            monthly_peaks={"2026-10-01": 9.0, "2026-11-01": 3.2},
            breakdown=said,
        )
    assert total == pytest.approx(52.37 * (3.2 * 30 + 4.0 * 14) / 365)
    # And says what they were billed on, not the current mean alone (#240).
    assert said == {"billed_peak_kw": pytest.approx((3.2 * 30 + 4.0 * 14) / 44)}


def test_manual_signing_rate_blank_fields_keep_the_current_card() -> None:
    """The signed_rate step is all-optional and tells the user "leave blank to
    keep using the current published card". Only the headline field means "no
    override"; every other blank box must fall back to the card's own value,
    not to zero. Substituting 0.0 wiped the standing charge for a user who
    typed only their locked energy rate, and zeroed a dynamic formula's base."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.cohort_legs import _manual_energy_leg
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        FixedRates,
    )
    from tests import make_snapshot

    card = make_snapshot(
        energy=FixedRates(single=0.20, peak=0.22, offpeak=0.18, yearly_fixed_fee=95.0)
    )
    entry = SimpleNamespace(data={"manual_energy_single": 0.17})
    leg = _manual_energy_leg(entry, card.energy)  # type: ignore[arg-type]
    assert isinstance(leg, FixedRates)
    assert leg.single == pytest.approx(0.17)  # the override
    assert leg.yearly_fixed_fee == pytest.approx(95.0)  # kept, not zeroed
    assert leg.peak == pytest.approx(0.22)
    assert leg.offpeak == pytest.approx(0.18)

    dyn = make_snapshot(
        energy=DynamicRates(factor=1.05, base=0.017, yearly_fixed_fee=60.0)
    )
    entry = SimpleNamespace(data={"manual_energy_factor": 1.12})
    leg = _manual_energy_leg(entry, dyn.energy)  # type: ignore[arg-type]
    assert isinstance(leg, DynamicRates)
    assert leg.factor == pytest.approx(1.12)
    assert leg.base == pytest.approx(0.017)  # kept, not zeroed
    assert leg.yearly_fixed_fee == pytest.approx(60.0)

    # An explicit 0 is still an override, distinct from a blank box.
    entry = SimpleNamespace(
        data={"manual_energy_single": 0.17, "manual_yearly_fee": 0.0}
    )
    leg = _manual_energy_leg(entry, card.energy)  # type: ignore[arg-type]
    assert isinstance(leg, FixedRates)
    assert leg.yearly_fixed_fee == 0.0


async def test_half_wired_registers_bill_nothing_on_every_ytd_path() -> None:
    """A day/night register pair with only one half wired cannot be billed: the
    missing band's kWh are simply absent. The static per-day path has always
    refused the whole year for that, but the hourly path (TOU / Impact /
    dynamic / exclusive-night) resolved each side independently and only bailed
    when BOTH were empty. So a half-wired consumption pair collapsed to "no
    consumption sensors" while a wired injection sensor kept crediting, billing
    the feed-in credit against zero consumption and driving the YTD negative.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    entry = SimpleNamespace(
        data={
            "supplier": "test",
            "contract": "test",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "injection",
            "day_consumption_kwh": "sensor.day_cons",
            # night register deliberately absent
            "injection_kwh": "sensor.inj",
        }
    )

    assert energy_meters._partial_register_pair(entry, "consumption") is True  # type: ignore[arg-type]
    assert energy_meters._partial_register_pair(entry, "injection") is False  # type: ignore[arg-type]

    today = date(2026, 8, 1)
    with patch.object(energy_meters, "_recorder_daily_kwh", AsyncMock(return_value={})):
        daily = await meter_daily._resolve_daily_kwh(None, entry, today)  # type: ignore[arg-type]
    assert daily is None, "static path must refuse a half-wired pair"

    hourly = await ytd_cost._ytd_hourly_energy(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        make_snapshot(),
        entry,  # type: ignore[arg-type]
        today,
        meter="dynamic",
        window_start=date(2026, 1, 1),
    )
    assert hourly is None, "hourly path must refuse it the same way"

    # A fully wired pair is still accepted by the predicate.
    entry.data["night_consumption_kwh"] = "sensor.night_cons"
    assert energy_meters._partial_register_pair(entry, "consumption") is False  # type: ignore[arg-type]


async def test_both_year_to_date_walks_refuse_a_silent_register_half() -> None:
    """A night register with no state_class is wired and valid and compiles no
    statistics at all. The yearly volume refused it, but the running bill
    added whatever each register returned: current_year_cost read 32% low by
    late September, with every day counted as seen, while the projection
    beside it refused the same data."""
    entry = SimpleNamespace(
        data={
            "supplier": "test",
            "contract": "test",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "solar_regime": "none",
            "day_consumption_kwh": "sensor.day_cons",
            "night_consumption_kwh": "sensor.night_cons",
        }
    )
    today = date(2026, 8, 1)
    days = {date(2026, 7, 1) + timedelta(days=i): 4.0 for i in range(31)}
    hours = {
        datetime(2026, 7, 1, tzinfo=UTC) + timedelta(hours=i): 0.2 for i in range(744)
    }

    async def _daily(
        _h: object, entity_id: str, _s: date, _e: date
    ) -> dict[date, float]:
        return days if entity_id == "sensor.day_cons" else {}

    async def _hourly(
        _h: object, entity_id: str, _s: date, _e: date
    ) -> dict[datetime, float]:
        return hours if entity_id == "sensor.day_cons" else {}

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
    ):
        daily = await meter_daily._resolve_daily_kwh(None, entry, today)  # type: ignore[arg-type]
        hourly = await ytd_cost._ytd_hourly_energy(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            make_snapshot(),
            entry,  # type: ignore[arg-type]
            today,
            meter="dynamic",
            window_start=date(2026, 7, 1),
        )
    assert daily is None, "the per-day walk must refuse a silent half"
    assert hourly is None, "the hourly walk must refuse it the same way"


async def test_both_year_to_date_walks_bill_a_stopped_pair_where_both_report() -> None:
    """A night register that stopped after a rename left the day band billing
    alone for the rest of the year: 289 EUR under by late September on a
    register stopped at the end of February, reported as full coverage. The
    walks now bill the days both halves report, the hourly one hour by hour,
    which is what the coverage attributes then say."""
    entry = SimpleNamespace(
        data={
            "supplier": "test",
            "contract": "test",
            "region": "wallonia",
            "dso": "ores",
            "meter": "bi",
            "solar_regime": "none",
            "day_consumption_kwh": "sensor.day_cons",
            "night_consumption_kwh": "sensor.night_cons",
        }
    )
    today = date(2026, 8, 1)
    d0 = date(2026, 7, 1)
    h0 = datetime(2026, 7, 1, tzinfo=UTC)

    async def _daily(
        _h: object, entity_id: str, _s: date, _e: date
    ) -> dict[date, float]:
        if entity_id == "sensor.day_cons":
            return {d0 + timedelta(days=i): 4.0 for i in range(10)}
        return {d0 + timedelta(days=i): 1.0 for i in range(3)}

    async def _hourly(
        _h: object, entity_id: str, _s: date, _e: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.day_cons":
            return {h0 + timedelta(days=i): 0.4 for i in range(10)}
        return {h0 + timedelta(days=i): 0.1 for i in range(3)}

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
    ):
        daily = await meter_daily._resolve_daily_kwh(None, entry, today)  # type: ignore[arg-type]
        hourly = await meter_hourly._metered_hourly_kwh(
            None,  # type: ignore[arg-type]
            entry,  # type: ignore[arg-type]
            "consumption",
            d0,
            today,
        )
    assert daily == {d0 + timedelta(days=i): (4.0, 1.0, 0.0, 0.0) for i in range(3)}
    assert hourly is not None
    assert hourly.kwh == {h0 + timedelta(days=i): pytest.approx(0.5) for i in range(3)}


async def test_a_totals_sensor_rescues_a_half_wired_pair() -> None:
    """A half-wired pair cannot be billed FROM THE REGISTERS, but a totals
    sensor on the same side covers both bands completely and the split is
    recovered from hourly statistics.

    Refusing regardless threw away a fully wired totals sensor and floored
    current_year_cost at fees only, which reads to the user as the
    integration not working at all.
    """

    entry = SimpleNamespace(
        data={
            "supplier": "test",
            "contract": "test",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
            "day_consumption_kwh": "sensor.day_cons",
            # night register absent, but a complete totals sensor IS wired
            "consumption_kwh": "sensor.grid_import_total",
        }
    )
    assert energy_meters._partial_register_pair(entry, "consumption") is False  # type: ignore[arg-type]

    today = date(2026, 8, 1)
    with patch.object(
        energy_meters, "_recorder_daily_kwh", AsyncMock(return_value={today: 10.0})
    ):
        daily = await meter_daily._resolve_daily_kwh(None, entry, today)  # type: ignore[arg-type]
    assert daily is not None, "the totals sensor must still be used"

    # With no totals sensor it is still refused.
    del entry.data["consumption_kwh"]
    assert energy_meters._partial_register_pair(entry, "consumption") is True  # type: ignore[arg-type]


def test_all_kwh_resolvers_agree_that_registers_win() -> None:
    """Three helpers answer "which entity holds this side's kWh", and they
    disagreed when BOTH wirings were configured: the static per-day path and
    diagnostics took the day/night registers, the hourly path (TOU / Impact /
    dynamic / exclusive-night) and the backfill took the totals sensor. The
    same user was then billed off a different meter depending on their contract
    kind, and the two figures drifted apart.

    const.py states the rule: "when both are configured, the day/night
    registers win"."""
    from types import SimpleNamespace

    both = SimpleNamespace(
        data={
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
            "consumption_kwh": "sensor.total",
            "day_injection_kwh": "sensor.dinj",
            "night_injection_kwh": "sensor.ninj",
            "injection_kwh": "sensor.tinj",
        }
    )
    # _kwh_sensor_ids feeds the daily path and diagnostics; registers first.
    day, night, total = energy_meters._kwh_sensor_ids(both, "consumption")  # type: ignore[arg-type]
    assert (day, night) == ("sensor.day", "sensor.night")
    assert total == "sensor.total"
    # The hourly path must pick the same meter.
    assert energy_meters._hourly_consumption_sensors(both) == [  # type: ignore[arg-type]
        "sensor.day",
        "sensor.night",
    ]  # type: ignore[arg-type]
    assert energy_meters._hourly_injection_sensors(both) == [  # type: ignore[arg-type]
        "sensor.dinj",
        "sensor.ninj",
    ]  # type: ignore[arg-type]

    # Totals-only still resolves to the total.
    totals_only = SimpleNamespace(
        data={"consumption_kwh": "sensor.total", "injection_kwh": "sensor.tinj"}
    )
    assert energy_meters._hourly_consumption_sensors(totals_only) == ["sensor.total"]  # type: ignore[arg-type]
    assert energy_meters._hourly_injection_sensors(totals_only) == ["sensor.tinj"]  # type: ignore[arg-type]

    # Nothing wired stays empty.
    empty = SimpleNamespace(data={})
    assert energy_meters._hourly_consumption_sensors(empty) == []  # type: ignore[arg-type]
    assert energy_meters._hourly_injection_sensors(empty) == []  # type: ignore[arg-type]


async def test_cohort_leg_bills_the_same_fee_on_every_call_path() -> None:
    """Every `_cohort_energy_leg` call site must resolve one fee.

    `apply_vat` zeroes `vat_rate` for an entry that deducts VAT, and that was
    the only record of the basis the card was published at. Every caller hands
    in an already-resolved snapshot, so threading the rate as a parameter
    reached the live tick alone and left the rest 21 EUR/yr adrift on the same
    entry. The rate now rides on the snapshot every caller already hands in.
    """
    from custom_components.be_electricity_prices import providers
    from custom_components.be_electricity_prices.cohort import (
        _cohort_energy_leg,
    )
    from custom_components.be_electricity_prices.providers._resolve import apply_vat

    extractor = providers.get("engie")
    contract = next(c.id for c in extractor.contracts if "fix" in c.id)
    entry = SimpleNamespace(
        data={
            CONF_SUPPLIER: "engie",
            CONF_CONTRACT: contract,
            CONF_REGION: "fluvius_imewo",
            CONF_CONTRACT_START_DATE: "2026-01-15",
            CONF_MANUAL_YEARLY_FEE: 121.0,
            CONF_INCLUDE_VAT: False,
        },
        options={},
        entry_id="e1",
    )
    raw = make_snapshot(
        energy=FixedRates(single=0.20, yearly_fixed_fee=100.0),
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0, vat_rate=0.21),
    )

    async def fee(snapshot: Any) -> float:
        leg = await _cohort_energy_leg(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            extractor,
            contract,
            "fluvius_imewo",
            entry,  # type: ignore[arg-type]
            snapshot,
        )
        assert leg is not None
        return float(leg.yearly_fixed_fee)

    # Engie keeps an archive now, and the archived card is not what this
    # test is about: answer "no archived card" the way the store does, so the
    # typed fee is the only overlay.
    async def _no_archived_card(*args: Any, **kwargs: Any) -> Any:
        return None

    # The typed 121,00 is gross; an entry that deducts VAT bills 100,00. The
    # raw card (live tick) and the resolved card (YTD / monthly) must agree.
    with patch.object(cohort, "month_card", new=_no_archived_card):
        assert await fee(raw) == pytest.approx(100.0)
        assert await fee(apply_vat(raw, include_vat=False)) == pytest.approx(100.0)


def test_published_vat_rate_round_trips_and_tolerates_an_old_cache() -> None:
    """Adding the field needs no schema bump: a cache written before it
    existed loads and falls back to the raw card's own vat_rate."""
    from custom_components.be_electricity_prices.providers.base import TaxOverlay

    raw = make_snapshot(
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0, vat_rate=0.21)
    )
    payload = snapshot_codec._snapshot_to_dict(
        raw, datetime(2026, 8, 5, tzinfo=UTC), probe_key="k"
    )
    assert "published_vat_rate" in payload["taxes"]
    assert snapshot_codec._snapshot_from_dict(payload).taxes.vat_rate == pytest.approx(
        0.21
    )

    old = {
        **payload,
        "taxes": {
            k: v for k, v in payload["taxes"].items() if k != "published_vat_rate"
        },
    }
    restored = snapshot_codec._snapshot_from_dict(old).taxes
    assert restored.published_vat_rate == 0.0
    assert (restored.published_vat_rate or restored.vat_rate) == pytest.approx(0.21)


def test_typed_signing_fee_lands_on_the_entry_basis() -> None:
    """The fee box is labelled "incl. VAT" and the typed figure is taken at
    that word, so it must be put onto whatever basis the entry bills on.

    A business that deducts VAT bills ex-VAT: apply_vat leaves its card fees
    as the professional card printed them, so a typed 121,00 sat next to a
    100,00 card fee on the same entry.
    """
    from custom_components.be_electricity_prices.providers._rates import FixedRates

    card = FixedRates(single=0.20, yearly_fixed_fee=100.0)

    def _entry_with(include_vat: bool) -> Any:
        return SimpleNamespace(
            data={
                "supplier": "engie",
                "contract": "engie_pro_easy_fixed",
                "manual_yearly_fee": 121.0,
                "include_vat": include_vat,
            }
        )

    # Deducting business: the gross figure is converted to the card's basis.
    net = cohort_legs._manual_energy_leg(_entry_with(False), card, 0.21)  # type: ignore[arg-type]
    assert net is not None
    assert net.yearly_fixed_fee == pytest.approx(100.0)

    # Not deducting: the entry bills gross, so the typed figure stands.
    gross = cohort_legs._manual_energy_leg(_entry_with(True), card, 0.21)  # type: ignore[arg-type]
    assert gross is not None
    assert gross.yearly_fixed_fee == pytest.approx(121.0)

    # A residential (VAT-inclusive) card has no conversion to make either way.
    res = cohort_legs._manual_energy_leg(_entry_with(False), card, 0.0)  # type: ignore[arg-type]
    assert res is not None
    assert res.yearly_fixed_fee == pytest.approx(121.0)


def _spp_snap() -> SupplierSnapshot:
    """A flat energy leg with a monthly Belpex_SPP-indexed feed-in credit
    (energie.be Vast)."""
    return _snapshot(
        prosumer=None,
        capacity=None,
        energy=FixedRates(single=0.1826),
        injection=InjectionRates(
            factor=0.6, base=-0.008, current=0.0343, spp_indexed=True
        ),
    )


def test_month_spot_needed_for_a_flat_card_with_an_spp_indexed_credit() -> None:
    """energie.be Vast: the energy leg needs no spot, the credit does.

    Without this the credit sits at the card's printed indicative forever,
    and that indicative is the formula on the VNR FORECAST rather than the
    realized month.
    """
    assert _injection_needs_month_spot(_spp_snap(), _entry(solar_regime="injection"))
    # Nothing reads the credit off the injection regime.
    assert not _injection_needs_month_spot(_spp_snap(), _entry(solar_regime="none"))


def test_month_spot_not_needed_when_the_energy_leg_already_fetches_spots() -> None:
    """A spot-monthly or dynamic leg resolves the credit through the energy
    path; claiming it here would fetch the same spots twice."""
    inj = InjectionRates(factor=0.6, base=-0.008, current=0.0343, spp_indexed=True)
    for energy in (
        SpotMonthlyRates(factor=1.19, base=0.008),
        DynamicRates(factor=1.1, base=0.005),
    ):
        assert not _injection_needs_month_spot(
            _snapshot(prosumer=None, capacity=None, energy=energy, injection=inj),
            _entry(solar_regime="injection"),
        )


def test_an_spp_indexed_credit_is_never_read_as_a_per_hour_one() -> None:
    """The reason _injection_needs_month_spot is its own predicate rather than
    a widening of _injection_needs_spot.

    _injection_hourly_on_cohort reads that one to conclude the injection keeps
    its OWN hourly formula and must not be baked to a month mean. Folding this
    monthly shape into it would skip the bake and credit the card's printed
    indicative forever, which is the bug this shape exists to fix.
    """
    entry = _entry(solar_regime="injection")
    snap = _spp_snap()
    assert not _injection_hourly_on_cohort(snap, snap.injection, entry)


def test_compare_quote_weights_a_monthly_leg_that_splits_by_meter() -> None:
    """A monthly-indexed card splits by hour with a COEFFICIENT pair per meter.

    _tou_weighted_per_kwh spread its weighting over the day only when the leg
    carried peak / offpeak RATES, which SpotMonthlyRates does not have: its
    bands are factor_peak / factor_offpeak. Energy Knights Essentia is the
    first card to reach the compare page with them, and Fluvius publishes no
    day / night distribution split to stand in, so a bi-hourly quote returned
    whichever band the dialog happened to open in. On its August 2026 card
    that is 0,0066 EUR/kWh between the two, about 23 EUR a year at 3500 kWh,
    against a target the user is deciding whether to switch to.
    """
    from custom_components.be_electricity_prices import compare_quote

    snap = make_snapshot(
        energy=SpotMonthlyRates(
            factor=1.0918,
            base=0.00742,
            factor_peak=1.1077,
            base_peak=0.00848,
            factor_offpeak=1.05682,
            base_offpeak=0.00848,
            yearly_fixed_fee=10.0,
        ),
        # Fluvius prints one "afname normaal" rate and no day / night split,
        # which is why the overlay disjunct cannot stand in for the missing
        # energy bands.
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.0535,
                distribution_exclusive_night=0.0481,
                transport=0.0,
                data_management_per_year=18.92,
                capacity_eur_per_kw_year=52.37,
            )
        },
    )
    quotes = {
        hour: compare_quote._tou_weighted_per_kwh(
            snap,
            "fluvius_antwerpen",
            "flanders",
            datetime(2026, 8, 12, hour, tzinfo=ZoneInfo("Europe/Brussels")),
            0.129219,
            "bi",
            "bi_horaire",
        )
        for hour in range(24)
    }
    priced = [v for v in quotes.values() if v is not None]
    assert len(priced) == 24
    assert len(set(priced)) == 1, (
        "a bi-hourly quote must not depend on the hour the dialog opened: "
        f"{min(priced)} to {max(priced)}"
    )
    # And it lands between the two bands rather than on either of them, which
    # is what a weighted average of the week has to do.
    peak_only = compare_quote._tou_weighted_per_kwh(
        snap,
        "fluvius_antwerpen",
        "flanders",
        datetime(2026, 8, 12, 14, tzinfo=ZoneInfo("Europe/Brussels")),
        0.129219,
        "mono",
        "bi_horaire",
    )
    assert peak_only is not None
    assert quotes[14] != pytest.approx(peak_only)


async def test_effective_snapshot_splices_the_months_realised_index_onto_the_leg(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month-indexed card re-priced through a SpotMonthlyRates leg keeps the
    contract's coefficients, and each delivery month supplies its own index:
    the archived card for a closed month carries the value Eneco published for
    it, and the splice hands that to the leg. The live card, and a month whose
    next card is not out yet, carry none."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    live = VariableRates(
        current=0.1761,
        formula_factor=1.0812,
        formula_base=0.0318106,
        month_indexed=True,
        rlp_indexed=True,
    )
    current = make_snapshot(energy=live)

    async def _ffm(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot:
        if (year_month.year, year_month.month) == (2026, 8):
            return make_snapshot(
                energy=replace(live, current=0.176686, index_realised=0.1334366)
            )
        return make_snapshot(energy=live)

    _monthly_snapshots(hass).clear()
    entry = _entry(contract="test", api_key="k")
    august = await _effective_snapshot_for_month(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        date(2026, 8, 1),
        current,
        entry,
    )
    assert isinstance(august.energy, SpotMonthlyRates)
    assert august.energy.rlp_indexed is True
    assert august.energy.index_realised == pytest.approx(0.1334366)
    assert august.energy.factor == pytest.approx(1.0812)
    july = await _effective_snapshot_for_month(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        date(2026, 7, 1),
        current,
        entry,
    )
    assert isinstance(july.energy, SpotMonthlyRates)
    assert july.energy.index_realised is None


async def test_a_settled_trihoraire_month_bills_its_belix_with_no_spot_cache(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A keyed Cociter trihoraire entry bills a month through the banded
    SpotMonthlyRates leg, and the splice hands it the BELIX the month settled
    at off that month's card. The Impact leg recorded none, so a closed month
    the day-ahead cache no longer covered had no index at all and lost its
    commodity leg, where a keyless entry billed the settled bands."""
    from custom_components.be_electricity_prices.providers._settle import (
        settled_energy,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _energy_month_spot,
    )

    freezer.move_to("2026-09-15 12:00:00+02:00")
    card = ImpactRates(
        pic=0.168805,
        medium=0.14,
        eco=0.11,
        pic_factor=1.06,
        pic_base=0.053,
        medium_factor=1.06,
        medium_base=0.03,
        eco_factor=1.06,
        eco_base=0.005,
        month_indexed=True,
    )
    current = make_snapshot(energy=card)
    august_card = settled_energy(card, 0.12932)
    assert isinstance(august_card, ImpactRates)

    async def _ffm(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot:
        if (year_month.year, year_month.month) == (2026, 8):
            return make_snapshot(energy=august_card)
        return current

    _monthly_snapshots(hass).clear()
    august = await _effective_snapshot_for_month(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        date(2026, 8, 1),
        current,
        _entry(contract="test", api_key="k"),
    )
    leg = august.energy
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.index_realised == pytest.approx(0.12932)
    spot = _energy_month_spot(leg, {}, 2026, 8, date(2026, 9, 15), None, {})
    assert spot == pytest.approx(0.12932)
    tz = ZoneInfo("Europe/Brussels")
    for hour, band in (
        (18, august_card.pic),
        (8, august_card.medium),
        (3, august_card.eco),
    ):
        when = datetime(2026, 8, 12, hour, tzinfo=tz)
        assert energy_eur_per_kwh(
            leg, when, spot, "mono", "wallonia", "impact"
        ) == pytest.approx(band)


def test_cohort_leg_carries_the_weighting_but_never_the_realised_index() -> None:
    """The coefficients and which mean they resolve against are the contract's
    and travel with the leg; a realised index belongs to one delivery month
    and would, carried from the signing card, price every month at the signing
    month's index."""
    archived = make_snapshot(
        energy=VariableRates(
            current=0.15,
            formula_factor=1.0812,
            formula_base=0.03,
            month_indexed=True,
            rlp_indexed=True,
            index_realised=0.0999,
        )
    )
    leg = _cohort_energy_from_archived(archived)
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.rlp_indexed is True
    assert leg.index_realised is None


async def test_compensation_year_is_allocated_by_the_profile_when_loaded(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A yearly-read meter is settled on its net for the year, spread over the
    months by the residential load profile. January over-injects at a dear
    rate and February draws at a cheap one: as metered the year nets to a
    negative energy term and the sensor sits on the fees floor; allocated, the
    26 kWh the year actually nets to is priced at the profile-weighted rate of
    the two months, and that is what the supplier invoices."""
    freezer.move_to("2026-02-28 12:00:00+02:00")
    zero_taxes = TaxOverlay(federal_excise=0.0, energy_contribution=0.0)
    free_grid = {"ores": DsoOverlay(distribution_single=0.0, transport=0.0)}

    async def _ffm(
        _session: object, _contract: str, _region: str, year_month: date
    ) -> SupplierSnapshot:
        rate = 0.30 if year_month.month == 1 else 0.10
        return make_snapshot(
            energy=FixedRates(single=rate), dsos=free_grid, taxes=zero_taxes
        )

    _monthly_snapshots(hass).clear()
    current = make_snapshot(
        energy=FixedRates(single=0.10), dsos=free_grid, taxes=zero_taxes
    )
    entry = _yearly_entry(meter="mono", solar_regime="compensation", solar_kva=0.0)
    today = dt_util.now().date()
    days = _days_through(date(2026, 1, 1), today)
    cons_per_day = {d: (0.0 if d.month == 1 else 12.0) for d in days}
    inj_per_day = {d: (10.0 if d.month == 1 else 0.0) for d in days}
    uniform = {(d.month, d.day, h): 1.0 for d in days for h in range(24)}
    with _patch_recorder_per_entity(
        {
            "sensor.day_cons": cons_per_day,
            "sensor.night_cons": dict.fromkeys(cons_per_day, 0.0),
            "sensor.day_inj": inj_per_day,
            "sensor.night_inj": dict.fromkeys(inj_per_day, 0.0),
        }
    ):
        as_metered = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _fixed_extractor(_ffm),
            current,
            entry,
        )
        breakdown: dict[str, float] = {}
        allocated = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _fixed_extractor(_ffm),
            current,
            entry,
            rlp_weights=uniform,
            breakdown=breakdown,
        )
    # Metered: 31 x -10 x 0.30 + 28 x 12 x 0.10 = -59.4 -> clamped to the floor.
    assert as_metered == pytest.approx(0.0)
    # Allocated: net 26 kWh at the time-weighted rate of the two months.
    net = 28 * 12.0 - 31 * 10.0
    rate = (31 * 24 * 0.30 + 28 * 24 * 0.10) / (59 * 24)
    assert allocated == pytest.approx(net * rate, rel=1e-6)
    assert breakdown["energy_ytd_raw_eur"] == pytest.approx(net * rate, rel=1e-6)


async def test_compensation_registers_are_clamped_one_by_one(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A bi-hourly meter has two counters. The night register ending the year
    below where it started is forfeited on its own and never offsets the day
    register, with or without the profile."""
    freezer.move_to("2026-01-31 12:00:00+01:00")
    zero_taxes = TaxOverlay(federal_excise=0.0, energy_contribution=0.0)
    grid = {
        "ores": DsoOverlay(
            distribution_single=0.0,
            distribution_peak=0.0,
            distribution_offpeak=0.0,
            transport=0.0,
        )
    }
    snap = make_snapshot(
        energy=FixedRates(single=0.20, peak=0.20, offpeak=0.20),
        dsos=grid,
        taxes=zero_taxes,
    )
    entry = _yearly_entry(meter="bi", solar_regime="compensation", solar_kva=0.0)
    today = dt_util.now().date()
    days = _days_through(date(2026, 1, 1), today)
    with _patch_recorder_per_entity(
        {
            "sensor.day_cons": {d: 5.0 for d in days},
            "sensor.day_inj": {d: 0.0 for d in days},
            "sensor.night_cons": {d: 0.0 for d in days},
            "sensor.night_inj": {d: 8.0 for d in days},
        }
    ):
        metered = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
        )
        allocated = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            rlp_weights={(d.month, d.day, h): 1.0 for d in days for h in range(24)},
        )
    # Day register: 31 x 5 kWh at 0.20 = 31.0 EUR; the night surplus is gone.
    assert metered == pytest.approx(31.0)
    assert allocated == pytest.approx(31.0)


async def test_a_double_flow_meter_bills_the_cheaper_network_option(
    hass: HomeAssistant, freezer: Any
) -> None:
    """CWaPE bills a compensation install whose meter counts draw and
    injection apart on its GROSS draws for distribution and transport, capped
    by article 81 at the prosumer tariff plus those charges on the net draws
    (Note explicative tarif prosumer, 23 June 2025, sections 4 and 4.3).
    Energy stays netted either way. The meter that runs backwards, and an
    entry that did not say it has the other kind, keep the prosumer tariff."""
    freezer.move_to("2026-01-31 12:00:00+01:00")

    def _snap(prosumer_rate: float) -> SupplierSnapshot:
        return make_snapshot(
            energy=FixedRates(single=0.20),
            dsos={
                "ores": DsoOverlay(
                    distribution_single=0.10,
                    transport=0.02,
                    prosumer_eur_per_kva_year=prosumer_rate,
                )
            },
            taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
        )

    days = _days_through(date(2026, 1, 1), dt_util.now().date())

    async def _year(snap: SupplierSnapshot, inj: float, **data: object) -> float:
        entry = _yearly_entry(
            meter="mono", solar_regime="compensation", solar_kva=5.0, **data
        )
        with _patch_recorder_per_entity(
            {
                "sensor.day_cons": {d: 10.0 for d in days},
                "sensor.night_cons": {d: 0.0 for d in days},
                "sensor.day_inj": {d: inj for d in days},
                "sensor.night_inj": {d: 0.0 for d in days},
            }
        ):
            cost = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                _stub_extractor(),
                snap,
                entry,
            )
        assert cost is not None
        return cost

    # 31 days of 10 kWh drawn and 6 put back: 310 gross, 124 net. The tariff
    # is 5 kVA x 60 EUR / 12 = 25 EUR for January.
    dear = _snap(60.0)
    flat_fee = 124 * 0.32 + 25.0
    gross = 124 * 0.20 + 310 * 0.12
    assert await _year(dear, 6.0) == pytest.approx(flat_fee)
    assert await _year(dear, 6.0, double_flow_meter=False) == pytest.approx(flat_fee)
    assert await _year(dear, 6.0, double_flow_meter=True) == pytest.approx(gross)
    assert gross < flat_fee

    # The compare page quotes a year of twelve such months from its two totals
    # and lands on the same bill, the cap included.
    from custom_components.be_electricity_prices.compare_quote import _annual_bill

    quoted = _annual_bill(
        dear,
        _yearly_entry(
            meter="mono",
            solar_regime="compensation",
            solar_kva=5.0,
            double_flow_meter=True,
        ),
        0.0,
        0.32,
        3720.0,
        2232.0,
        meter="mono",
    )
    assert quoted == pytest.approx(12 * gross)

    # Little put back and a cheap tariff: the gross draws cost more, and the
    # cap leaves the prosumer tariff on the net draws standing.
    cheap = _snap(6.0)
    capped = 279 * 0.32 + 2.5
    assert capped < 279 * 0.20 + 310 * 0.12
    assert await _year(cheap, 1.0, double_flow_meter=True) == pytest.approx(capped)


async def test_the_network_cap_weighs_only_the_days_the_meter_reported(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Article 81's cap compares the prosumer tariff of the days the meter
    reported with the network those same days drew.

    Summed over the whole window, the tariff of the days no meter read came
    off the bill with no network billed against it: a household whose meter
    history starts in March lost January's and February's tariff, 50 EUR on
    a first quarter. Those days keep the tariff, which is the cap."""
    freezer.move_to("2026-03-31 12:00:00+02:00")
    snap = make_snapshot(
        energy=FixedRates(single=0.20),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.02,
                prosumer_eur_per_kva_year=60.0,
            )
        },
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
    )
    march = _days_through(date(2026, 3, 1), dt_util.now().date())
    entry = _yearly_entry(
        meter="mono",
        solar_regime="compensation",
        solar_kva=5.0,
        double_flow_meter=True,
    )
    diag: dict[str, float] = {}
    with _patch_recorder_per_entity(
        {
            "sensor.day_cons": {d: 10.0 for d in march},
            "sensor.night_cons": {d: 0.0 for d in march},
            "sensor.day_inj": {d: 6.0 for d in march},
            "sensor.night_inj": {d: 0.0 for d in march},
        }
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            breakdown=diag,
        )
    # March alone: 310 kWh drawn, 124 net, and March's 25 EUR of tariff.
    rebate = 25.0 + 124 * 0.12 - 310 * 0.12
    assert diag["network_cap_rebate_eur"] == pytest.approx(rebate)
    # The quarter's tariff, 75 EUR, stays billed less that rebate.
    assert cost == pytest.approx(124 * 0.32 + 75.0 - rebate)


def _flat_month_spots(today: date, value: float = 0.06) -> dict[datetime, float]:
    """One flat month of hourly spots up to ``today``.

    Flat on purpose: with every hour at the same price the delivery month's
    mean equals it, so a walk that resolves the month index and one that
    resolves the hour's own price land on the same number, and any remaining
    gap is a routing difference rather than a sampling one.
    """
    out: dict[datetime, float] = {}
    when = dt_util.start_of_local_day(date(today.year, today.month, 1))
    end = dt_util.start_of_local_day(today) + timedelta(hours=23)
    while when <= end:
        out[when.astimezone(UTC)] = value
        when += timedelta(hours=1)
    return out


async def test_impact_comptage_credits_the_delivery_month_index(
    hass: HomeAssistant,
) -> None:
    """The Walloon comptage option must not move the feed-in credit.

    ``dso_tariff_mode == impact`` routes the year-to-date onto the per-hour
    walk, which used to be called without the spot cache. A month-indexed
    credit then resolved against nothing and fell back to the figure the card
    prints for the PREVIOUS month, while the injection_price sensor beside it
    billed the delivery month's. Measured on a TotalEnergies Impact shape the
    same household was credited 1,47 c/kWh against the 0,59 it bills.
    """
    today = dt_util.now().date()
    spots = _flat_month_spots(today)
    mean = sum(spots.values()) / len(spots)
    inj = InjectionRates(
        current=0.0147, factor=0.228, base=-0.00625, month_indexed=True
    )
    snap = make_snapshot(
        energy=VariableRates(current=0.19),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.12,
                distribution_offpeak=0.07,
                distribution_pic=0.15,
                distribution_medium=0.11,
                distribution_eco=0.06,
                transport=0.0145,
            )
        },
        taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.002),
        injection=inj,
    )
    per_hour = {utc: 1.0 for utc in spots}
    # The day the clocks change has 23 hours, or 25.
    per_day: dict[date, float] = {}
    for utc, kwh in per_hour.items():
        day = dt_util.as_local(utc).date()
        per_day[day] = per_day.get(day, 0.0) + kwh

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return (
            dict(per_hour)
            if entity_id == "sensor.inj"
            else dict.fromkeys(per_hour, 0.0)
        )

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        return (
            dict(per_day) if entity_id == "sensor.inj" else dict.fromkeys(per_day, 0.0)
        )

    async def _credit(mode: str) -> float:
        entry = _yearly_entry(
            meter="mono",
            solar_regime="injection",
            dso_tariff_mode=mode,
            consumption_kwh="sensor.cons",
            injection_kwh="sensor.inj",
            day_consumption_kwh=None,
            night_consumption_kwh=None,
            day_injection_kwh=None,
            night_injection_kwh=None,
        )
        with (
            patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
            patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
        ):
            total = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                _stub_extractor(),
                snap,
                entry,
                historical_spots=dict(spots),
            )
        assert total is not None
        # Consumption is unwired and the card carries no fees, so the whole
        # figure is the feed-in credit over the kWh injected.
        return -total / sum(per_day.values())

    assert inj.factor is not None and inj.base is not None
    settled = inj.factor * mean + inj.base
    assert await _credit("bi_horaire") == pytest.approx(settled)
    assert await _credit("impact") == pytest.approx(settled)


async def test_tou_energy_credits_the_month_index_not_the_printed_figure(
    hass: HomeAssistant,
) -> None:
    """A time-of-use card's feed-in credit follows the delivery month too.

    Engie Empower Flextime and Luminus SmartFlex are billed on the per-hour
    walk because their ENERGY is banded, and that walk was called without the
    spot cache, so their month-indexed credit sat on the card's printed
    figure all year.
    """
    today = dt_util.now().date()
    spots = _flat_month_spots(today)
    mean = sum(spots.values()) / len(spots)
    snap = make_snapshot(
        energy=TimeOfUseRates(peak=0.22, transition=0.18, offpeak=0.14),
        injection=InjectionRates(
            current=0.0381, factor=0.481, base=-0.006392, month_indexed=True
        ),
    )
    per_hour = {utc: 1.0 for utc in spots}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        return (
            dict(per_hour)
            if entity_id == "sensor.inj"
            else dict.fromkeys(per_hour, 0.0)
        )

    entry = _yearly_entry(
        meter="mono",
        solar_regime="injection",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
        day_consumption_kwh=None,
        night_consumption_kwh=None,
        day_injection_kwh=None,
        night_injection_kwh=None,
    )
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        total = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=dict(spots),
        )
    assert total is not None
    credit = -total / len(per_hour)
    assert credit == pytest.approx(0.481 * mean - 0.006392)
    assert credit != pytest.approx(0.0381)


async def test_dynamic_compensation_net_is_allocated_on_the_profile(
    hass: HomeAssistant,
) -> None:
    """A dynamic contract's compensation net is spread on the load profile.

    ``_NetAllocation`` prices a Walloon reversing meter by spreading the year's
    net over the profile, which is how the supplier settles it. The dynamic
    branch never forwarded ``rlp_weights``, so passing the profile changed the
    figure by nothing at all and the sensor disagreed with the backfilled
    series, which allocates on every branch.
    """
    today = dt_util.now().date()
    spots = _flat_month_spots(today)
    # A price that moves with the clock, or the two settlements coincide.
    spots = {utc: 0.02 + 0.08 * (dt_util.as_local(utc).hour / 23.0) for utc in spots}
    snap = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0))
    cons = {utc: 1.0 for utc in spots}
    inj = {utc: 0.6 if 9 <= dt_util.as_local(utc).hour < 17 else 0.0 for utc in spots}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons":
            return dict(cons)
        return dict(inj) if entity_id == "sensor.inj" else {}

    entry = _yearly_entry(
        meter="dynamic",
        solar_regime="compensation",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
        day_consumption_kwh=None,
        night_consumption_kwh=None,
        day_injection_kwh=None,
        night_injection_kwh=None,
    )
    weights = {
        (
            dt_util.as_local(utc).month,
            dt_util.as_local(utc).day,
            dt_util.as_local(utc).hour,
        ): (2.0 if dt_util.as_local(utc).hour >= 17 else 0.5)
        for utc in spots
    }
    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        metered = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=dict(spots),
        )
        allocated = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=dict(spots),
            rlp_weights=weights,
        )
    assert metered is not None and allocated is not None
    assert metered != pytest.approx(allocated)


def test_a_month_index_is_never_read_as_an_hourly_one() -> None:
    """``_injection_needs_spot`` means "this credit carries a PER-HOUR index".

    Its absent-``current`` test reads "the card printed no rate to prefer",
    which is a tell for a per-slot formula and says nothing about the period
    the credit settles on. A month-indexed card that stops printing its
    indicative has both, and every one of the four extractors that set the
    month flag can emit that shape: they return the leg as long as either the
    figure or the formula parsed. Claimed as per-hour it lost the month bake
    the coordinator gates on this, so the injection_price sensor reported
    nothing at all while the running bill went on crediting the month formula.
    """
    entry = _yearly_entry(solar_regime="injection")
    month_only = InjectionRates(factor=0.9, base=-0.01, month_indexed=True)
    spp_only = InjectionRates(factor=0.9, base=-0.01, spp_indexed=True)
    for flag, leg in (("month_indexed", month_only), ("spp_indexed", spp_only)):
        snap = make_snapshot(energy=VariableRates(current=0.19), injection=leg)
        assert _injection_needs_spot(snap, entry) is False, flag
        assert _injection_hourly_on_cohort(snap, leg, entry) is False, flag
        assert _injection_needs_month_spot(snap, entry) is True, flag
        # And the per-hour replay does not claim it either, or the credit
        # would be applied twice: once at the month mean and once per hour.
        assert _injection_replays_hourly_spot(leg) is False, flag

    # The shapes it does describe are untouched: Cociter Tarif Variable
    # prints no indicative and settles per hour, and every Bolt fixed and
    # variable card prints one it calls an illustration.
    for leg in (
        InjectionRates(factor=0.97, base=-0.021),
        InjectionRates(current=0.0531, factor=0.9, base=-0.01, slot_indexed=True),
    ):
        snap = make_snapshot(energy=VariableRates(current=0.19), injection=leg)
        assert _injection_needs_spot(snap, entry) is True
        assert _injection_replays_hourly_spot(leg) is True


def test_the_vreg_ceiling_and_its_network_term_share_a_vat_basis() -> None:
    """The VREG rule caps the capacity charge plus the per-kWh network term
    together, so the three figures have to be on one basis.

    They were not on a professional card. ``apply_vat`` grosses the EUR/year
    fees and leaves every per-kWh rate as printed, because the pricing engine
    grosses those per component; the ceiling is a per-kWh rate and was grossed
    with the fees anyway. The headroom was then measured as a gross ceiling
    minus a net distribution term, overstating it by the VAT on that term --
    about 88 EUR of headroom on a 3500 kWh connection, in the one direction
    that stops the cap biting.
    """
    from custom_components.be_electricity_prices.fees import (
        _capped_capacity_annual,
    )
    from custom_components.be_electricity_prices.providers._resolve import apply_vat

    overlay = DsoOverlay(
        distribution_single=0.10,
        transport=0.0145,
        capacity_eur_per_kw_year=50.0,
        network_ceiling_eur_per_kwh=0.16,
    )
    net = make_snapshot(
        dsos={"fluvius": overlay},
        taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.002, vat_rate=0.21),
    )
    gross = apply_vat(net, include_vat=True)
    # The ceiling stays as the card printed it, like every other per-kWh rate.
    assert gross.dsos["fluvius"].network_ceiling_eur_per_kwh == pytest.approx(0.16)
    # And the whole sandwich scales by exactly the VAT factor, which is what
    # "one basis" means: the capped charge on the gross card is the capped
    # charge on the net one, grossed.
    capped_net = _capped_capacity_annual(overlay, 12.0 * 50.0, 3500.0, "mono")
    capped_gross = _capped_capacity_annual(
        gross.dsos["fluvius"], 12.0 * 50.0 * 1.21, 3500.0, "mono", 0.21
    )
    assert capped_gross == pytest.approx(capped_net * 1.21)
    # The cap really is binding here, or the assertion above proves nothing.
    assert capped_net < 12.0 * 50.0


async def test_the_capacity_cap_follows_the_meter_the_quote_is_priced_on(
    hass: HomeAssistant,
) -> None:
    """The comparison page quotes a meter the household need not have.

    Every other leg of that quote already follows the override -- the energy
    rate, the band split, the supplier's yearly fee. The VREG ceiling did not:
    it is measured against the per-kWh network term, an exclusive-night
    circuit bills its own, and _ytd_capacity read the entry's meter whatever
    the quote was priced on.
    """
    overlay = DsoOverlay(
        distribution_single=0.20,
        distribution_exclusive_night=0.02,
        transport=0.0145,
        capacity_eur_per_kw_year=50.0,
        network_ceiling_eur_per_kwh=0.16,
    )
    snap = make_snapshot(dsos={"fluvius": overlay})
    entry = _yearly_entry(
        region="flanders", dso="fluvius", meter="mono", annual_consumption_kwh=3500.0
    )
    today = dt_util.now().date()

    async def _capacity(meter: Any) -> float:
        return await ytd_cost._ytd_capacity(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            today,
            4.0,
            meter=meter,
            cached_only=True,
            window_start=date(2026, 1, 1),
        )

    # On the mono rate the per-kWh term eats the whole allowance, so the cap
    # binds down to the regulated 2,5 kW minimum. The night circuit's own rate
    # leaves headroom, so the charge stands.
    assert await _capacity("mono") < await _capacity("exclusive_night")
    # And the entry's own meter is still the default.
    assert await _capacity(None) == pytest.approx(await _capacity("mono"))


async def test_the_projection_nets_each_side_on_its_own_shape(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A reversing meter nets against the rate in force at the time.

    The projection netted the two annual totals first and priced the residue
    at the CONSUMPTION-weighted rate, which values exported kWh at the hours
    the household draws them. The two shapes are opposites: consumption is
    evening-heavy and export is a midday bell, and on a bi-hourly card those
    hours carry different rates. The compare page and the live sensor both
    price each side on its own shape; this one now does too.
    """
    freezer.move_to("2026-10-01 12:00:00+02:00")
    entry = _projection_entry(
        solar_regime="compensation", injection_kwh="sensor.inj", meter="bi"
    )

    async def _daily_rows(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        days = (end - start).days + 1
        per = {"sensor.cons": 10.0, "sensor.inj": 6.0}.get(entity_id)
        if per is None:
            return {}
        return {start + timedelta(days=i): per for i in range(days)}

    # Consumption in the evening peak, export at midday: on the bi-hourly
    # schedule those are the peak and the off-peak band respectively.
    async def _hourly_deltas(
        _hass: object, entity_id: str, start: date, end: date, _bucket: str
    ) -> list[tuple[datetime, float]]:
        hours = {"sensor.cons": (19,), "sensor.inj": (2,)}.get(entity_id)
        if hours is None:
            return []
        base = dt_util.start_of_local_day(start)
        return [(base + timedelta(hours=h), 1.0) for h in hours]

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily_rows),
        patch.object(energy_meters, "_recorder_deltas", new=_hourly_deltas),
    ):
        diag: dict[str, Any] = {}
        got = await _compute_projected_year_cost(
            hass,
            entry,  # type: ignore[arg-type]
            _yearly_snapshot(),
            _yearly_snapshot(),
            billed_peak_kw=0.0,
            today=dt_util.now().date(),
            breakdown=diag,
        )
    assert got is not None
    snap = _yearly_snapshot()
    peak = static_breakdown(snap, "ores", "wallonia", "peak")
    offpeak = static_breakdown(snap, "ores", "wallonia", "offpeak")
    assert peak is not None and offpeak is not None
    # Drawn at the peak rate, exported at the off-peak one: each side on its
    # own shape, which is what this test is here for.
    #
    # The clamp then goes per register, as the meter and the live sensor do.
    # Everything drawn sits on the day register and everything exported on the
    # night one, so the night register ends the year negative and is forfeited
    # whole rather than paying off the day register. That is the corrected
    # behaviour: the annual estimate used to net the two totals and clamp once.
    day_register = diag["annual_kwh"] * peak.all_in
    night_register = -diag["annual_injection_kwh"] * offpeak.all_in
    assert night_register < 0.0, "the setup must drive one register negative"
    assert got == pytest.approx(day_register, rel=0.01)

    # The export was still valued at the off-peak rate on the way to being
    # written off, which is the shape pricing this test pins: netting once
    # would have credited it and landed somewhere else entirely.
    netted_once = day_register + night_register
    assert got != pytest.approx(netted_once, rel=0.01)
    # And the two rates really do differ, or the assertion proves nothing.
    assert peak.all_in != pytest.approx(offpeak.all_in)


@pytest.mark.parametrize(("meter", "mode"), [("mono", "impact"), ("bi", "bi_horaire")])
async def test_the_projection_prices_each_register_at_its_own_rate(
    hass: HomeAssistant, freezer: Any, meter: str, mode: str
) -> None:
    """A compensation year forfeits a register at that register's own rates,
    in the projection as in the year-to-date.

    The per-register clamp priced every register at the all-hours rates. That
    is exact while no register clamps, and wrong as soon as one does: under
    Tarif Impact a PV household's midday and night bands run backwards and
    are forfeited, the evening band is billed alone, and the projection billed
    its kWh at the year's mean, 57 to 99 EUR a year under what the
    year-to-date bills on the same card. A Walloon off-peak register holds the
    midday hours, so a bi-hourly meter clamps the same way. Over one calendar
    year of the same hourly load the two have to agree."""
    from custom_components.be_electricity_prices import cohort
    from tests import make_entry

    last = date(2026, 12, 31)
    freezer.move_to(dt_util.start_of_local_day(last) + timedelta(hours=23, minutes=59))
    snap = make_snapshot(
        energy=FixedRates(single=0.20, peak=0.24, offpeak=0.16),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.13,
                distribution_offpeak=0.07,
                distribution_pic=0.22,
                distribution_medium=0.10,
                distribution_eco=0.05,
                transport=0.02,
                prosumer_eur_per_kva_year=60.0,
            )
        },
    )
    entry = make_entry(
        meter=meter,
        dso_tariff_mode=mode,
        solar_regime="compensation",
        solar_kva=5.0,
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
    )
    entry.add_to_hass(hass)
    # The same day every day, evening-heavy draw and a midday bell of export,
    # so a year of hour-of-day shares describes the year exactly.
    draw = [0.25] * 7 + [0.45] * 2 + [0.25] * 2 + [0.35] * 6 + [0.75] * 5 + [0.25] * 2
    bell = [0.0] * 8 + [0.2, 0.5, 0.8, 1.0, 1.1, 1.1, 1.0, 0.8, 0.5, 0.2] + [0.0] * 6
    first_hour = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    year_hours = [
        first_hour + timedelta(hours=i)
        for i in range(
            int(
                (
                    dt_util.start_of_local_day(last + timedelta(days=1)) - first_hour
                ).total_seconds()
                // 3600
            )
        )
    ]

    async def fake_deltas(
        _h: Any, entity_id: str, start: date, end: date, period: str
    ) -> list[tuple[datetime, float]]:
        side = {"sensor.cons": (draw, 9.6), "sensor.inj": (bell, 8.2)}.get(entity_id)
        if side is None:
            return []
        shape, per_day = side
        lo = dt_util.start_of_local_day(start).astimezone(UTC)
        hi = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
        rows = [
            (h, shape[dt_util.as_local(h).hour] * per_day / sum(shape))
            for h in year_hours
            if lo <= h < hi
        ]
        if period == "hour":
            return rows
        days: dict[datetime, float] = {}
        for h, kwh in rows:
            day = dt_util.start_of_local_day(dt_util.as_local(h)).astimezone(UTC)
            days[day] = days.get(day, 0.0) + kwh
        return sorted(days.items())

    async def same_card(*args: Any, **_k: Any) -> Any:
        return args[6]

    with (
        patch.object(energy_meters, "_read_deltas", new=fake_deltas),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
        patch.object(cohort, "_snapshot_for_month", new=same_card),
    ):
        ytd = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
        )
        diag: dict[str, Any] = {}
        # Its trailing year is calendar 2026, the window the year-to-date bills.
        projected = await _compute_projected_year_cost(
            hass, entry, snap, snap, billed_peak_kw=0.0, today=last, breakdown=diag
        )
    assert projected is not None and ytd is not None
    assert diag["annual_injection_kwh"] > 0.0
    assert projected == pytest.approx(ytd, abs=0.05)


def test_a_published_month_index_is_billed_without_any_spots() -> None:
    """The supplier's own settled index for a month needs no day-ahead cache.

    ``_energy_month_spot`` answers with it first, before any mean, because a
    published value settles the month exactly. ``_hour_spot`` short-circuited
    on an empty spot cache before asking, so a month whose index is known
    forfeited its whole commodity leg on a cold start or after a failed
    ENTSO-E fetch, and billed network and taxes alone.
    """
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _energy_month_spot,
        _hour_spot,
    )

    leg = SpotMonthlyRates(factor=1.0, base=0.02, index_realised=0.0912)
    local = datetime(2026, 5, 15, 13, 0, tzinfo=ZoneInfo("Europe/Brussels"))
    today = date(2026, 9, 8)
    assert _energy_month_spot(leg, {}, 2026, 5, today, None, {}) == pytest.approx(
        0.0912
    )
    assert _hour_spot(
        leg, local, local.astimezone(UTC), {}, {}, {}, today, None
    ) == pytest.approx(0.0912)
    # A leg with no published value still has nothing to bill on an empty
    # cache, and says so rather than inventing a rate.
    bare = SpotMonthlyRates(factor=1.0, base=0.02)
    assert (
        _hour_spot(bare, local, local.astimezone(UTC), {}, {}, {}, today, None) is None
    )


async def test_a_plain_month_index_ignores_a_solar_profile_it_was_handed(
    hass: HomeAssistant,
) -> None:
    """``_spp_injection_spot`` weights whatever profile it is given.

    It cannot tell a deliberate opt-in from a caller that simply passed the
    profile it happened to hold, and the plain and solar-weighted means are
    DIFFERENT indices, not one coarser than the other. A card that names the
    plain arithmetic mean (Eneco's Belpex-injectie, the EPEXDAM cards) must
    therefore be credited on it whatever arrives alongside. Five call sites
    now pass this argument, so the gate belongs at the engine rather than in
    each of them.
    """
    today = dt_util.now().date()
    # Midday-heavy, so the two means are far apart and the test can see which
    # one was used.
    spots = {
        utc: 0.09 - 0.06 * max(0.0, 1 - abs(dt_util.as_local(utc).hour - 13) / 7)
        for utc in _flat_month_spots(today)
    }
    plain = sum(spots.values()) / len(spots)
    spp = {
        (
            dt_util.as_local(u).month,
            dt_util.as_local(u).day,
            dt_util.as_local(u).hour,
        ): (2.0 if 9 <= dt_util.as_local(u).hour < 17 else 0.02)
        for u in spots
    }
    snap = make_snapshot(
        energy=VariableRates(current=0.19),
        injection=InjectionRates(
            current=0.0432, factor=0.9, base=-0.01, month_indexed=True
        ),
    )
    days = _days_through(date(today.year, today.month, 1), today)
    per_day = {d: 24.0 for d in days}

    async def _fake_daily(
        _hass: object, entity_id: str, _s: date, _e: date
    ) -> dict[date, float]:
        return (
            dict(per_day) if entity_id == "sensor.inj" else dict.fromkeys(per_day, 0.0)
        )

    entry = _yearly_entry(
        meter="mono",
        solar_regime="injection",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
        day_consumption_kwh=None,
        night_consumption_kwh=None,
        day_injection_kwh=None,
        night_injection_kwh=None,
    )
    with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
        total = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=dict(spots),
            spp_weights=spp,
        )
    assert total is not None
    credit = -total / sum(per_day.values())
    # The plain mean, which is what this card names.
    assert credit == pytest.approx(0.9 * plain - 0.01)


# ---- welcome credit ---------------------------------------------------------


def _credit(
    amount: float | None,
    start: str | None,
    window_start: date,
    today: date,
    eligible: float = 900.0,
) -> float:
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
    )

    return _welcome_credit_eur(
        make_snapshot(welcome_credit_eur=amount, welcome_credit_lump_capped=True),
        None if start is None else date.fromisoformat(start),
        window_start,
        today,
        eligible,
    )


def test_welcome_credit_needs_a_contract_start_date() -> None:
    """Without one there is no first year to place the credit in, which is
    every entry that sets no date, so nothing changes for them."""
    assert _credit(200.0, None, date(2026, 1, 1), date(2026, 9, 10)) == 0.0
    # And a card that grants none never credits, dated or not.
    assert _credit(None, "2026-03-01", date(2026, 1, 1), date(2026, 9, 10)) == 0.0


def test_welcome_credit_accrues_pro_rata_and_totals_the_printed_amount() -> None:
    """*"De korting wordt toegekend pro rata per dag"*, and a full first year
    accrues exactly what the card printed."""
    assert _credit(200.0, "2026-03-01", date(2026, 3, 1), date(2027, 2, 28)) == (
        pytest.approx(200.0)
    )
    # 1 March to 10 September is 194 of the 365 days.
    assert _credit(200.0, "2026-03-01", date(2026, 1, 1), date(2026, 9, 10)) == (
        pytest.approx(200.0 * 194 / 365)
    )


def test_every_half_of_a_welcome_credit_moves_onto_the_entry_basis() -> None:
    """A professional card prints excluding VAT, the credit included.

    The four halves are added together and then compared against the
    ceiling, so grossing the flat one alone mixes two bases inside one sum.
    Measured on Mega's professional Smart Flex: 38 EUR short at 3500 kWh and
    168 at 20.000, where the ceiling binds and was still the card's ex-VAT
    figure.
    """
    from custom_components.be_electricity_prices.providers._resolve import apply_vat

    card = make_snapshot(
        taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.0, vat_rate=0.21),
        welcome_credit_eur=95.0,
        welcome_credit_eur_per_kwh=0.052,
        welcome_credit_cap_eur=800.0,
        welcome_credit_direct_debit_eur=5.0,
    )
    grossed = apply_vat(card, include_vat=True)
    assert grossed.welcome_credit_eur == pytest.approx(95.0 * 1.21)
    assert grossed.welcome_credit_eur_per_kwh == pytest.approx(0.052 * 1.21)
    assert grossed.welcome_credit_cap_eur == pytest.approx(800.0 * 1.21)
    assert grossed.welcome_credit_direct_debit_eur == pytest.approx(5.0 * 1.21)

    # A residential card prints VAT-inclusive and is returned untouched.
    residential = make_snapshot(
        welcome_credit_eur=37.1,
        welcome_credit_eur_per_kwh=0.04929,
        welcome_credit_cap_eur=848.0,
    )
    assert apply_vat(residential, include_vat=True) is residential


def test_a_credit_stated_per_kwh_is_measured_on_the_volume() -> None:
    """Mega states most of its ristourne as a reduction on the energy price.

    "une reduction de 4.929 c EUR/kWh ... sur le prix de l'energie ... pour
    votre premiere annee de consommation nette d'electricite", beside a flat
    cut off the standing charge and under a ceiling. A flat amount alone
    cannot express that, so the credit is the flat part plus the per-kWh one
    times the NET volume, capped by what the card allows.
    """
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
    )

    def _credit(kwh: float, cap: float | None = None) -> float:
        snap = make_snapshot(
            welcome_credit_eur=37.1,
            welcome_credit_eur_per_kwh=0.04929,
            welcome_credit_cap_eur=cap,
            welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        )
        # The anniversary falls inside this window, so the lump lands whole.
        return _welcome_credit_eur(
            snap, date(2026, 1, 1), date(2026, 12, 1), date(2027, 1, 5), 10_000.0, kwh
        )

    # 37,1 flat plus 4,929 c EUR/kWh over 3500 kWh net.
    assert _credit(3500.0) == pytest.approx(37.1 + 0.04929 * 3500)
    # The volume moves it, which is the whole point of the per-kWh term.
    assert _credit(7000.0) > _credit(3500.0)
    # And the card's own ceiling binds: "plafonne a 848 EUR".
    assert _credit(100_000.0, 848.0) == pytest.approx(848.0)
    # Without a volume there is only the flat part, which is what a card
    # stating no per-kWh term has always given.
    assert _credit(0.0) == pytest.approx(37.1)


def test_a_per_kwh_welcome_credit_rides_the_first_year_not_the_window() -> None:
    """The card measures it over a YEAR: "pour votre premiere annee de
    consommation nette d'electricite".

    Every windowed caller was passing its own window's net volume instead, so
    the per-kWh leg was billed on whatever share of a year had elapsed. On
    Mega's Smart Flex, whose credit lands whole at the anniversary, a March
    anniversary read a January-to-March window and credited 114,03 EUR where
    the card grants 291,50; a 20.000 kWh entry took 326,78 against its own
    848,00 ceiling. A pro-rata card divided the same partial volume by the
    days a second time, and Mega's October 2026 residential cards are one.
    """
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
        first_year_net_kwh,
    )

    # Smart Flex, direct debit settled: 68,90 flat plus 6,36 c EUR/kWh.
    snap = make_snapshot(
        welcome_credit_eur=68.9,
        welcome_credit_eur_per_kwh=0.0636,
        welcome_credit_cap_eur=848.0,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )
    year, window_start, today = 3500.0, date(2026, 1, 1), date(2026, 3, 15)
    # What the window itself drew, at a flat rate: 74 of 365 days.
    window_kwh = year * 74 / 365

    on_the_year = _welcome_credit_eur(
        snap,
        date(2025, 3, 15),
        window_start,
        today,
        10_000.0,
        first_year_net_kwh(year, window_kwh, 0.0, compensation=False),
    )
    assert on_the_year == pytest.approx(68.9 + 0.0636 * 3500)
    # The window basis is what it used to pass, and it is short by 177,47.
    on_the_window = _welcome_credit_eur(
        snap, date(2025, 3, 15), window_start, today, 10_000.0, window_kwh
    )
    assert on_the_year - on_the_window == pytest.approx(177.47, abs=0.01)

    # The ceiling binds on a big connection, which the window basis never
    # reached: 326,78 against 848,00.
    big = 20_000.0
    assert _welcome_credit_eur(
        snap,
        date(2025, 3, 15),
        window_start,
        today,
        99_999.0,
        first_year_net_kwh(big, big * 74 / 365, 0.0, compensation=False),
    ) == pytest.approx(848.0)


def test_the_first_year_volume_nets_only_where_the_meter_nets() -> None:
    """ "consommation nette" is the volume the energy price was charged on.

    Only the compensation regime bills a netted register: the Walloon
    reversing meter turns back, so what is billed already carries the export.
    On the injection regime the household is billed its gross draw and
    credited for what it put back on a separate line, and on no-solar there
    is nothing to net. Netting on all three credited a 3500 kWh site
    exporting 2500 on 1000 kWh of ristourne, 123,23 EUR under the card.
    """
    from custom_components.be_electricity_prices.welcome_credit import (
        first_year_net_kwh,
    )

    # Compensation, a fifth put back over the window: four fifths of the year.
    assert first_year_net_kwh(
        3500.0, 1000.0, 200.0, compensation=True
    ) == pytest.approx(2800.0)
    # No export: the yearly volume stands as it is.
    assert first_year_net_kwh(3500.0, 900.0, 0.0, compensation=True) == pytest.approx(
        3500.0
    )
    # Exporting more than it drew floors at zero rather than going negative.
    assert first_year_net_kwh(3500.0, 500.0, 900.0, compensation=True) == 0.0
    # A window with nothing in it has no share to take, so the year stands.
    assert first_year_net_kwh(3500.0, 0.0, 0.0, compensation=True) == pytest.approx(
        3500.0
    )

    # Injection and no-solar bill the gross draw, so the export never comes
    # off however much of it there is.
    assert first_year_net_kwh(
        3500.0, 1000.0, 800.0, compensation=False
    ) == pytest.approx(3500.0)
    # What the gate is worth on Online Flex, 4,929 c EUR/kWh over 2500 kWh.
    assert pytest.approx(123.23, abs=0.01) == 0.04929 * (3500.0 - 1000.0)


def test_an_anniversary_credit_waits_as_long_as_the_card_says() -> None:
    """Four Mega cards say FOURTEEN months, not twelve.

    "La ristourne vous est uniquement accordee apres quatorze mois
    ininterrompus de consommation au tarif Zen Fixed de Mega et octroyee sur
    la premiere facture de regularisation apres cette periode". Zen Fixed and
    pro Zen Fixed say it on every archived card, Smart Flex and pro Smart
    Flex on 30 of their 54. Paying at 365 days put a December signing's
    320,65 EUR in the wrong calendar year, credited to a year the household
    was not paid in and missing from the one it was.

    Only WHEN, not how much: the amount is measured over the first year,
    which is a different sentence on the same card.
    """
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _months_after,
        _welcome_credit_eur,
    )

    def _year(months: int, calendar: int) -> float:
        snap = make_snapshot(
            welcome_credit_eur=74.2,
            welcome_credit_eur_per_kwh=0.0583,
            welcome_credit_cap_eur=848.0,
            welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
            welcome_credit_after_months=months,
        )
        return _welcome_credit_eur(
            snap,
            date(2025, 12, 1),
            date(calendar, 1, 1),
            date(calendar, 12, 31),
            99_999.0,
            3500.0,
        )

    whole = 74.2 + 0.0583 * 3500
    # Twelve months from 1 December 2025 is 1 December 2026.
    assert _year(12, 2026) == pytest.approx(whole)
    assert _year(12, 2027) == 0.0
    # Fourteen is 1 February 2027, a calendar year later.
    assert _year(14, 2026) == 0.0
    assert _year(14, 2027) == pytest.approx(whole)
    # Granted once and in one window, whichever wait applies.
    assert _year(14, 2028) == 0.0

    # Counted in whole months, as the card counts. A day the target month
    # does not have lands on its last, inside the month the card names.
    assert _months_after(date(2025, 12, 1), 14) == date(2027, 2, 1)
    assert _months_after(date(2025, 12, 31), 14) == date(2027, 2, 28)
    assert _months_after(date(2024, 2, 29), 12) == date(2025, 2, 28)
    # A pro-rata card never waits, so the field cannot touch it.
    accruing = make_snapshot(welcome_credit_eur=200.0, welcome_credit_after_months=14)
    assert _welcome_credit_eur(
        accruing, date(2026, 1, 1), date(2026, 1, 1), date(2026, 12, 31), 99_999.0
    ) == pytest.approx(200.0)


def test_a_percentage_campaign_is_credited_against_the_realised_rate() -> None:
    """Luminus states its campaign as a share of the energy cost, not in euro.

    "- 33,00 % De remise sur votre consommation annuel en heures pleines et
    creuses pendant 12 mois", paid "au pro rata sur vos prochains decomptes".
    A percentage meets a rate to become money, and the rate used is the
    household's OWN realised one over the window, which is what makes this
    work on every rate shape: it blends a bi-hourly card by the hours actually
    drawn rather than needing register weights, and a variable or spot-priced
    card by what it really billed.

    Worth 254,56 EUR on the September Comfy card at 3500 kWh.
    """
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
        WELCOME_CREDIT_PRO_RATA,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
        window_energy_rate,
    )

    rate = 0.22040  # Comfy Flanders, September 2026
    card = make_snapshot(
        welcome_credit_pct_of_energy=0.33,
        welcome_credit_kind=WELCOME_CREDIT_PRO_RATA,
    )
    credited = _welcome_credit_eur(
        card,
        date(2026, 9, 1),
        date(2026, 9, 1),
        date(2027, 8, 31),
        99_999.0,
        3500.0,
        window_energy_rate(rate * 3500.0, 3500.0),
    )
    assert credited == pytest.approx(0.33 * rate * 3500.0)
    assert credited == pytest.approx(254.56, abs=0.01)
    # A window that walked its days credits the kWh they drew, whatever share
    # of the year they are: "pour chaque kWh consomme". A winter quarter of a
    # heat pump draws well over a quarter of its year.
    winter = _welcome_credit_eur(
        card,
        date(2026, 10, 1),
        date(2026, 1, 1),
        date(2026, 12, 31),
        99_999.0,
        8000.0,
        rate,
        drawn_kwh=2836.0,
    )
    assert winter == pytest.approx(0.33 * rate * 2836.0)

    # A volume of free energy is NOT scaled by the year either: the card grants
    # 750 kWh once, not 750 a year. It is valued at the CARD's single rate
    # rather than the realised one, because its own sentence names one
    # register where the percentage above names both: "le prix unitaire en
    # EUR/kWh TTC du cout de l'energie, applicable aux compteurs mono-horaires
    # ... par 750 kWh". See
    # test_a_volume_cashback_is_valued_at_the_rate_its_card_names.
    volume = make_snapshot(
        energy=FixedRates(single=0.2027),  # MaxxFix, September 2026
        welcome_credit_kwh=750.0,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        welcome_credit_after_months=12,
    )
    lump = _welcome_credit_eur(
        volume,
        date(2026, 9, 1),
        date(2027, 1, 1),
        date(2027, 12, 31),
        99_999.0,
        3500.0,
        window_energy_rate(rate * 3500.0, 3500.0),
    )
    assert lump == pytest.approx(750.0 * 0.2027)
    assert lump == pytest.approx(152.03, abs=0.01)

    # Without a rate there is no money in it, which is what a window that
    # drew nothing means.
    assert (
        _welcome_credit_eur(
            card,
            date(2026, 9, 1),
            date(2026, 9, 1),
            date(2027, 8, 31),
            99_999.0,
            3500.0,
            0.0,
        )
        == 0.0
    )
    assert window_energy_rate(100.0, 0.0) == 0.0
    assert window_energy_rate(771.40, 3500.0) == pytest.approx(0.22040)


def test_a_campaign_the_card_denies_a_night_meter_is_not_credited() -> None:
    """ "non-valable sur un compteur exclusif nuit", which Luminus's published
    conditions repeat. Which meter the entry has is a per-entry answer, so it
    is settled once in the snapshot rather than at the six places that spend
    the credit."""
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_welcome_credit_meter,
    )

    card = make_snapshot(
        welcome_credit_pct_of_energy=0.33,
        welcome_credit_eur=50.0,
        welcome_credit_excludes_night_meter=True,
    )
    for meter in ("mono", "bi", "dynamic"):
        kept = resolve_welcome_credit_meter(card, meter)
        assert kept.welcome_credit_pct_of_energy == pytest.approx(0.33)
        assert kept.welcome_credit_eur == pytest.approx(50.0)
        # Answered for this entry, so no later reader applies it twice.
        assert kept.welcome_credit_excludes_night_meter is False

    dropped = resolve_welcome_credit_meter(card, "exclusive_night")
    assert dropped.welcome_credit_pct_of_energy is None
    assert dropped.welcome_credit_eur is None
    assert dropped.welcome_credit_excludes_night_meter is False

    # A volume is granted once per contract, on the main meter's entry.
    volume = make_snapshot(welcome_credit_kwh=675.0)
    assert resolve_welcome_credit_meter(volume, "bi") is volume
    night = resolve_welcome_credit_meter(volume, "exclusive_night")
    assert night.welcome_credit_kwh is None

    # A card stating no exclusion is identity on every meter.
    plain = make_snapshot(welcome_credit_eur=50.0)
    assert resolve_welcome_credit_meter(plain, "exclusive_night") is plain


def test_the_entry_resolver_settles_the_campaign_meter() -> None:
    """The resolver is only worth having if _resolve_snapshot calls it."""
    import inspect

    source = inspect.getsource(snapshot_resolve._resolve_snapshot)
    assert "resolve_welcome_credit_meter(" in source, (
        "a campaign the card denies an exclusive-night connection would be "
        "credited to it"
    )


def test_a_credit_with_no_flat_half_is_still_a_credit() -> None:
    """``extract_ristourne`` reads "whichever half it prints".

    A card stating a per-kWh reduction and no flat one is a credit, and the
    two guards that gated on ``welcome_credit_eur`` alone turned it into
    none, while the backfill beside them tested nothing and paid it. No card
    in the registry is that shape today; the three paths would have
    disagreed about the first one that is.
    """
    import inspect

    from custom_components.be_electricity_prices import compare_quote, ytd_cost
    from custom_components.be_electricity_prices.compare_quote import (
        _grants_a_welcome_credit,
    )

    per_kwh_only = make_snapshot(
        welcome_credit_eur=None, welcome_credit_eur_per_kwh=0.04929
    )
    flat_only = make_snapshot(welcome_credit_eur=37.1)
    neither = make_snapshot()
    assert _grants_a_welcome_credit(per_kwh_only)
    assert _grants_a_welcome_credit(flat_only)
    assert not _grants_a_welcome_credit(neither)

    # Every shape the leaf can price, including the two 0.27.2 added, which
    # set neither EUR half and so read as no credit at all.
    pct_only = make_snapshot(welcome_credit_pct_of_energy=0.33)
    kwh_only = make_snapshot(welcome_credit_kwh=750.0)
    assert _grants_a_welcome_credit(pct_only)
    assert _grants_a_welcome_credit(kwh_only)

    # And the year-to-date sensor asks the same question. Pinned on the shared
    # predicate rather than on a field name: both gates spelled the fields out
    # and both went stale the moment a fifth shape landed.
    source = inspect.getsource(ytd_cost._compute_current_year_cost)
    assert "grants_a_welcome_credit(signing_snapshot)" in source
    # The compare helper does not restate the test for itself any more.
    body = inspect.getsource(compare_quote._annual_welcome_credit)
    assert 'getattr(credited, "welcome_credit_eur", None)' not in body
    assert "grants_a_welcome_credit" in inspect.getsource(
        compare_quote._grants_a_welcome_credit
    )


def test_every_windowed_caller_credits_on_a_year_not_its_window() -> None:
    """The leaf was right and the wiring was where this went wrong before.

    ``first_year_net_kwh`` can be perfect and a caller still hand
    ``_welcome_credit_eur`` its own window's volume, which is the defect it
    exists to fix and which no test of the helper alone can see. Two windowed
    callers spend it: the year to date, the comparisons' columns and the
    month's share of it included (through ``window_welcome_credit``), and the
    backfill accrual. Each has to convert, and the one forwarder that does not
    (``_year_ahead_welcome_credit``) is quoting an annual bill, so its volume
    already is a year.
    """
    import inspect

    from custom_components.be_electricity_prices import (
        backfill_cost,
        month_credit,
        welcome_credit,
        ytd_cost,
    )

    windowed: dict[str, Any] = {
        "ytd_cost": ytd_cost.window_welcome_credit,
        # Per contract since a supplier switch can split the year.
        "backfill": backfill_cost._accrue_cost,
    }
    for name, func in windowed.items():
        source = inspect.getsource(func)
        assert "_welcome_credit_eur(" in source, name
        assert "first_year_net_kwh" in source, (
            f"{name} calls _welcome_credit_eur without converting its window "
            "volume to the first contract year"
        )
    for func in (
        ytd_cost._compute_current_year_cost,
        month_credit.credit_before_month,
    ):
        assert "window_welcome_credit(" in inspect.getsource(func)

    # The year-ahead forwarder is the deliberate exception.
    ahead = inspect.getsource(welcome_credit._year_ahead_welcome_credit)
    assert "_welcome_credit_eur(" in ahead
    assert "first_year_net_kwh(" not in ahead


def test_every_caller_credits_a_closed_first_year_on_what_it_metered() -> None:
    """Once the first contract year has closed, a per-kWh half, a feed-in
    bonus and a percentage credit ride what that year metered
    (``first_year.first_year_volume``). Each caller pricing the credit has to
    read it and hand it on, or the leaf goes on estimating a year that is
    over: the year to date and the month's share of it, the backfill and the
    year ahead of the contract held, on the page and on the projection. Held
    on the source, since a caller left on the estimate agrees with the others
    until the first year of an entry that has one closes."""
    import inspect

    from custom_components.be_electricity_prices import (
        backfill_cost,
        backfill_window,
        compare_quote,
        month_credit,
        projected_cost,
        welcome_credit,
        ytd_cost,
    )
    from tests import compare_page_calls

    forwarders: tuple[tuple[Any, str], ...] = (
        (ytd_cost.window_welcome_credit, "metered=metered"),
        (compare_quote._annual_welcome_credit, "metered=metered"),
        (welcome_credit._year_ahead_welcome_credit, "metered=metered"),
        (backfill_cost._accrue_cost, "metered=ctx.first_year"),
    )
    for forwarder, hands_on in forwarders:
        assert hands_on in inspect.getsource(forwarder), forwarder.__name__
    readers: tuple[Any, ...] = (
        ytd_cost._compute_current_year_cost,
        month_credit.month_bill,
        backfill_window._build_context,
        compare_quote._own_credits,
    )
    for reader in readers:
        assert "first_year_volume(" in inspect.getsource(reader), reader.__name__
    # The year ahead of the contract held goes through the one helper that
    # reads it; only the two quoting helpers call the generic one.
    for name, call in compare_page_calls("_annual_welcome_credit"):
        assert name == "compare_quote.py", f"{name}:{call.lineno}"
    assert compare_page_calls("_own_credits")
    assert "_own_credits(" in inspect.getsource(
        projected_cost._compute_projected_year_cost
    )


def test_every_caller_counts_a_credit_from_the_same_day() -> None:
    """A welcome credit counts from the contract start date, or from the card a
    contract moved to where its product had none yet on that day
    (``signing_month.credited_from``). A caller reading the date itself placed
    the 547 EUR of a Mega Zen Fixed of March 2026, supplied since October
    2025, on 15 December 2026 rather than on 1 May 2027."""
    import inspect

    from custom_components.be_electricity_prices import (
        backfill_cost,
        compare_quote,
        coordinator_issues,
        first_year,
        month_credit,
        ytd_cost,
        ytd_energy,
    )

    for module in (
        backfill_cost,
        compare_quote,
        coordinator_issues,
        first_year,
        month_credit,
        ytd_cost,
        ytd_energy,
    ):
        source = inspect.getsource(module)
        assert "credited_from(" in source, module.__name__
        assert "CONF_CONTRACT_START_DATE" not in source, module.__name__


@pytest.mark.parametrize(
    ("supplier", "contract", "since"),
    [
        # "zowel verkregen [...] door een nieuwe klant als door een bestaande"
        ("energyvision", "energyvision_fixed_3y", "2026-03-01"),
        # "na een jaar ononderbroken verbruik op dit contract"
        ("frank", "frank_dynamic_jn", "2026-03-01"),
        ("frank", "frank_variable_vt", "2026-03-01"),
        # "tant pour les clients Bolt existants que pour les nouveaux"
        ("bolt", "bolt_plenty_fix", "2026-03-01"),
        # "met uitsluiting van contract hernieuwingen"
        ("dats24", "dats24_groen_variabel", "2023-03-10"),
        # New customers alone.
        ("luminus", "luminus_comfy", "2023-03-10"),
    ],
)
def test_a_credit_existing_customers_get_counts_from_the_card_chosen(
    supplier: str, contract: str, since: str
) -> None:
    """EnergyVision's 3 jaar vast of March 2026 grants 300 EUR to the customers
    it had already too. One supplied since 2023 that chose it was credited
    nothing, its first year taken for the first of the supply."""
    entry = make_entry(
        supplier=supplier,
        contract=contract,
        region="flanders",
        contract_start_date="2023-03-10",
        tariff_card_date="2026-03-15",
    )
    assert credited_from(entry) == date.fromisoformat(since)


async def test_a_credit_of_the_card_moved_to_counts_from_its_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Zen Fixed was first sold in February 2026. A household supplied by Mega
    since November 2025 that took it on March's card is paid that card's
    discount fourteen months from March, or by the day from March on where the
    card says so, whatever day the bill is asked for."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
        WELCOME_CREDIT_PRO_RATA,
    )

    await hass.config.async_set_time_zone("Europe/Brussels")
    entry = _entry(
        supplier="mega",
        contract="mega_zen_fixed",
        contract_start_date="2025-11-03",
        tariff_card_date="2026-03-01",
        consumption_kwh="sensor.cons_total",
    )

    async def _fake_daily(
        _hass: object, _entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        return {start + timedelta(days=n): 10.0 for n in range((end - start).days + 1)}

    async def credit(kind: str, asked: str, first: date, last: date) -> float:
        freezer.move_to(f"{asked} 12:00:00+01:00")
        stats: dict[str, float] = {}
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                make_snapshot(
                    supplier="mega",
                    contract="mega_zen_fixed",
                    welcome_credit_eur=100.0,
                    welcome_credit_after_months=14,
                    welcome_credit_kind=kind,
                ),
                entry,
                window_start_override=first,
                window_end=last,
                breakdown=stats,
            )
        return stats["welcome_credit_eur"]

    lump = WELCOME_CREDIT_ANNIVERSARY
    year, spring = date(2026, 1, 1), date(2027, 1, 1)
    assert await credit(lump, "2026-12-24", year, date(2026, 12, 24)) == 0.0
    for asked in ("2027-04-15", "2027-05-20"):
        assert await credit(lump, asked, spring, date(2027, 3, 31)) == 0.0
    assert await credit(lump, "2027-05-20", spring, date(2027, 5, 20)) == 100.0
    by_day = await credit(
        WELCOME_CREDIT_PRO_RATA, "2026-12-24", year, date(2026, 12, 24)
    )
    # 1 March to 24 December.
    assert by_day == pytest.approx(100.0 * 299 / 365)


def test_the_feed_in_bonus_rides_the_first_years_export_outside_the_cap() -> None:
    """Mega adds a bonus on the first year's FEED-IN beside its ristourne:
    "Si vous injectez de l'energie ... un bonus de 1,06 c EUR/kWh ... pour
    votre injection sur le reseau de distribution pour votre premiere annee de
    souscription". It multiplies the export, not the draw, it is paid with the
    ristourne at the anniversary, and the ceiling the card prints is the
    ristourne's alone."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
        _year_ahead_welcome_credit,
        grants_a_welcome_credit,
    )

    card = make_snapshot(
        welcome_credit_eur_per_kwh=0.05,
        welcome_credit_cap_eur=100.0,
        welcome_credit_injection_eur_per_kwh=0.0106,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )

    def year(injected: float) -> float:
        return _welcome_credit_eur(
            card,
            date(2025, 6, 1),
            date(2026, 1, 1),
            date(2026, 12, 31),
            99_999.0,
            3500.0,
            first_year_injection_kwh=injected,
        )

    # 175 EUR of ristourne capped at 100, and the bonus on top of the cap.
    assert year(3000.0) == pytest.approx(100.0 + 0.0106 * 3000.0)
    # No sold export, no bonus.
    assert year(0.0) == pytest.approx(100.0)
    # A card granting the bonus alone is a card granting a credit.
    bonus_only = make_snapshot(
        welcome_credit_injection_eur_per_kwh=0.0106,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )
    assert grants_a_welcome_credit(bonus_only)
    # And the year-ahead quote carries it for a fresh signing.
    assert _year_ahead_welcome_credit(
        bonus_only,
        date(2026, 9, 1),
        date(2026, 9, 1),
        99_999.0,
        first_year_injection_kwh=3000.0,
    ) == pytest.approx(31.8)


def test_the_rate_a_free_volume_is_valued_at_takes_the_energy_vat() -> None:
    """A card naming the rate its free volume is valued at prints an energy
    price, so a professional card's HTVA figure is grossed like the rest."""
    from custom_components.be_electricity_prices.providers._resolve import apply_vat

    card = make_snapshot(welcome_credit_kwh=675.0)
    card = replace(
        card, welcome_credit_kwh_rate=0.2, taxes=replace(card.taxes, vat_rate=0.21)
    )
    assert apply_vat(card, include_vat=True).welcome_credit_kwh_rate == pytest.approx(
        0.242
    )
    assert apply_vat(card, include_vat=False).welcome_credit_kwh_rate == pytest.approx(
        0.2
    )


def test_a_free_volume_valued_at_the_card_rate_takes_the_energy_vat() -> None:
    """With no stated valuation rate the free volume is worth the card's single
    rate, and on an ex-VAT card that rate is printed without VAT. An entry
    billed with VAT has to value it on the same basis as a stated rate, which
    apply_vat grosses, rather than a VAT rate short of it."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers._resolve import apply_vat
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
    )

    card = make_snapshot(
        energy=FixedRates(single=0.2),
        welcome_credit_kwh=750.0,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )
    card = replace(card, taxes=replace(card.taxes, vat_rate=0.21))

    def _credit(snap: SupplierSnapshot, include_vat: bool) -> float:
        return _welcome_credit_eur(
            apply_vat(snap, include_vat=include_vat),
            date(2025, 10, 1),
            date(2026, 1, 1),
            date(2026, 10, 31),
            1e9,
        )

    stated = replace(card, welcome_credit_kwh_rate=0.2)
    assert _credit(card, True) == pytest.approx(750.0 * 0.242)
    assert _credit(card, True) == pytest.approx(_credit(stated, True))
    # A business deducting VAT keeps the card's figure.
    assert _credit(card, False) == pytest.approx(750.0 * 0.2)


@pytest.mark.parametrize("include_vat", [True, False])
def test_the_feed_in_bonus_is_credited_as_printed(include_vat: bool) -> None:
    """A professional card prints the bonus HTVA ("1 c EUR/kWh (HTVA)"). It is
    a bonus on the feed-in price, which is credited without VAT."""
    from custom_components.be_electricity_prices.providers._resolve import apply_vat
    from custom_components.be_electricity_prices.providers.base import (
        InjectionRates,
    )

    taxed = make_snapshot(
        welcome_credit_injection_eur_per_kwh=0.01,
        injection=InjectionRates(current=0.05, vat_applies=True),
    )
    taxed = replace(taxed, taxes=replace(taxed.taxes, vat_rate=0.21))
    resolved = apply_vat(taxed, include_vat=include_vat)
    assert resolved.welcome_credit_injection_eur_per_kwh == 0.01


async def test_the_year_to_date_credits_the_feed_in_bonus_to_a_seller_only(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The running bill takes the bonus off in the window the anniversary
    falls in, on a measured year of export, and only on the injection regime:
    under compensation the meter nets the export and there is no feed-in
    price for the bonus to add to."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    freezer.move_to("2026-03-31 12:00:00+01:00")
    plain = _snapshot(prosumer=None, capacity=None)
    card = replace(
        plain,
        welcome_credit_injection_eur_per_kwh=0.0106,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.cons_total":
            return {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(90)}
        return {}

    async def _cost(regime: str, snap: Any, measured: float | None) -> float:
        entry = _entry(
            region="flanders",
            solar_regime=regime,
            meter="mono",
            contract="test",
            # The anniversary, 1 March 2026, falls inside the window.
            contract_start_date="2025-03-01",
            consumption_kwh="sensor.cons_total",
        )
        entry.runtime_data = SimpleNamespace(_annual_injection_kwh=measured)

        async def _signing(*_a: Any, **_k: Any) -> Any:
            return snap

        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
            patch(
                "custom_components.be_electricity_prices.ytd_cost."
                "signing_month_snapshot",
                new=_signing,
            ),
        ):
            return cast(
                float,
                await _compute_current_year_cost(
                    hass,
                    None,  # type: ignore[arg-type]
                    make_stub_extractor(),
                    snap,
                    entry,
                ),
            )

    sold = await _cost("injection", plain, 3000.0) - await _cost(
        "injection", card, 3000.0
    )
    assert sold == pytest.approx(0.0106 * 3000.0)
    # Netted, not sold: nothing.
    assert await _cost("compensation", card, 3000.0) == pytest.approx(
        await _cost("compensation", plain, 3000.0)
    )
    # No measured year of export: nothing rather than a guess.
    assert await _cost("injection", card, None) == pytest.approx(
        await _cost("injection", plain, None)
    )


async def test_a_compare_proxy_keeps_the_feed_in_bonus_in_the_year_to_date(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The compare page prices a target's year-to-date on a ``_quote_entry``
    proxy whenever its meter, settlement or direct-debit answer differs from
    the household's. The proxy carries no coordinator, so the measured export
    the bonus multiplies read as nothing there, and the target's year-to-date
    dropped Mega's feed-in bonus while the annual row beside it kept it."""
    from custom_components.be_electricity_prices.compare_inputs import _quote_entry
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    freezer.move_to("2026-03-31 12:00:00+01:00")
    plain = _snapshot(prosumer=None, capacity=None)
    card = replace(
        plain,
        welcome_credit_injection_eur_per_kwh=0.0106,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.cons_total":
            return {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(90)}
        return {}

    async def _cost(snap: Any, *, proxy: bool) -> float:
        entry = _entry(
            region="flanders",
            solar_regime="injection",
            meter="mono",
            contract="test",
            contract_start_date="2025-03-01",
            consumption_kwh="sensor.cons_total",
            direct_debit=False,
        )
        entry.runtime_data = SimpleNamespace(_annual_injection_kwh=3000.0)
        quoted = (
            _quote_entry(entry, "injection", meter=None, direct_debit=True)
            if proxy
            else entry
        )
        assert (quoted is not entry) is proxy

        async def _signing(*_a: Any, **_k: Any) -> Any:
            return snap

        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
            patch(
                "custom_components.be_electricity_prices.ytd_cost."
                "signing_month_snapshot",
                new=_signing,
            ),
        ):
            return cast(
                float,
                await _compute_current_year_cost(
                    hass,
                    None,  # type: ignore[arg-type]
                    make_stub_extractor(),
                    snap,
                    quoted,
                ),
            )

    bonus = await _cost(plain, proxy=True) - await _cost(card, proxy=True)
    assert bonus == pytest.approx(0.0106 * 3000.0)
    assert await _cost(card, proxy=True) == pytest.approx(
        await _cost(card, proxy=False)
    )


def test_the_direct_debit_part_of_a_credit_is_settled_once() -> None:
    """ "une reduction de base de 37.1 EUR + 5.3 EUR supplementaires en cas de
    paiement par domiciliation bancaire": how the household pays is a
    per-entry answer, so it is baked into the credit and cleared, the way the
    standing charge's own direct-debit cut already is."""
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_direct_debit,
    )

    card = make_snapshot(welcome_credit_eur=37.1, welcome_credit_direct_debit_eur=5.3)
    paying = resolve_direct_debit(card, direct_debit=True)
    assert paying.welcome_credit_eur == pytest.approx(42.4)
    assert paying.welcome_credit_direct_debit_eur is None

    not_paying = resolve_direct_debit(card, direct_debit=False)
    assert not_paying.welcome_credit_eur == pytest.approx(37.1)
    assert not_paying.welcome_credit_direct_debit_eur is None


def test_welcome_credit_expires_after_the_first_year() -> None:
    """*"Dit geldt enkel tijdens je eerste inschrijvingsjaar"*. A negative fee
    would have kept taking it off every year with nothing to flag it, which is
    the whole reason the fee box floors at zero."""
    assert _credit(200.0, "2025-01-01", date(2026, 1, 1), date(2026, 9, 10)) == 0.0
    # The year the contract started still gets its share, and only its share.
    assert _credit(200.0, "2025-06-01", date(2026, 1, 1), date(2026, 9, 10)) == (
        pytest.approx(200.0 * 151 / 365)
    )
    # A start date in the future credits nothing yet.
    assert _credit(200.0, "2027-01-01", date(2026, 1, 1), date(2026, 9, 10)) == 0.0


def test_welcome_credit_is_capped_at_what_the_period_charged() -> None:
    """*"Indien de som van deze componenten lager is dan de vermelde
    welkomstkorting, wordt de korting beperkt tot maximaal het bedrag van deze
    som."* The cap is prorated onto the credited days, so a running figure
    never credits more than those days were charged."""
    # 194 credited days out of a 253-day window: 120 EUR of eligible cost over
    # the window is 92,02 over the credited part, under the 106,30 accrued.
    assert _credit(200.0, "2026-03-01", date(2026, 1, 1), date(2026, 9, 10), 120.0) == (
        pytest.approx(120.0 * 194 / 253)
    )
    # A window that charged nothing eligible credits nothing.
    assert _credit(200.0, "2026-03-01", date(2026, 1, 1), date(2026, 9, 10), 0.0) == 0.0
    # A negative eligible base (compensation banking its injection) is a floor,
    # not a debt.
    assert _credit(200.0, "2026-03-01", date(2026, 1, 1), date(2026, 9, 10), -50.0) == (
        0.0
    )


def test_a_daily_credit_with_no_stated_ceiling_is_paid_whole() -> None:
    """Mega's residential cards from October 2026 grant "une ristourne fixe de
    144 EUR" by the day and name no limit: held to the 110 EUR standing charge
    of a house that draws nothing, 34 EUR went missing. The feed-in bonus
    comes on top of the ceiling of a card that states one."""
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
    )

    card = make_snapshot(
        welcome_credit_eur=144.0, welcome_credit_injection_eur_per_kwh=0.0106
    )
    year = (date(2026, 3, 1), date(2026, 3, 1), date(2027, 2, 28))
    assert _welcome_credit_eur(card, *year, 110.0) == pytest.approx(144.0)
    capped = replace(card, welcome_credit_lump_capped=True)
    assert _welcome_credit_eur(
        capped, *year, 110.0, first_year_injection_kwh=3000.0
    ) == pytest.approx(110.0 + 31.8)


async def test_year_cost_subtracts_the_welcome_credit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The credit has to reach the BILL, not just exist on the snapshot, and
    it has to reach it on every path this engine prices a window with. A fixed
    card walks per day, so this pins that one; the branch that returns before
    the per-day walk is what the shared finaliser exists for."""
    freezer.move_to("2026-03-31 12:00:00+01:00")
    entry = _entry(
        region="flanders",
        solar_regime="none",
        meter="mono",
        contract="test",
        contract_start_date="2026-01-01",
        consumption_kwh="sensor.cons_total",
    )

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.cons_total":
            return {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(90)}
        return {}

    async def _cost(credit: float | None) -> float:
        snap = replace(
            _snapshot(prosumer=None, capacity=None), welcome_credit_eur=credit
        )
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            return cast(
                float,
                await _compute_current_year_cost(
                    hass,
                    None,  # type: ignore[arg-type]
                    make_stub_extractor(),
                    snap,
                    entry,
                ),
            )

    without = await _cost(None)
    with_credit = await _cost(200.0)
    # 1 January to 31 March is 90 of the 365 days of the first year.
    assert without - with_credit == pytest.approx(200.0 * 90 / 365)


async def test_welcome_credit_is_given_to_a_candidate_on_the_same_start_date(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The compare page walks this same engine for a contract the household
    never signed, and the column it fills answers what THIS year would have
    cost on it, signed when the household signed its own. A welcome credit is
    part of that answer: crediting the own row and not the candidate's put the
    household's real bill beside alternatives priced as though nobody had
    ever been granted one, a whole credit in the household's favour. The
    candidate reads its credit off its current card, on the entry's own start
    date."""
    freezer.move_to("2026-03-31 12:00:00+01:00")
    entry = _entry(
        region="flanders",
        solar_regime="none",
        meter="mono",
        contract="test",
        contract_start_date="2026-01-01",
        consumption_kwh="sensor.cons_total",
    )
    snap = replace(_snapshot(prosumer=None, capacity=None), welcome_credit_eur=200.0)

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.cons_total":
            return {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(90)}
        return {}

    async def _cost(contract_override: str | None) -> tuple[float, float]:
        stats: dict[str, float] = {}
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            total = await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                contract_override=contract_override,
                breakdown=stats,
            )
        return cast(float, total), stats["welcome_credit_eur"]

    own, own_credit = await _cost(None)
    other, other_credit = await _cost("someone_elses_contract")
    assert own_credit == pytest.approx(200.0 * 90 / 365)
    assert other_credit == pytest.approx(own_credit)
    assert other == pytest.approx(own)

    # And with no start date on the entry neither side is credited.
    undated = _entry(
        region="flanders",
        solar_regime="none",
        meter="mono",
        contract="test",
        consumption_kwh="sensor.cons_total",
    )
    stats: dict[str, float] = {}
    with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            undated,
            contract_override="someone_elses_contract",
            breakdown=stats,
        )
    assert stats["welcome_credit_eur"] == 0.0


def test_anniversary_credit_lands_whole_in_the_window_that_holds_it() -> None:
    """Frank grants its cashback as a lump rather than an accrual: *"De korting
    wordt toegekend via de factuur na een jaar ononderbroken verbruik"*. So it
    is nothing at all until the first year completes, then the whole amount,
    and only in the window the anniversary falls in - which is what stops a
    figure that resets every 1 January from granting it twice."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
    )

    snap = make_snapshot(
        welcome_credit_eur=120.0, welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY
    )
    anniversary = date(2026, 1, 10) + timedelta(days=365)

    def credit(window_start: date, today: date, eligible: float = 900.0) -> float:
        return _welcome_credit_eur(
            snap,
            date(2026, 1, 10),
            window_start,
            today,
            eligible,
        )

    # Mid-way through the first year: nothing yet, where a pro-rata card would
    # already have accrued more than half of it.
    assert credit(date(2026, 1, 1), date(2026, 9, 10)) == 0.0
    # The window holding the anniversary takes the whole lump.
    assert credit(date(2027, 1, 1), anniversary) == pytest.approx(120.0)
    # The year after does not take it again.
    assert credit(date(2028, 1, 1), date(2028, 12, 31)) == 0.0
    # And it is NOT capped: Frank's card states no cap, unlike EnergyVision's,
    # so a tiny connection still gets the cashback its invoice will carry.
    assert credit(date(2027, 1, 1), anniversary, 5.0) == pytest.approx(120.0)


def test_a_capped_anniversary_lump_is_held_to_a_year_of_eligible_charges() -> None:
    """EnergyVision's April to June 2026 cards pay the credit as a lump after a
    year and add *"Indien de som van deze componenten lager is dan de vermelde
    welkomstkorting, wordt de korting beperkt tot maximaal het bedrag van deze
    som"*. A window that could not walk that year, a quote of the coming one,
    stretches its own eligible charges to a year instead."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
    )

    snap = replace(
        make_snapshot(
            welcome_credit_eur=250.0, welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY
        ),
        welcome_credit_lump_capped=True,
    )
    start = date(2026, 6, 10)
    anniversary = date(2027, 6, 10)
    # 1 January to 10 June 2027 is 161 days: 60 EUR charged over them is a
    # year of 136,02, which is all the lump may come to.
    assert _welcome_credit_eur(
        snap, start, date(2027, 1, 1), anniversary, 60.0
    ) == pytest.approx(60.0 * 365 / 161)
    # A household whose charges pass the credit gets the whole of it.
    assert _welcome_credit_eur(
        snap, start, date(2027, 1, 1), anniversary, 400.0
    ) == pytest.approx(250.0)
    # Still a lump: nothing before the anniversary.
    assert (
        _welcome_credit_eur(snap, start, date(2026, 6, 10), date(2026, 12, 31), 60.0)
        == 0.0
    )


async def test_a_capped_lump_takes_its_first_years_charges_as_its_ceiling() -> None:
    """The cap is what the first contract year charged, from the start date to
    the day before the anniversary, asked of the walk once for a window the
    lump lands in and held as the card's ceiling there."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        lump_held_to_first_year,
    )

    capped = replace(
        make_snapshot(
            welcome_credit_eur=200.0, welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY
        ),
        welcome_credit_lump_capped=True,
    )
    start = date(2026, 5, 10)
    asked: list[tuple[date, date]] = []

    async def charged(first: date, last: date) -> float | None:
        asked.append((first, last))
        return 171.73

    held = await lump_held_to_first_year(
        capped, start, date(2027, 1, 1), date(2027, 7, 15), charged
    )
    assert asked == [(start, date(2027, 5, 9))]
    assert held.welcome_credit_cap_eur == pytest.approx(171.73)
    assert held.welcome_credit_lump_capped is False
    # A ceiling the card prints itself still binds when it is lower.
    printed = replace(capped, welcome_credit_cap_eur=150.0)
    lower = await lump_held_to_first_year(
        printed, start, date(2027, 1, 1), date(2027, 7, 15), charged
    )
    assert lower.welcome_credit_cap_eur == pytest.approx(150.0)
    # No walk where the lump is not in the window, or the card states no cap,
    # and none that could not price the year changes anything.
    asked.clear()
    for snap, window_end in (
        (capped, date(2027, 4, 30)),
        (replace(capped, welcome_credit_lump_capped=False), date(2027, 7, 15)),
    ):
        same = await lump_held_to_first_year(
            snap, start, date(2027, 1, 1), window_end, charged
        )
        assert same is snap
    assert asked == []

    async def failed(_first: date, _last: date) -> float | None:
        return None

    kept = await lump_held_to_first_year(
        capped, start, date(2027, 1, 1), date(2027, 7, 15), failed
    )
    assert kept is capped


async def test_a_capped_lump_holds_one_value_after_the_anniversary(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Measured on the window it lands in, stretched to a year, the lump of a
    May 2026 signing moved with every later day of 2027 and in May passed the
    first year's charges it is capped at. Walked on the first year itself, it
    is that year's charges in June and in December alike, and the months of
    the year (each the year to date less the year to the day before it) add up
    to it."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    entry = _entry(
        region="wallonia",
        solar_regime="none",
        meter="mono",
        contract="test",
        contract_start_date="2026-05-10",
        consumption_kwh="sensor.cons_total",
    )
    snap = replace(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=FixedRates(single=0.10, yearly_fixed_fee=36.5),
        ),
        welcome_credit_eur=200.0,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        welcome_credit_lump_capped=True,
    )

    async def _fake_daily(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons_total":
            return {}
        # A household drawing four times as much in winter, so no stretch of
        # part of a year is the year.
        days = (end - start).days + 1
        return {
            start + timedelta(days=n): 2.0
            if (start + timedelta(days=n)).month in (11, 12, 1, 2)
            else 0.5
            for n in range(days)
        }

    async def _walk(today: str, **window: Any) -> dict[str, float]:
        freezer.move_to(today)
        stats: dict[str, float] = {}
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                breakdown=stats,
                **window,
            )
        return stats

    first_year = (
        await _walk(
            "2027-07-15 12:00:00+02:00",
            window_start_override=date(2026, 5, 10),
            window_end=date(2027, 5, 9),
        )
    )["welcome_credit_eligible_eur"]
    assert first_year < 200.0
    june = await _walk("2027-06-15 12:00:00+02:00")
    december = await _walk("2027-12-31 12:00:00+01:00")
    assert june["welcome_credit_eur"] == pytest.approx(first_year)
    assert december["welcome_credit_eur"] == pytest.approx(first_year)
    # December's share: the year to date less the year to 30 November.
    november = await _walk("2027-12-31 12:00:00+01:00", window_end=date(2027, 11, 30))
    assert november["welcome_credit_eur"] == pytest.approx(first_year)


async def test_a_closed_first_year_is_walked_once(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The first contract year a capped lump is held to is over once the lump
    is paid, so what it charged is kept on the coordinator and walked again
    only when the cards of its months change. Walking it on every tick to 31
    December cost 0,3 to 3,5 s a tick on a Raspberry Pi, the lump coming out
    the same each time. Not before the year is over and its last day is in
    the recorder, and never for the compare page's proxy, which carries no
    coordinator."""
    from custom_components.be_electricity_prices import first_year
    from custom_components.be_electricity_prices.snapshot_store import (
        _month_key,
        _monthly_snapshots,
    )

    entry = _entry(region="flanders", contract="test")
    entry.runtime_data = SimpleNamespace(_first_year_memo={})
    proxy = _entry(region="flanders", contract="test")
    first, last = date(2026, 5, 10), date(2027, 5, 9)
    walked = AsyncMock(side_effect=[171.0, 172.0, 173.0, 174.0, 175.0])

    async def charges(on: Any = entry) -> float | None:
        return await first_year.first_year_charges(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            make_snapshot(),
            on,
            first,
            last,
        )

    with patch.object(first_year, "_walked_charges", walked):
        # The anniversary's first hour, before the year's last one is in the
        # recorder: walked, and not kept.
        freezer.move_to("2027-05-10 00:30:00+02:00")
        assert await charges() == 171.0
        freezer.move_to("2027-05-10 01:30:00+02:00")
        assert await charges() == 172.0
        # Kept from then on, whatever the day.
        freezer.move_to("2027-12-31 23:59:30+01:00")
        assert await charges() == 172.0
        assert walked.await_count == 2
        # A card of one of its months settling is a change, and is walked.
        _monthly_snapshots(hass)[
            _month_key("test", "test", "flanders", date(2026, 9, 1))
        ] = make_snapshot()
        assert await charges() == 173.0
        assert await charges() == 173.0
        # A later month's card is not one of them.
        _monthly_snapshots(hass)[
            _month_key("test", "test", "flanders", date(2027, 9, 1))
        ] = make_snapshot()
        assert await charges() == 173.0
        assert walked.await_count == 3
        # The proxy walks every time.
        assert await charges(proxy) == 174.0
        assert await charges(proxy) == 175.0


async def test_a_first_year_walk_the_recorder_did_not_answer_is_not_kept(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A busy recorder answers each read with nothing, and the first walk after
    the anniversary then priced none of the year, or part of it. Kept, it left
    the lump on the stretched estimate until 31 December: 4,15 EUR on the
    anniversary and 4,45 by 24 October for a 700 kWh GS1800V on the April 2026
    card. Such a walk serves its own tick and is asked again on the next, as
    the day's meter results are (``energy_meters.noting_failed_reads``)."""
    from custom_components.be_electricity_prices import energy_meters, first_year

    entry = _entry(region="flanders", contract="test")
    entry.runtime_data = SimpleNamespace(_first_year_memo={})
    answers = iter([(True, None), (True, 120.0), (False, None), (False, 171.0)])
    walks: list[float | None] = []

    async def walk(*_a: Any, **_k: Any) -> float | None:
        busy, value = next(answers)
        if busy:
            energy_meters._note_failed_read("sensor.cons")
        walks.append(value)
        return value

    async def charges() -> float | None:
        return await first_year.first_year_charges(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            make_snapshot(),
            entry,
            date(2026, 5, 10),
            date(2027, 5, 9),
        )

    freezer.move_to("2027-05-10 01:30:00+02:00")
    with patch.object(first_year, "_walked_charges", walk):
        # Nothing, then a figure short of the year, while the recorder is
        # busy, then nothing priced at all: none of them kept.
        assert await charges() is None
        assert await charges() == 120.0
        assert await charges() is None
        # The first full answer is.
        assert await charges() == 171.0
        assert await charges() == 171.0
    assert walks == [None, 120.0, None, 171.0]


async def test_a_first_year_across_1_january_takes_each_years_load_curve(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The load curve is keyed by local (month, day, hour) without its year,
    and the walk of a first contract year is handed the one the coordinator
    holds, the running year's. A year begun in April 2026 priced its 2026
    months on 2027's weekdays. Cut at 1 January, each piece takes its own
    year's curve where the store holds it, and nothing is downloaded for it:
    the tick walks this every hour. A walk the cut would not change is left
    whole, a compare candidate's own blend among them."""
    from custom_components.be_electricity_prices import first_year
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )

    freezer.move_to("2027-05-15 12:00:00+02:00")
    entry = _entry(region="flanders", contract="test")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    held = {(6, 15, 10): 2027.0}
    own = {(6, 15, 10): 2026.0}
    coord._rlp_weights, coord._rlp_weights_year, coord._rlp_blend = (
        held,
        2027,
        "flanders",
    )
    _profile_cache(hass)[("rlp", 2026, "flanders")] = (own, dt_util.utcnow())
    # Another blend of that year, which is not the entry's.
    _profile_cache(hass)[("rlp", 2026, "distinct")] = (
        {(6, 15, 10): 1.0},
        dt_util.utcnow(),
    )
    # And the running year's row refreshed by another entry: this one's
    # 2027 piece stays on the curve the rest of its bill is priced on.
    _profile_cache(hass)[("rlp", 2027, "flanders")] = (
        {(6, 15, 10): 2027.5},
        dt_util.utcnow(),
    )
    entry.runtime_data = coord
    first, last = date(2026, 4, 10), date(2027, 4, 9)
    walk: dict[str, Any] = {"rlp_weights": held, "spp_weights": None}

    def curves(on: Any, handed: dict[str, Any]) -> list[tuple[date, date, Any]]:
        return [
            (start, end, piece.get("rlp_weights"))
            for start, end, piece in first_year._year_pieces(on, first, last, handed)
        ]

    cut = [(first, date(2026, 12, 31), own), (date(2027, 1, 1), last, held)]
    assert curves(entry, walk) == cut
    pieces = first_year._year_pieces(entry, first, last, walk)
    assert pieces[0][2] == {
        "rlp_weights": own,
        "rlp_index_weights": None,
        "spp_weights": None,
    }
    assert pieces[1][2] is walk
    # The entry's own curve as the index too is the same walk.
    assert curves(entry, {**walk, "rlp_index_weights": held}) == cut
    # Left whole: another blend's index, no curve, no coordinator, and an
    # earlier year the installation does not hold.
    foreign = {**walk, "rlp_index_weights": {(6, 15, 10): 5.0}}
    assert first_year._year_pieces(entry, first, last, foreign) == [
        (first, last, foreign)
    ]
    assert first_year._year_pieces(entry, first, last, {}) == [(first, last, {})]
    proxy = _entry(region="flanders", contract="test")
    assert first_year._year_pieces(proxy, first, last, walk) == [(first, last, walk)]
    del _profile_cache(hass)[("rlp", 2026, "flanders")]
    assert first_year._year_pieces(entry, first, last, walk) == [(first, last, walk)]


async def test_a_kept_first_year_is_walked_again_when_its_years_curve_moves(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A closed first year is kept for as long as what it was priced on stays
    the same, and a piece cut at 1 January is priced on its own year's curve.
    That curve arriving in the store, as a backfill into that year fetches
    it, is a change, and the year is walked again on it."""
    from custom_components.be_electricity_prices import first_year
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )

    freezer.move_to("2027-05-15 12:00:00+02:00")
    entry = _entry(region="flanders", contract="test")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    held = {(6, 15, 10): 2027.0}
    coord._rlp_weights, coord._rlp_weights_year, coord._rlp_blend = (
        held,
        2027,
        "flanders",
    )
    entry.runtime_data = coord
    walked = AsyncMock(side_effect=[171.0, 172.0, 173.0])

    async def charges() -> float | None:
        return await first_year.first_year_charges(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            make_snapshot(),
            entry,
            date(2026, 4, 10),
            date(2027, 4, 9),
            rlp_weights=held,
        )

    with patch.object(first_year, "_walked_charges", walked):
        assert await charges() == 171.0
        assert await charges() == 171.0
        _profile_cache(hass)[("rlp", 2026, "flanders")] = (
            {(6, 15, 10): 2026.0},
            dt_util.utcnow(),
        )
        assert await charges() == 172.0
        assert await charges() == 172.0
    assert walked.await_count == 2
    assert len(walked.await_args_list[1].args[5]) == 2


async def test_a_first_year_cut_at_1_january_adds_up_its_pieces(
    hass: HomeAssistant,
) -> None:
    """Each piece is billed on its own and the year is their sum, stretched
    over what none of them priced as one walk stretches it. A piece that
    priced nothing eligible leaves the year unknown, as the one walk did."""
    from custom_components.be_electricity_prices import first_year, ytd_cost

    entry = _entry(region="flanders", contract="test")
    windows: list[tuple[date, date, Any]] = []

    async def bill(*_a: Any, breakdown: dict[str, float], **walk: Any) -> float:
        start, end = walk.pop("window_start_override"), walk.pop("window_end")
        windows.append((start, end, walk.get("rlp_weights")))
        days = float((end - start).days + 1)
        if walk.get("rlp_weights") != "none":
            breakdown["welcome_credit_eligible_eur"] = days
        breakdown["energy_component_ytd_eur"] = days / 2.0
        breakdown["green_component_ytd_eur"] = days / 10.0
        breakdown["days_priced"] = days - 10.0
        breakdown["days_elapsed"] = days
        return 0.0

    pieces = [
        (date(2026, 4, 10), date(2026, 12, 31), {"rlp_weights": "2026"}),
        (date(2027, 1, 1), date(2027, 4, 9), {"rlp_weights": "2027"}),
    ]
    with patch.object(ytd_cost, "_compute_current_year_cost", bill):
        got = await first_year._walked_charges(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            make_snapshot(),
            entry,
            pieces,
        )
        # 266 and 99 days, 20 of them unpriced.
        assert got == pytest.approx(365.0 + 365.0 * 0.6 * (365.0 / 345.0 - 1.0))
        assert windows == [
            (date(2026, 4, 10), date(2026, 12, 31), "2026"),
            (date(2027, 1, 1), date(2027, 4, 9), "2027"),
        ]
        pieces[1] = (date(2027, 1, 1), date(2027, 4, 9), {"rlp_weights": "none"})
        assert (
            await first_year._walked_charges(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                make_snapshot(),
                entry,
                pieces,
            )
            is None
        )


async def test_a_first_year_bill_cut_at_1_january_is_the_same_bill(
    hass: HomeAssistant, freezer: Any
) -> None:
    """What the cut adds up is what one walk of the year bills: the energy
    and the green levy per day, the standing charge per day of each month.
    So a year cut at 1 January on one curve is the year walked whole, and
    only a different curve changes it."""
    entry = _entry(
        region="wallonia",
        solar_regime="none",
        meter="mono",
        contract="test",
        consumption_kwh="sensor.cons_total",
    )
    snap = replace(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=FixedRates(single=0.10, yearly_fixed_fee=36.5),
        ),
        welcome_credit_eur=200.0,
    )

    async def _fake_daily(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons_total":
            return {}
        days = (end - start).days + 1
        return {
            start + timedelta(days=n): 2.0
            if (start + timedelta(days=n)).month in (11, 12, 1, 2)
            else 0.5
            for n in range(days)
        }

    async def eligible(first: date, last: date) -> float:
        stats: dict[str, float] = {}
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                breakdown=stats,
                window_start_override=first,
                window_end=last,
            )
        return stats["welcome_credit_eligible_eur"]

    freezer.move_to("2027-07-15 12:00:00+02:00")
    whole = await eligible(date(2026, 5, 10), date(2027, 5, 9))
    cut = await eligible(date(2026, 5, 10), date(2026, 12, 31)) + await eligible(
        date(2027, 1, 1), date(2027, 5, 9)
    )
    assert whole > 0.0
    assert cut == pytest.approx(whole)


@pytest.mark.parametrize(
    ("start", "wait", "paid"),
    [
        (date(2025, 10, 5), 12, date(2026, 10, 5)),
        (date(2025, 10, 15), 14, date(2026, 12, 15)),
    ],
    ids=["twelve_months", "fourteen_months"],
)
async def test_a_paid_lump_rides_what_its_first_year_drew(
    hass: HomeAssistant, freezer: Any, start: date, wait: int, paid: date
) -> None:
    """Mega's per-kWh half is a reduction "pour votre premiere annee de
    consommation nette", paid in one lump after the card's wait. Priced on
    the trailing year the coordinator measures every day, it kept moving once
    paid: signed on 5 October 2025 on 37,10 EUR plus 2,862 c/kWh, a first
    year of 2.442,6 kWh is granted 107,01, and the year to date credited
    106,99 on the day and 117,04 by 31 December once a car added half again
    to the draw. A card paying after fourteen months was off on the day it
    paid. Once the first year has closed, the lump is what that year drew."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    entry = _entry(
        region="wallonia",
        solar_regime="none",
        meter="mono",
        contract="test",
        contract_start_date=start.isoformat(),
        consumption_kwh="sensor.cons_total",
    )
    snap = replace(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=FixedRates(single=0.10, yearly_fixed_fee=36.5),
        ),
        welcome_credit_eur=37.10,
        welcome_credit_eur_per_kwh=0.02862,
        welcome_credit_cap_eur=848.0,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        welcome_credit_after_months=wait,
    )
    second_year = start.replace(year=start.year + 1)

    def drawn(day: date) -> float:
        # Six kWh a day through the first year, nine after it: a car.
        return 6.0 if day < second_year else 9.0

    async def _fake_daily(
        _hass: object, entity_id: str, first: date, last: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons_total":
            return {}
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        return {day: drawn(day) for day in days}

    coordinator = SimpleNamespace(
        _first_year_memo={}, _first_year_volumes={}, _annual_kwh_full_year=True
    )
    entry.runtime_data = coordinator

    async def credited(today: date) -> float:
        freezer.move_to(f"{today.isoformat()} 12:00:00+01:00")
        # The trailing year, as the coordinator measures it once a day.
        coordinator._annual_kwh = sum(
            drawn(today - timedelta(days=n)) for n in range(365)
        )
        stats: dict[str, float] = {}
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                breakdown=stats,
            )
        return stats["welcome_credit_eur"]

    granted = 37.10 + 0.02862 * 6.0 * 365
    assert await credited(paid) == pytest.approx(granted)
    assert await credited(date(2026, 12, 31)) == pytest.approx(granted)


async def test_a_closed_first_year_is_read_once_for_what_it_metered(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Its draw, net of its export where the meter nets it, and its export
    where it is sold, over a full year of meter. Nothing while the year runs
    or for a window past every day the credit reaches, and no draw where the
    recorder does not hold the year of it. Kept on the coordinator from the
    first read the recorder answered after the year's last hour is in, as the
    first year's charges are, and read every time for a proxy carrying no
    coordinator."""
    from custom_components.be_electricity_prices import first_year
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        FirstYearVolume,
    )

    card = make_snapshot(
        welcome_credit_eur_per_kwh=0.05,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )
    held_from = [date(2025, 1, 1)]
    reads: list[str] = []

    async def _fake_daily(
        _hass: object, entity_id: str, first: date, last: date
    ) -> dict[date, float]:
        reads.append(entity_id)
        rate = {"sensor.cons": 10.0, "sensor.inj": 4.0}.get(entity_id)
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        return {day: rate for day in days if rate and day >= held_from[0]}

    def entry_for(regime: str) -> MockConfigEntry:
        entry = _entry(
            solar_regime=regime,
            contract_start_date="2025-10-05",
            consumption_kwh="sensor.cons",
            injection_kwh="sensor.inj",
        )
        entry.runtime_data = SimpleNamespace(_first_year_volumes={})
        return entry

    async def volume(
        entry: Any, window_start: date = date(2026, 1, 1)
    ) -> FirstYearVolume | None:
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            return await first_year.first_year_volume(hass, entry, card, window_start)

    freezer.move_to("2026-10-04 23:30:00+02:00")
    assert await volume(entry_for("none")) is None
    assert reads == []
    freezer.move_to("2026-10-28 12:00:00+01:00")
    netted = entry_for("compensation")
    assert await volume(netted) == FirstYearVolume(6.0 * 365, 0.0)
    assert await volume(entry_for("injection")) == FirstYearVolume(3650.0, 1460.0)
    assert await volume(entry_for("none")) == FirstYearVolume(3650.0, 0.0)
    # Read once, then kept.
    reads.clear()
    assert await volume(netted) == FirstYearVolume(6.0 * 365, 0.0)
    assert reads == []
    # A window opening after the lump was paid gets no credit to price.
    assert await volume(entry_for("none"), date(2027, 1, 1)) is None
    assert reads == []
    # A history starting part-way through the year is not that year.
    held_from[0] = date(2026, 1, 1)
    assert await volume(entry_for("none")) == FirstYearVolume(None, 0.0)


async def test_a_first_year_read_is_kept_only_once_closed_and_answered(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Before 01:00 on the day after it, the year's last hour may not be in
    the recorder, and a busy recorder answers each read with nothing: either
    read serves its own tick and the next one reads again."""
    from custom_components.be_electricity_prices import first_year
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        FirstYearVolume,
    )

    card = make_snapshot(
        welcome_credit_eur_per_kwh=0.05,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )
    entry = _entry(
        solar_regime="none",
        contract_start_date="2025-10-05",
        consumption_kwh="sensor.cons",
    )
    entry.runtime_data = SimpleNamespace(_first_year_volumes={})
    busy = [False]
    reads: list[date] = []

    async def _fake_daily(
        _hass: object, entity_id: str, first: date, last: date
    ) -> dict[date, float]:
        reads.append(first)
        if busy[0]:
            energy_meters._note_failed_read(entity_id)
            return {}
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        return {day: 10.0 for day in days}

    async def volume() -> FirstYearVolume | None:
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            return await first_year.first_year_volume(
                hass, entry, card, date(2026, 1, 1)
            )

    freezer.move_to("2026-10-05 00:30:00+02:00")
    assert await volume() == FirstYearVolume(3650.0, 0.0)
    freezer.move_to("2026-10-05 01:30:00+02:00")
    busy[0] = True
    assert await volume() == FirstYearVolume(None, 0.0)
    busy[0] = False
    assert await volume() == FirstYearVolume(3650.0, 0.0)
    assert await volume() == FirstYearVolume(3650.0, 0.0)
    assert len(reads) == 3
    # A proxy carries no coordinator and reads every time.
    entry.runtime_data = None
    await volume()
    await volume()
    assert len(reads) == 5


async def test_each_side_of_a_closed_first_year_stands_on_its_own(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An export meter that recorded the whole first year with nothing on it
    says the year exported nothing. Read as a meter short of the year, it sent
    the draw half back to the trailing year too, and so did an export meter
    whose history starts inside the year. Each side keeps its own estimate
    instead, but under compensation, where the export comes off the draw."""
    from custom_components.be_electricity_prices import first_year
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        FirstYearVolume,
    )

    card = make_snapshot(
        welcome_credit_eur_per_kwh=0.05,
        welcome_credit_injection_eur_per_kwh=0.0106,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )
    # The panels after the first year, from the anniversary on.
    held_from = {"sensor.cons": date(2025, 1, 1), "sensor.inj": date(2025, 1, 1)}

    async def _fake_daily(
        _hass: object, entity_id: str, first: date, last: date
    ) -> dict[date, float]:
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        held = (day for day in days if day >= held_from.get(entity_id, last))
        if entity_id == "sensor.cons":
            return {day: 10.0 for day in held}
        return {day: 4.0 if day >= date(2026, 10, 5) else 0.0 for day in held}

    async def volume(regime: str, wired: bool = True) -> FirstYearVolume | None:
        entry = _entry(
            solar_regime=regime,
            contract_start_date="2025-10-05",
            consumption_kwh="sensor.cons",
            **({"injection_kwh": "sensor.inj"} if wired else {}),
        )
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            return await first_year.first_year_volume(
                hass, entry, card, date(2026, 1, 1)
            )

    freezer.move_to("2026-12-31 12:00:00+01:00")
    assert await volume("injection") == FirstYearVolume(3650.0, 0.0)
    assert await volume("compensation") == FirstYearVolume(3650.0, 0.0)
    # The export meter added on 1 March: only the bonus keeps its estimate,
    # and under compensation the net does.
    held_from["sensor.inj"] = date(2026, 3, 1)
    assert await volume("injection") == FirstYearVolume(3650.0, None)
    assert await volume("compensation") == FirstYearVolume(None, 0.0)
    # And the draw meter added on 1 March: the draw half keeps its estimate.
    held_from.update({"sensor.cons": date(2026, 3, 1), "sensor.inj": date(2025, 1, 1)})
    assert await volume("injection") == FirstYearVolume(None, 0.0)
    # No export meter at all: nothing to net, and the bonus keeps its
    # estimate, which is what a measured year of export would be read from.
    held_from["sensor.cons"] = date(2025, 1, 1)
    assert await volume("injection", wired=False) == FirstYearVolume(3650.0, None)
    assert await volume("compensation", wired=False) == FirstYearVolume(3650.0, 0.0)


@pytest.mark.parametrize("export", ["none_in_the_first_year", "metered_from_march"])
async def test_a_short_or_empty_export_side_keeps_the_draw_half_metered(
    hass: HomeAssistant, freezer: Any, export: str
) -> None:
    """Mega Online Flex signed on 5 October 2025, on the injection regime,
    with 37,10 EUR, 2,862 c/kWh on the first year's draw and 1,06 c/kWh on
    its export. The return register read zero until panels went up on 6
    October 2026, or was only added on 1 March 2026, and the draw rose by half
    after the anniversary. Both halves went back to the trailing year:
    106,99, then 111,36 and 120,87 where the card grants 107,01, or 109,59
    and 117,04 with the late register."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    entry = _entry(
        region="wallonia",
        solar_regime="injection",
        meter="mono",
        contract="test",
        contract_start_date="2025-10-05",
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    snap = replace(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=FixedRates(single=0.10, yearly_fixed_fee=36.5),
        ),
        welcome_credit_eur=37.10,
        welcome_credit_eur_per_kwh=0.02862,
        welcome_credit_injection_eur_per_kwh=0.0106,
        welcome_credit_cap_eur=848.0,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )
    anniversary = date(2026, 10, 5)
    recorded_from = (
        date(2026, 3, 1) if export == "metered_from_march" else date(2024, 1, 1)
    )

    def meter(entity_id: str, day: date) -> float | None:
        if entity_id == "sensor.cons_total":
            return 6.0 if day < anniversary else 9.0
        if day < recorded_from:
            return None
        return 5.0 if day >= anniversary or export == "metered_from_march" else 0.0

    async def _fake_daily(
        _hass: object, entity_id: str, first: date, last: date
    ) -> dict[date, float]:
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        read = {day: meter(entity_id, day) for day in days}
        return {day: kwh for day, kwh in read.items() if kwh is not None}

    coordinator = SimpleNamespace(
        _first_year_memo={}, _first_year_volumes={}, _annual_kwh_full_year=True
    )
    entry.runtime_data = coordinator

    async def credited(today: date) -> float:
        freezer.move_to(f"{today.isoformat()} 12:00:00+01:00")
        # The trailing years the coordinator measures once a day.
        year = [today - timedelta(days=n) for n in range(365)]
        coordinator._annual_kwh = sum(
            meter("sensor.cons_total", d) or 0.0 for d in year
        )
        exported = [meter("sensor.inj_total", d) for d in year]
        held = [kwh for kwh in exported if kwh is not None]
        coordinator._annual_injection_kwh = (
            sum(held) if len(held) == 365 and sum(held) > 0.0 else None
        )
        stats: dict[str, float] = {}
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                breakdown=stats,
            )
        return stats["welcome_credit_eur"]

    # The first year's draw and no bonus: none was exported in it, or the
    # register holds no year of it to credit one on.
    granted = 37.10 + 0.02862 * 6.0 * 365
    assert await credited(anniversary) == pytest.approx(granted)
    assert await credited(date(2026, 12, 31)) == pytest.approx(granted)


def test_the_months_share_rides_the_same_first_year_as_the_year() -> None:
    """The month's credit is the year's less the year's to the day before
    the month. Priced on the metered first year on one side and on the
    trailing estimate on the other, a pro-rata credit whose year had closed
    in November showed December a credit of its own."""
    from custom_components.be_electricity_prices.month_credit import (
        credit_before_month,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        FirstYearVolume,
    )
    from custom_components.be_electricity_prices.ytd_cost import (
        window_welcome_credit,
    )

    entry = _entry(solar_regime="none", contract_start_date="2025-11-10")
    card = make_snapshot(welcome_credit_eur=20.0, welcome_credit_eur_per_kwh=0.05)
    metered = FirstYearVolume(2000.0, 0.0)
    year = {
        "welcome_credit_eligible_eur": 5000.0,
        "consumption_ytd_kwh": 3000.0,
        "energy_component_ytd_eur": 300.0,
    }
    month = {
        "welcome_credit_eligible_eur": 400.0,
        "consumption_ytd_kwh": 250.0,
        "energy_component_ytd_eur": 25.0,
    }
    year_from, month_from = date(2026, 1, 1), date(2026, 12, 1)
    whole = window_welcome_credit(
        card, entry, year_from, date(2026, 12, 15), 5000.0, year, metered
    )
    assert whole == pytest.approx((20.0 + 0.05 * 2000.0) * 313 / 365)
    before = credit_before_month(
        card, entry, year_from, month_from, year, month, metered
    )
    assert whole - before == pytest.approx(0.0)


async def test_the_own_contracts_year_ahead_takes_the_first_year_it_metered(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card paying after fourteen months has its lump still ahead once the
    first year has closed, and the projection and the compare page's own row
    quote it: on what that year drew, not on the coming year's volume."""
    from custom_components.be_electricity_prices.compare_quote import _own_credits
    from custom_components.be_electricity_prices.const import (
        DSO_MODE_BI_HORAIRE,
        WELCOME_CREDIT_ANNIVERSARY,
    )

    freezer.move_to("2026-11-02 12:00:00+01:00")
    entry = _entry(
        region="wallonia",
        solar_regime="none",
        meter="mono",
        contract_start_date="2025-10-15",
        consumption_kwh="sensor.cons",
    )
    card = replace(
        _snapshot(prosumer=None, capacity=None),
        welcome_credit_eur=15.90,
        welcome_credit_eur_per_kwh=0.03816,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        welcome_credit_after_months=14,
    )

    async def _fake_daily(
        _hass: object, entity_id: str, first: date, last: date
    ) -> dict[date, float]:
        days = (first + timedelta(days=n) for n in range((last - first).days + 1))
        return {day: 6.0 for day in days} if entity_id == "sensor.cons" else {}

    with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
        quoted, loyalty = await _own_credits(
            hass,
            entry,
            card,
            card,
            dt_util.now(),
            "ores",
            "wallonia",
            None,
            "mono",
            DSO_MODE_BI_HORAIRE,
            None,
            # The coming year's volume, half again the first year's.
            3285.0,
            regime="none",
            inj_hour_weights=None,
        )
    assert quoted == pytest.approx(15.90 + 0.03816 * 6.0 * 365)
    assert loyalty == 0.0


def test_a_failed_read_reaches_every_enclosing_collector() -> None:
    """A block collecting failed reads inside another hands them on, so the
    first-year walk's own check cannot hide a busy recorder from a caller
    that opened one around it."""
    from custom_components.be_electricity_prices import energy_meters

    with energy_meters.noting_failed_reads() as outer:
        with energy_meters.noting_failed_reads() as inner:
            energy_meters._note_failed_read("sensor.cons")
        assert inner == {"sensor.cons"}
        energy_meters._note_failed_read("sensor.inj")
    assert outer == {"sensor.cons", "sensor.inj"}


async def test_a_daily_meter_verdict_from_a_failed_read_is_not_kept(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The days before a window say whether a meter reports once a day, and
    the verdict is kept for the day. One taken from a read the recorder did
    not answer read as "no day moved" and was kept until midnight, so a meter
    read once a day was billed at the hour each reading arrived. The failed
    read now serves its own call, reaches the caller's collector, and the
    next call reads again."""
    from custom_components.be_electricity_prices import energy_meters, meter_hourly
    from custom_components.be_electricity_prices.meter_hourly import MeteredHours

    freezer.move_to("2026-01-04 09:00:30+01:00")
    entry = MockConfigEntry(domain=DOMAIN, data={"consumption_kwh": "sensor.cons"})
    polled: dict[datetime, float] = {}
    for back in range(1, 29):
        day = date(2026, 1, 1) - timedelta(days=back)
        first = dt_util.start_of_local_day(day).astimezone(UTC)
        for hour in range(24):
            polled[first + timedelta(hours=hour)] = 9.6 if hour == 23 else 0.0
    answers: list[MeteredHours | None] = [
        None,
        MeteredHours(kwh=polled, sensors=("sensor.cons",)),
    ]

    async def _read(*_args: Any) -> MeteredHours | None:
        answer = answers.pop(0)
        if answer is None:
            energy_meters._note_failed_read("sensor.cons")
        return answer

    meter_hourly._READ_DAILY_BEFORE.clear()
    with (
        patch.object(meter_hourly, "_side_hourly_kwh", _read),
        energy_meters.noting_failed_reads() as failed,
    ):
        busy = await meter_hourly._read_daily_before(
            hass, entry, "consumption", date(2026, 1, 1)
        )
        assert failed == {"sensor.cons"}
        assert not meter_hourly._READ_DAILY_BEFORE
        answered = await meter_hourly._read_daily_before(
            hass, entry, "consumption", date(2026, 1, 1)
        )
    assert busy == (0, 0)
    assert answered == (28, 28)
    assert list(meter_hourly._READ_DAILY_BEFORE.values()) == [(28, 28)]


async def test_welcome_credit_is_read_from_the_signing_month_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The credit belongs to the product version signed, not to today's card.
    EnergyVision moved the figure four times between March and September 2026
    (300, 200, 250, 200), so a March cohort reading September's card would be
    credited 200 where its own card promised 300."""
    freezer.move_to("2026-03-31 12:00:00+01:00")
    march = replace(_snapshot(prosumer=None, capacity=None), welcome_credit_eur=300.0)
    today_card = replace(
        _snapshot(prosumer=None, capacity=None), welcome_credit_eur=200.0
    )
    entry = _entry(
        region="flanders",
        solar_regime="none",
        meter="mono",
        contract="test",
        contract_start_date="2026-01-01",
        consumption_kwh="sensor.cons_total",
    )

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.cons_total":
            return {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(90)}
        return {}

    async def _fake_signing(*_a: Any, **_k: Any) -> Any:
        return march

    async def _cost(with_archive: bool) -> float:
        stack = patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily)
        archive = patch(
            "custom_components.be_electricity_prices.ytd_cost.signing_month_snapshot",
            new=_fake_signing if with_archive else _no_archive,
        )
        with stack, archive:
            return cast(
                float,
                await _compute_current_year_cost(
                    hass,
                    None,  # type: ignore[arg-type]
                    make_stub_extractor(),
                    today_card,
                    entry,
                ),
            )

    async def _no_archive(*_a: Any, **_k: Any) -> Any:
        return today_card

    # 90 of the 365 days elapsed, so the two cards differ by 100 EUR of credit
    # prorated over them.
    without_archive = await _cost(False)
    with_archive = await _cost(True)
    assert without_archive - with_archive == pytest.approx((300.0 - 200.0) * 90 / 365)


async def test_month_window_bills_only_the_running_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """``current_month_cost`` is the same engine over a shorter window, so a
    month that used a third of the year's kWh has to cost a third of its
    energy - and its standing charges have to prorate over the month's days
    rather than the year's, which is what the window override exists for."""
    freezer.move_to("2026-03-31 12:00:00+01:00")
    entry = _entry(
        region="flanders",
        solar_regime="none",
        meter="mono",
        contract="test",
        consumption_kwh="sensor.cons_total",
    )
    # A standing charge of exactly 1 EUR a day, so the fee leg is big enough
    # to see. Without one the whole bill is energy and this test passes even
    # when the window override never reaches the fee walk.
    snap = _snapshot(
        prosumer=None,
        capacity=None,
        energy=FixedRates(single=0.18, yearly_fixed_fee=365.0),
    )

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons_total":
            return {}
        # A flat 10 kWh a day since 1 January: 90 days in the window, 31 of
        # them in March.
        return {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(90)}

    async def _cost(window: date | None) -> float:
        with patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily):
            return cast(
                float,
                await _compute_current_year_cost(
                    hass,
                    None,  # type: ignore[arg-type]
                    make_stub_extractor(),
                    snap,
                    entry,
                    window_start_override=window,
                ),
            )

    year = await _cost(None)
    march = await _cost(date(2026, 3, 1))
    # Every kWh bills at one flat rate here, so the energy legs are in the
    # ratio of the days, and the standing charge prorates the same way. That
    # makes the whole bill proportional, which is the invariant worth pinning:
    # a window override reaching the energy walk but not the fee walk breaks it.
    assert march == pytest.approx(year * 31 / 90)
    # And the fee leg is really in there, or the proportionality above is a
    # statement about energy alone: 31 days of a 1 EUR/day standing charge.
    assert march > 31.0


async def test_a_percentage_credit_is_valued_on_the_contracts_own_months(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Luminus's campaign is a share of what the contract charged for
    energy, so it is valued at the rate of the days the contract ran. The
    year window valued it at the whole window's blended rate, months before
    the start included, and the month window beside it at the month's own:
    a September signing's months then summed to 3,53 EUR less than its year."""
    from custom_components.be_electricity_prices import cohort

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = _entry(
        region="flanders",
        solar_regime="none",
        meter="mono",
        contract="test",
        contract_start_date="2026-09-05",
        consumption_kwh="sensor.cons_total",
    )
    summer = _snapshot(prosumer=None, capacity=None, energy=FixedRates(single=0.15))
    september = replace(
        _snapshot(prosumer=None, capacity=None, energy=FixedRates(single=0.25)),
        welcome_credit_pct_of_energy=0.33,
    )

    async def _month(*args: Any, **_k: Any) -> Any:
        month = next(a for a in args if isinstance(a, date))
        return september if month.month == 9 else summer

    async def _signing(*_a: Any, **_k: Any) -> Any:
        return september

    async def _fake_daily(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons_total":
            return {}
        days = (end - start).days + 1
        return {start + timedelta(days=n): 10.0 for n in range(days)}

    async def _credit(window: date | None) -> float:
        stats: dict[str, float] = {}
        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
            patch.object(cohort, "_effective_snapshot_for_month", new=_month),
            patch.object(ytd_cost, "_effective_snapshot_for_month", new=_month),
            patch.object(ytd_cost, "signing_month_snapshot", new=_signing),
        ):
            await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                september,
                entry,
                window_start_override=window,
                breakdown=stats,
            )
        return stats["welcome_credit_eur"]

    year = await _credit(None)
    month = await _credit(date(2026, 9, 1))
    # The sixteen days of the campaign drew 160 kWh at September's 0,25.
    assert month == pytest.approx(0.33 * 160.0 * 0.25)
    assert year == pytest.approx(month)


@pytest.mark.parametrize("credit", ["capped", "percentage"])
async def test_the_credit_before_the_month_is_the_two_walks_difference(
    hass: HomeAssistant, freezer: Any, credit: str
) -> None:
    """The month's share of the year's welcome credit needs the credit the
    year had reached by the day before the month. Both walks the tick makes
    leave sums over their own days, so the year's figures less the month's
    price those days exactly as a walk over them does, a cap that binds and a
    percentage valued on the first-year days' own rate included."""
    from custom_components.be_electricity_prices import cohort
    from custom_components.be_electricity_prices.month_credit import (
        credit_before_month,
    )

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = _entry(
        region="flanders",
        solar_regime="none",
        meter="mono",
        contract="test",
        contract_start_date="2026-07-10",
        consumption_kwh="sensor.cons_total",
    )
    card = _snapshot(
        prosumer=None,
        capacity=None,
        energy=FixedRates(single=0.10, yearly_fixed_fee=20.0),
    )
    # A credit no small connection's charges reach, or a share of the energy
    # on a card whose price moves every month.
    signing = (
        replace(card, welcome_credit_eur=400.0, welcome_credit_lump_capped=True)
        if credit == "capped"
        else replace(card, welcome_credit_pct_of_energy=0.33)
    )

    async def _month(*args: Any, **_k: Any) -> Any:
        month = next(a for a in args if isinstance(a, date))
        energy = FixedRates(single=0.10 + 0.02 * month.month, yearly_fixed_fee=20.0)
        return replace(signing, energy=energy) if credit == "percentage" else signing

    async def _signing(*_a: Any, **_k: Any) -> Any:
        return signing

    async def _fake_daily(
        _hass: object, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons_total":
            return {}
        days = (end - start).days + 1
        return {
            start + timedelta(days=n): 0.5 + (start + timedelta(days=n)).month / 10
            for n in range(days)
        }

    async def _walk(**window: Any) -> dict[str, float]:
        stats: dict[str, float] = {}
        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
            patch.object(cohort, "_effective_snapshot_for_month", new=_month),
            patch.object(ytd_cost, "_effective_snapshot_for_month", new=_month),
            patch.object(ytd_cost, "signing_month_snapshot", new=_signing),
        ):
            await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                signing,
                entry,
                breakdown=stats,
                **window,
            )
        return stats

    year = await _walk()
    month = await _walk(window_start_override=date(2026, 9, 1))
    walked = await _walk(window_end=date(2026, 8, 31))
    assert walked["welcome_credit_eur"] > 0.0
    if credit == "capped":
        # The cap binds, or this would not show the cap is priced right.
        assert walked["welcome_credit_eur"] < 400.0 * 53 / 365
    assert credit_before_month(
        signing, entry, date(2026, 1, 1), date(2026, 9, 1), year, month
    ) == pytest.approx(walked["welcome_credit_eur"])


async def test_month_window_is_a_no_op_on_the_year_when_omitted() -> None:
    """The override defaults to None and the year-to-date figure must be the
    number it always was; every existing entry gets the second pass for free
    and the first one unchanged."""
    from custom_components.be_electricity_prices.coordinator_data import (
        month_window_reset,
        month_window_start,
    )

    entry = cast(Any, SimpleNamespace(data={}))
    when = datetime(2026, 3, 31, 12, tzinfo=UTC)
    reset = month_window_reset(entry, when)
    assert (reset.year, reset.month, reset.day) == (2026, 3, 1)
    assert (reset.hour, reset.minute, reset.second) == (0, 0, 0)

    # An entry that bills its year from its contract start date and signed
    # part-way through THIS month starts there instead. Billing the whole month
    # would charge the fortnight before the contract existed, and the yearly
    # window already refuses those days.
    mid = cast(
        Any,
        SimpleNamespace(
            data={"contract_start_date": "2026-03-17", "ytd_from_contract_start": True}
        ),
    )
    assert month_window_start(mid, date(2026, 3, 31)) == date(2026, 3, 17)
    assert month_window_reset(mid, when).day == 17

    # A start date in an earlier month does not move it: that month is over and
    # the running one is billed whole.
    older = cast(
        Any,
        SimpleNamespace(
            data={"contract_start_date": "2026-01-09", "ytd_from_contract_start": True}
        ),
    )
    assert month_window_start(older, date(2026, 3, 31)) == date(2026, 3, 1)
    # And an entry that never opted in is on the 1st whatever its start date.
    optout = cast(Any, SimpleNamespace(data={"contract_start_date": "2026-03-17"}))
    assert month_window_start(optout, date(2026, 3, 31)) == date(2026, 3, 1)


async def test_signing_month_is_resolved_for_the_entrys_own_contract_only(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The compare sweep walks the year-to-date engine once per candidate.
    Without this gate each one resolves an archived card addressed by a signing
    month that belongs to a different contract, and the credit is gated again
    where it is used, so every one of those lookups is discarded: a card fetch
    per candidate off the sweep's budget for an answer nothing reads."""
    freezer.move_to("2026-09-10 12:00:00+02:00")
    asked: list[str] = []

    async def _fake_for_month(
        _hass: Any,
        _session: Any,
        _extractor: Any,
        contract: str,
        _region: str,
        _month: date,
        _entry: Any,
        **_kw: Any,
    ) -> Any:
        asked.append(contract)
        return None

    entry = _entry(contract="mine", contract_start_date="2026-03-01")
    extractor = replace(
        make_stub_extractor(), fetch_for_month=AsyncMock(return_value=None), id="x"
    )
    snap = _snapshot(prosumer=None, capacity=None)

    with patch.object(cohort, "month_card", new=_fake_for_month):
        own = await cohort.signing_month_snapshot(
            hass,
            None,  # type: ignore[arg-type]
            cast(Any, extractor),
            "mine",
            "flanders",
            entry,
            snap,
        )
        other = await cohort.signing_month_snapshot(
            hass,
            None,  # type: ignore[arg-type]
            cast(Any, extractor),
            "someone_elses",
            "flanders",
            entry,
            snap,
        )

    assert asked == ["mine"]
    # The foreign contract comes back as the card it was handed, so a caller
    # can use the result without checking which it got.
    assert other is snap
    assert own is snap


async def test_a_credit_tied_to_a_signing_month_reaches_that_cohort_alone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Bolt's October Plenty offer is for "un nouveau contrat ... au cours du
    mois d'octobre 2026". Its variable cards are addressed by version, so for
    a Plenty Online contract signed in March no card of March can be had and
    October's stands in, which handed that contract a 9 c/kWh cut, about 315
    EUR at 3500 kWh, it was never offered. A compare candidate is credited as
    if signed when the household signed its own, so it follows the same rule.
    """
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    freezer.move_to("2026-10-10 12:00:00+02:00")
    october = replace(
        _snapshot(prosumer=None, capacity=None),
        welcome_credit_eur_per_kwh=0.09,
        welcome_credit_injection_eur_per_kwh=0.01,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        welcome_credit_signing_month=date(2026, 10, 1),
    )

    async def _no_month_card(*_args: Any, **_kw: Any) -> Any:
        return None

    extractor = replace(
        make_stub_extractor(), fetch_for_month=AsyncMock(return_value=None), id="x"
    )

    async def _signed(contract: str, start: str) -> SupplierSnapshot:
        return await cohort.signing_month_snapshot(
            hass,
            None,  # type: ignore[arg-type]
            cast(Any, extractor),
            contract,
            "flanders",
            _entry(contract="mine", contract_start_date=start),
            october,
        )

    with patch.object(cohort, "month_card", new=_no_month_card):
        march = await _signed("mine", "2026-03-15")
        signed_now = await _signed("mine", "2026-10-02")
        candidate = await _signed("someone_elses", "2026-03-15")
        candidate_now = await _signed("someone_elses", "2026-10-02")

    assert march.welcome_credit_eur_per_kwh is None
    assert march.welcome_credit_injection_eur_per_kwh is None
    assert candidate.welcome_credit_eur_per_kwh is None
    assert signed_now is october
    assert candidate_now is october


def test_the_signing_month_of_a_credit_round_trips() -> None:
    snap = replace(
        make_snapshot(welcome_credit_eur=300.0),
        welcome_credit_signing_month=date(2026, 9, 1),
    )
    payload = snapshot_codec._snapshot_to_dict(
        snap, datetime(2026, 10, 1, tzinfo=UTC), probe_key="k"
    )
    restored = snapshot_codec._snapshot_from_dict(payload)
    assert restored.welcome_credit_signing_month == date(2026, 9, 1)
    # A row written before the field existed reads as tied to no month.
    old = {k: v for k, v in payload.items() if k != "welcome_credit_signing_month"}
    assert snapshot_codec._snapshot_from_dict(old).welcome_credit_signing_month is None


def test_a_year_ahead_quote_reaches_the_wait_the_card_states() -> None:
    """Four Mega cards pay the ristourne after fourteen months, 426 days out,
    so a strict 365-day window quoted Zen Fixed and its pro twin at zero while
    the page ranked them against fifteen siblings paying at twelve.

    The window already ran one day past the year for exactly this reason: a
    card paying "na een jaar" pays on day 366, and dropping it by one day
    quotes the tier as though its whole reason for existing were not there. A
    card that says fourteen months is owed the same reading.
    """
    from datetime import date

    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _year_ahead_welcome_credit,
    )

    def quoted(months: int) -> float:
        card = make_snapshot(
            welcome_credit_eur=200.0,
            welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
            welcome_credit_after_months=months,
        )
        return _year_ahead_welcome_credit(
            card, date(2026, 9, 22), date(2026, 9, 22), 99_999.0, 3500.0, 0.20
        )

    # Twelve months lands on day 366, which the window already reached.
    assert quoted(12) == pytest.approx(200.0)
    # Fourteen is 426 days out and was dropped whole.
    assert quoted(14) == pytest.approx(200.0)

    # And it stops there. The window is stretched to MEET the anniversary, so
    # the test that pays the lump can never fail for one: a card saying
    # twenty-four or thirty months would have pulled year-two and year-three
    # money into a figure named for one year. Fourteen is the longest any card
    # states, and past it the quote is the same zero it was before the
    # extension existed.
    assert quoted(15) == 0.0
    assert quoted(24) == 0.0
    assert quoted(30) == 0.0

    # An accruing credit is untouched by any of this, because it does not wait.
    accruing = make_snapshot(welcome_credit_eur=200.0, welcome_credit_after_months=14)
    assert _year_ahead_welcome_credit(
        accruing, date(2026, 9, 22), date(2026, 9, 22), 99_999.0, 3500.0, 0.20
    ) == pytest.approx(200.0)


def test_a_volume_cashback_is_valued_at_the_rate_its_card_names() -> None:
    """The four cards granting one say which rate to value it at, and it is
    not the household's blended one: "le prix unitaire en EUR/kWh TTC du cout
    de l'energie, applicable aux compteurs MONO-HORAIRES ... par 750 kWh".

    Valuing it at the realised rate short-changed a bi-hourly household and
    took 16 to 18 EUR off an exclusive-night one, and on the two variable
    cards it floated with the year where the clause pins the signing card.
    """
    from datetime import date

    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        FixedRates,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
    )

    def credited(snapshot: Any, realised: float) -> float:
        return _welcome_credit_eur(
            snapshot,
            date(2026, 9, 1),
            date(2026, 9, 1),
            date(2027, 9, 2),
            99_999.0,
            3500.0,
            realised,
        )

    # MaxxFix: 750 kWh at the card's own 0,2027 is the 152,03 its own terms
    # promise, whatever the household's registers did.
    card = make_snapshot(
        energy=FixedRates(single=0.2027),
        welcome_credit_kwh=750.0,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        welcome_credit_after_months=12,
    )
    assert credited(card, 0.2027) == pytest.approx(152.03, abs=0.01)
    # A bi-hourly household whose blend came out 5% under, and an
    # exclusive-night one far under: same credit, because the card says so.
    assert credited(card, 0.2027 * 0.95) == pytest.approx(152.03, abs=0.01)
    assert credited(card, 0.12) == pytest.approx(152.03, abs=0.01)

    # A card publishing no single rate has nothing to read, so the realised
    # rate stays the fallback rather than the credit collapsing to zero.
    dynamic = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02),
        welcome_credit_kwh=750.0,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
        welcome_credit_after_months=12,
    )
    assert credited(dynamic, 0.20) == pytest.approx(750.0 * 0.20, abs=0.01)


def test_the_month_bucket_is_not_decided_by_the_current_card() -> None:
    """The walk prices each month off that month's own archived card and asks
    THAT card, at ``snap_h``, whether it wants a month mean. The bucket those
    means are looked up in was built from what TODAY's card wants, so a card
    that has since dropped its monthly formula left the bucket empty under a
    month still asking for one, while the backfill beside it buckets
    internally and kept answering.

    Worth 0,003026 EUR/kWh on an Eneco month and up to 20,8% on Ecopower's SPP
    shape. Nothing in the archive is in that state today and Ecopower has
    already moved a card the other way, so it is one ordinary revision away.

    Pinned on the source because the wiring IS the claim: the two walks agree
    on every card that exists, which is exactly why no priced comparison can
    see it.
    """
    import inspect

    from custom_components.be_electricity_prices import ytd_cost

    src = inspect.getsource(ytd_cost._ytd_hourly_energy)

    # Pinned on the DEPENDENCY, not on the line that holds it. Reading one
    # line starting "month_bucket =" was weak both ways: hoisting the same
    # condition onto a line above reintroduces the defect and keeps the line
    # clean, and any reformatting of a line already 87 characters against
    # ruff's 88 would have failed a correct rewrite.
    assert "_injection_on_month_mean(snapshot)" not in src, (
        "the bucket is being decided from the CURRENT card again, wherever "
        "the condition now sits"
    )
    assert "_bucket_by_local_month(historical_spots)" in src

    # And the per-hour resolution still asks the month's own card, which is
    # the half that was always right.
    assert "monthly_mean=_injection_on_month_mean(snap_h)" in src


@pytest.mark.parametrize("cached_only", [True, False])
async def test_a_signing_card_not_read_yet_credits_no_campaign_of_today_s(
    hass: HomeAssistant, freezer: Any, cached_only: bool
) -> None:
    """The setup path cannot fetch, and a later tick's read can fail, so the
    signing month falls back to today's card. Sound for rates. A campaign
    belongs to the month it ran in and Luminus's is printed only on that
    month's live card, so reading one here credits a March cohort a campaign
    it was never offered, and the figure then disappears on the next tick when
    the archive answers."""
    from custom_components.be_electricity_prices.const import WELCOME_CREDIT_PRO_RATA
    from custom_components.be_electricity_prices.welcome_credit import (
        grants_a_welcome_credit,
    )

    freezer.move_to("2026-09-10 12:00:00+02:00")

    async def _no_fetch(
        _hass: Any,
        _session: Any,
        _extractor: Any,
        _contract: str,
        _region: str,
        _month: date,
        _entry: Any,
        **_kw: Any,
    ) -> Any:
        # What month_card answers under cached_only with nothing cached, and
        # after a read that failed.
        return None

    entry = _entry(contract="mine", contract_start_date="2026-03-01")
    extractor = replace(
        make_stub_extractor(),
        fetch_for_month=AsyncMock(return_value=None),
        id="luminus",
    )
    card = make_snapshot(
        welcome_credit_pct_of_energy=0.33,
        welcome_credit_kind=WELCOME_CREDIT_PRO_RATA,
    )

    with patch.object(cohort, "month_card", new=_no_fetch):
        stand_in = await cohort.signing_month_snapshot(
            hass,
            None,  # type: ignore[arg-type]
            cast(Any, extractor),
            "mine",
            "flanders",
            entry,
            card,
            cached_only=cached_only,
        )

    assert stand_in.welcome_credit_pct_of_energy is None
    assert not grants_a_welcome_credit(stand_in)
    # Everything else about the stand-in card is untouched: it is still the
    # right answer for the rates, which is why it is handed back at all.
    assert stand_in.energy == card.energy
    assert stand_in.dsos == card.dsos


async def test_a_cold_tick_credits_a_signing_month_the_archive_has_no_card_for(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month cached as None is the archive's final answer that no card exists
    for it, and every warm tick then credits the welcome credit off the current
    card. The cold tick holds the same row, so it must answer the same rather
    than withhold the credit as it does for a month it has not fetched yet."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_fetched_at,
        _monthly_snapshots,
    )

    freezer.move_to("2026-10-05 12:00:00+02:00")
    entry = _entry(contract="frank_dynamic_jn", contract_start_date="2026-03-10")
    extractor = replace(
        make_stub_extractor(), fetch_for_month=AsyncMock(return_value=None), id="frank"
    )
    card = make_snapshot(
        welcome_credit_eur=35.0, welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY
    )

    async def _signed(cached_only: bool) -> Any:
        return await cohort.signing_month_snapshot(
            hass,
            None,  # type: ignore[arg-type]
            cast(Any, extractor),
            "frank_dynamic_jn",
            "flanders",
            entry,
            card,
            cached_only=cached_only,
        )

    # Never fetched: the cold tick still withholds it.
    assert (await _signed(True)).welcome_credit_eur is None

    key = ("frank", "frank_dynamic_jn", "flanders", "2026-03")
    _monthly_snapshots(hass)[key] = None
    _monthly_fetched_at(hass)[key] = dt_util.utcnow()
    cold = await _signed(True)
    warm = await _signed(False)
    assert warm.welcome_credit_eur == pytest.approx(35.0)
    assert cold.welcome_credit_eur == pytest.approx(35.0)

    # Asked again a day later, when the archive does not answer: still 35 EUR.
    freezer.tick(timedelta(hours=25))
    with patch.object(
        snapshot_months, "_archived_card_from_github", AsyncMock(side_effect=OSError)
    ) as archive:
        warm = await _signed(False)
    assert archive.await_count == 1
    assert warm.welcome_credit_eur == pytest.approx(35.0)

    # Given to another entry, whose box keeps it off the archive, it is no
    # answer for this one, which may ask and gets none either.
    snapshot_store._monthly_sources(hass)[key] = snapshot_store.RowSource(
        snapshot_store.SUPPLIER, asked=False
    )
    _monthly_failed_fetches(hass).clear()
    assert (await _signed(True)).welcome_credit_eur is None
    with patch.object(
        snapshot_months, "_archived_card_from_github", AsyncMock(side_effect=OSError)
    ) as archive:
        warm = await _signed(False)
    assert archive.await_count == 1
    assert warm.welcome_credit_eur is None


@pytest.mark.parametrize("cached_only", [True, False])
@pytest.mark.parametrize(
    ("label", "valid_until", "kept"),
    [
        ("Novembre 2026", None, True),
        ("Tarif", date(2026, 11, 30), True),
        ("Décembre 2026", None, False),
        ("Tarif", date(2026, 12, 31), False),
        ("Tarif", None, False),
    ],
)
async def test_the_signing_month_s_card_still_in_hand_keeps_its_credit(
    hass: HomeAssistant,
    freezer: Any,
    cached_only: bool,
    label: str,
    valid_until: date | None,
    kept: bool,
) -> None:
    """With the connection down over midnight on the 1st, the card in hand is
    still November's: a contract signed on it kept no credit until the first
    read worked, 221 EUR of a Mega Smart Fixed year."""
    freezer.move_to("2026-12-01 00:30:00+01:00")
    down = AsyncMock(side_effect=OSError)
    extractor = replace(make_stub_extractor(), fetch_for_month=down, id="mega")
    card = make_snapshot(
        welcome_credit_eur=120.0, publication_label=label, valid_until=valid_until
    )
    with patch.object(snapshot_months, "_archived_card_from_github", down):
        signed = await cohort.signing_month_snapshot(
            hass,
            MagicMock(),
            cast(Any, extractor),
            "mine",
            "flanders",
            _entry(contract="mine", contract_start_date="2026-11-05"),
            card,
            cached_only=cached_only,
        )
    assert signed.welcome_credit_eur == (pytest.approx(120.0) if kept else None)


def test_annual_volume_precedence_puts_a_typed_figure_above_a_scaled_one() -> None:
    """Four answers in order: a full year of meter, then what the entry typed,
    then a shorter measurement scaled up, then the household default.

    The middle pair is the one a business notices. Its card bands the excise,
    and a seasonally uncorrected extrapolation of a winter quarter can cross a
    band: a 30.000 kWh entry whose 90 days scale to 52.000 would be billed the
    50.000+ rate on a volume it never reaches."""
    from custom_components.be_electricity_prices.annual_volume import entry_annual_kwh

    def entry(typed: float | None, kwh: float | None, full: bool) -> Any:
        data = {} if typed is None else {"annual_consumption_kwh": typed}
        if kwh is None:
            return SimpleNamespace(data=data)
        return SimpleNamespace(
            data=data,
            runtime_data=SimpleNamespace(_annual_kwh=kwh, _annual_kwh_full_year=full),
        )

    # A full year of meter beats a stated volume; a scaled quarter does not.
    assert entry_annual_kwh(entry(30000.0, 41000.0, True)) == 41000.0
    assert entry_annual_kwh(entry(30000.0, 52000.0, False)) == 30000.0
    assert entry_annual_kwh(entry(30000.0, None, False)) == 30000.0

    # A residential entry types nothing, so the scaled band still beats the
    # default, which is the whole reason the measurement was wired in.
    assert entry_annual_kwh(entry(None, 6000.0, False)) == 6000.0
    assert entry_annual_kwh(entry(None, 6000.0, True)) == 6000.0
    assert entry_annual_kwh(entry(None, None, False)) == 3500.0

    # A corrupt stored value falls through rather than raising.
    corrupt = cast(Any, SimpleNamespace(data={"annual_consumption_kwh": "x"}))
    assert entry_annual_kwh(corrupt) == 3500.0


async def _tiny_connection_cost(
    hass: HomeAssistant,
    snap: Any,
    entry: Any,
    *,
    kwh_day: float,
    inj_day: float = 0.0,
    spots: dict[datetime, float] | None = None,
) -> float:
    """The engine over 1 January .. 31 March 2026 on a flat ``kwh_day``.

    Both walks are fed: the per-day one through ``_recorder_daily_kwh`` and
    the hourly one through ``_sum_hourly_kwh``, so the same helper drives a
    fixed card and a dynamic one.
    """
    from custom_components.be_electricity_prices import ytd_energy

    days = 90
    daily = {
        date(2026, 1, 1) + timedelta(days=n): (kwh_day, 0.0, inj_day, 0.0)
        for n in range(days)
    }
    start = datetime(2026, 1, 1, tzinfo=ZoneInfo("Europe/Brussels")).astimezone(UTC)
    stop = datetime(2026, 4, 1, tzinfo=ZoneInfo("Europe/Brussels")).astimezone(UTC)
    hours: list[datetime] = []
    when = start
    while when < stop:
        hours.append(when)
        when += timedelta(hours=1)
    per_cons = {h: kwh_day / 24 for h in hours}
    per_inj = {h: inj_day / 24 for h in hours}

    async def _fake_daily(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[date, float]:
        if entity_id == "sensor.cons_total":
            return {d: v[0] for d, v in daily.items()}
        if entity_id == "sensor.inj_total":
            return {d: v[2] for d, v in daily.items()}
        return {}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.cons_total":
            return dict(per_cons)
        if entity_id == "sensor.inj_total":
            return dict(per_inj)
        return {}

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_fake_daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        patch.object(ytd_energy, "_top_up_today_hourly", side_effect=_noop),
    ):
        return cast(
            float,
            await _compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                snap,
                entry,
                historical_spots=spots or {},
            ),
        )


def _card_rule_credit(
    snap: Any, region: str, kwh: float, days: int, energy_per_kwh: float
) -> float:
    """What footnote e grants: the accrued amount, capped at what the period
    charged for the ENERGY component, the standing charge and the green /
    WKK contribution. Network tariffs, taxes and any feed-in credit are not
    in the sum."""
    from custom_components.be_electricity_prices.pricing import (
        renewables_eur_per_kwh,
        yearly_fixed_fee_for_meter,
    )

    accrued = 200.0 * days / 365
    eligible = (
        kwh * energy_per_kwh
        + yearly_fixed_fee_for_meter(snap.energy, "mono") * days / 365
        + kwh * renewables_eur_per_kwh(snap.taxes, region)
    )
    return min(accrued, eligible)


async def test_welcome_credit_cap_counts_the_energy_component_alone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """*"De korting heeft uitsluitend betrekking op de energiekost, de vaste
    vergoeding, de bijdrage groene stroom en WKK ... niet van toepassing op
    nettarieven, taksen en heffingen."* On a tiny connection the cap is the
    binding term, and measuring it against the all-in per-kWh cost (network
    and taxes included) credited a 365 kWh/year site 42,61 EUR over a quarter
    where the card grants 26,28."""
    from custom_components.be_electricity_prices.pricing import static_breakdown

    freezer.move_to("2026-03-31 12:00:00+01:00")
    taxes = TaxOverlay(
        federal_excise=0.05, energy_contribution=0.002, flanders_renewables=0.015
    )
    entry = _entry(
        region="flanders",
        solar_regime="none",
        meter="mono",
        contract="test",
        contract_start_date="2026-01-01",
        consumption_kwh="sensor.cons_total",
    )
    energy = FixedRates(single=0.14, yearly_fixed_fee=50.0)
    without = replace(
        _snapshot(prosumer=None, capacity=None, energy=energy), taxes=taxes
    )
    with_credit = replace(
        without, welcome_credit_eur=200.0, welcome_credit_lump_capped=True
    )
    bd = static_breakdown(without, "ores", "flanders", "single", "bi_horaire")
    assert bd is not None and bd.all_in > bd.energy

    for kwh_day in (1.0, 1.5, 2.0):
        plain = await _tiny_connection_cost(hass, without, entry, kwh_day=kwh_day)
        credited = await _tiny_connection_cost(
            hass, with_credit, entry, kwh_day=kwh_day
        )
        want = _card_rule_credit(without, "flanders", kwh_day * 90, 90, bd.energy)
        assert plain - credited == pytest.approx(want), kwh_day


async def test_welcome_credit_cap_is_gross_of_the_feed_in_credit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The energiekost the cap is measured against is what the household was
    charged for the energy it took; the feed-in credit is a separate invoice
    line and does not shrink it. Netting it in under-credited a site that
    exports more than it uses."""
    from custom_components.be_electricity_prices.pricing import static_breakdown

    freezer.move_to("2026-03-31 12:00:00+01:00")
    taxes = TaxOverlay(
        federal_excise=0.05, energy_contribution=0.002, flanders_renewables=0.015
    )
    entry = _entry(
        region="flanders",
        solar_regime="injection",
        meter="mono",
        contract="test",
        contract_start_date="2026-01-01",
        consumption_kwh="sensor.cons_total",
        injection_kwh="sensor.inj_total",
    )
    energy = FixedRates(single=0.14, yearly_fixed_fee=50.0)
    without = replace(
        _snapshot(
            prosumer=None,
            capacity=None,
            energy=energy,
            injection=InjectionRates(current=0.05),
        ),
        taxes=taxes,
    )
    with_credit = replace(
        without, welcome_credit_eur=200.0, welcome_credit_lump_capped=True
    )
    bd = static_breakdown(without, "ores", "flanders", "single", "bi_horaire")
    assert bd is not None

    plain = await _tiny_connection_cost(hass, without, entry, kwh_day=2.0, inj_day=10.0)
    credited = await _tiny_connection_cost(
        hass, with_credit, entry, kwh_day=2.0, inj_day=10.0
    )
    assert plain - credited == pytest.approx(
        _card_rule_credit(without, "flanders", 180.0, 90, bd.energy)
    )


async def test_welcome_credit_cap_reads_the_energy_component_on_the_hourly_walk(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Same rule on the branch a dynamic card takes, where the energy
    component is ``factor * spot + base`` per hour."""
    freezer.move_to("2026-03-31 12:00:00+01:00")
    taxes = TaxOverlay(
        federal_excise=0.05, energy_contribution=0.002, flanders_renewables=0.015
    )
    entry = _entry(
        region="flanders",
        solar_regime="none",
        meter="dynamic",
        contract="test",
        contract_start_date="2026-01-01",
        consumption_kwh="sensor.cons_total",
    )
    energy = DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=50.0)
    without = replace(
        _snapshot(prosumer=None, capacity=None, energy=energy), taxes=taxes
    )
    with_credit = replace(
        without, welcome_credit_eur=200.0, welcome_credit_lump_capped=True
    )
    tz = ZoneInfo("Europe/Brussels")
    hours: list[datetime] = []
    when = datetime(2026, 1, 1, tzinfo=tz).astimezone(UTC)
    while when < datetime(2026, 4, 1, tzinfo=tz).astimezone(UTC):
        hours.append(when)
        when += timedelta(hours=1)
    spots = {h: 0.06 for h in hours}

    plain = await _tiny_connection_cost(hass, without, entry, kwh_day=1.0, spots=spots)
    credited = await _tiny_connection_cost(
        hass, with_credit, entry, kwh_day=1.0, spots=spots
    )
    # The hourly walk sees 90 local days of hours; Q1 2026 has 2159 of them.
    kwh = len(hours) / 24
    assert plain - credited == pytest.approx(
        _card_rule_credit(without, "flanders", kwh, 90, 1.0 * 0.06 + 0.02)
    )


async def test_annual_volume_and_entry_annual_kwh_resolve_the_same_volume() -> None:
    """The compare page multiplies the kWh ``_annual_volume`` returns by rates
    that ``entry_annual_kwh`` resolved, so the two have to rank a typed figure
    and a scaled measurement the same way. They did not: a 30.000 kWh business
    with 90 days of meter scaling to 52.000 had its excise band resolved on
    30.000 and its rows priced on 52.000."""
    from custom_components.be_electricity_prices import compare_quote
    from custom_components.be_electricity_prices.annual_volume import entry_annual_kwh
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh

    async def _resolve(
        typed: float | None, kwh: float, days: int
    ) -> tuple[float, float]:
        data = {} if typed is None else {"annual_consumption_kwh": typed}
        entry = SimpleNamespace(data=data)
        with patch.object(
            compare_quote,
            "_measured_kwh",
            AsyncMock(return_value=MeasuredKwh(kwh, days)),
        ):
            vol = await compare_quote._annual_volume(
                cast(Any, None), cast(Any, entry), date(2025, 9, 12), date(2026, 9, 11)
            )
        # The coordinator keeps the figure only when the meter produced it,
        # which is what entry_annual_kwh then reads.
        runtime = SimpleNamespace(
            _annual_kwh=vol.kwh if vol.measured else None,
            _annual_kwh_full_year=vol.measured and compare_quote._covers_a_year(days),
        )
        entry.runtime_data = runtime
        return vol.kwh, entry_annual_kwh(cast(Any, entry))

    # A full year of meter beats the typed figure on both sides.
    assert await _resolve(30000.0, 41000.0, 365) == (41000.0, 41000.0)
    # A quarter scaled up does not: the typed figure wins on both sides.
    page, priced = await _resolve(30000.0, 52000.0 * 90 / 365, 90)
    assert (page, priced) == (30000.0, 30000.0)
    # With nothing typed the scaled figure stands on both sides.
    page, priced = await _resolve(None, 6000.0 * 90 / 365, 90)
    assert page == pytest.approx(6000.0) and priced == pytest.approx(6000.0)
    # And under the floor, typed then the default, on both sides.
    assert await _resolve(30000.0, 500.0, 30) == (30000.0, 30000.0)
    assert await _resolve(None, 500.0, 30) == (3500.0, 3500.0)


def test_year_ahead_welcome_credit_covers_a_fresh_signing_and_a_running_year() -> None:
    """The coming year of a quote: a customer signing today is granted the
    printed amount, whether the card accrues it by the day or pays it as a
    lump *"na een jaar ononderbroken verbruik"*, which lands the day after
    365 have passed and so needs the window to reach it. An existing customer
    is credited what is left of their first year, and one whose first year is
    over gets nothing."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _year_ahead_welcome_credit,
    )

    today = date(2026, 9, 11)
    pro_rata = make_snapshot(welcome_credit_eur=200.0, welcome_credit_lump_capped=True)
    lump = make_snapshot(
        welcome_credit_eur=120.0, welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY
    )
    # Signing today.
    assert _year_ahead_welcome_credit(pro_rata, today, today, 900.0) == (
        pytest.approx(200.0)
    )
    assert _year_ahead_welcome_credit(lump, today, today, 900.0) == pytest.approx(120.0)
    # Signed 100 days ago: 265 days of the first year are still ahead.
    signed = today - timedelta(days=100)
    assert _year_ahead_welcome_credit(pro_rata, signed, today, 900.0) == (
        pytest.approx(200.0 * 265 / 365)
    )
    assert _year_ahead_welcome_credit(lump, signed, today, 900.0) == pytest.approx(
        120.0
    )
    # A first year that ended before today credits nothing more.
    old = today - timedelta(days=400)
    assert _year_ahead_welcome_credit(pro_rata, old, today, 900.0) == 0.0
    assert _year_ahead_welcome_credit(lump, old, today, 900.0) == 0.0
    # No start date, no credit; and the cap still binds on a tiny connection,
    # prorated onto the 365 credited days of the 366-day window.
    assert _year_ahead_welcome_credit(pro_rata, None, today, 900.0) == 0.0
    assert _year_ahead_welcome_credit(pro_rata, today, today, 80.0) == pytest.approx(
        80.0 * 365 / 366
    )


def test_annual_bill_subtracts_a_welcome_credit_last() -> None:
    """The credit comes off after every regime's arithmetic, so it is the
    same money whichever way the year was priced."""
    from custom_components.be_electricity_prices.compare_quote import _annual_bill

    snap = _snapshot(prosumer=None, capacity=None)
    for regime in ("none", "injection", "compensation"):
        entry = _entry(region="flanders", solar_regime=regime, meter="mono")
        plain = _annual_bill(snap, entry, 0.0, 0.30, 3500.0, 1000.0, 0.05)
        credited = _annual_bill(
            snap, entry, 0.0, 0.30, 3500.0, 1000.0, 0.05, credit_eur=200.0
        )
        assert plain - credited == pytest.approx(200.0), regime


def test_weighted_per_kwh_can_return_the_energy_component_alone() -> None:
    """The cap of a welcome credit wants the supplier's energy component, not
    the all-in rate, weighted exactly the way the all-in one is."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.pricing import static_breakdown

    snap = _snapshot(prosumer=None, capacity=None)
    when = datetime(2026, 9, 11, 13, tzinfo=ZoneInfo("Europe/Brussels"))
    all_in = _tou_weighted_per_kwh(
        snap, "ores", "wallonia", when, None, "mono", "bi_horaire"
    )
    energy = _tou_weighted_per_kwh(
        snap, "ores", "wallonia", when, None, "mono", "bi_horaire", component="energy"
    )
    bd = static_breakdown(snap, "ores", "wallonia", "single", "bi_horaire")
    assert bd is not None and all_in is not None and energy is not None
    assert all_in == pytest.approx(bd.all_in)
    assert energy == pytest.approx(bd.energy)
    assert energy < all_in


async def test_projection_takes_the_remaining_welcome_credit_off_the_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The running bill subtracts the first-year welcome credit and the
    projection did not, so the two full-year figures on one entry disagreed
    by the credit. The projection now takes off what is left of the first
    year over the coming one, read off the signing month's card the way the
    running bill reads it, and says so in its attributes."""
    freezer.move_to("2026-07-01 12:00:00+02:00")
    plain = _yearly_snapshot()
    signed_card = replace(_yearly_snapshot(), welcome_credit_eur=300.0)
    todays_card = replace(_yearly_snapshot(), welcome_credit_eur=200.0)
    # Signed 100 days before today: 265 days of the first year are ahead.
    entry = _projection_entry(contract_start_date="2026-03-23")

    without, diag0 = await _project(hass, entry, _daily(10.0), priced=plain)
    with_today, diag1 = await _project(hass, entry, _daily(10.0), priced=todays_card)
    with_signed, _diag2 = await _project(
        hass, entry, _daily(10.0), priced=todays_card, signing=signed_card
    )
    assert without is not None and with_today is not None and with_signed is not None
    assert diag0["welcome_credit_eur"] == 0.0
    assert without - with_today == pytest.approx(200.0 * 265 / 365, abs=0.01)
    assert diag1["welcome_credit_eur"] == pytest.approx(200.0 * 265 / 365, abs=0.01)
    # The amount belongs to the version signed, not to today's card.
    assert without - with_signed == pytest.approx(300.0 * 265 / 365, abs=0.01)

    # No start date, no first year to place it in; a finished first year
    # credits nothing more.
    undated, diag3 = await _project(
        hass, _projection_entry(), _daily(10.0), priced=todays_card
    )
    assert (
        undated == pytest.approx(without, abs=0.01)
        and diag3["welcome_credit_eur"] == 0.0
    )
    expired, diag4 = await _project(
        hass,
        _projection_entry(contract_start_date="2025-03-01"),
        _daily(10.0),
        priced=todays_card,
    )
    assert (
        expired == pytest.approx(without, abs=0.01)
        and diag4["welcome_credit_eur"] == 0.0
    )


def test_a_direct_debit_reduction_takes_the_standing_charge_s_basis() -> None:
    """A card priced excluding VAT: the reduction comes off a yearly fee that
    apply_vat has already grossed, so it has to be grossed with it. Left as
    printed, 100 EUR less 20 at 21% billed 101,00 instead of 96,80."""
    from custom_components.be_electricity_prices.providers._resolve import (
        apply_vat,
        resolve_direct_debit,
    )
    from custom_components.be_electricity_prices.providers.base import TaxOverlay

    card = replace(
        make_snapshot(
            energy=FixedRates(single=0.1, yearly_fixed_fee=100.0),
            taxes=TaxOverlay(
                federal_excise=0.0, energy_contribution=0.0, vat_rate=0.21
            ),
        ),
        direct_debit_discount_eur=20.0,
    )
    billed = resolve_direct_debit(apply_vat(card, include_vat=True), direct_debit=True)
    assert billed.energy.yearly_fixed_fee == pytest.approx((100.0 - 20.0) * 1.21)
    # A business deducting VAT keeps both as printed.
    net = resolve_direct_debit(apply_vat(card, include_vat=False), direct_debit=True)
    assert net.energy.yearly_fixed_fee == pytest.approx(80.0)


async def test_a_month_row_is_resolved_on_the_way_out_of_the_cache(
    hass: HomeAssistant,
) -> None:
    """A month row must be priced for the month it is a row FOR.

    ``_snapshot_for_month`` caches the card as parsed and resolves on every
    read, which is what applies VAT, the abolished federal contribution, the
    flat excise, the excise band, the volume tranche and the settlement grid
    to that delivery month. Every caller in the package passes ``entry``, so
    the ``entry is None`` path the other harnesses here take is one production
    never takes, and the resolve step could be deleted outright with the whole
    suite still green.

    What that would cost: an August 2026 row would keep the 0,0020417 energy
    contribution the law abolished on 1 August and the old 0,0503288 excise,
    about 12,6 EUR a year at 3.500 kWh, billed by the year-to-date sensor, by
    the backfilled cost series and by the compare page's YTD column alike.

    Asserted against ``_resolve_snapshot`` rather than against literals, so
    the row tracks whatever that resolver grows next.
    """
    from dataclasses import replace as _replace

    from tests import make_entry

    entry = make_entry(supplier="cociter", contract="cociter_variable")
    entry.add_to_hass(hass)
    archived = _replace(
        _archive_snapshot("2026-08"),
        supplier="cociter",
        contract="cociter_variable",
        taxes=_replace(
            make_snapshot().taxes,
            federal_excise=0.0503288,
            energy_contribution=0.0020417,
        ),
    )

    async def _fetch(*_args: object, **_kw: object) -> SupplierSnapshot:
        return archived

    extractor = SupplierExtractor(
        id="cociter",
        label="Cociter",
        contracts=(),
        fetch=AsyncMock(),
        fetch_for_month=_fetch,
    )
    _monthly_snapshots(hass).clear()
    month = date(2026, 8, 1)
    row = await _snapshot_for_month(
        hass,
        MagicMock(),
        extractor,
        "cociter_variable",
        "wallonia",
        month,
        _archive_snapshot("current"),
        entry,  # type: ignore[arg-type]
    )
    expected = snapshot_resolve._resolve_snapshot(  # type: ignore[arg-type]
        entry, archived, delivery_month=month
    )
    assert row.taxes.energy_contribution == 0.0
    assert row.taxes == expected.taxes
    # The CACHED object stays the card as parsed, so the next read resolves
    # from the same source rather than compounding on its own output.
    cached = _monthly_snapshots(hass)[
        ("cociter", "cociter_variable", "wallonia", "2026-08")
    ]
    assert cached is not None
    assert cached.taxes.energy_contribution == pytest.approx(0.0020417)
    again = await _snapshot_for_month(
        hass,
        MagicMock(),
        extractor,
        "cociter_variable",
        "wallonia",
        month,
        _archive_snapshot("current"),
        entry,  # type: ignore[arg-type]
    )
    assert again.taxes == expected.taxes


async def test_the_signing_card_is_priced_for_the_month_it_was_signed_in(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The cohort leg is cut from the signing month's card AFTER that card is
    resolved for that month, which is why ``cohort._cohort_legs`` hands the
    entry to ``_snapshot_for_month``.

    Every harness here fed it a residential VAT-inclusive card with no tier and
    no quarter-hour setting, so resolution was the identity and the entry
    argument could be dropped with the whole suite still green. Checked by
    dropping it: 1225 tests, none failed.

    What it would cost, since this leg feeds the live tick, the year-to-date,
    the backfill and the compare page alike: a professional entry would bill the
    signing card's standing charge ex-VAT, and a quarter-hourly entry's leg
    would come back on the hourly grid, so the spot layer would fetch the wrong
    product and the tick would price hourly.
    """
    from custom_components.be_electricity_prices.cohort import _cohort_legs
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_entry

    freezer.move_to("2026-09-15 12:00:00+02:00")
    ex_vat = TaxOverlay(federal_excise=0.05, energy_contribution=0.002, vat_rate=0.21)
    current = make_snapshot(
        energy=FixedRates(single=0.30, yearly_fixed_fee=200.0), taxes=ex_vat
    )
    archived = make_snapshot(
        energy=FixedRates(single=0.20, yearly_fixed_fee=100.0), taxes=ex_vat
    )

    async def _ffm(*_a: object, **_k: object) -> SupplierSnapshot:
        return archived

    _monthly_snapshots(hass).clear()
    start = date(2026, 6, 1)
    entry = make_entry(
        supplier="test", contract="test", contract_start_date="2026-06-10"
    )
    entry.add_to_hass(hass)
    legs = await _cohort_legs(
        hass,
        MagicMock(),
        _fixed_extractor(_ffm),
        "test",
        "wallonia",
        entry,  # type: ignore[arg-type]
        current,
    )
    expected = snapshot_resolve._resolve_snapshot(  # type: ignore[arg-type]
        entry, archived, delivery_month=start
    )
    assert legs.energy == expected.energy
    # Which is the card's 100 EUR/yr grossed, not the 100 it prints.
    assert isinstance(legs.energy, FixedRates)
    assert legs.energy.yearly_fixed_fee == pytest.approx(121.0)
