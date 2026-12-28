"""Direct debit on the comparison pages.

How a household pays is a fact about the household, so a quote inherits the
entry's answer. The entry holds one only where its own card asks the question,
and none if it was set up before its card asked, so the one-to-one page asks
where either card prices a direct-debit payer differently, and the ranking,
which cannot ask, flags the row.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    contract_periods,
    energy_meters,
)
from custom_components.be_electricity_prices.compare_table import (
    RankedRow,
    _ranking_table,
)
from custom_components.be_electricity_prices.contract_periods import (
    PricedPeriod,
    PricedPeriods,
    periods_key,
    previous_periods,
)
from custom_components.be_electricity_prices.coordinator_persist import (
    _daily_compare_from_dict,
    _daily_compare_to_dict,
)
from custom_components.be_electricity_prices.providers import bolt
from custom_components.be_electricity_prices.providers.base import LoyaltyDiscount
from custom_components.be_electricity_prices.providers.mega import parse_snapshot
from tests import fixture_text, make_entry
from tests.test_loyalty import REVERSING, _sunny_midday
from tests.test_options_flow import (
    _compare_placeholders,
    _real_coordinator,
    _skip_key_prompt,
    _stub_snapshot,
)


def _smart_fixed() -> Any:
    return parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
    )


async def _quote(hass: HomeAssistant, direct_debit: bool) -> dict[str, str]:
    entry = make_entry(
        supplier="engie",
        contract="engie_easy_fixed",
        solar_regime="none",
        annual_consumption_kwh=3500.0,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("engie", "engie_easy_fixed", 0.18)
    )
    assert "direct_debit" not in entry.data
    return await _compare_placeholders(
        hass,
        entry,
        supplier="mega",
        contract="mega_smart_fixed",
        target_snapshot=_smart_fixed(),
        meter="mono",
        direct_debit=direct_debit,
    )


async def test_a_household_never_asked_is_asked_for_the_target(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An Engie household's own card never asks how it pays. Mega Smart Fixed
    grants its whole ristourne to a direct-debit payer alone, so the answer
    moves the quote by that ristourne: about 429 EUR a year at 3500 kWh, which
    every such household used to be quoted without."""
    freezer.move_to("2026-04-15 12:00:00+02:00")
    paying = await _quote(hass, direct_debit=True)
    not_paying = await _quote(hass, direct_debit=False)
    gap = float(not_paying["compare_annual"]) - float(paying["compare_annual"])
    assert gap > 400.0
    # The household's own side is the same either way.
    assert paying["current_annual"] == not_paying["current_annual"]


