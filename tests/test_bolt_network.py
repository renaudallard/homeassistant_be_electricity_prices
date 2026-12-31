"""Bolt's Walloon and Brussels cards of 2027 are billed the regulator's network.

January 2027's print the network tariffs of 2026 for every area but ORES, and
their own small print bills the ones the regulator approved.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_electricity_prices import (
    brugel,
    compare_household,
    coordinator_tick,
    cwape,
    network_year,
    snapshot_resolve,
)
from custom_components.be_electricity_prices.const import (
    DOMAIN,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.providers import bolt
from custom_components.be_electricity_prices.providers._bolt_days import card_days
from custom_components.be_electricity_prices.providers._bolt_overlays import (
    network_year as printed_year,
)
from custom_components.be_electricity_prices.providers._pdf import extract_pdf_text
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot
from tests.harness import MockConfigEntry

from . import fixture_text

_FIXTURES = Path(__file__).parent / "fixtures"
_JANUARY, _DECEMBER = date(2027, 1, 1), date(2026, 12, 1)


def _card(contract: str, name: str, region: str) -> SupplierSnapshot:
    return bolt.parse_snapshot(contract, fixture_text(name, layout=True), region)


def _entry(
    region: str, dso: str, contract: str = "bolt_online", supplier: str = "bolt"
) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": supplier,
            "contract": contract,
            "region": region,
            "dso": dso,
            "meter": "mono",
        },
    )


@pytest.fixture
def _sheets_held() -> Iterator[None]:
    """The CWaPE's grids and Brugel's sheet of 2027."""
    for dso, name in {
        "aiesh": "cwape_aiesh_2027.xlsx",
        "resa": "cwape_resa_elec_2027.xlsx",
    }.items():
        grid = cwape.parse_grid((_FIXTURES / name).read_bytes())
        assert grid is not None
        cwape._grids[dso] = {"2027": grid}
    sheet = (_FIXTURES / "brugel_elec_2027.pdf").read_bytes()
    terms = brugel._parse_network(extract_pdf_text(sheet))
    assert terms is not None
    brugel._network[2027] = terms
    yield
    cwape._grids.clear()
    brugel._network.clear()


@pytest.mark.parametrize(
    ("contract", "name", "region", "year"),
    [
        ("bolt_online", "bolt_online_wallonia_2027-01.pdf", REGION_WALLONIA, 2026),
        ("bolt_pro_fix", "bolt_pro_fix_wallonia_2027-01.pdf", REGION_WALLONIA, 2026),
        ("bolt_online", "bolt_online_brussels_2027-01.pdf", REGION_BRUSSELS, 2026),
        ("bolt_online", "bolt_online_jan_2027.pdf", REGION_FLANDERS, None),
        ("bolt_fix", "bolt_fix.pdf", REGION_WALLONIA, None),
        ("bolt_fix", "bolt_fix.pdf", REGION_BRUSSELS, None),
    ],
)
def test_a_card_names_the_year_of_its_network_table(
    contract: str, name: str, region: str, year: int | None
) -> None:
    """Flanders' card of January prints 2027's, and a card of 2026 its own."""
    assert _card(contract, name, region).network_year == year


@pytest.mark.parametrize(
    ("label", "year"),
    [
        ("Décembre 2026", None),
        ("Janvier 2027", 2026),
        ("Août 2027", 2026),
        ("Janvier 2028", 2027),
        ("", None),
    ],
)
def test_every_month_from_2027_names_the_year_before(
    label: str, year: int | None
) -> None:
    """Nothing on a card says whether its rows were brought up to date."""
    assert printed_year(REGION_WALLONIA, label, "") == year
    assert printed_year(REGION_BRUSSELS, label, "") == year
    assert printed_year(REGION_FLANDERS, label, "") is None


def test_a_card_naming_its_days_alone_is_dated_by_them() -> None:
    """Both fixed cards of March 2026 print their days and no month."""
    text = fixture_text("bolt_fix_2026-03_2.pdf", layout=True)
    days = card_days(text)
    assert days is not None and days[1].year == 2026
    for year, printed in ((2026, None), (2027, 2026)):
        card = bolt.parse_snapshot(
            "bolt_fix", text.replace("2026", str(year)), REGION_WALLONIA
        )
        assert card.publication_label == ""
        assert card.network_year == printed


@pytest.mark.parametrize(
    ("contract", "name", "region", "dso", "single"),
    [
        (
            "bolt_online",
            "bolt_online_wallonia_2027-01.pdf",
            REGION_WALLONIA,
            "aiesh",
            0.1396906 * 1.06,
        ),
        (
            "bolt_online",
            "bolt_online_wallonia_2027-01.pdf",
            REGION_WALLONIA,
            "resa",
            0.1197949 * 1.06,
        ),
        (
            "bolt_pro_fix",
            "bolt_pro_fix_wallonia_2027-01.pdf",
            REGION_WALLONIA,
            "aiesh",
            0.1396906,
        ),
        (
            "bolt_online",
            "bolt_online_brussels_2027-01.pdf",
            REGION_BRUSSELS,
            "sibelga",
            0.10274,
        ),
    ],
)
def test_the_month_is_billed_the_regulator_s_sheet_once_read(
    contract: str,
    name: str,
    region: str,
    dso: str,
    single: float,
    request: pytest.FixtureRequest,
) -> None:
    """Until the sheet is read the card's table stands, as it does for a month
    of 2026 billed on the card."""
    card = _card(contract, name, region)
    entry = _entry(region, dso, contract)
    unread = snapshot_resolve._resolve_snapshot(entry, card, delivery_month=_JANUARY)
    printed = unread.dsos[dso].distribution_single
    assert printed is not None and printed < single

    request.getfixturevalue("_sheets_held")
    january = snapshot_resolve._resolve_snapshot(entry, card, delivery_month=_JANUARY)
    billed = january.dsos[dso]
    assert billed.distribution_single == pytest.approx(single, abs=1e-5)
    # A professional card's kWh prices take their VAT with the energy, later.
    pro = card.taxes.vat_rate > 0
    for field, value in network_year.own_year_sheet(region, _JANUARY, dso).items():
        yearly = field.endswith(("_per_year", "_kva_year", "_13kva"))
        vat = (1.21 if yearly else 1.0) if pro else 1.06
        want = None if value is None else pytest.approx(value * vat)
        assert getattr(billed, field) == want, field
    december = snapshot_resolve._resolve_snapshot(entry, card, delivery_month=_DECEMBER)
    assert december.dsos[dso].distribution_single == printed


async def test_only_an_entry_of_those_regions_reads_a_sheet() -> None:
    """Flanders' cards are right, so an entry there downloads nothing more."""
    for contract in bolt.EXTRACTOR.contracts:
        assert contract.earlier_network_cards == {REGION_WALLONIA, REGION_BRUSSELS}
    read = AsyncMock()
    with patch.object(snapshot_resolve, "_ensure_sheet", read):
        for region, dso in (
            (REGION_FLANDERS, "fluvius_antwerpen"),
            (REGION_WALLONIA, "resa"),
            (REGION_BRUSSELS, "sibelga"),
        ):
            data = _entry(region, dso).data
            assert snapshot_resolve.reads_network_sheet(data) == (
                region != REGION_FLANDERS
            )
            await snapshot_resolve.ensure_custom_network(None, data, 2027)  # type: ignore[arg-type]
    assert [call.args[1:] for call in read.await_args_list] == [
        (REGION_WALLONIA, "resa", 2027),
        (REGION_BRUSSELS, "sibelga", 2027),
    ]


