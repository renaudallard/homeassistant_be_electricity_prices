"""The energy fund of a Flemish connection nobody is domiciled at (#197)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import energy_fund
from custom_components.be_electricity_prices.const import (
    CONF_DOMICILED,
    DOMAIN,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
)
from custom_components.be_electricity_prices.contract_periods import (
    _with_household_facts,
    reads_energy_fund_table,
)
from custom_components.be_electricity_prices.entry_answers import (
    _domiciled,
    asks_domicile,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
    TaxOverlay,
)
from custom_components.be_electricity_prices.providers.engie import parse_snapshot
from custom_components.be_electricity_prices.snapshot_resolve import (
    _proxy_for_month,
    _resolve_snapshot,
)
from tests import fixture_text, make_entry, make_snapshot
from tests.harness import MockConfigEntry

_PAGE = (
    Path(__file__).resolve().parent / "fixtures" / "vlaanderen_energiefonds_tarief.html"
)
# The table as vlaanderen.be published it on 10 December 2026.
_PUBLISHED = {2023: 9.54, 2024: 9.57, 2025: 9.88, 2026: 10.07, 2027: 10.61}


@pytest.fixture(scope="module")
def page() -> str:
    return _PAGE.read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def fresh_table() -> Iterator[None]:
    """Nothing held and nothing read, before and after each test."""
    energy_fund._HELD.clear()
    energy_fund._ARCHIVED.clear()
    energy_fund._fetched_at = None
    energy_fund._failed_at = None
    energy_fund._ARCHIVE.fetched_at = None
    energy_fund._ARCHIVE.failed_at = None
    yield
    energy_fund._HELD.clear()
    energy_fund._ARCHIVED.clear()
    energy_fund._fetched_at = None
    energy_fund._failed_at = None


def test_the_published_table_reads(page: str) -> None:
    assert energy_fund.parse(page) == _PUBLISHED


def test_a_page_without_the_table_is_refused() -> None:
    with pytest.raises(energy_fund.EnergyFundError, match="no tariff table"):
        energy_fund.parse("<html><table><tr><td>x</td></tr></table></html>")


def test_a_row_short_of_a_year_is_refused(page: str) -> None:
    short = page.replace("<td>10,61</td>", "", 1)
    assert short != page
    with pytest.raises(energy_fund.EnergyFundError, match="5 years for 4 rates"):
        energy_fund.parse(short)


def test_a_rate_out_of_bounds_is_refused(page: str) -> None:
    wrong = page.replace("<td>10,07</td>", "<td>100,00</td>", 1)
    assert wrong != page
    with pytest.raises(energy_fund.EnergyFundError, match=r"rate 100\.0"):
        energy_fund.parse(wrong)


def test_years_out_of_order_are_refused(page: str) -> None:
    wrong = page.replace("(2024)", "(2022)", 1)
    assert wrong != page
    with pytest.raises(energy_fund.EnergyFundError, match="years"):
        energy_fund.parse(wrong)


def test_a_figure_float_cannot_read_is_refused(page: str) -> None:
    """Four hundred digits are past what float() holds, and to_float raises
    a ValueError the daily read would not catch."""
    wrong = page.replace("<td>10,07</td>", f"<td>{'9' * 400},99</td>", 1)
    assert wrong != page
    with pytest.raises(energy_fund.EnergyFundError):
        energy_fund.parse(wrong)


def test_an_escaped_label_still_reads(page: str) -> None:
    escaped = page.replace(
        "Niet-residentiële afnemer", "Niet-residenti&euml;le afnemer"
    )
    assert escaped != page
    assert energy_fund.parse(escaped) == _PUBLISHED


def _pumped(unit: str, size: int = 200_000) -> str:
    return (unit * (size // len(unit) + 1))[:size]


# What a host could send instead: 200,000 characters of tags left open. Each
# is split on, never matched to a closing tag, so the page costs one pass.
@pytest.mark.parametrize(
    "crafted",
    [
        pytest.param(_pumped("<table"), id="tables, none closing"),
        pytest.param(f"<table>{_pumped('<tr>')}</table>", id="rows"),
        pytest.param(f"<table><tr>{_pumped('<td>')}</table>", id="cells"),
        pytest.param(f"<table><tr><td>{_pumped('<')}</table>", id="stray tags"),
    ],
)
def test_a_crafted_page_is_read_in_time_linear_in_its_length(crafted: str) -> None:
    started = time.perf_counter()
    with pytest.raises(energy_fund.EnergyFundError):
        energy_fund.parse(crafted)
    assert time.perf_counter() - started < 2.0


def _card() -> SupplierSnapshot:
    return parse_snapshot(
        "engie_dynamic", {REGION_FLANDERS: fixture_text("engie_dynamic_v.pdf")}
    )


def test_a_domiciled_entry_keeps_the_card_s_figure() -> None:
    energy_fund._HELD.update(_PUBLISHED)
    card = _card()
    assert energy_fund.resolve_domicile(card, date(2026, 12, 1), domiciled=True) is card


@pytest.mark.parametrize(
    ("month", "rate"), [(date(2026, 12, 1), 10.07), (date(2027, 1, 1), 10.61)]
)
def test_no_domicile_bills_the_rate_of_the_month_s_year(
    month: date, rate: float
) -> None:
    energy_fund._HELD.update(_PUBLISHED)
    resolved = energy_fund.resolve_domicile(_card(), month, domiciled=False)
    assert resolved.taxes.energy_fund_eur_per_month == rate


def test_a_year_not_read_keeps_the_card_s_figure() -> None:
    card = _card()
    assert (
        energy_fund.resolve_domicile(card, date(2026, 12, 1), domiciled=False) is card
    )


def _entry(data: dict[str, Any], **base: str) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": base.get("supplier", "engie"),
            "contract": base.get("contract", "engie_dynamic"),
            "region": base.get("region", REGION_FLANDERS),
            "dso": "fluvius_antwerpen",
            "meter": "dynamic",
            **data,
        },
    )


@pytest.mark.parametrize(
    ("region", "supplier", "contract", "asked"),
    [
        (REGION_FLANDERS, "engie", "engie_dynamic", True),
        (REGION_FLANDERS, "engie", "engie_pro_dynamic", False),
        (REGION_FLANDERS, "engie", "engie_empty_house", False),
        (REGION_WALLONIA, "engie", "engie_dynamic", False),
        (REGION_FLANDERS, SUPPLIER_SOCIAL, "social_engie", False),
        (REGION_FLANDERS, SUPPLIER_CUSTOM, "custom", False),
    ],
)
def test_only_a_flemish_residential_card_asks(
    region: str, supplier: str, contract: str, asked: bool
) -> None:
    assert asks_domicile(region, supplier, contract) is asked


def test_the_table_is_read_where_nobody_is_domiciled() -> None:
    flemish = {"region": REGION_FLANDERS, "supplier": "engie"}
    dynamic = {**flemish, "contract": "engie_dynamic"}
    assert reads_energy_fund_table({**dynamic, CONF_DOMICILED: False})
    assert not reads_energy_fund_table(dynamic)
    assert not reads_energy_fund_table(
        {**dynamic, "region": REGION_WALLONIA, CONF_DOMICILED: False}
    )
    # Empty House is sold where nobody is domiciled, and its comparison
    # quotes bill the rate.
    assert reads_energy_fund_table({**flemish, "contract": "engie_empty_house"})


def test_a_contract_before_a_switch_reads_the_table_for_its_days() -> None:
    """A second home switching to Empty House, or ticking the box on the new
    contract, still bills its earlier contract's days at the rate."""
    earlier = {
        "region": REGION_FLANDERS,
        "supplier": "engie",
        "contract": "engie_dynamic",
        CONF_DOMICILED: False,
    }
    now = {
        "region": REGION_FLANDERS,
        "supplier": "mega",
        "contract": "mega_smart_flex",
        CONF_DOMICILED: True,
        "previous_contracts": [{"until": "2026-07-01", "data": earlier}],
    }
    assert reads_energy_fund_table(now)
    assert not reads_energy_fund_table({**now, "previous_contracts": []})


