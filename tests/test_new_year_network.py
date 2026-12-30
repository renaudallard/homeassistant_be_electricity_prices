"""A card billed in a year other than its own: the network of that year.

A card prints its own year's network tariffs. Held into January while its
supplier's next card is not out, a month of the new year takes its network
off the regulator's sheet of that year once it is read, and keeps the card's
table until then (``network_year``). A card standing in for a month of an
earlier year does the same with that year's sheet.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    brugel,
    cohort,
    coordinator_tick,
    cwape,
    fluvius,
    network_year,
    snapshot_resolve,
    ytd_cost,
)
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.flow_schemas_custom import (
    _NETWORK_SOURCE,
)
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    custom,
    mega,
    social,
    totalenergies,
    trevion,
)
from custom_components.be_electricity_prices.providers._pdf_render import (
    extract_pdf_text,
)
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot
from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
from custom_components.be_electricity_prices.snapshot_resolve import (
    _proxy_for_month,
    _resolve_snapshot,
)
from custom_components.be_electricity_prices.snapshot_store import (
    _monthly_fetched_at,
    _monthly_snapshots,
)
from tests.harness import MockConfigEntry

from . import fixture_text

_FIXTURES = Path(__file__).parent / "fixtures"
_ZENNE_DIJLE = "fluvius_zenne_dijle"
_FEBRUARY = date(2027, 2, 1)
# An area of each region whose sheets of 2026 and 2027 are both kept.
_AREAS = [
    ("flanders", "fluvius_antwerpen"),
    ("wallonia", "ores"),
    ("brussels", "sibelga"),
]


def _entry(supplier: str, contract: str, region: str, dso: str) -> MockConfigEntry:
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


def _flex() -> SupplierSnapshot:
    """Trevion's Groene Stroom Flex, still sold, on its September 2026 card."""
    return trevion.parse_snapshot(
        "groene_stroom_flex", fixture_text("trevion_flex_2026-09.pdf", layout=True)
    )


def _flex_entry() -> MockConfigEntry:
    return _entry("trevion", "groene_stroom_flex", "flanders", _ZENNE_DIJLE)


def _zenne_dijle(year: int) -> fluvius.AreaTerms:
    terms = fluvius.parse_area_terms(
        (_FIXTURES / "fluvius_zenne_dijle_2026.xlsx").read_bytes(), 2026
    )
    assert terms is not None
    return terms if year == 2026 else replace(terms, kwh_normal=0.0611)


@pytest.fixture
def _fluvius_held() -> Iterator[None]:
    yield
    fluvius._area.clear()


@pytest.fixture
def _cwape_held() -> Iterator[None]:
    yield
    cwape._grids.clear()
    cwape._transport.clear()


@pytest.fixture
def _brugel_held() -> Iterator[brugel.NetworkTerms]:
    sheet = (_FIXTURES / "brugel_elec_2026.pdf").read_bytes()
    terms = brugel._parse_network(extract_pdf_text(sheet))
    assert terms is not None
    yield terms
    brugel._network.clear()
    brugel._failed_at.clear()


@pytest.mark.usefixtures("_fluvius_held")
def test_a_flemish_card_bills_the_new_year_on_its_sheet_once_read() -> None:
    """Flex's September 2026 card held into 2027: with only Fluvius's 2026
    sheet held a 2027 month keeps the card's table, the sheet of the year
    before saying nothing the card does not. Once the 2027 sheet is read the
    entry's area bills it, on the card's VAT basis; the other areas and the
    months of 2026 keep the card's figures."""
    snap = _flex()
    entry = _flex_entry()
    fluvius._area[(2026, _ZENNE_DIJLE)] = _zenne_dijle(2026)
    held = _resolve_snapshot(entry, snap, delivery_month=_FEBRUARY)
    assert (
        held.dsos[_ZENNE_DIJLE]
        == _resolve_snapshot(entry, snap, delivery_month=date(2026, 10, 1)).dsos[
            _ZENNE_DIJLE
        ]
    )

    terms = _zenne_dijle(2027)
    fluvius._area[(2027, _ZENNE_DIJLE)] = terms
    billed = _resolve_snapshot(entry, snap, delivery_month=_FEBRUARY)
    overlay = billed.dsos[_ZENNE_DIJLE]
    assert overlay.distribution_single == pytest.approx(0.0611 * 1.06)
    assert overlay.capacity_eur_per_kw_year == pytest.approx(
        terms.capacity_per_kw_year * 1.06
    )
    assert overlay.data_management_per_year == pytest.approx(
        terms.data_management_per_year * 1.06
    )
    assert billed.dsos["fluvius_antwerpen"] == held.dsos["fluvius_antwerpen"]
    own = _resolve_snapshot(entry, snap, delivery_month=date(2026, 12, 1))
    assert own.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(
        snap.dsos[_ZENNE_DIJLE].distribution_single
    )


