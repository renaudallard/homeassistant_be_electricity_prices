"""Eneco's and EnergyVision's Walloon cards of January 2027 do not print the
2027 grids as the CWaPE replaced them on 10 December 2026: a home there is
billed off those (#256)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from custom_components.be_electricity_prices import cwape, snapshot_resolve
from custom_components.be_electricity_prices.const import (
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_electricity_prices.providers import eneco, energyvision
from custom_components.be_electricity_prices.providers._validity import (
    earlier_network_year,
)
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot

from . import fixture_text
from .test_bolt_network import _entry

_FIXTURES = Path(__file__).parent / "fixtures"
_JANUARY, _DECEMBER = date(2027, 1, 1), date(2026, 12, 1)
_FIELDS = (
    "distribution_single",
    "distribution_peak",
    "distribution_offpeak",
    "distribution_exclusive_night",
    "distribution_pic",
    "distribution_medium",
    "distribution_eco",
    "prosumer_eur_per_kva_year",
    "data_management_per_year",
)
# The rates in force in 2027 with 6% VAT, added up by hand from the grids'
# low voltage page.
_IN_FORCE = {
    "ores": (
        0.13414,
        0.14893,
        0.08155,
        0.08155,
        0.18674,
        0.12099,
        0.05525,
        98.778,
        14.352,
    ),
    "aieg": (
        0.11597,
        0.12861,
        0.07103,
        0.07103,
        0.16092,
        0.10474,
        0.04856,
        87.092,
        18.390,
    ),
}


def _eneco(
    name: str = "eneco_flex_w", region: str = REGION_WALLONIA
) -> SupplierSnapshot:
    return eneco.parse_snapshot(
        fixture_text(f"{name}_2027-01.pdf"),
        "power_flex",
        "",
        region,
        fixture_text(f"{name}_inj_2027-01.pdf"),
    )


def _energyvision(
    name: str = "energyvision_fixed_3y_w",
    feed_in: str = "energyvision_feed_in_variable_w",
    region: str = REGION_WALLONIA,
) -> SupplierSnapshot:
    return energyvision.parse_snapshot(
        "energyvision_fixed_3y",
        fixture_text(f"{name}_2027-01.pdf"),
        "",
        region=region,
        feed_in=fixture_text(f"{feed_in}_2027-01.pdf"),
    )


@pytest.fixture
def _grids_held() -> Iterator[None]:
    for dso, name in {
        "ores": "cwape_ores_2027_december.xlsx",
        "aieg": "cwape_aieg_2027.xlsx",
    }.items():
        grid = cwape.parse_grid((_FIXTURES / name).read_bytes())
        assert grid is not None
        cwape._grids[dso] = {"2027": grid}
    yield
    cwape._grids.clear()


@pytest.mark.parametrize(
    ("supplier", "dso", "printed"),
    [
        ("eneco", "ores", 0.1233),
        ("eneco", "aieg", 0.111),
        ("energyvision", "aieg", 0.111),
    ],
)
def test_a_walloon_home_is_billed_the_grid_in_force(
    supplier: str, dso: str, printed: float, request: pytest.FixtureRequest
) -> None:
    """The card's row stands until the grid is read, and for a month of 2026."""
    card = _eneco() if supplier == "eneco" else _energyvision()
    assert card.network_year == 2026
    entry = _entry(REGION_WALLONIA, dso, card.contract, supplier)
    assert snapshot_resolve.reads_network_sheet(entry.data)

    def single(month: date) -> float | None:
        billed = snapshot_resolve._resolve_snapshot(entry, card, delivery_month=month)
        return billed.dsos[dso].distribution_single

    assert single(_JANUARY) == pytest.approx(printed)
    request.getfixturevalue("_grids_held")
    january = snapshot_resolve._resolve_snapshot(entry, card, delivery_month=_JANUARY)
    for field, want in zip(_FIELDS, _IN_FORCE[dso], strict=True):
        got = getattr(january.dsos[dso], field)
        assert got == pytest.approx(want, rel=1e-4), field
    assert single(_DECEMBER) == pytest.approx(printed)


@pytest.mark.usefixtures("_grids_held")
def test_energyvision_s_right_row_bills_the_same_off_the_grid() -> None:
    """Its ORES row is the one in force, to the rounding it prints at."""
    card = _energyvision()
    entry = _entry(REGION_WALLONIA, "ores", card.contract, "energyvision")
    january = snapshot_resolve._resolve_snapshot(entry, card, delivery_month=_JANUARY)
    for field in _FIELDS:
        printed = getattr(card.dsos["ores"], field)
        yearly = field.endswith("_year")
        billed = getattr(january.dsos["ores"], field)
        assert billed != printed, field
        assert billed == pytest.approx(printed, abs=0.01 if yearly else 0.0001), field


def test_a_dynamic_home_on_impact_is_billed_the_grid_s_bands(
    request: pytest.FixtureRequest,
) -> None:
    """Eneco's dynamic card prints no Impact column: the network is billed by
    day and night until the grid, which has the three bands, is read."""
    card = _eneco()
    rows = {
        dso: replace(
            row, distribution_pic=None, distribution_medium=None, distribution_eco=None
        )
        for dso, row in card.dsos.items()
    }
    card = replace(card, contract="power_dynamic", dsos=rows)
    entry = _entry(REGION_WALLONIA, "ores", "power_dynamic", "eneco")

    def pic() -> float | None:
        billed = snapshot_resolve._resolve_snapshot(
            entry, card, delivery_month=_JANUARY
        )
        return billed.dsos["ores"].distribution_pic

    assert pic() is None
    request.getfixturevalue("_grids_held")
    assert pic() == pytest.approx(0.18674, abs=1e-5)


def test_the_flemish_cards_keep_their_table() -> None:
    flemish = (
        _eneco("eneco_flex_v", REGION_FLANDERS),
        _energyvision(
            "energyvision_fixed_3y",
            "energyvision_feed_in_variable",
            REGION_FLANDERS,
        ),
    )
    for card in flemish:
        assert card.network_year is None
        entry = _entry(
            REGION_FLANDERS, "fluvius_antwerpen", card.contract, card.supplier
        )
        assert not snapshot_resolve.reads_network_sheet(entry.data)


def test_eneco_prints_the_replaced_grid_of_ores() -> None:
    grid = cwape.parse_grid((_FIXTURES / "cwape_ores_2027.xlsx").read_bytes())
    assert grid is not None
    printed = _eneco().dsos["ores"]
    for field, value in grid.overlay_fields().items():
        if field in _FIELDS and value is not None:
            assert getattr(printed, field) == pytest.approx(
                value * 1.06, abs=0.01 if field.endswith("_year") else 0.0001
            ), field


def test_only_walloon_products_read_the_grid() -> None:
    for extractor in (eneco.EXTRACTOR, energyvision.EXTRACTOR):
        for contract in extractor.contracts:
            walloon = contract.regions & {REGION_WALLONIA}
            assert contract.earlier_network_cards == walloon, contract.id
            assert REGION_BRUSSELS not in contract.earlier_network_cards


@pytest.mark.parametrize(
    ("end", "year"),
    [
        (date(2026, 12, 31), None),
        (date(2027, 1, 31), 2026),
        (date(2028, 3, 31), 2027),
        (None, None),
    ],
)
def test_the_year_a_card_from_2027_on_names(end: date | None, year: int | None) -> None:
    assert earlier_network_year(end) == year