def test_an_empty_house_household_is_quoted_as_nobody_domiciled() -> None:
    """Its own card bills the "sans domicile" row as printed; a residential
    target quoted for it bills the rate."""
    entry = _entry({}, contract="engie_empty_house")
    empty_house = replace(_card(), contract="engie_empty_house")
    assert _domiciled(entry, empty_house) is True
    assert _domiciled(entry, _card()) is False


def test_an_entry_without_an_answer_is_domiciled() -> None:
    assert _domiciled(_entry({}), _card()) is True
    assert _domiciled(_entry({CONF_DOMICILED: False}), _card()) is False


def test_the_answer_does_not_reach_a_professional_card() -> None:
    """The compare page resolves another card through a proxy holding this
    entry's answer, and a professional card prints the rate already."""
    pro = replace(_card(), contract="engie_pro_dynamic")
    assert _domiciled(_entry({CONF_DOMICILED: False}), pro) is True


def test_the_resolver_bills_the_rate_for_the_month_billed() -> None:
    energy_fund._HELD.update(_PUBLISHED)
    entry = _entry({CONF_DOMICILED: False})
    card = _card()
    assert card.taxes.energy_fund_eur_per_month == 0.0
    december = _resolve_snapshot(entry, card, delivery_month=date(2026, 12, 1))
    january = _resolve_snapshot(entry, card, delivery_month=date(2027, 1, 1))
    assert december.taxes.energy_fund_eur_per_month == 10.07
    assert january.taxes.energy_fund_eur_per_month == 10.61
    kept = _resolve_snapshot(_entry({}), card, delivery_month=date(2026, 12, 1))
    assert kept.taxes.energy_fund_eur_per_month == 0.0