@pytest.mark.usefixtures("_fluvius_held")
def test_a_card_of_the_new_year_or_with_no_date_keeps_its_table() -> None:
    """The rule reads the card's own year: a card of 2027 keeps its table in
    2027, and one that states no date and names no month is left alone."""
    fluvius._area[(2027, _ZENNE_DIJLE)] = _zenne_dijle(2027)
    entry = _flex_entry()
    card = _flex()
    for snap in (
        replace(card, valid_until=date(2027, 1, 31)),
        replace(card, valid_until=None, publication_label=""),
    ):
        billed = _resolve_snapshot(entry, snap, delivery_month=_FEBRUARY)
        assert billed.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(
            snap.dsos[_ZENNE_DIJLE].distribution_single
        )


def test_a_brussels_card_bills_brugel_s_sheet_of_the_new_year(
    _brugel_held: brugel.NetworkTerms,
) -> None:
    """Mega's Smart Fixed on its Brussels card: Brugel's 2026 sheet alone
    leaves a 2027 month on the card's table, and the 2027 sheet once read
    bills it."""
    terms = _brugel_held
    text = extract_pdf_text((_FIXTURES / "mega_smart_fixed_b.pdf").read_bytes())
    snap = replace(
        mega.parse_snapshot("mega_smart_fixed", text, "brussels"),
        valid_until=date(2026, 12, 31),
    )
    entry = _entry("mega", "mega_smart_fixed", "brussels", "sibelga")
    brugel._network[2026] = terms
    held = _resolve_snapshot(entry, snap, delivery_month=_FEBRUARY)
    assert held.dsos["sibelga"].distribution_single == pytest.approx(
        snap.dsos["sibelga"].distribution_single
    )
    brugel._network[2027] = replace(terms, day=0.1123)
    billed = _resolve_snapshot(entry, snap, delivery_month=_FEBRUARY)
    assert billed.dsos["sibelga"].distribution_single == pytest.approx(0.1123 * 1.06)
    assert billed.dsos["sibelga"].transport == pytest.approx(terms.transport * 1.06)


@pytest.mark.usefixtures("_cwape_held")
def test_a_walloon_card_bills_the_cwape_grid_that_began_in_the_new_year() -> None:
    """Mega Dynamic on its Walloon card: ORES's 2026 grid valid into 2027
    would bill what the card prints, so only the grid that began in 2027
    does, each grid standing on its own, the transport of 2026 included."""
    snap = replace(
        mega.parse_snapshot(
            "mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia"
        ),
        valid_until=date(2026, 12, 31),
    )
    entry = _entry("mega", "mega_dynamic", "wallonia", "ores")
    grid_2026 = cwape.parse_grid((_FIXTURES / "cwape_ores_2026.xlsx").read_bytes())
    grid_2027 = cwape.parse_grid((_FIXTURES / "cwape_ores_2027.xlsx").read_bytes())
    transport = cwape.parse_transport(
        (_FIXTURES / "cwape_transport_2026.xlsx").read_bytes()
    )
    assert grid_2026 is not None and grid_2027 is not None and transport is not None
    cwape._grids["ores"] = {"2026": grid_2026}
    cwape._transport["2026"] = transport
    card = snap.dsos["ores"]
    held = _resolve_snapshot(entry, snap, delivery_month=_FEBRUARY).dsos["ores"]
    assert held.distribution_single == pytest.approx(card.distribution_single)

    cwape._grids["ores"]["2027"] = grid_2027
    billed = _resolve_snapshot(entry, snap, delivery_month=_FEBRUARY).dsos["ores"]
    assert billed.distribution_single == pytest.approx(grid_2027.single * 1.06)
    assert billed.transport == pytest.approx(held.transport)


@pytest.mark.usefixtures("_fluvius_held")
def test_the_coordinator_stamps_the_new_year_s_sheet(freezer: Any) -> None:
    """The figures the new year's sheet gives a card of an earlier year are
    in the stamp the coordinator re-resolves on, so a sheet read after the
    card was resolved reaches it on the next tick; nothing for a card of the
    running year."""
    freezer.move_to("2027-01-15 12:00:00+01:00")
    data = _flex_entry().data
    snap = _flex()
    today = date(2027, 1, 15)
    assert snapshot_resolve.sheet_network(data, today, snap) == {}
    fluvius._area[(2027, _ZENNE_DIJLE)] = _zenne_dijle(2027)
    stamp = snapshot_resolve.sheet_network(data, today, snap)
    assert stamp["distribution_single"] == pytest.approx(0.0611)
    january = replace(snap, valid_until=date(2027, 1, 31))
    assert snapshot_resolve.sheet_network(data, today, january) == {}
    assert snapshot_resolve.sheet_network(data, today) == {}