async def test_a_household_that_answered_is_not_asked_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A Mega household answered on its own card, and that answer is the one
    the target inherits."""
    freezer.move_to("2026-04-15 12:00:00+02:00")
    entry = make_entry(
        supplier="mega",
        contract="mega_smart_fixed",
        solar_regime="none",
        direct_debit=True,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("mega", "mega_smart_fixed", 0.18)
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "mega"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "mega_smart_fixed"}
    )
    assert result["step_id"] != "compare_direct_debit"


def _own_card(supplier: str, contract: str) -> Any:
    """A card that pays a household on it by direct debit something: Comfy's
    loyalty discount, or the ristourne Mega ties to it."""
    card = _stub_snapshot(supplier, contract, 0.20)
    if supplier == "luminus":
        return replace(
            card,
            loyalty_discounts=(LoyaltyDiscount(after_months=12, pct_of_energy=0.05),),
        )
    return replace(
        card, welcome_credit_eur=100.0, welcome_credit_requires_direct_debit=True
    )


@pytest.mark.parametrize("what_if", ["compensation", "none"])
@pytest.mark.parametrize("target", [("engie", "engie_easy_fixed"), None])
@pytest.mark.parametrize(
    ("own", "started"),
    [
        (("luminus", "luminus_comfy"), "2025-01-15"),
        # Signed this month, so on the card in hand.
        (("mega", "mega_smart_fixed"), "2026-04-03"),
    ],
)
async def test_the_pages_answer_counts_for_the_contract_held_too(
    hass: HomeAssistant,
    freezer: Any,
    own: tuple[str, str],
    started: str,
    target: tuple[str, str] | None,
    what_if: str,
) -> None:
    """An entry set up before its own card asked how it pays holds no answer.
    The page asks then too, whatever the target is, and the answer quotes
    what it would stored: every figure of the page, the year to date and the
    contract as configured beside a what-if included. What the contract held
    before it cost stands on that one's own answer."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    switched = started > "2026"
    earlier: dict[str, Any] = {**REVERSING, "contract_start_date": "2025-01-01"}
    before = make_entry(**earlier)
    reprice = AsyncMock()

    async def page(answer: bool, stored: bool | None = None) -> dict[str, str]:
        settings: dict[str, Any] = {**REVERSING, "contract_start_date": started}
        if stored is not None:
            settings["direct_debit"] = stored
        if switched:
            settings["previous_contracts"] = [
                {"until": started, "data": dict(before.data)}
            ]
        entry = make_entry(supplier=own[0], contract=own[1], **settings)
        entry.add_to_hass(hass)
        coord = entry.runtime_data = _real_coordinator(hass, entry, _own_card(*own))
        periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 4, 29))
        row = PricedPeriod(
            supplier="eneco",
            contract="power_fix",
            start=date(2026, 1, 1),
            end=date(2026, 4, 2),
            cost=120.0,
            month_cost=2.0,
            stand_in=False,
        )
        reprice.return_value = [row] * len(periods)
        reprice.reset_mock()
        coord._previous_priced = PricedPeriods(
            key=periods_key(periods),
            day=date(2026, 4, 29),
            month=date(2026, 4, 1),
            rows=(row,) * len(periods),
        )
        quoted = target or own
        with (
            patch.object(energy_meters, "_read_deltas", new=_sunny_midday),
            patch.object(
                energy_meters, "_live_today_kwh", AsyncMock(return_value=None)
            ),
            patch.object(contract_periods, "price_previous_periods", new=reprice),
        ):
            out = await _compare_placeholders(
                hass,
                entry,
                supplier=quoted[0],
                contract=quoted[1],
                target_snapshot=(
                    _stub_snapshot(*target, 0.18) if target else _own_card(*own)
                ),
                solar_regime=what_if,
                direct_debit=answer,
            )
        assert out["error"] == ""
        # The contract before it is priced again under another regime alone.
        assert reprice.await_count == (switched and what_if == "none")
        for call in reprice.await_args_list:
            assert "direct_debit" not in call.kwargs["overrides"]
        return out

    stored_yes = await page(False, stored=True)
    stored_no = await page(False, stored=False)
    assert await page(True) == stored_yes
    assert await page(False) == stored_no
    for figure in ("current_annual", "current_ytd"):
        assert float(stored_yes[figure]) < float(stored_no[figure])


# As in test_compare_own_contract.py: laying out the card is slow uncached.
@pytest.mark.timeout(180)
async def test_a_contract_held_that_prices_none_reads_the_same_either_way(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The answer is the household's, so its own side is quoted on it whatever
    it holds, and a card that prices none bills the same: Bolt's variable one
    too, whose months are billed on the coordinator's day-ahead."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    card = bolt.parse_snapshot(
        "bolt_variable", fixture_text("bolt_variable.pdf", layout=True), "wallonia"
    )
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    hours = [now - timedelta(hours=h) for h in range(1, 370 * 24)]
    settings: dict[str, Any] = {
        "consumption_kwh": "sensor.cons",
        "injection_kwh": "sensor.inj",
        "solar_regime": "injection",
        "solar_kva": 5.0,
        "api_key": "k",
    }
    pages = []
    for answer in (True, False):
        entry = make_entry(supplier="bolt", contract="bolt_variable", **settings)
        entry.add_to_hass(hass)
        coord = entry.runtime_data = _real_coordinator(hass, entry, card)
        coord._historical_spots = {
            t: 0.15 if 17 <= dt_util.as_local(t).hour <= 21 else 0.05 for t in hours
        }
        coord._spot_cache = {now + timedelta(hours=h): 0.08 for h in range(24)}
        with (
            patch.object(energy_meters, "_read_deltas", new=_sunny_midday),
            patch.object(
                energy_meters, "_live_today_kwh", AsyncMock(return_value=None)
            ),
        ):
            page = await _compare_placeholders(
                hass,
                entry,
                supplier="mega",
                contract="mega_smart_fixed",
                target_snapshot=_smart_fixed(),
                solar_regime="none",
                direct_debit=answer,
            )
        assert page["error"] == ""
        pages.append(page)
    paying, not_paying = pages
    assert float(paying["compare_annual"]) < float(not_paying["compare_annual"])
    own = {k: v for k, v in paying.items() if k.startswith(("current_", "solar_"))}
    assert own == {k: not_paying[k] for k in own}
    assert float(own["current_annual"]) > 0.0 and float(own["current_ytd"]) > 0.0