def test_a_professional_product_no_longer_sold_takes_the_new_year_s_rate() -> None:
    """Mega's Off-peak Fixed (pro) has no card after October 2026's: from
    1 January it billed 2027's network beside 2026's 10,07 of the fund."""
    data: dict[str, Any] = {
        "region": REGION_FLANDERS,
        "supplier": "mega",
        "contract": "mega_pro_offpeak_fixed",
    }
    assert reads_energy_fund_table(data)
    assert not reads_energy_fund_table({**data, "region": REGION_WALLONIA})
    assert not reads_energy_fund_table({**data, "contract": "mega_pro_smart_flex"})
    energy_fund._HELD.update(_PUBLISHED)
    card = make_snapshot(
        supplier="mega",
        contract="mega_pro_offpeak_fixed",
        taxes=TaxOverlay(
            federal_excise=0.05,
            energy_contribution=0.0,
            energy_fund_eur_per_month=10.05,
            vat_rate=0.21,
        ),
    )
    entry = make_entry(**data, dso="fluvius_antwerpen")
    billed = [
        _resolve_snapshot(
            entry, card, delivery_month=month
        ).taxes.energy_fund_eur_per_month
        for month in (date(2026, 12, 1), date(2027, 1, 1))
    ]
    assert billed == [10.05, 10.61]
    # One still sold brings the year's own rate on its next card.
    sold = replace(card, contract="mega_pro_smart_flex")
    kept = _resolve_snapshot(entry, sold, delivery_month=date(2027, 1, 1))
    assert kept.taxes.energy_fund_eur_per_month == 10.05


def test_the_store_round_trips_and_never_replaces_what_is_held() -> None:
    energy_fund._HELD.update(_PUBLISHED)
    stored = energy_fund.held_table()
    assert stored["2026"] == 10.07
    energy_fund._HELD.clear()
    energy_fund.restore(stored)
    assert energy_fund._HELD == _PUBLISHED
    # Another entry's older copy does not replace what is held.
    energy_fund.restore({"2026": 9.0})
    assert energy_fund.non_residential_fund(2026) == 10.07
    # What does not read as a year and a rate is ignored.
    energy_fund._HELD.clear()
    energy_fund.restore({"2026": 1000.0, "year": 10.0, "2027": "10,61", "2028": True})
    energy_fund.restore(["2026", 10.07])
    assert energy_fund.held_table() == {}


async def test_a_read_holds_the_table_once_a_day(page: str) -> None:
    fetch = AsyncMock(return_value=page)
    with patch.object(energy_fund, "fetch_text", fetch):
        await energy_fund.ensure_energy_fund(AsyncMock())
        await energy_fund.ensure_energy_fund(AsyncMock())
    assert fetch.await_count == 1
    assert energy_fund._HELD == _PUBLISHED


async def test_two_entries_ticking_together_read_it_once(page: str) -> None:
    fetch = AsyncMock(return_value=page)
    session = AsyncMock()
    with patch.object(energy_fund, "fetch_text", fetch):
        await asyncio.gather(
            energy_fund.ensure_energy_fund(session),
            energy_fund.ensure_energy_fund(session),
        )
    assert fetch.await_count == 1
    assert energy_fund._HELD == _PUBLISHED


async def test_a_failed_read_keeps_what_is_held_and_backs_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    energy_fund._HELD.update(_PUBLISHED)
    fetch = AsyncMock(side_effect=ExtractorError("HTTP 503"))
    with patch.object(energy_fund, "fetch_text", fetch):
        await energy_fund.ensure_energy_fund(AsyncMock())
        await energy_fund.ensure_energy_fund(AsyncMock())
    assert fetch.await_count == 1
    assert energy_fund._HELD == _PUBLISHED
    # With nothing held, a page that does not read is worth a warning.
    energy_fund._HELD.clear()
    energy_fund._failed_at = dt_util.utcnow() - timedelta(hours=7)
    bot_check = AsyncMock(return_value="<html>challenge</html>")
    with (
        patch.object(energy_fund, "fetch_text", bot_check),
        caplog.at_level(logging.WARNING),
    ):
        await energy_fund.ensure_energy_fund(AsyncMock())
    assert bot_check.await_count == 1
    assert "energy fund rates could not be read" in caplog.text
    assert energy_fund.held_table() == {}