async def test_a_year_s_sheet_is_read_for_a_card_of_another_year() -> None:
    """The sheet of a year is read for an entry whose card prices another
    one, the year after it as the tick asks or the year before as a backfill
    does, and not for a card of that year, an entry with no card yet, or one
    that reads its sheet anyway."""
    session: Any = object()
    area = AsyncMock()
    data = _flex_entry().data
    snap = _flex()
    with patch.object(snapshot_resolve, "ensure_area_terms", area):
        for year in (2027, 2025):
            await snapshot_resolve.ensure_delivery_year_sheet(session, data, snap, year)
            area.assert_awaited_once_with(session, year, _ZENNE_DIJLE)
            area.reset_mock()
        await snapshot_resolve.ensure_delivery_year_sheet(session, data, snap, 2026)
        await snapshot_resolve.ensure_delivery_year_sheet(session, data, None, 2027)
        withdrawn = _entry("trevion", "lifepowr", "flanders", _ZENNE_DIJLE).data
        await snapshot_resolve.ensure_delivery_year_sheet(
            session, withdrawn, snap, 2027
        )
        area.assert_not_awaited()


@pytest.mark.usefixtures("_fluvius_held")
def test_a_card_standing_in_for_an_earlier_year_takes_that_year_s_sheet() -> None:
    """Flex's 2026 card standing in for June 2025, as a backfill bills it for
    a supplier with no archive that far back: Fluvius's 2026 sheet alone
    leaves it on the card's table, and the 2025 sheet once read bills it."""
    snap = _flex()
    entry = _flex_entry()
    june = date(2025, 6, 1)
    fluvius._area[(2026, _ZENNE_DIJLE)] = _zenne_dijle(2026)
    held = _resolve_snapshot(entry, snap, delivery_month=june)
    assert held.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(
        snap.dsos[_ZENNE_DIJLE].distribution_single
    )
    fluvius._area[(2025, _ZENNE_DIJLE)] = replace(_zenne_dijle(2026), kwh_normal=0.0577)
    billed = _resolve_snapshot(entry, snap, delivery_month=june)
    assert billed.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(0.0577 * 1.06)
    assert billed.dsos["fluvius_antwerpen"] == held.dsos["fluvius_antwerpen"]


@pytest.mark.usefixtures("_fluvius_held")
def test_a_walk_bills_an_earlier_year_s_month_on_that_year_s_sheet(
    freezer: Any,
) -> None:
    """In November 2026 the card prices its own year on its table, and a walk
    standing it in for June 2025 bills that month on the 2025 sheet; a month
    of 2026 keeps the card's table."""
    freezer.move_to("2026-11-15 12:00:00+01:00")
    fluvius._area[(2025, _ZENNE_DIJLE)] = replace(_zenne_dijle(2026), kwh_normal=0.0577)
    raw = _flex()
    entry = _flex_entry()
    current = _resolve_snapshot(entry, raw)
    assert current.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(
        raw.dsos[_ZENNE_DIJLE].distribution_single
    )
    june = _proxy_for_month(entry, current, raw, date(2025, 6, 1))
    assert june.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(0.0577 * 1.06)
    october = _proxy_for_month(entry, current, raw, date(2026, 10, 1))
    assert october.dsos == current.dsos


@pytest.mark.usefixtures("_fluvius_held")
def test_a_walk_bills_a_month_of_the_card_s_year_on_its_table(freezer: Any) -> None:
    """In January 2027 the held card is resolved on the 2027 sheet, and a
    walk standing it in for December 2026 bills that month on the card's
    own table; a 2027 month keeps the sheet."""
    freezer.move_to("2027-01-15 12:00:00+01:00")
    fluvius._area[(2027, _ZENNE_DIJLE)] = _zenne_dijle(2027)
    raw = _flex()
    entry = _flex_entry()
    current = _resolve_snapshot(entry, raw)
    assert current.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(
        0.0611 * 1.06
    )
    december = _proxy_for_month(entry, current, raw, date(2026, 12, 1))
    assert december.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(
        raw.dsos[_ZENNE_DIJLE].distribution_single
    )
    march = _proxy_for_month(entry, current, raw, date(2027, 3, 1))
    assert march.dsos == current.dsos