async def test_a_home_on_another_supplier_is_quoted_the_sheet(
    hass: Any, freezer: Any, request: pytest.FixtureRequest
) -> None:
    """The comparison page reads the sheet for the card quoted, whatever the
    household is on."""
    freezer.move_to("2027-01-06 12:00:00+01:00")
    card = _card("bolt_online", "bolt_online_wallonia_2027-01.pdf", REGION_WALLONIA)
    entry = _entry(REGION_WALLONIA, "resa", "power_flex", "eneco")

    async def read(*_args: Any) -> None:
        request.getfixturevalue("_sheets_held")

    sheet = AsyncMock(side_effect=read)
    with (
        patch.object(
            compare_household,
            "ensure_custom_network",
            snapshot_resolve.ensure_custom_network,
        ),
        patch.object(snapshot_resolve, "_ensure_sheet", sheet),
    ):
        quoted = await compare_household._HouseholdMixin._resolve_quoted(
            cast(Any, SimpleNamespace(hass=hass)), entry, card, {}
        )
    sheet.assert_awaited_once()
    assert quoted.dsos["resa"].distribution_single == pytest.approx(0.1197949 * 1.06)


async def test_a_tick_puts_the_sheet_on_the_card_the_entry_holds(
    hass: Any, freezer: Any, request: pytest.FixtureRequest
) -> None:
    """The CWaPE did not answer when the card was read: the next tick that
    reads its grid bills it, with no new card."""
    freezer.move_to("2027-01-06 12:00:00+01:00")
    card = _card("bolt_online", "bolt_online_wallonia_2027-01.pdf", REGION_WALLONIA)
    entry = _entry(REGION_WALLONIA, "aiesh")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(card)
    assert coord._snapshot is not None
    assert coord._snapshot.dsos["aiesh"].distribution_single == pytest.approx(0.1364)

    async def read(*_args: Any) -> None:
        request.getfixturevalue("_sheets_held")

    with (
        patch.object(
            coordinator_tick,
            "ensure_custom_network",
            snapshot_resolve.ensure_custom_network,
        ),
        patch.object(snapshot_resolve, "_ensure_sheet", AsyncMock(side_effect=read)),
    ):
        await coord._ensure_network_sheets(2027)
    coord._reresolve_snapshot()
    assert coord._snapshot.dsos["aiesh"].distribution_single == pytest.approx(
        0.1396906 * 1.06
    )