async def test_the_page_names_the_card_that_prices_direct_debit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The target's where it does, else the household's own."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    entry = make_entry(
        supplier="luminus", contract="luminus_comfy", solar_regime="none"
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _own_card("luminus", "luminus_comfy")
    )
    named = []
    for target in (("engie", "engie_easy_fixed"), ("mega", "mega_smart_fixed")):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        for answer in (
            {"next_step_id": "compare"},
            {"supplier": target[0]},
            {"contract": target[1]},
        ):
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], answer
            )
        assert result["step_id"] == "compare_direct_debit"
        assert result["description_placeholders"] is not None
        named.append(result["description_placeholders"]["contract"])
    assert "Luminus Comfy" in named[0] and "Smart Fixed" in named[1]


def test_the_ranking_says_which_rows_assume_no_direct_debit() -> None:
    rows = [
        RankedRow(label="Engie Easy Fixed", annual=1200.0, is_own=True),
        RankedRow(label="Mega Smart Fixed", annual=1100.0, direct_debit_assumed=True),
    ]
    table = _ranking_table(rows)
    assert "Mega Smart Fixed · -100,00 `NO DIRECT DEBIT`" in table
    assert "priced as not paying by direct debit" in table
    assert "`NO DIRECT DEBIT`" not in _ranking_table(rows[:1])


def test_the_flag_survives_a_restart() -> None:
    from datetime import UTC, datetime

    from custom_components.be_electricity_prices.compare_table import DailyCompare

    stored = DailyCompare(
        rows=(
            RankedRow(label="Engie Easy Fixed", annual=1200.0, is_own=True),
            RankedRow(
                label="Mega Smart Fixed", annual=1100.0, direct_debit_assumed=True
            ),
        ),
        own=1200.0,
        priced=2,
        total=2,
        ran_at=datetime(2026, 10, 10, 3, tzinfo=UTC),
    )
    restored = _daily_compare_from_dict(_daily_compare_to_dict(stored))
    assert restored is not None
    assert [row.direct_debit_assumed for row in restored.rows] == [False, True]


async def test_the_sweep_tags_the_rows_it_priced_on_no_answer(
    hass: HomeAssistant, freezer: Any
) -> None:
    """End to end through the ranking page: an Eneco household was never asked,
    so a card that rewards direct debit is tagged and no other is, on a product
    flagged for it either: none of Mega's residential cards of December 2026
    asks for direct debit, and seven were tagged."""
    from dataclasses import replace
    from unittest.mock import AsyncMock, patch

    from homeassistant import data_entry_flow

    from custom_components.be_electricity_prices.providers import (
        EXTRACTORS,
        offers_direct_debit,
    )
    from custom_components.be_electricity_prices.providers.base import (
        SupplierSnapshot,
    )

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        card = _stub_snapshot("mega", "x", 0.16)
        if contract != "mega_smart_fixed":
            return card
        return replace(card, welcome_credit_requires_direct_debit=True)

    freezer.move_to("2026-04-29 13:00:00+02:00")
    entry = make_entry(solar_regime="none")
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    patched = {
        sid: replace(
            ext,
            fetch=AsyncMock(return_value=_stub_snapshot(sid, "x", 0.16)),
            probe=None,
        )
        for sid, ext in EXTRACTORS.items()
    }
    patched["mega"] = replace(EXTRACTORS["mega"], fetch=fetch, probe=None)
    with patch.dict(EXTRACTORS, patched):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        result = await _skip_key_prompt(hass, result)
        for _ in range(400):
            if result["type"] != data_entry_flow.FlowResultType.SHOW_PROGRESS:
                break
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
    assert result["step_id"] == "compare_all_result", result
    ph = result["description_placeholders"]
    assert ph is not None
    ranking = ph["ranking"]
    rows = [line for line in ranking.splitlines() if line[:1].isdigit()]
    tagged = [line for line in rows if "`NO DIRECT DEBIT`" in line]
    assert ["Mega Smart Fixed" in line for line in tagged] == [True], ranking
    assert "priced as not paying by direct debit" in ranking
    assert any("Mega Online Fixed" in line for line in rows), ranking
    assert offers_direct_debit("mega", "mega_online_fixed")