@pytest.mark.usefixtures("_fluvius_held")
async def test_a_walk_bills_the_fees_of_the_card_s_year_on_its_table(
    hass: Any, freezer: Any
) -> None:
    """In January 2027 a walk over December 2026, which no card of its own
    is held for, bills that month's capacity term and data management on the
    card's own table, as it bills its kWh, whatever the 2027 sheet the held
    card is resolved on says."""
    freezer.move_to("2027-01-15 12:00:00+01:00")
    raw = _flex()
    entry = _flex_entry()
    entry.add_to_hass(hass)
    key = ("trevion", "groene_stroom_flex", "flanders", "2026-12")
    _monthly_snapshots(hass)[key] = None
    _monthly_fetched_at(hass)[key] = dt_util.utcnow()

    async def december() -> tuple[float, float]:
        breakdown: dict[str, float] = {}
        await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            EXTRACTORS["trevion"],
            _resolve_snapshot(entry, raw),
            entry,
            breakdown=breakdown,
            billed_peak_kw=4.0,
            window_start_override=date(2026, 12, 1),
            window_end=date(2026, 12, 31),
            snapshot_raw=raw,
        )
        return breakdown["capacity_ytd_eur"], breakdown["standing_charges_ytd_eur"]

    table = await december()
    fluvius._area[(2027, _ZENNE_DIJLE)] = replace(
        _zenne_dijle(2026), capacity_per_kw_year=70.0, data_management_per_year=25.0
    )
    sheet = _resolve_snapshot(entry, raw).dsos[_ZENNE_DIJLE]
    assert sheet.capacity_eur_per_kw_year == pytest.approx(70.0 * 1.06)
    assert await december() == pytest.approx(table)


def test_card_year_reads_the_date_or_else_the_title() -> None:
    card = _flex()
    assert network_year.card_year(replace(card, valid_until=date(2026, 9, 30))) == 2026
    titled = replace(card, valid_until=None, publication_label="Septembre 2026")
    assert network_year.card_year(titled) == 2026
    assert network_year.card_year(replace(titled, publication_label="")) is None
    assert network_year.card_year(replace(titled, publication_label="2026-11")) == 2026
    assert network_year.card_year(replace(titled, publication_label="Q4 2026")) is None


@pytest.mark.usefixtures("_fluvius_held")
def test_an_ecopower_card_held_into_january_bills_the_new_year_s_sheet() -> None:
    """Ecopower publishes a month's card after it, labelled "2026-12" by the
    month its index settled, so every January bills on December's card: its
    area takes the new year's sheet once read, as a dated card's does."""
    fluvius._area[(2027, _ZENNE_DIJLE)] = _zenne_dijle(2027)
    card = replace(_flex(), valid_until=None, publication_label="2026-12")
    billed = _resolve_snapshot(_flex_entry(), card, delivery_month=date(2027, 1, 1))
    assert billed.dsos[_ZENNE_DIJLE].distribution_single == pytest.approx(0.0611 * 1.06)


async def test_an_earlier_contract_reads_the_sheet_of_a_year_its_card_does_not_price(
    hass: Any,
) -> None:
    """An earlier contract priced on a card of another year bills each month
    off the sheet of the month's own year once read, but its card is fetched
    only when the period is priced, after every read the tick makes, so no
    sheet of that year was read for it and its card's table stood. The
    period's card reads the sheet of each year it covers that the card does
    not price, and of no other."""
    from custom_components.be_electricity_prices import period_cards
    from custom_components.be_electricity_prices.contract_periods import (
        ContractPeriod,
    )

    from . import make_entry, make_snapshot

    data = dict(make_entry(supplier="engie", contract="engie_easy_fixed").data)
    raw = make_snapshot(
        supplier="engie", contract="engie_easy_fixed", valid_until=date(2026, 11, 30)
    )
    period = ContractPeriod(date(2025, 6, 1), date(2026, 2, 28), data)
    coordinator = type("Coordinator", (), {"_snapshot": None, "_snapshot_raw": None})()
    read = AsyncMock()
    with (
        patch.object(
            period_cards,
            "_current_card",
            AsyncMock(return_value=(ArchivedCard(raw, False), False)),
        ),
        patch.object(
            period_cards,
            "ensure_delivery_year_sheet",
            snapshot_resolve.ensure_delivery_year_sheet,
        ),
        patch.object(snapshot_resolve, "_ensure_sheet", read),
    ):
        await period_cards.period_card(hass, None, coordinator, period)  # type: ignore[arg-type]
    assert [call.args[1:] for call in read.await_args_list] == [
        ("wallonia", "ores", 2025)
    ]


def _held_into_january(snap: SupplierSnapshot) -> SupplierSnapshot:
    """A card standing as the household's own January 2027 one, so the
    entry's own card asks for no sheet and only the quoted card can."""
    return replace(snap, valid_until=date(2027, 1, 31), publication_label="")


def _quoted_in_january(region: str) -> tuple[str, Any, Any, Any]:
    """The area, the household's own card, a candidate still on a 2026 card,
    and what puts the area's 2027 sheet in memory, for ``region``."""
    from custom_components.be_electricity_prices.providers import engie

    if region == "wallonia":
        grid = cwape.parse_grid((_FIXTURES / "cwape_ores_2027.xlsx").read_bytes())
        assert grid is not None and grid.valid_from == date(2027, 1, 1)
        own = mega.parse_snapshot(
            "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
        )
        text = {"wallonia": fixture_text("engie_easy_fixed_w_2026-11.pdf")}

        def hold() -> None:
            cwape._grids["ores"] = {"2027": grid}

        return (
            "ores",
            _held_into_january(own),
            engie.parse_snapshot("engie_easy_fixed", text),
            hold,
        )
    own = mega.parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_v.pdf"), "flanders"
    )
    text = {"flanders": fixture_text("engie_easy_fixed_v.pdf")}

    def hold_area() -> None:
        fluvius._area[(2027, _ZENNE_DIJLE)] = _zenne_dijle(2027)

    return (
        _ZENNE_DIJLE,
        _held_into_january(own),
        engie.parse_snapshot("engie_easy_fixed", text),
        hold_area,
    )