async def test_a_page_that_does_not_read_warns_whatever_is_held(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A layout change leaves a new year on the card's figure, held table or
    not, so it is worth a warning every time."""
    energy_fund._HELD.update(_PUBLISHED)
    with (
        patch.object(energy_fund, "fetch_text", AsyncMock(return_value="<html/>")),
        caplog.at_level(logging.WARNING),
    ):
        await energy_fund.ensure_energy_fund(AsyncMock())
    assert "energy fund rates could not be read" in caplog.text


async def test_a_table_read_after_a_restart_reaches_the_card_in_hand(
    hass: Any,
) -> None:
    """The table is held in a module global, empty after a restart without
    a store, so the stored card is resolved on the card's own figure; the tick
    that reads the page then has to resolve it again."""
    from custom_components.be_electricity_prices.coordinator import BePricesCoordinator

    entry = _entry({CONF_DOMICILED: False})
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(_card())
    booted = coord._snapshot
    assert booted is not None
    assert booted.taxes.energy_fund_eur_per_month == 0.0
    coord._reresolve_snapshot()
    assert coord._snapshot is booted

    # The running year's rate, whichever year the suite runs in.
    energy_fund._HELD[dt_util.now().year] = 10.07
    coord._reresolve_snapshot()
    assert coord._snapshot is not booted
    assert coord._snapshot.taxes.energy_fund_eur_per_month == 10.07
    settled = coord._snapshot
    coord._reresolve_snapshot()
    assert coord._snapshot is settled


def test_a_month_standing_in_takes_its_own_year_s_rate() -> None:
    """A month with no card of its own is billed on today's card resolved
    for today, so its year's rate is taken from the month like the levies."""
    energy_fund._HELD.update(_PUBLISHED)
    entry = _entry({CONF_DOMICILED: False})
    raw = _card()
    current = _resolve_snapshot(entry, raw, delivery_month=date(2026, 12, 1))
    assert current.taxes.energy_fund_eur_per_month == 10.07
    december = _proxy_for_month(entry, current, raw, date(2025, 12, 1))
    assert december.taxes.energy_fund_eur_per_month == 9.88


def test_a_contract_recorded_before_the_question_takes_the_entry_s_answer() -> None:
    data = {"region": REGION_FLANDERS, CONF_DOMICILED: False}
    older = {"supplier": "engie", "contract": "engie_dynamic"}
    assert _with_household_facts(older, data)[CONF_DOMICILED] is False
    answered = {**older, CONF_DOMICILED: True}
    assert _with_household_facts(answered, data)[CONF_DOMICILED] is True


async def test_a_page_without_the_running_year_says_so(
    page: str, caplog: pytest.LogCaptureFixture
) -> None:
    year = dt_util.now().year
    later = page
    for old in sorted(_PUBLISHED, reverse=True):
        later = later.replace(f"({old})", f"({old + 50})")
    assert energy_fund.parse(later).keys().isdisjoint({year})
    with (
        patch.object(energy_fund, "fetch_text", AsyncMock(return_value=later)),
        caplog.at_level(logging.WARNING),
    ):
        await energy_fund.ensure_energy_fund(AsyncMock())
    assert f"lists no rate for {year} yet" in caplog.text


def test_engie_empty_house_is_flagged_in_the_registry() -> None:
    from custom_components.be_electricity_prices.providers import (
        sold_without_domicile,
    )

    assert sold_without_domicile("engie", "engie_empty_house")
    assert not sold_without_domicile("engie", "engie_dynamic")


def test_a_year_the_page_dropped_is_billed_off_the_archive() -> None:
    energy_fund._hold_archive({"energy_fund": {"2023": 9.54, "2024": 9.57}})
    energy_fund.hold_read({2024: 9.6, 2026: 10.07})
    assert energy_fund.non_residential_fund(2023) == 9.54
    # The page answers before the archive for a year both give.
    assert energy_fund.non_residential_fund(2024) == 9.6
    assert energy_fund.held_table() == {"2023": 9.54, "2024": 9.6, "2026": 10.07}
    # A table keeping no year leaves what is held; one that does replaces it.
    energy_fund._hold_archive({"residential": {}})
    assert energy_fund.non_residential_fund(2023) == 9.54
    energy_fund._hold_archive({"energy_fund": {"2022": 9.0}})
    assert energy_fund.non_residential_fund(2023) is None


async def test_the_archive_is_read_from_the_law_table() -> None:
    from custom_components.be_electricity_prices import archive_table
    from custom_components.be_electricity_prices.const import LAW_TABLE_URL

    fetch = AsyncMock(return_value='{"residential": {}, "energy_fund": {"2023": 9.54}}')
    with patch.object(archive_table, "fetch_text", fetch):
        await energy_fund.ensure_energy_fund_archive(AsyncMock())
        await energy_fund.ensure_energy_fund_archive(AsyncMock())
    assert fetch.await_count == 1
    assert fetch.await_args is not None
    assert fetch.await_args.args[1] == LAW_TABLE_URL
    assert energy_fund.non_residential_fund(2023) == 9.54