@pytest.mark.parametrize("region", ["wallonia", "flanders"])
@pytest.mark.usefixtures("_cwape_held", "_fluvius_held")
async def test_a_quoted_card_of_another_year_reads_the_year_s_sheet(
    hass: Any, freezer: Any, region: str
) -> None:
    """On 6 January 2027 a candidate still on a 2026 card is quoted on the
    network of 2027 once the sheet is read, as the entry's own card is billed.
    The tick reads that sheet for the entry's own card alone, so a household
    whose own card was already January's had its candidates quoted on the old
    year's grid, on the one-off page and in the ranking alike, and a supplier
    late with its January card ranked cheaper for it. Each side reads it on
    its own, and only for the area and the year the quote is billed in."""
    from custom_components.be_electricity_prices import compare_household
    from custom_components.be_electricity_prices.compare_engine import (
        _sweep_rows,
        _SweepEngine,
        evict_sweep_rows,
    )

    from . import make_entry
    from .test_options_flow import _compare_placeholders, _real_coordinator

    freezer.move_to("2027-01-06 12:00:00+01:00")
    dso, own, card, hold = _quoted_in_january(region)
    entry = make_entry(
        supplier="mega",
        contract="mega_smart_fixed",
        region=region,
        dso=dso,
        meter="mono",
        solar_regime="none",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, own)
    entry.runtime_data = coord
    candidate = ("engie", "engie_easy_fixed", False)

    async def page() -> str:
        quote = await _compare_placeholders(
            hass,
            entry,
            supplier="engie",
            contract="engie_easy_fixed",
            target_snapshot=card,
            meter="mono",
        )
        return quote["compare_annual"]

    async def row() -> float | None:
        engine = _SweepEngine(hass, entry, {})
        household = await engine._resolve_household(coord, candidates=[candidate])
        evict_sweep_rows(hass, entry.entry_id)
        _sweep_rows(hass, entry.entry_id, region)[(region, *candidate[:2])] = (
            card,
            False,
        )
        sweep = {"region": region, "household": household, "listings": {}}
        return (await engine._sweep_one(sweep, *candidate)).annual

    async def read(_session: Any, area_region: str, area: str, year: int) -> None:
        assert (area_region, area, year) == (region, dso, 2027)
        hold()

    def forget() -> None:
        cwape._grids.clear()
        fluvius._area.clear()

    hold()
    on_sheet = (await page(), await row())
    forget()
    # Without the read, the old year's table: what the quote said before.
    on_table = (await page(), await row())
    assert on_table[0] != on_sheet[0] and on_table[1] != on_sheet[1]

    reader = AsyncMock(side_effect=read)
    with (
        patch.object(
            compare_household,
            "ensure_delivery_year_sheet",
            snapshot_resolve.ensure_delivery_year_sheet,
        ),
        patch.object(snapshot_resolve, "_ensure_sheet", reader),
    ):
        forget()
        assert await page() == on_sheet[0]
        forget()
        assert await row() == pytest.approx(on_sheet[1])
    assert reader.await_count == 2


@pytest.mark.parametrize("own", ["belvus_flex_online", "power_flex", "custom"])
@pytest.mark.usefixtures("_fluvius_held")
async def test_a_quote_reads_the_sheet_of_a_product_printing_an_older_table(
    hass: Any, freezer: Any, own: str
) -> None:
    """Belvus's first cards of a year may print the last year's table, so the
    product is billed off the sheet. The page reads it for a candidate as the
    tick does for an entry on it: unread, the last year's sheet a household
    holds stood in. It asks for the card quoted, whatever contract the
    household is on, and reads the sheet once however many quotes ask."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices import compare_household
    from custom_components.be_electricity_prices.providers import belvus

    freezer.move_to("2027-01-06 12:00:00+01:00")
    text = fixture_text("belvus_flex_online_2026-11.pdf")
    card = belvus.parse_snapshot(
        "belvus_flex_online", text.replace("November 2026", "Januari 2027")
    )
    fluvius._area[(2026, _ZENNE_DIJLE)] = _zenne_dijle(2026)
    entry = (
        _custom_entry("flanders", _ZENNE_DIJLE)
        if own == "custom"
        else _entry(
            "eneco" if own == "power_flex" else "belvus", own, "flanders", _ZENNE_DIJLE
        )
    )
    sheet = AsyncMock(return_value=_zenne_dijle(2027))

    with (
        patch.object(
            compare_household,
            "ensure_custom_network",
            snapshot_resolve.ensure_custom_network,
        ),
        patch.object(
            compare_household,
            "ensure_delivery_year_sheet",
            snapshot_resolve.ensure_delivery_year_sheet,
        ),
        patch.object(fluvius, "_fetch_area_terms", sheet),
    ):
        for _ in range(2):
            quoted = await compare_household._HouseholdMixin._resolve_quoted(
                cast(Any, SimpleNamespace(hass=hass)), entry, card, {}
            )
            overlay = quoted.dsos[_ZENNE_DIJLE]
            assert overlay.distribution_single == pytest.approx(0.0611 * 1.06)
    sheet.assert_awaited_once()


@pytest.mark.parametrize(
    ("region", "dso"),
    [
        ("flanders", _ZENNE_DIJLE),
        ("wallonia", "ores"),
        ("brussels", "sibelga"),
    ],
)
@pytest.mark.usefixtures("_fluvius_held", "_cwape_held")
def test_the_social_tariff_keeps_its_network_in_a_new_year(
    region: str, dso: str, _brugel_held: brugel.NetworkTerms
) -> None:
    """The CREG's price holds its own network component, so a December card
    held into January is billed on it still: the regulators' sheets of 2027,
    all read here, are the commercial tariffs, with a capacity and a prosumer
    term a protected customer does not pay."""
    snap = social.build_snapshot(
        social.CONTRACT_OTHER,
        region,
        social.parse_creg(fixture_text("creg_social_2026_q4.pdf")),
        date(2026, 12, 1),
        injection=None,
        connection_fee=0.00075,
        source_url="t://",
    )
    fluvius._area[(2027, _ZENNE_DIJLE)] = _zenne_dijle(2027)
    grid = cwape.parse_grid((_FIXTURES / "cwape_ores_2027.xlsx").read_bytes())
    assert grid is not None
    cwape._grids["ores"] = {"2027": grid}
    brugel._network[2027] = _brugel_held
    january = date(2027, 1, 1)
    data = _entry("social", social.CONTRACT_OTHER, region, dso).data
    assert network_year.own_year_sheet(region, january, dso)
    assert network_year.delivery_year_network(data, snap, january, region) is snap
    assert snapshot_resolve.sheet_network(data, january, snap) == {}


def _hold_sheets(year: int) -> dict[str, dict[str, float]]:
    """What the three regulators published for ``year``, held as a tick that
    read it would have it, and the overlay fields each area takes off it,
    excluding VAT."""
    area = fluvius.parse_area_terms(
        (_FIXTURES / f"fluvius_antwerpen_{year}.xlsx").read_bytes(), year
    )
    grid = cwape.parse_grid((_FIXTURES / f"cwape_ores_{year}.xlsx").read_bytes())
    text = extract_pdf_text((_FIXTURES / f"brugel_elec_{year}.pdf").read_bytes())
    terms = brugel._parse_network(text)
    assert area is not None and grid is not None and terms is not None
    fluvius._area[(year, "fluvius_antwerpen")] = area
    cwape._grids.setdefault("ores", {})[str(year)] = grid
    brugel._network[year] = terms
    sheets: dict[str, Any] = {
        "fluvius_antwerpen": area,
        "ores": grid,
        "sibelga": terms,
    }
    return {
        dso: {k: v for k, v in sheet.overlay_fields().items() if v is not None}
        for dso, sheet in sheets.items()
    }


def _custom_entry(region: str, dso: str, *, ticked: bool = True) -> MockConfigEntry:
    """A custom entry whose network was typed by hand, taking its region's
    sheet instead where ``ticked``."""
    from .test_custom import _brussels_network, _flemish_network, _walloon_network

    typed = {
        "flanders": _flemish_network,
        "wallonia": _walloon_network,
        "brussels": _brussels_network,
    }[region]
    data = typed(**({_NETWORK_SOURCE[region]: True} if ticked else {}))
    return MockConfigEntry(domain=DOMAIN, data={**data, "dso": dso})


@pytest.mark.parametrize(("region", "dso"), _AREAS)
@pytest.mark.usefixtures("_fluvius_held", "_cwape_held", "_brugel_held")
async def test_a_custom_entry_s_month_of_last_year_bills_that_year_s_sheet(
    hass: Any, freezer: Any, region: str, dso: str
) -> None:
    """December backfilled in January, on an entry taking its network off its
    region's sheet: no archive holds a card for it, so the entry stands in, on
    the sheet of December's year and not of the running one. An entry typing
    its network bills what it typed, whatever the month."""
    freezer.move_to("2027-01-15 12:00:00+01:00")
    december, january = (
        _hold_sheets(year)[dso]["distribution_single"] for year in (2026, 2027)
    )
    assert december != january

    async def billed(entry: MockConfigEntry, month: date) -> float | None:
        entry.add_to_hass(hass)
        raw = custom.build_snapshot(entry.data, region, dso)
        snap = await cohort._effective_snapshot_for_month(
            hass,
            None,  # type: ignore[arg-type]
            EXTRACTORS["custom"],
            entry.data["contract"],
            region,
            month,
            _resolve_snapshot(entry, raw),
            entry,
            current_raw=raw,
        )
        return snap.dsos[dso].distribution_single

    ticked = _custom_entry(region, dso)
    assert await billed(ticked, date(2026, 12, 1)) == pytest.approx(december)
    assert await billed(ticked, date(2027, 1, 1)) == pytest.approx(january)
    # No sheet of 2025 is held: the running year's bills it, not what is typed.
    assert await billed(ticked, date(2025, 12, 1)) == pytest.approx(january)
    typed = _custom_entry(region, dso, ticked=False)
    assert await billed(typed, date(2026, 12, 1)) == pytest.approx(0.04)


def _ticking(
    hass: Any, entry: MockConfigEntry, card: SupplierSnapshot | None, **setup: bool
) -> BePricesCoordinator:
    """A coordinator holding ``card``, or none, whose tick reads no other and
    prices a dynamic contract's quarters at 0,10 EUR/kWh."""
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry, **setup)
    if card is not None:
        coord._set_snapshot(card)

    def spots(_priced: SupplierSnapshot) -> dict[datetime, float]:
        start = dt_util.start_of_local_day().astimezone(UTC)
        return {start + timedelta(minutes=15 * n): 0.1 for n in range(192)}

    for name, mock in {
        "_maybe_refresh_snapshot": AsyncMock(),
        "_track_monthly_peak": AsyncMock(),
        "_tick_spot_prices": AsyncMock(side_effect=spots),
        "_tick_profiles": AsyncMock(return_value=(False, False, False)),
        "_save_persistent": AsyncMock(),
    }.items():
        setattr(coord, name, mock)
    return coord


@pytest.fixture
def _sheets_out() -> Iterator[list[tuple[str, str, int]]]:
    """The sheets a tick asks for, each region, area and year, with every one
    asked for out: read off the copies kept in place of the regulators."""
    asked: list[tuple[str, str, int]] = []

    async def read(_session: Any, region: str, area: str, year: int) -> None:
        asked.append((region, area, year))
        _hold_sheets(year)

    with (
        patch.object(
            coordinator_tick,
            "ensure_delivery_year_sheet",
            snapshot_resolve.ensure_delivery_year_sheet,
        ),
        patch.object(
            coordinator_tick,
            "ensure_custom_network",
            snapshot_resolve.ensure_custom_network,
        ),
        patch.object(snapshot_resolve, "_ensure_sheet", AsyncMock(side_effect=read)),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs"
            "._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
    ):
        yield asked


def _network_of(data: Any, day: date) -> float:
    """What every slot of ``day`` in the tick's table bills for the network."""
    rates = {
        row.network
        for slot, row in data.hourly.items()
        if dt_util.as_local(slot).date() == day
    }
    (rate,) = rates
    return rate


def _december_card(contract: str, region: str) -> SupplierSnapshot:
    """TotalEnergies' own December 2026 card of ``contract`` in ``region``."""
    letter = {"flanders": "v", "wallonia": "w", "brussels": "b"}[region]
    dutch = "_nl" if (contract, region) == ("mydynamic", "brussels") else ""
    name = f"totalenergies_{contract}_{letter}_2026-12{dutch}.pdf"
    return totalenergies.parse_snapshot(
        f"totalenergies_{contract}", fixture_text(name, layout=True), region
    )


_NEW_YEAR_S_EVE = date(2026, 12, 31)
_NEW_YEAR = date(2027, 1, 1)


@pytest.mark.parametrize(
    ("contract", "region", "dso"),
    [
        *(("electricite_variable", region, dso) for region, dso in _AREAS),
        ("mydynamic", "flanders", "fluvius_antwerpen"),
        ("mydynamic", "brussels", "sibelga"),
    ],
)
@pytest.mark.usefixtures("_fluvius_held", "_cwape_held", "_brugel_held")
async def test_the_first_of_january_bills_its_own_sheet_the_day_before(
    hass: Any,
    freezer: Any,
    _sheets_out: list[tuple[str, str, int]],
    contract: str,
    region: str,
    dso: str,
) -> None:
    """The table of 31 December holds the hours of 1 January, which the new
    year's network bills. The tick read the running year's sheet alone, so
    they stood on the December card's table until the first tick of the new
    year, in the cheapest hours and in a dynamic contract's tomorrow sensors.
    The new year's sheet is asked for on that day and no other, and the hours
    of the 31st stay on the card."""
    card = _december_card(contract, region)
    entry = _entry(card.supplier, card.contract, region, dso)
    freezer.move_to("2026-12-30 15:00:00+01:00")
    coord = _ticking(hass, entry, card)
    on_card = _network_of(await coord._async_update_data(), _NEW_YEAR_S_EVE)
    assert _sheets_out == []

    freezer.move_to("2026-12-31 15:00:00+01:00")
    data = await coord._async_update_data()
    assert _sheets_out == [(region, dso, 2027)]
    assert _network_of(data, _NEW_YEAR_S_EVE) == on_card
    sheet = _hold_sheets(2027)[dso]
    printed = card.dsos[dso].transport / 1.06
    assert _network_of(data, _NEW_YEAR) == pytest.approx(
        (sheet["distribution_single"] + sheet.get("transport", printed)) * 1.06
    )


@pytest.mark.usefixtures("_fluvius_held", "_cwape_held", "_brugel_held")
async def test_setup_leaves_the_new_year_s_sheet_to_the_refresh_after_it(
    hass: Any, freezer: Any, _sheets_out: list[tuple[str, str, int]]
) -> None:
    """A restart at 23:50 on 31 December: setup's own refresh, which Home
    Assistant waits for, asks for nothing more than on any other day, and the
    one it asks for next prices the hours after midnight on the new sheet. At
    00:10 the new year is the running one, whose sheet setup reads."""
    card = _december_card("electricite_variable", "wallonia")
    entry = _entry(card.supplier, card.contract, "wallonia", "ores")
    freezer.move_to("2026-12-31 23:50:00+01:00")
    coord = _ticking(hass, entry, card, defer_meter_reads=True)
    on_card = _network_of(await coord._async_update_data(), _NEW_YEAR)
    assert _sheets_out == []
    coord._tick_asked = True
    on_sheet = _network_of(await coord._async_update_data(), _NEW_YEAR)
    assert _sheets_out == [("wallonia", "ores", 2027)]
    assert on_sheet != on_card

    _sheets_out.clear()
    cwape._grids.clear()
    freezer.move_to("2027-01-01 00:10:00+01:00")
    coord = _ticking(hass, entry, card, defer_meter_reads=True)
    assert _network_of(await coord._async_update_data(), _NEW_YEAR) == on_sheet
    assert _sheets_out == [("wallonia", "ores", 2027)]


@pytest.mark.parametrize(("region", "dso"), _AREAS)
@pytest.mark.usefixtures("_fluvius_held", "_cwape_held", "_brugel_held")
async def test_a_custom_entry_s_first_of_january_bills_the_new_sheet(
    hass: Any,
    freezer: Any,
    _sheets_out: list[tuple[str, str, int]],
    region: str,
    dso: str,
) -> None:
    """An entry taking its network off its region's sheet, on 31 December: the
    day on the running year's sheet, the hours after midnight on the new
    year's, and both on the figures typed for an entry that types them."""
    freezer.move_to("2026-12-31 15:00:00+01:00")
    coord = _ticking(hass, _custom_entry(region, dso), None)
    data = await coord._async_update_data()
    assert _sheets_out == [(region, dso, 2026), (region, dso, 2027)]
    for day in (_NEW_YEAR_S_EVE, _NEW_YEAR):
        sheet = _hold_sheets(day.year)[dso]
        assert _network_of(data, day) == pytest.approx(
            (sheet["distribution_single"] + sheet.get("transport", 0.01)) * 1.06
        )

    _sheets_out.clear()
    coord = _ticking(hass, _custom_entry(region, dso, ticked=False), None)
    data = await coord._async_update_data()
    assert _sheets_out == []
    for day in (_NEW_YEAR_S_EVE, _NEW_YEAR):
        assert _network_of(data, day) == pytest.approx(0.05 * 1.06)


@pytest.mark.usefixtures("_fluvius_held", "_cwape_held", "_brugel_held")
async def test_an_analog_meter_s_rate_of_the_new_year_is_read_with_its_sheet(
    hass: Any, freezer: Any, _sheets_out: list[tuple[str, str, int]]
) -> None:
    """An analog meter pays its area's analog column of the same sheet: the
    new year's rate with the old year's surcharge would mix two of them."""
    card = _december_card("electricite_variable", "flanders")
    data = _entry(card.supplier, card.contract, "flanders", "fluvius_antwerpen").data
    entry = MockConfigEntry(domain=DOMAIN, data={**data, "analog_meter": True})
    freezer.move_to("2026-12-31 15:00:00+01:00")
    read = AsyncMock()
    with patch.object(coordinator_tick, "ensure_analog_surcharge", read):
        await _ticking(hass, entry, card)._async_update_data()
    assert [call.args[1:] for call in read.await_args_list] == [
        (2026, "fluvius_antwerpen"),
        (2027, "fluvius_antwerpen"),
    ]
