"""A supplier switch recorded on the entry: the contracts held earlier in the
year, the days each covers and what it cost (``contract_periods.py``), the
window end that prices them, the options step that records one and the
backfill that splits at it."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import json
import logging
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant import data_entry_flow
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import backfill as bf
from custom_components.be_electricity_prices import (
    backfill_window,
    cohort,
    contract_periods,
    energy_meters,
    month_credit,
    period_cards,
    snapshot_months,
    ytd_cost,
    ytd_energy,
    ytd_legs,
)
from custom_components.be_electricity_prices.cohort import _CohortLegs
from custom_components.be_electricity_prices.compare_inputs import _QuoteEntry
from custom_components.be_electricity_prices.const import (
    CONF_CONTRACT_END_DATE,
    CONF_CONTRACT_START_DATE,
    CONF_DOUBLE_FLOW_METER,
    CONF_LEFT_FOR,
    CONF_LEFT_ON,
    CONF_MANUAL_ENERGY_SINGLE,
    CONF_PREVIOUS_CONTRACTS,
    CONF_SOLAR_REGIME,
    CONF_SWITCH_DATE,
    CONF_TARIFF_CARD_DATE,
    CONF_YTD_FROM_CONTRACT_START,
    DOMAIN,
)
from custom_components.be_electricity_prices.contract_periods import (
    ContractPeriod,
    PricedPeriod,
    PricedPeriods,
    current_period_start,
    keep_settled,
    periods_key,
    previous_as_quoted,
    previous_costs,
    previous_periods,
    previous_rows,
    priced_from_dict,
    priced_to_dict,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.coordinator_data import (
    month_window_reset,
    ytd_window_reset,
)
from custom_components.be_electricity_prices.flow_switch import (
    _drop_left_contract_answers,
    _record_switch,
    _removable_switch,
    _remove_last_switch,
    _validate_contract_dates,
    _validate_switch_date,
)
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    InjectionRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    CardNotReadableError,
    DsoOverlay,
    ExtractorError,
    LoyaltyDiscount,
    MinimumFee,
)
from custom_components.be_electricity_prices.signing_month import (
    customer_since,
    loyal_since,
)
from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
from custom_components.be_electricity_prices.welcome_credit import _welcome_credit_eur
from tests import (
    hold_month_cards,
    make_entry,
    make_recorder,
    make_snapshot,
    make_stub_extractor,
)
from tests.harness import MockConfigEntry
from tests.test_options_flow import _shown_values

_TICK = "custom_components.be_electricity_prices.coordinator_tick"
_COSTS = "custom_components.be_electricity_prices.coordinator_costs"
_SPOTS = "custom_components.be_electricity_prices.coordinator_spots"
_API = "custom_components.be_electricity_prices.api"


def _held(supplier: str, contract: str, **extra: Any) -> dict[str, Any]:
    """An earlier contract's settings, as the switch step keeps them."""
    return {**make_entry(supplier=supplier, contract=contract, **extra).data}


# The days each contract covers.


def test_each_earlier_contract_covers_the_days_before_its_successor() -> None:
    data = {
        "supplier": "eneco",
        "contract": "power_fix",
        CONF_PREVIOUS_CONTRACTS: [
            {"until": "2026-07-01", "data": _held("bolt", "bolt_variable")},
            {"until": "2026-03-01", "data": _held("engie", "engie_easy_fixed")},
        ],
    }
    periods = previous_periods(data, date(2026, 1, 1), date(2026, 9, 24))
    assert [(p.start, p.end, p.data["supplier"]) for p in periods] == [
        (date(2026, 1, 1), date(2026, 2, 28), "engie"),
        (date(2026, 3, 1), date(2026, 6, 30), "bolt"),
    ]
    # Each left on the next one's first day, for its supplier.
    assert [(p.data[CONF_LEFT_ON], p.data[CONF_LEFT_FOR]) for p in periods] == [
        ("2026-03-01", "bolt"),
        ("2026-07-01", "eneco"),
    ]
    assert current_period_start(data, date(2026, 1, 1)) == date(2026, 7, 1)


def test_an_earlier_contract_billed_from_its_start_keeps_that_start() -> None:
    """A household whose first contract began on 1 March ticked the box to bill
    the year from then. Recording a switch unticks it on the entry, which is
    about the new contract, and the copy of the contract left still says it
    billed from 1 March: January and February belong to no contract."""
    before = dict(
        make_entry(contract_start_date="2026-03-01", ytd_from_contract_start=True).data
    )
    data = _record_switch(before, date(2026, 7, 1))
    periods = previous_periods(data, date(2026, 1, 1), date(2026, 9, 24))
    assert [(p.start, p.end) for p in periods] == [
        (date(2026, 3, 1), date(2026, 6, 30))
    ]
    # Without the box, the same contract bills from the window's first day.
    held = data[CONF_PREVIOUS_CONTRACTS][0]["data"]
    held.pop(CONF_YTD_FROM_CONTRACT_START)
    periods = previous_periods(data, date(2026, 1, 1), date(2026, 9, 24))
    assert periods[0].start == date(2026, 1, 1)


def test_a_switch_outside_the_window_prices_nothing() -> None:
    """Last year's switch, a record that does not read back, and every earlier
    contract on an entry billing the year from its own contract's start."""
    data = {
        CONF_PREVIOUS_CONTRACTS: [
            {"until": "2025-11-01", "data": _held("bolt", "bolt_variable")},
            {"until": "2026-04-01", "data": _held("engie", "engie_easy_fixed")},
            {"until": "not a date", "data": _held("mega", "mega_fix")},
            {"until": "2026-05-01"},
            "junk",
        ]
    }
    periods = previous_periods(data, date(2026, 1, 1), date(2026, 9, 24))
    assert [(p.start, p.end, p.data["supplier"]) for p in periods] == [
        (date(2026, 1, 1), date(2026, 3, 31), "engie")
    ]
    assert previous_periods(data, date(2026, 4, 1), date(2026, 9, 24)) == []
    assert previous_periods({}, date(2026, 1, 1), date(2026, 9, 24)) == []
    assert current_period_start({}, date(2026, 1, 1)) == date(2026, 1, 1)


def test_a_new_customers_credit_is_not_for_a_household_the_supplier_has() -> None:
    """Luminus grants its campaign to new customers alone, and a household
    moving between two of its contracts was credited it on the ranking, on a
    quote and, once the move was recorded, on its own bill."""
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )

    def credit(data: Any, contract: str, *, new_customers: bool = True) -> float:
        card = dataclasses.replace(
            make_snapshot(supplier="luminus", contract=contract),
            welcome_credit_pct_of_energy=0.2,
            welcome_credit_new_customers=new_customers,
        )
        entry = cast(ConfigEntry, _QuoteEntry(data=dict(data)))
        resolved = _resolve_snapshot(entry, card)
        # Answered for this entry, so no later reader asks it again.
        assert resolved.welcome_credit_new_customers is False
        return resolved.welcome_credit_pct_of_energy or 0.0

    elsewhere = _held("eneco", "power_fix")
    plus = _held("luminus", "luminus_comfy_plus")
    # A typed card is its supplier's, where the household named it.
    typed = _held("custom", "custom_fixed")
    assert credit(typed, "luminus_comfy") == 0.2
    assert credit({**typed, "custom_supplier": "eneco"}, "luminus_comfy") == 0.2
    assert credit({**typed, "custom_supplier": "luminus"}, "luminus_comfy") == 0.0
    # A contract not held yet: new to one household, a change of tariff to
    # the other, unless the card asks for no new customer.
    assert credit(elsewhere, "luminus_comfy") == 0.2
    assert credit(plus, "luminus_comfy") == 0.0
    assert credit(plus, "luminus_comfy", new_customers=False) == 0.2
    # The one held: signed as a new customer unless the recorded switch says
    # the contract it left was the same supplier's.
    assert credit(plus, "luminus_comfy_plus") == 0.2
    for left, granted in ((elsewhere, 0.2), (plus, 0.0)):
        moved = _record_switch(left, date(2026, 4, 1))
        moved.update(supplier="luminus", contract="luminus_comfy")
        assert credit(moved, "luminus_comfy") == granted
        # And no less once that one is left too: what it followed is kept.
        ended = _record_switch(moved, date(2026, 8, 1))
        ended.update(supplier="eneco", contract="power_fix")
        first, second = previous_periods(ended, date(2026, 1, 1), date(2026, 9, 24))
        assert credit(second.data, "luminus_comfy") == granted
        assert credit(first.data, str(left["contract"])) == 0.2
        # Nor when it is left in a later year than it began, or that switch
        # is removed again.
        later = _record_switch(moved, date(2027, 7, 1))
        later.update(supplier="eneco", contract="power_fix")
        (only,) = previous_periods(later, date(2027, 1, 1), date(2027, 8, 1))
        assert credit(only.data, "luminus_comfy") == granted
        assert credit(_remove_last_switch(later), "luminus_comfy") == granted


@pytest.mark.parametrize(
    ("social", "granted"),
    [("social_luminus", 0.0), ("social_engie", 0.2), ("social_other", 0.2)],
)
def test_a_household_on_the_suppliers_social_tariff_is_no_new_customer(
    social: str, granted: float
) -> None:
    """A household Luminus supplies on the social tariff was quoted and ranked
    its campaign for new customers, 183,33 EUR on Comfy, and credited it once it
    was back on Comfy, though its months as a customer count through that
    spell. The social tariff of another supplier leaves it a new customer."""
    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )

    assert social in {c.id for c in get("social").contracts}
    card = dataclasses.replace(
        make_snapshot(supplier="luminus", contract="luminus_comfy"),
        welcome_credit_pct_of_energy=0.2,
        welcome_credit_new_customers=True,
    )

    def credit(data: Any) -> float:
        entry = cast(ConfigEntry, _QuoteEntry(data=dict(data)))
        return _resolve_snapshot(entry, card).welcome_credit_pct_of_energy or 0.0

    held = {**_held("social", social), "contract_start_date": "2025-06-01"}
    # Quoted and ranked, then on its own bill, also once that is left too.
    assert credit(held) == granted
    back = _record_switch(held, date(2026, 4, 1))
    back.update(supplier="luminus", contract="luminus_comfy")
    assert credit(back) == granted
    ended = _record_switch(back, date(2026, 8, 1))
    ended.update(supplier="eneco", contract="power_fix")
    _first, second = previous_periods(ended, date(2026, 1, 1), date(2026, 9, 24))
    assert credit(second.data) == granted
    # The same answer as the day it became Luminus's customer.
    since = customer_since(cast(ConfigEntry, _QuoteEntry(data=back)))
    assert since == (date(2025, 6, 1) if not granted else date(2026, 4, 1))


@pytest.mark.parametrize(
    ("months", "until", "today", "credited"),
    [
        (12, "2026-10-14", "2026-12-20", 0.0),
        (12, "2026-10-15", "2026-12-20", 50.0),
        (12, "2026-10-16", "2026-12-20", 50.0),
        # A switch recorded ahead, on the eve of the anniversary.
        (12, "2026-10-21", "2026-10-14", 0.0),
        # A card that asks for fourteen months.
        (14, "2026-10-15", "2026-12-20", 0.0),
        (14, "2026-12-15", "2026-12-20", 50.0),
    ],
)
def test_a_contract_left_on_its_anniversary_is_owed_the_credit_of_its_year(
    months: int, until: str, today: str, credited: float
) -> None:
    """Frank's Korting is due "na een jaar ononderbroken verbruik": signed on
    15 October 2025 and left for another supplier on 15 October 2026, it ran
    that year to the evening before. The 50 EUR fell on the day it was left,
    in no window of its own, and Mega's Smart Fixed lost 270 EUR that way."""
    entry = make_entry(
        previous_contracts=[
            {
                "until": until,
                "data": _held(
                    "frank", "frank_dynamic_korting", contract_start_date="2025-10-15"
                ),
            }
        ]
    )
    (period,) = previous_periods(
        entry.data, date(2026, 1, 1), date.fromisoformat(today)
    )
    card = dataclasses.replace(
        make_snapshot(),
        welcome_credit_eur=50.0,
        welcome_credit_kind="anniversary",
        welcome_credit_after_months=months,
    )
    old = cast(ConfigEntry, _QuoteEntry(data=period.data))
    got = ytd_cost.window_welcome_credit(card, old, period.start, period.end, 500.0, {})
    assert got == credited


@pytest.mark.parametrize(
    ("until", "today", "rest", "days"),
    [
        # 1 January to 30 April, and what was left of the year to 4 November.
        ("2026-05-01", "2026-12-20", True, 308),
        ("2026-05-01", "2026-12-20", False, 120),
        # A window short of the last day has not had it.
        ("2026-05-01", "2026-03-31", True, 90),
        # Left once its year was over.
        ("2026-12-01", "2026-12-20", True, 308),
    ],
)
def test_a_contract_left_within_its_year_is_owed_the_rest_its_card_promises(
    until: str, today: str, rest: bool, days: int
) -> None:
    """Mega's Cosy Fixed grants its ristourne "integralement et une seule fois
    par contrat", what is left of it "lors de la facture de cloture". Left
    after six months, the contract kept 87 of its 175 EUR."""
    entry = make_entry(
        previous_contracts=[
            {
                "until": until,
                "data": _held(
                    "mega", "mega_cosy_fixed", contract_start_date="2025-11-05"
                ),
            }
        ]
    )
    (period,) = previous_periods(
        entry.data, date(2026, 1, 1), date.fromisoformat(today)
    )
    card = dataclasses.replace(
        make_snapshot(), welcome_credit_eur=175.0, welcome_credit_rest_on_leaving=rest
    )
    old = cast(ConfigEntry, _QuoteEntry(data=period.data))
    got = ytd_cost.window_welcome_credit(card, old, period.start, period.end, 500.0, {})
    assert got == pytest.approx(175.0 * days / 365)


def test_the_rest_of_the_ristourne_brings_no_feed_in_bonus_forward() -> None:
    """The bonus is "accorde, durant la premiere annee du contrat, des la
    premiere facture d'acompte": the days the contract ran and no more."""
    card = dataclasses.replace(
        make_snapshot(),
        welcome_credit_eur=175.0,
        welcome_credit_injection_eur_per_kwh=0.0053,
        welcome_credit_rest_on_leaving=True,
    )
    got = _welcome_credit_eur(
        card,
        date(2025, 11, 5),
        date(2026, 1, 1),
        date(2026, 4, 30),
        500.0,
        first_year_injection_kwh=2000.0,
        due_by=date(2026, 5, 1),
    )
    assert got == pytest.approx(175.0 * 308 / 365 + 0.0053 * 2000.0 * 120 / 365)


def test_the_key_moves_with_the_periods_it_was_priced_for() -> None:
    one = [ContractPeriod(date(2026, 1, 1), date(2026, 3, 31), _held("engie", "x"))]
    two = [
        *one,
        ContractPeriod(date(2026, 4, 1), date(2026, 6, 30), _held("bolt", "y")),
    ]
    assert periods_key(one) == periods_key(list(one))
    assert periods_key(one) != periods_key(two)


def test_the_key_of_a_pricing_stored_by_an_earlier_version_holds() -> None:
    """2026.12.40 stored its pricing without the day the contract was left, and
    2026.12.43 without whom it was left for. In the key, either dropped it, and
    a home that had recorded a switch had no year cost after the upgrade until
    the contract was priced again."""
    kept = {"until": "2026-05-01", "data": _held("ebem", "ebem_groen_variabel")}
    data = {**_held("eneco", "power_fix"), CONF_PREVIOUS_CONTRACTS: [kept]}
    (period,) = previous_periods(data, date(2026, 1, 1), date(2026, 12, 20))
    assert period.data[CONF_LEFT_ON] == "2026-05-01"
    assert period.data[CONF_LEFT_FOR] == "eneco"
    settings = {
        k: v for k, v in period.data.items() if k not in (CONF_LEFT_ON, CONF_LEFT_FOR)
    }
    stored = [ContractPeriod(period.start, period.end, settings)]
    assert periods_key([period]) == periods_key(stored)


# The window end.


async def test_a_year_split_at_a_switch_adds_up_to_the_unsplit_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Same contract both sides, so the split must be exact: every day, every
    fee and every month card on exactly one side of the switch."""
    freezer.move_to("2026-03-20 12:00:00+01:00")
    snap = make_snapshot(energy=FixedRates(single=0.25, yearly_fixed_fee=60.0))
    entry = make_entry(consumption_kwh="sensor.cons")
    days = {date(2026, 1, 1) + timedelta(days=d): 8.0 + d % 5 for d in range(79)}

    async def fake_daily(
        _h: Any, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        if entity_id != "sensor.cons":
            return {}
        return {d: kwh for d, kwh in days.items() if start <= d <= end}

    def price(**window: Any) -> Any:
        return ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            **window,
        )

    with patch.object(energy_meters, "_recorder_daily_kwh", new=fake_daily):
        whole = await price()
        old = await price(
            window_start_override=date(2026, 1, 1), window_end=date(2026, 2, 14)
        )
        new = await price(window_start_override=date(2026, 2, 15))
    assert whole is not None and old is not None and new is not None
    assert old > 0 and new > 0
    assert whole == pytest.approx(old + new, abs=1e-9)


async def test_an_hourly_year_splits_the_same_way_and_the_closed_side_reads_no_live_meter(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-02-10 12:00:00+01:00")
    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=48.0)
    )
    entry = make_entry(meter="dynamic", consumption_kwh="sensor.cons")
    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    stop = dt_util.start_of_local_day(date(2026, 2, 10)).astimezone(UTC)
    hours: list[datetime] = []
    when = start
    while when < stop:
        hours.append(when)
        when += timedelta(hours=1)
    spots = {h: 0.05 + (h.hour % 7) * 0.01 for h in hours}
    per_hour = {h: 0.3 + (h.hour % 3) * 0.1 for h in hours}

    async def fake_hourly(
        _h: Any, entity_id: str, first: date, last: date
    ) -> dict[datetime, float]:
        if entity_id != "sensor.cons":
            return {}
        return {
            h: kwh
            for h, kwh in per_hour.items()
            if first <= dt_util.as_local(h).date() <= last
        }

    top_up = AsyncMock()

    def price(**window: Any) -> Any:
        return ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            historical_spots=spots,
            **window,
        )

    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=fake_hourly),
        patch.object(ytd_energy, "_top_up_today_hourly", new=top_up),
    ):
        whole = await price()
        top_up.reset_mock()
        old = await price(
            window_start_override=date(2026, 1, 1), window_end=date(2026, 1, 20)
        )
        assert top_up.await_count == 0, "a closed window read the live meter"
        new = await price(window_start_override=date(2026, 1, 21))
    assert whole is not None and old is not None and new is not None
    assert whole == pytest.approx(old + new, abs=1e-9)


async def test_compensation_nets_each_contract_on_its_own(
    hass: HomeAssistant, freezer: Any
) -> None:
    """CWaPE CD-14d03, section 5.1.2: a change of supplier splits the year and
    each part nets its own injection. A surplus banked before the switch
    cannot pay for consumption after it, so the two contracts together cost
    more than one year netted as a whole."""
    freezer.move_to("2026-03-20 12:00:00+01:00")
    snap = make_snapshot(energy=FixedRates(single=0.30))
    entry = make_entry(
        solar_regime="compensation",
        solar_kva=4.0,
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
    )
    switch = date(2026, 2, 15)

    async def fake_daily(
        _h: Any, entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        out: dict[date, float] = {}
        day = max(start, date(2026, 1, 1))
        while day <= end and day <= date(2026, 3, 19):
            before = day < switch
            if entity_id == "sensor.cons":
                out[day] = 5.0 if before else 10.0
            elif entity_id == "sensor.inj":
                out[day] = 10.0 if before else 0.0
            day += timedelta(days=1)
        return out

    def price(**window: Any) -> Any:
        return ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            **window,
        )

    with patch.object(energy_meters, "_recorder_daily_kwh", new=fake_daily):
        whole = await price()
        old = await price(
            window_start_override=date(2026, 1, 1),
            window_end=switch - timedelta(days=1),
        )
        new = await price(window_start_override=switch)
    assert whole is not None and old is not None and new is not None
    # 225 kWh banked before the switch, worth at least 0,30 EUR/kWh of energy.
    assert (old + new) - whole > 60.0


# Recording a switch.


def test_recording_a_switch_keeps_the_contract_and_clears_its_answers() -> None:
    data = dict(
        make_entry(
            contract_start_date="2025-03-01",
            tariff_card_date="2025-02-01",
            contract_end_date="2027-02-28",
            ytd_from_contract_start=True,
            manual_energy_single=0.2,
            previous_contracts=[
                {"until": "2024-06-01", "data": _held("eneco", "power_flex")},
                {"until": "2025-06-01", "data": _held("bolt", "bolt_variable")},
                {"until": "2026-02-01", "data": _held("engie", "engie_easy_fixed")},
            ],
        ).data
    )
    out = _record_switch(data, date(2026, 6, 15))
    records = out[CONF_PREVIOUS_CONTRACTS]
    # Of the earlier years' switches the last stays, which the contract held
    # into this year began with.
    assert [r["until"] for r in records] == ["2025-06-01", "2026-02-01", "2026-06-15"]
    held = records[-1]["data"]
    assert held["supplier"] == data["supplier"]
    assert held[CONF_CONTRACT_START_DATE] == "2025-03-01"
    assert CONF_PREVIOUS_CONTRACTS not in held
    assert out[CONF_CONTRACT_START_DATE] == "2026-06-15"
    for key in (
        CONF_TARIFF_CARD_DATE,
        CONF_CONTRACT_END_DATE,
        CONF_YTD_FROM_CONTRACT_START,
        CONF_MANUAL_ENERGY_SINGLE,
    ):
        assert key not in out, key


def _customer_since(data: Any) -> date | None:
    return loyal_since(cast(ConfigEntry, _QuoteEntry(data)))


def _renewed_yearly(until: int, start: int = 2022) -> dict[str, Any]:
    """A Luminus Comfy household since 1 June ``start`` that recorded every
    renewal as a switch, the last on 1 June ``until``."""
    data = _held(
        "luminus",
        "luminus_comfy",
        contract_start_date=f"{start}-06-01",
        direct_debit=True,
    )
    for year in range(start + 1, until + 1):
        data = _record_switch(data, date(year, 6, 1))
    return data


def test_a_renewal_recorded_as_a_switch_keeps_the_customers_years() -> None:
    """Luminus's 10 % asks for a customer "sans interruption depuis au moins 24
    mois". Its contracts run a year, and a renewal recorded as a switch, which
    the README advises, had the count start over."""
    data = _renewed_yearly(2026)
    held = [r["until"] for r in data[CONF_PREVIOUS_CONTRACTS]]
    assert held == ["2023-06-01", "2024-06-01", "2025-06-01", "2026-06-01"]
    assert _customer_since(data) == date(2022, 6, 1)
    # The contract renewed this June bills January to May on the same years.
    (left,) = previous_periods(data, date(2026, 1, 1), date(2026, 12, 25))
    assert left.data[CONF_CONTRACT_START_DATE] == "2025-06-01"
    assert _customer_since(left.data) == date(2022, 6, 1)
    # Without a start date on the first, its renewal is the earliest known.
    data[CONF_PREVIOUS_CONTRACTS][0]["data"].pop(CONF_CONTRACT_START_DATE)
    assert _customer_since(data) == date(2023, 6, 1)


@pytest.mark.parametrize(
    ("change", "earlier"),
    [
        # Another product of the same supplier: "client Luminus Comfy". A
        # customer of Luminus still, whose first months are long over.
        ({"contract": "luminus_comfy_plus"}, ["2023", "2024", "2025", "2026"]),
        ({"supplier": "eneco", "contract": "power_fix"}, ["2026"]),
        # Supplied by nobody it recorded for a month.
        ({"contract_start_date": "2026-07-01"}, ["2026"]),
    ],
)
def test_a_contract_that_renews_none_counts_from_its_own_start(
    change: dict[str, str], earlier: list[str]
) -> None:
    data = {**_renewed_yearly(2026), **change}
    start = date.fromisoformat(data[CONF_CONTRACT_START_DATE])
    assert _customer_since(data) == start
    # Left in its turn, it takes along those held with its supplier, or the
    # one it followed.
    later = _record_switch(data, date(2027, 9, 1))
    held = [r["until"] for r in later[CONF_PREVIOUS_CONTRACTS]]
    assert held == [*(f"{year}-06-01" for year in earlier), "2027-09-01"]


@pytest.mark.parametrize(
    ("switch_date", "error"),
    [
        ("2026-09-25", "switch_date_outside_year"),
        ("2026-01-01", "switch_date_before_last"),
        ("2025-12-31", "switch_date_outside_year"),
        ("2026-06-30", "switch_date_before_last"),
        ("2026-07-01", "switch_date_before_last"),
        ("2026-07-02", None),
        ("2026-09-24", None),
        # The contract being left started on 10 July.
        ("2026-07-10", "switch_date_before_start"),
    ],
)
def test_a_switch_date_prices_days_this_year_after_the_last_switch(
    freezer: Any, switch_date: str, error: str | None
) -> None:
    freezer.move_to("2026-09-24 12:00:00+02:00")
    data: dict[str, Any] = {
        CONF_PREVIOUS_CONTRACTS: [
            {"until": "2026-07-01", "data": _held("engie", "engie_easy_fixed")}
        ]
    }
    if error == "switch_date_before_start":
        data[CONF_CONTRACT_START_DATE] = "2026-07-10"
    errors = _validate_switch_date(data, {CONF_SWITCH_DATE: switch_date})
    assert errors == ({} if error is None else {CONF_SWITCH_DATE: error})


@pytest.mark.parametrize(
    ("start", "error"),
    [
        ("2026-06-01", "start_date_before_switch"),
        ("2026-08-31", "start_date_before_switch"),
        ("2026-09-01", None),
        (None, None),
    ],
)
def test_the_contract_cannot_start_before_the_last_switch(
    freezer: Any, start: str | None, error: str | None
) -> None:
    """The entry's contract is the one supplying since the last switch, so
    a start date before it would price the contract left only from that
    date and look the new contract's signing card up a month too early."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    data: dict[str, Any] = {
        CONF_PREVIOUS_CONTRACTS: [
            {"until": "2026-09-01", "data": _held("engie", "engie_easy_fixed")}
        ]
    }
    user_input = {} if start is None else {CONF_CONTRACT_START_DATE: start}
    errors = _validate_contract_dates(user_input, data)
    assert errors == ({} if error is None else {CONF_CONTRACT_START_DATE: error})
    # Nothing to hold it to without a recorded switch.
    assert _validate_contract_dates(user_input, {}) == {}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_options_menu_records_a_switch_and_sets_up_the_new_contract(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(ytd_from_contract_start=True, contract_start_date="2025-03-01")
    entry.add_to_hass(hass)
    old_supplier = entry.data["supplier"]
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "switch" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "switch"}
    )
    assert result["step_id"] == "switch"
    bad = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SWITCH_DATE: "2026-10-01"}
    )
    assert bad["errors"] == {CONF_SWITCH_DATE: "switch_date_outside_year"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SWITCH_DATE: "2026-06-15"}
    )
    assert result["step_id"] == "edit"
    answers: dict[str, dict[str, Any]] = {
        "edit": {"supplier": "cociter", "region": "wallonia"},
        "contract": {
            "contract": "cociter_variable",
            CONF_CONTRACT_START_DATE: "2026-06-15",
        },
        "dso": {"dso": "ores"},
        "meter": {"meter": "bi"},
        "dso_tariff_mode": {"dso_tariff_mode": "bi_horaire"},
        "solar": {"solar_kva": "0.0", "solar_regime": "none"},
    }
    for _ in range(12):
        if result["type"] != data_entry_flow.FlowResultType.FORM:
            break
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], answers.get(result["step_id"], {})
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["supplier"] == "cociter"
    assert entry.data[CONF_CONTRACT_START_DATE] == "2026-06-15"
    # Unticked by the switch, so the contract step shows it off and stores that.
    assert not entry.data.get(CONF_YTD_FROM_CONTRACT_START)
    (record,) = entry.data[CONF_PREVIOUS_CONTRACTS]
    assert record["until"] == "2026-06-15"
    assert record["data"]["supplier"] == old_supplier
    assert record["data"][CONF_CONTRACT_START_DATE] == "2025-03-01"


@pytest.mark.parametrize(
    ("supplier", "contract", "stored", "asked", "renewed"),
    [
        ("luminus", "luminus_comfy", None, True, False),
        ("luminus", "luminus_comfy", None, True, True),
        ("mega", "mega_smart_fixed", None, True, False),
        ("energyvision", "energyvision_groene_stroom", None, True, False),
        ("luminus", "luminus_comfy", False, False, False),
        ("eneco", "power_fix", None, False, False),
    ],
)
@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_switch_asks_how_the_contract_left_was_paid(
    hass: HomeAssistant,
    freezer: Any,
    supplier: str,
    contract: str,
    stored: bool | None,
    asked: bool,
    renewed: bool,
    answer: bool,
) -> None:
    """Nothing asks about a contract once it is left, so one set up before its
    product asked how it is paid is asked at the switch, and its copy keeps the
    answer: without it a Comfy contract left in June lost its loyalty discount
    for the whole of its days. The form comes back with the answer given, and a
    renewal is offered it as its own."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    settings: dict[str, Any] = {} if stored is None else {"direct_debit": stored}
    entry = make_entry(supplier=supplier, contract=contract, **settings)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "switch"}
    )
    typed = {"direct_debit": answer} if asked else {}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SWITCH_DATE: "2026-10-01", **typed}
    )
    assert _shown_values(result) == {CONF_SWITCH_DATE: "2026-10-01", **typed}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SWITCH_DATE: "2026-06-15", **typed}
    )
    new = (supplier, contract) if renewed else ("cociter", "cociter_variable")
    answers: dict[str, dict[str, Any]] = {
        "edit": {"supplier": new[0], "region": "wallonia"},
        "contract": {"contract": new[1]},
        "dso": {"dso": "ores"},
        "meter": {"meter": "mono"},
    }
    for _ in range(12):
        if result["type"] != data_entry_flow.FlowResultType.FORM:
            break
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], answers.get(result["step_id"], {})
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    (record,) = entry.data[CONF_PREVIOUS_CONTRACTS]
    assert record["data"].get("direct_debit") == (answer if asked else stored)
    # Cociter prices none, so on it the entry holds no answer.
    assert entry.data.get("direct_debit") == (answer if renewed else None)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_switch_to_another_supplier_offers_the_switch_day_as_its_start(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Moving to another supplier empties the dates the contract being left
    still holds, but the start date the switch step set to the switch day is
    the new contract's own and stays on the form."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(contract_start_date="2025-03-01", tariff_card_date="2025-02-01")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "switch"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SWITCH_DATE: "2026-06-15"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    schema = result["data_schema"]
    assert schema is not None
    shown = {
        str(marker.schema): (marker.description or {}).get("suggested_value")
        for marker in schema.schema
    }
    assert shown[CONF_CONTRACT_START_DATE] == "2026-06-15"
    assert shown[CONF_TARIFF_CARD_DATE] is None


@pytest.mark.parametrize(
    ("switch_day", "shown"), [("2026-09-01", "2026-09-01"), ("2025-09-01", None)]
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_correcting_the_supplier_picked_at_a_switch_keeps_the_switch_day(
    hass: HomeAssistant, freezer: Any, switch_day: str, shown: str | None
) -> None:
    """A switch recorded onto the wrong supplier is corrected in Edit settings.
    The start date the switch set is the day the contract after it began,
    whichever supplier that is: dropped as an answer of the contract left, it
    put the corrected Engie Easy Fixed on October's card instead of
    September's, 0,2310 against 0,18695 EUR/kWh. A switch from an earlier
    year is a settled change, and a move away from the contract that followed
    it is a new contract with dates of its own."""
    freezer.move_to("2026-10-23 12:00:00+02:00")
    data = _record_switch(dict(make_entry().data), date.fromisoformat(switch_day))
    data.update(supplier="luminus", contract="luminus_comfy")
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "engie", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    schema = result["data_schema"]
    assert schema is not None
    suggested = {
        str(marker.schema): (marker.description or {}).get("suggested_value")
        for marker in schema.schema
    }
    assert suggested[CONF_CONTRACT_START_DATE] == shown


def test_removing_the_last_switch_puts_the_settings_back_as_they_were() -> None:
    first = _held("bolt", "bolt_variable")
    data = dict(
        make_entry(
            contract_start_date="2025-03-01",
            tariff_card_date="2025-02-01",
            ytd_from_contract_start=True,
            manual_energy_single=0.2,
            previous_contracts=[{"until": "2026-02-01", "data": first}],
        ).data
    )
    recorded = _record_switch(data, date(2026, 6, 15))
    # What the edit chain changes after the switch step.
    recorded.update(supplier="cociter", contract="cociter_variable")
    out = contract_periods.recorded_contracts(recorded)
    assert len(out) == 2
    back = _remove_last_switch(recorded)
    assert back == data
    # The earlier switch stays, and removing it too leaves none.
    assert [r["until"] for r in back[CONF_PREVIOUS_CONTRACTS]] == ["2026-02-01"]
    assert CONF_PREVIOUS_CONTRACTS not in _remove_last_switch(back)


def test_removing_a_switch_keeps_an_answer_its_copy_could_not_hold() -> None:
    """A switch recorded before the double-flow question existed kept a copy
    with no answer to it. Removing the switch put that copy back whole, so a
    household that ticked the box since lost it, and with it the gross draw
    rebate for the whole year, while the same copy reads the entry's answer
    for as long as the switch stands. An answer the copy does hold wins."""
    data = dict(make_entry(contract_start_date="2025-03-01").data)
    recorded = _record_switch(data, date(2026, 6, 15))
    recorded.update(supplier="cociter", contract="cociter_variable")
    recorded[CONF_DOUBLE_FLOW_METER] = True
    back = _remove_last_switch(recorded)
    assert back[CONF_DOUBLE_FLOW_METER] is True
    assert {k: v for k, v in back.items() if k != CONF_DOUBLE_FLOW_METER} == data

    answered = _record_switch(
        {**data, CONF_DOUBLE_FLOW_METER: False}, date(2026, 6, 15)
    )
    answered[CONF_DOUBLE_FLOW_METER] = True
    assert _remove_last_switch(answered)[CONF_DOUBLE_FLOW_METER] is False


def test_recording_or_removing_a_switch_leaves_the_published_reset() -> None:
    """A contract signed on 15 March billed its year from then. Recording a
    switch unticks the box, but the year still begins on 15 March, the old
    contract's days in it. A last_reset moved back to 1 January while the
    value did not reset makes the statistics compiler add the whole year to
    date to the long-term sum, and removing the switch would add it again.
    The month has the same reset when the start and the switch share it."""

    def _resets(
        start: str, until: date, when: datetime
    ) -> set[tuple[datetime, datetime]]:
        data = dict(
            make_entry(contract_start_date=start, ytd_from_contract_start=True).data
        )
        recorded = _record_switch(data, until)
        out = set()
        for settings in (data, recorded, _remove_last_switch(recorded)):
            entry = MockConfigEntry(domain=DOMAIN, data=settings)
            out.add((ytd_window_reset(entry, when), month_window_reset(entry, when)))
        return out

    tz = dt_util.get_default_time_zone()
    when = datetime(2026, 10, 5, 12, tzinfo=tz)
    assert _resets("2026-03-15", date(2026, 10, 1), when) == {
        (datetime(2026, 3, 15, tzinfo=tz), datetime(2026, 10, 1, tzinfo=tz))
    }
    when = datetime(2026, 10, 12, 12, tzinfo=tz)
    assert _resets("2026-10-03", date(2026, 10, 10), when) == {
        (datetime(2026, 10, 3, tzinfo=tz), datetime(2026, 10, 3, tzinfo=tz))
    }


def test_a_later_switch_keeps_out_the_contracts_a_ticked_box_left_out() -> None:
    """A household switched on 1 April and ticked the box so the year covers
    the new contract only. Recording a second switch on 1 September unticks
    it on the entry: the first contract came back into the year and the
    reset moved to 1 January while the sensor did not reset, which the
    statistics compiler counts as the whole year added on top."""
    first = dict(make_entry(supplier="eneco", contract="power_fix").data)
    second = {
        **_record_switch(first, date(2026, 4, 1)),
        "supplier": "engie",
        "contract": "engie_easy_fixed",
        CONF_YTD_FROM_CONTRACT_START: True,
    }
    third = {
        **_record_switch(second, date(2026, 9, 1)),
        "supplier": "luminus",
        "contract": "luminus_comfy",
    }
    today = date(2026, 9, 24)
    window = cohort.ytd_window_start(cast(ConfigEntry, _QuoteEntry(third)), today)
    assert window == date(2026, 1, 1)
    assert [
        (p.start, p.end, p.data["supplier"])
        for p in previous_periods(third, window, today)
    ] == [(date(2026, 4, 1), date(2026, 8, 31), "engie")]

    tz = dt_util.get_default_time_zone()
    when = datetime(2026, 9, 24, 12, tzinfo=tz)
    resets = {
        ytd_window_reset(MockConfigEntry(domain=DOMAIN, data=settings), when)
        for settings in (second, third, _remove_last_switch(third))
    }
    assert resets == {datetime(2026, 4, 1, tzinfo=tz)}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_options_menu_removes_the_last_switch(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-09-24 12:00:00+02:00")
    plain = make_entry()
    plain.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(plain.entry_id)
    assert "remove_switch" not in result["menu_options"]

    before = dict(make_entry(contract_start_date="2025-03-01").data)
    after = {
        **_record_switch(before, date(2026, 6, 15)),
        "supplier": "cociter",
        "contract": "cociter_variable",
    }
    entry = MockConfigEntry(domain=DOMAIN, data=after, title="Cociter")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "remove_switch" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_switch"}
    )
    assert result["step_id"] == "remove_switch"
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["until"] == "2026-06-15"
    assert placeholders["supplier"] == "Eneco"
    # The menu choice sent a second time shows the form again.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_switch"}
    )
    assert result["step_id"] == "remove_switch"
    assert dict(entry.data) == after
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert dict(entry.data) == before


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_switch_from_an_earlier_year_is_not_offered_for_removal(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A switch recorded last year is a real change of supplier, long settled,
    so the menu does not offer it and the step refuses it."""
    freezer.move_to("2027-02-10 12:00:00+01:00")
    before = dict(make_entry(contract_start_date="2025-03-01").data)
    after = {
        **_record_switch(before, date(2026, 6, 15)),
        "supplier": "cociter",
        "contract": "cociter_variable",
    }
    entry = MockConfigEntry(domain=DOMAIN, data=after, title="Cociter")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "remove_switch" not in result["menu_options"]
    # The step asks the same question, so it refuses the record too.
    assert _removable_switch(after, date(2027, 2, 10)) is None
    assert _removable_switch(after, date(2026, 9, 24)) is not None


@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("strings.json", "that day was before 1 January of this year"),
        ("translations/en.json", "that day was before 1 January of this year"),
        ("translations/fr.json", "ce jour tombe avant le 1er janvier de cette année"),
        ("translations/nl.json", "die dag vóór 1 januari van dit jaar"),
        ("translations/de.json", r"(Tag|lag) vor dem 1\. Januar dieses Jahres"),
    ],
)
def test_the_repairs_cards_record_a_change_of_1_january_as_a_switch(
    freezer: Any, name: str, words: str
) -> None:
    """The step takes 1 January and refuses the day before it, which is what
    Edit settings is left for. The cards sent the first of them there too."""
    freezer.move_to("2027-01-15 12:00:00+01:00")
    assert _validate_switch_date({}, {CONF_SWITCH_DATE: "2027-01-01"}) == {}
    assert _validate_switch_date({}, {CONF_SWITCH_DATE: "2026-12-31"}) != {}
    package = Path("custom_components/be_electricity_prices")
    issues = json.loads((package / name).read_text(encoding="utf-8"))["issues"]
    cards = {
        key: issue["description"]
        for key, issue in issues.items()
        if key.startswith(("supplier_deprecated", "contract_withdrawn"))
    }
    assert len(cards) == 6
    assert [key for key, text in cards.items() if not re.search(words, text)] == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_contract_that_begins_on_1_january_is_recorded_as_a_switch(
    hass: HomeAssistant, freezer: Any
) -> None:
    """1 January is when most new prices begin, and the step refused it, on
    that day its own default. Made as an edit, the change named no contract
    before it, and a household moving from Comfy+ to Comfy was credited
    Luminus's campaign for new customers, 183,33 EUR over 2027."""
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )

    freezer.move_to("2027-01-01 12:00:00+01:00")
    settings = {"region": "flanders", "dso": "fluvius_antwerpen"}
    before = {
        **_held("luminus", "luminus_comfy_plus", **settings),
        CONF_CONTRACT_START_DATE: "2024-05-01",
    }
    entry = MockConfigEntry(domain=DOMAIN, data=before, title="Luminus")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "switch"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "edit"

    new_year = date(2027, 1, 1)
    after = {**_record_switch(before, new_year), "contract": "luminus_comfy"}
    assert after[CONF_CONTRACT_START_DATE] == "2027-01-01"
    # No day of the year is the old contract's, and all of last year's are.
    assert previous_periods(after, new_year, date(2027, 9, 24)) == []
    assert current_period_start(after, new_year) == new_year
    (left,) = previous_periods(after, date(2026, 1, 1), date(2026, 12, 31))
    assert (left.start, left.end) == (date(2026, 1, 1), date(2026, 12, 31))
    assert left.data[CONF_LEFT_ON] == "2027-01-01"
    # A customer since 2024, so no new one.
    moved = cast(ConfigEntry, _QuoteEntry(data=after))
    assert customer_since(moved) == date(2024, 5, 1)
    card = dataclasses.replace(
        make_snapshot(supplier="luminus", contract="luminus_comfy"),
        welcome_credit_pct_of_energy=0.2,
        welcome_credit_new_customers=True,
    )
    assert _resolve_snapshot(moved, card).welcome_credit_pct_of_energy is None

    # Taken back like any switch of the year, and the start date it moved stays
    # when an edit corrects the supplier picked.
    assert _removable_switch(after, date(2027, 9, 24)) is not None
    assert _removable_switch(after, date(2028, 1, 2)) is None
    assert _remove_last_switch(after) == before
    corrected = {**after, "supplier": "eneco", "contract": "power_fix"}
    _drop_left_contract_answers(after, corrected)
    assert corrected[CONF_CONTRACT_START_DATE] == "2027-01-01"
    # Still there once this contract is left in its turn, by itself.
    later = _record_switch(after, date(2027, 6, 1))
    assert [r["until"] for r in later[CONF_PREVIOUS_CONTRACTS]] == [
        "2027-01-01",
        "2027-06-01",
    ]
    (own,) = previous_periods(later, new_year, date(2027, 9, 24))
    assert (own.start, own.end) == (new_year, date(2027, 5, 31))
    own_entry = cast(ConfigEntry, _QuoteEntry(data=own.data))
    assert _resolve_snapshot(own_entry, card).welcome_credit_pct_of_energy is None


def test_the_reload_signature_takes_a_list_of_earlier_contracts() -> None:
    """The coordinator compares entry.data to decide on a reload, and a
    frozenset of the raw values cannot hold the switch record's list."""
    entry = make_entry(
        previous_contracts=[{"until": "2026-06-15", "data": _held("engie", "x")}]
    )
    other = make_entry(
        previous_contracts=[{"until": "2026-06-16", "data": _held("engie", "x")}]
    )
    signature = BePricesCoordinator._compute_data_signature(entry)
    assert signature == BePricesCoordinator._compute_data_signature(entry)
    assert signature != BePricesCoordinator._compute_data_signature(other)


# The day's pricing.


def _priced(
    periods: list[ContractPeriod], *rows: PricedPeriod, month: date
) -> PricedPeriods:
    return PricedPeriods(
        key=periods_key(periods), day=date(2026, 9, 24), month=month, rows=rows
    )


def test_the_earlier_share_is_unknown_until_priced_for_these_periods() -> None:
    period = ContractPeriod(date(2026, 1, 1), date(2026, 6, 14), _held("engie", "x"))
    row = PricedPeriod(
        start=period.start,
        end=period.end,
        supplier="engie",
        contract="x",
        cost=250.0,
        month_cost=None,
        stand_in=False,
    )
    september = date(2026, 9, 1)
    assert previous_costs(None, [], september) == (0.0, 0.0)
    # Unpriced: the year waits, the month does not, since June is not in it.
    assert previous_costs(None, [period], september) == (None, 0.0)
    priced = _priced([period], row, month=september)
    assert previous_costs(priced, [period], september) == (250.0, 0.0)
    other = [ContractPeriod(date(2026, 1, 1), date(2026, 6, 20), _held("engie", "x"))]
    assert previous_costs(priced, other, september) == (None, 0.0)
    failed = _priced(
        [period], PricedPeriod(**{**row.__dict__, "cost": None}), month=september
    )
    assert previous_costs(failed, [period], september) == (None, 0.0)
    # A switch this month: the part of the old contract inside it counts too,
    # and waits on the pricing like the year does.
    june = ContractPeriod(date(2026, 1, 1), date(2026, 9, 14), _held("engie", "x"))
    assert previous_costs(None, [june], september) == (None, None)
    in_month = PricedPeriod(**{**row.__dict__, "end": june.end, "month_cost": 40.0})
    assert previous_costs(
        _priced([june], in_month, month=september), [june], september
    ) == (250.0, 40.0)
    assert priced_from_dict(priced_to_dict(priced)) == priced
    lacking = _priced(
        [period], dataclasses.replace(row, gap="index", short=True), month=september
    )
    blob = priced_to_dict(lacking)
    assert priced_from_dict(blob) == lacking
    # Stored by a version that did not ask what the bill lacks.
    del blob["rows"][0]["gap"], blob["rows"][0]["short"]
    assert priced_from_dict(blob) == priced
    assert priced_from_dict({"key": "x"}) is None


async def test_the_tick_adds_the_earlier_contract_and_reads_unknown_until_priced(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        contract_start_date="2026-06-15",
        previous_contracts=[
            {"until": "2026-06-15", "data": _held("engie", "engie_easy_fixed")}
        ],
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    windows: list[date | None] = []

    async def own(*_a: Any, **kwargs: Any) -> float:
        windows.append(kwargs.get("window_start_override"))
        return 100.0

    release = asyncio.Event()
    row = PricedPeriod(
        start=date(2026, 1, 1),
        end=date(2026, 6, 14),
        supplier="engie",
        contract="engie_easy_fixed",
        cost=250.0,
        month_cost=None,
        stand_in=False,
    )

    async def pricing(*_a: Any, **_k: Any) -> list[PricedPeriod]:
        await release.wait()
        return [row]

    with (
        patch(f"{_COSTS}._compute_current_year_cost", new=own),
        patch(f"{_COSTS}.price_previous_periods", new=pricing),
        patch(f"{_TICK}._cohort_legs", AsyncMock(return_value=_CohortLegs(None, None))),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        first = await coord._update_body()
        assert first.current_year_cost_eur is None
        assert first.current_month_cost_eur == pytest.approx(100.0)
        assert first.previous_contracts == ()
        release.set()
        assert coord._previous_pricing is not None
        await coord._previous_pricing
        second = await coord._update_body()
    # The entry's own contract from the day it started, the month from its 1st.
    assert windows[:2] == [date(2026, 6, 15), date(2026, 9, 1)]
    assert second.current_year_cost_eur == pytest.approx(350.0)
    assert second.current_month_cost_eur == pytest.approx(100.0)
    assert second.ytd_diagnostics is not None
    assert second.ytd_diagnostics["previous_contracts_eur"] == pytest.approx(250.0)
    # Nothing of the earlier contract falls in September.
    assert second.month_diagnostics is not None
    assert second.month_diagnostics["previous_contracts_eur"] == 0.0
    assert second.previous_contracts[0]["supplier"] == "engie"
    assert second.previous_contracts[0]["to"] == "2026-06-14"
    coord.async_request_refresh.assert_awaited()


async def test_a_pricing_that_missed_a_contract_is_asked_again_next_tick(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Kept for the day only when every contract priced: the year reads
    unknown while one did not, and that should last an hour, not a day."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        previous_contracts=[
            {"until": "2026-06-15", "data": _held("engie", "engie_easy_fixed")}
        ]
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    row = PricedPeriod(
        start=date(2026, 1, 1),
        end=date(2026, 6, 14),
        supplier="engie",
        contract="engie_easy_fixed",
        cost=None,
        month_cost=None,
        stand_in=False,
    )
    coord._previous_priced = _priced(periods, row, month=date(2026, 9, 1))
    priced_again = AsyncMock()
    coord._price_previous = priced_again  # type: ignore[method-assign]
    coord._schedule_previous_pricing(periods, date(2026, 9, 24))
    assert coord._previous_pricing is not None
    await coord._previous_pricing
    priced_again.assert_awaited_once()
    # Whole, the same day's pricing is kept.
    coord._previous_priced = _priced(
        periods, PricedPeriod(**{**row.__dict__, "cost": 250.0}), month=date(2026, 9, 1)
    )
    coord._previous_pricing = None
    coord._schedule_previous_pricing(periods, date(2026, 9, 24))
    assert coord._previous_pricing is None


async def test_a_pricing_that_keeps_failing_waits_for_the_next_hourly_tick(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The pricing asks for a refresh when it lands, and that refresh is a
    tick, which asked for the pricing again: a period that cannot be priced
    was fetched and walked again about every 10 s, all day."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = {**_held("eneco", "power_fix"), "supplier": "gone_supplier"}
    entry = make_entry(previous_contracts=[{"until": "2026-06-15", "data": held}])
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    runs = 0

    async def refresh() -> None:
        # All a refresh does here: the tick asks for the pricing again.
        nonlocal runs
        runs += 1
        coord._schedule_previous_pricing(periods, date(2026, 9, 24))

    coord.async_request_refresh = refresh  # type: ignore[method-assign]
    coord._schedule_previous_pricing(periods, date(2026, 9, 24))
    for _ in range(5):
        task = coord._previous_pricing
        if task is not None and not task.done():
            await task
    assert runs == 1
    assert coord._previous_priced is not None
    assert coord._previous_priced.rows[0].cost is None
    # The next hourly tick asks again.
    freezer.tick(timedelta(hours=1))
    before = coord._previous_pricing
    coord._schedule_previous_pricing(periods, date(2026, 9, 24))
    assert coord._previous_pricing is not None
    assert coord._previous_pricing is not before
    await coord._previous_pricing
    assert runs == 2


async def test_an_old_dynamic_contract_fills_the_spots_with_the_key_it_kept(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A household that left a dynamic contract for a fixed one may hold no
    ENTSO-E key any more, and the walk fetches nothing without one: the old
    contract would then bill no energy for its whole period."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        previous_contracts=[
            {
                "until": "2026-06-15",
                "data": _held(
                    "engie", "engie_dynamic", meter="dynamic", api_key="OLDKEY"
                ),
            }
        ]
    )
    entry.add_to_hass(hass)
    assert "api_key" not in entry.data
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    fill = AsyncMock()
    coord._ensure_historical_spots = fill  # type: ignore[method-assign]
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    with patch(f"{_COSTS}.price_previous_periods", AsyncMock(return_value=[])):
        await coord._price_previous(periods, date(2026, 9, 24))
    fill.assert_awaited_once_with(
        date(2026, 1, 1), date(2026, 6, 30), "OLDKEY", keyless=False
    )


@pytest.mark.parametrize(
    ("until", "today", "last"),
    [
        # Left mid-month: the month's index, and the quarter's, are the means
        # of days the household was no longer on the contract.
        ("2026-05-16", date(2026, 12, 21), date(2026, 6, 30)),
        ("2026-12-10", date(2026, 12, 21), date(2026, 12, 21)),
        ("2026-10-01", date(2026, 12, 21), date(2026, 9, 30)),
    ],
)
async def test_an_earlier_contract_s_day_ahead_covers_the_quarter_it_was_left_in(
    hass: HomeAssistant, freezer: Any, until: str, today: date, last: date
) -> None:
    """Cut at the switch, a closed month of a Bolt variable contract went back
    to the quarter's figures and any month index was a part of its mean."""
    freezer.move_to(f"{today} 12:00:00+01:00")
    held = _held("bolt", "bolt_variable", api_key="OLDKEY")
    entry = make_entry(previous_contracts=[{"until": until, "data": held}])
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    fill = AsyncMock()
    coord._ensure_historical_spots = fill  # type: ignore[method-assign]
    coord._ensure_rlp_weights = AsyncMock()  # type: ignore[method-assign]
    periods = previous_periods(entry.data, date(2026, 1, 1), today)
    with patch(f"{_COSTS}.price_previous_periods", AsyncMock(return_value=[])):
        await coord._price_previous(periods, today)
    assert fill.await_args is not None
    assert fill.await_args.args[1] == last


@pytest.mark.parametrize(
    ("held", "fetched"),
    [
        # A card indexed on the delivery month's mean, re-priced by the walk
        # whenever the settings hold a key: August on Mega Online Flex billed
        # 53,42 EUR of its 108,27 with no spots.
        (_held("engie", "engie_direct_online", api_key="OLDKEY"), True),
        (_held("mega", "mega_online_flex", api_key="OLDKEY"), True),
        # And one indexed on the delivery quarter's.
        (_held("bolt", "bolt_variable", api_key="OLDKEY"), True),
        # The keyless setting kept with the old contract does the same.
        (_held("mega", "mega_online_flex", keyless_spots=True), True),
        # A variable signing cohort, re-priced off its archived card's formula.
        (
            _held(
                "bolt",
                "bolt_variable",
                api_key="OLDKEY",
                contract_start_date="2026-02-10",
            ),
            True,
        ),
        # The walk keeps the printed figure without a key, and a variable card
        # that names no cohort month and is not month indexed prints its rate.
        (_held("engie", "engie_direct_online"), False),
        (_held("engie", "engie_easy_variable", api_key="OLDKEY"), False),
        (_held("engie", "engie_easy_fixed", api_key="OLDKEY"), False),
    ],
)
async def test_an_old_contract_the_walk_reprices_on_the_day_ahead_fills_the_spots(
    hass: HomeAssistant, freezer: Any, held: dict[str, Any], fetched: bool
) -> None:
    """Asked of what the walk does with the old contract, not of its kind:
    most month-indexed cards are registered variable, and the reload that
    follows a switch drops the spots the old contract had collected."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(previous_contracts=[{"until": "2026-06-15", "data": held}])
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    fill = AsyncMock()
    coord._ensure_historical_spots = fill  # type: ignore[method-assign]
    coord._ensure_rlp_weights = AsyncMock()  # type: ignore[method-assign]
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    with patch(f"{_COSTS}.price_previous_periods", AsyncMock(return_value=[])):
        await coord._price_previous(periods, date(2026, 9, 24))
    if fetched:
        fill.assert_awaited_once_with(
            date(2026, 1, 1),
            date(2026, 6, 30),
            held.get("api_key"),
            keyless=bool(held.get("keyless_spots")),
        )
    else:
        fill.assert_not_awaited()


@pytest.mark.parametrize(
    ("energy", "first"),
    [
        (
            VariableRates(
                current=0.2, month_indexed=True, formula_factor=1.1, formula_base=0.02
            ),
            date(2026, 5, 1),
        ),
        (
            VariableRates(
                current=0.2, quarter_indexed=True, formula_factor=1.1, formula_base=0.02
            ),
            date(2026, 4, 1),
        ),
        (DynamicRates(factor=1.0, base=0.01), date(2026, 5, 12)),
    ],
    ids=["month", "quarter", "hourly"],
)
async def test_an_old_contract_billed_from_its_start_fetches_the_month_it_reads(
    hass: HomeAssistant,
    freezer: Any,
    energy: VariableRates | DynamicRates,
    first: date,
) -> None:
    """A contract that billed its year from 12 May on a card indexed on the
    month's mean, left for a fixed one holding no key of its own: the tick no
    longer fetched the year, and the old contract's day-ahead was fetched from
    its start date, so May averaged from the 12th. It is fetched from the first
    day of the month or quarter its card reads, as the tick fetches its own,
    and from the start date itself where each hour reads its own spot."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held(
        "mega",
        "mega_online_flex",
        api_key="OLDKEY",
        contract_start_date="2026-05-12",
        ytd_from_contract_start=True,
    )
    entry = make_entry(previous_contracts=[{"until": "2026-07-01", "data": held}])
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    fill = AsyncMock()
    coord._ensure_historical_spots = fill  # type: ignore[method-assign]
    coord._ensure_rlp_weights = AsyncMock()  # type: ignore[method-assign]
    card = make_snapshot(supplier="mega", contract="mega_online_flex", energy=energy)

    async def _card(
        hass_: Any, session: Any, coordinator: Any, period: Any, overrides: Any = None
    ) -> Any:
        proxy: Any = _QuoteEntry(data=dict(period.data), runtime_data=coordinator)
        return period_cards.PeriodCard(proxy, make_stub_extractor(), card)

    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    assert periods[0].start == date(2026, 5, 12)
    with (
        patch(f"{_COSTS}.period_card", new=_card),
        patch(f"{_COSTS}.price_previous_periods", AsyncMock(return_value=[])),
    ):
        await coord._price_previous(periods, date(2026, 9, 24))
    fill.assert_awaited_once_with(first, date(2026, 6, 30), "OLDKEY", keyless=False)


@pytest.mark.parametrize(
    ("held", "loaded"),
    [
        # Mega's flex cards settle on the RLP-weighted month mean, and so do
        # TotalEnergies' variables and Eneco Flex One: all registered variable.
        (_held("mega", "mega_online_flex", api_key="OLDKEY"), True),
        (_held("eneco", "power_flex_one", api_key="OLDKEY"), True),
        # Keyless, the walk keeps the printed figure and weights nothing.
        (_held("mega", "mega_online_flex"), False),
        (_held("engie", "engie_easy_fixed", api_key="OLDKEY"), False),
    ],
)
async def test_an_old_contract_settled_on_a_weighted_mean_loads_the_profile(
    hass: HomeAssistant, freezer: Any, held: dict[str, Any], loaded: bool
) -> None:
    """Without the profile the walk falls back to the plain month mean, about
    1 to 1,5 EUR a month off on an RLP-indexed card. Loaded before pricing,
    in the entry's own blend: the old card's index is reduced from the same
    workbook read, and moving the live coordinator's blend is not ours to do."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(previous_contracts=[{"until": "2026-06-15", "data": held}])
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    rlp = AsyncMock()
    coord._ensure_rlp_weights = rlp  # type: ignore[method-assign]
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    assert contract_periods.periods_need_rlp(periods) is loaded
    with patch(f"{_COSTS}.price_previous_periods", AsyncMock(return_value=[])):
        await coord._price_previous(periods, date(2026, 9, 24))
    if loaded:
        rlp.assert_awaited_once_with(coord._rlp_blend)
    else:
        rlp.assert_not_awaited()


async def test_an_old_feed_in_settled_on_the_solar_profile_loads_it_before_pricing(
    hass: HomeAssistant, freezer: Any
) -> None:
    """energie.be's feed-in settles on the month's Belpex_SPP. Without the
    profile the walk credits the printed forecast (10,38 EUR for 300 kWh in
    April where the realised month gives 5,71), while the backfill of the
    same days loads it, so the sensor and the statistics disagreed. Loaded by
    the daily pricing only: the compare dialog never downloads 52 MB."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held("energiebe", "energiebe_fixed", solar_regime="injection")
    entry = make_entry(
        solar_regime="injection",
        previous_contracts=[{"until": "2026-05-01", "data": held}],
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord._historical_spots = {datetime(2026, 4, 1, 10, tzinfo=UTC): 0.02}
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    profile = {(4, 1, 12): 1.0}

    async def _load() -> None:
        coord._spp_weights = profile  # type: ignore[assignment]

    spp = AsyncMock(side_effect=_load)
    coord._ensure_spp_weights = spp  # type: ignore[method-assign]
    card = make_snapshot(
        energy=FixedRates(single=0.15),
        injection=InjectionRates(
            current=0.0346, factor=0.6, base=-0.008, spp_indexed=True
        ),
    )
    seen: list[Any] = []

    async def _cost(*args: Any, **kwargs: Any) -> float:
        seen.append(kwargs["spp_weights"])
        return 10.0

    async def _card(
        hass_: Any, session: Any, coordinator: Any, period: Any, overrides: Any = None
    ) -> Any:
        proxy: Any = _QuoteEntry(data=dict(period.data), runtime_data=coordinator)
        return period_cards.PeriodCard(proxy, make_stub_extractor(), card)

    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    with (
        patch.object(contract_periods, "period_card", new=_card),
        patch.object(contract_periods, "_compute_current_year_cost", new=_cost),
    ):
        await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coord,
            periods,
            month_start=date(2026, 9, 1),  # type: ignore[arg-type]
        )
        spp.assert_not_awaited()
        assert seen == [None]
        await coord._price_previous(periods, date(2026, 9, 24))
    spp.assert_awaited_once()
    assert seen[1:] == [profile]


@pytest.mark.parametrize("what_if", [True, False])
async def test_compensation_picked_on_the_page_reaches_the_contracts_before(
    hass: HomeAssistant, freezer: Any, what_if: bool
) -> None:
    """Their net is spread on the curve the installation holds, as the current
    contract's is: a home on another regime loads none. Priced as they were
    held, they take what the sensor has."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held("engie", "engie_easy_fixed")
    regime = {"solar_regime": "compensation"}
    entry = make_entry(
        previous_contracts=[
            {"until": "2026-06-15", "data": held if what_if else held | regime}
        ]
    )
    curve = {(1, 1, 0): 1.0}
    coordinator = SimpleNamespace(
        _rlp_weights={},
        quoted_rlp_weights={"distinct": curve}.get,
        rlp_weights_for_blend=lambda _blend: None,
        _billed_peak_kw=lambda: 0.0,
    )
    card = make_snapshot(energy=FixedRates(single=0.15))
    seen: list[Any] = []

    async def _cost(*_args: Any, **kwargs: Any) -> float:
        seen.append(kwargs["rlp_weights"])
        return 10.0

    async def _card(
        hass_: Any, session: Any, coordinator: Any, period: Any, overrides: Any = None
    ) -> Any:
        proxy: Any = _QuoteEntry(
            data={**period.data, **(overrides or {})}, runtime_data=coordinator
        )
        return period_cards.PeriodCard(proxy, make_stub_extractor(), card)

    with (
        patch.object(contract_periods, "period_card", new=_card),
        patch.object(contract_periods, "_compute_current_year_cost", new=_cost),
        patch.object(
            contract_periods, "billed_gap", AsyncMock(return_value=("", False))
        ),
    ):
        rows = await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24)),
            month_start=date(2026, 9, 1),
            overrides=regime if what_if else None,
        )
    assert [row.cost for row in rows] == [10.0]
    assert seen == [curve if what_if else None]


async def test_pricing_closes_each_window_on_the_day_before_the_switch(
    hass: HomeAssistant, freezer: Any
) -> None:
    """And falls back to the entry's own card, flagged, for a supplier that can
    be reached no more and whose cards no archive kept."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    own_card = make_snapshot(energy=FixedRates(single=0.30))
    coordinator = SimpleNamespace(
        _snapshot=own_card,
        entry=make_entry(),
        _historical_spots={},
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights={},
        _billed_peak_kw=lambda: 0.0,
    )
    periods = [
        ContractPeriod(
            date(2026, 1, 1), date(2026, 2, 28), _held("engie", "engie_easy_fixed")
        ),
        ContractPeriod(
            date(2026, 3, 1), date(2026, 9, 14), _held("bolt", "bolt_variable")
        ),
    ]
    calls: list[dict[str, Any]] = []

    async def fake(*args: Any, **kwargs: Any) -> float:
        calls.append({"card": args[3], **kwargs})
        return 10.0

    with (
        patch.object(
            period_cards,
            "_current_card",
            AsyncMock(return_value=(None, False)),
        ),
        patch.object(
            period_cards,
            "_latest_archived_card",
            AsyncMock(return_value=(None, False)),
        ),
        patch.object(contract_periods, "_compute_current_year_cost", new=fake),
    ):
        rows = await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            periods,
            month_start=date(2026, 9, 1),
        )
    assert [(r.supplier, r.cost, r.month_cost, r.stand_in) for r in rows] == [
        ("engie", 10.0, None, True),
        ("bolt", 10.0, 10.0, True),
    ]
    windows = [(c["window_start_override"], c["window_end"]) for c in calls]
    assert windows == [
        (date(2026, 1, 1), date(2026, 2, 28)),
        (date(2026, 3, 1), date(2026, 9, 14)),
        # Only the contract that reached into September has a month part.
        (date(2026, 9, 1), date(2026, 9, 14)),
    ]
    assert all(c["card"] is own_card for c in calls)


async def _cost_until_september(
    hass: HomeAssistant, held: dict[str, Any], **kwargs: Any
) -> tuple[float, bool]:
    """What ``_priced_until_september`` priced ``held``'s contract at, and
    whether the entry's own card stood in for it."""
    row = await _priced_until_september(hass, held, **kwargs)
    assert row.cost is not None
    return row.cost, row.stand_in


async def _priced_until_september(
    hass: HomeAssistant,
    held: dict[str, Any],
    *,
    own: Any,
    published: Any = None,
    before: tuple[dict[str, Any], ...] = (),
    until: str = "2026-09-01",
    in_september: float = 10.0,
) -> PricedPeriod:
    """``held``'s contract from 1 January 2026 to the day before ``until`` at
    10 kWh a day, ``in_september`` in that month.
    ``published`` is the card its supplier has today, None where none is left
    anywhere and the entry's ``own`` stands in, and ``before`` the switches
    recorded before the one that ended it."""
    entry = make_entry(
        consumption_kwh="sensor.cons",
        contract_start_date=until,
        previous_contracts=[
            *before,
            {"until": until, "data": {**held, "consumption_kwh": "sensor.cons"}},
        ],
    )

    async def _daily(_h: Any, eid: str, start: date, end: date) -> dict[date, float]:
        if eid != "sensor.cons":
            return {}
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        return {day: in_september if day.month == 9 else 10.0 for day in days}

    async def _in_hand(*args: Any, **_kwargs: Any) -> Any:
        """No card of the signing month is kept: the one in hand."""
        return args[6]

    coordinator = SimpleNamespace(
        _snapshot=own,
        entry=entry,
        _historical_spots={},
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights={},
        _billed_peak_kw=lambda: 0.0,
    )
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch.object(
            period_cards,
            "_current_card",
            AsyncMock(
                return_value=(published and ArchivedCard(published, False), False)
            ),
        ),
        patch.object(
            period_cards,
            "_latest_archived_card",
            AsyncMock(return_value=(None, False)),
        ),
        patch.object(ytd_cost, "signing_month_snapshot", new=_in_hand),
        patch.object(month_credit, "signing_month_snapshot", new=_in_hand),
    ):
        rows = await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24)),
            month_start=date(2026, 9, 1),
        )
    return rows[0]


@pytest.mark.parametrize(
    ("energy", "months", "published", "gap", "short"),
    [
        (FixedRates(single=0.30), range(1, 9), True, "", False),
        # April on another month's card, and every month on the card of the
        # contract that came after.
        (FixedRates(single=0.30), {1, 2, 3, 5, 6, 7, 8}, True, "card", False),
        (FixedRates(single=0.30), (), False, "card", False),
        # At the rate its card prints, and with no price for any hour.
        (
            VariableRates(
                current=0.15, formula_factor=1.1, formula_base=0.02, month_indexed=True
            ),
            range(1, 9),
            True,
            "index",
            False,
        ),
        (DynamicRates(factor=1.0, base=0.01), range(1, 9), True, "index", True),
    ],
)
async def test_an_earlier_contract_says_what_its_bill_lacks(
    hass: HomeAssistant,
    freezer: Any,
    energy: Any,
    months: Any,
    published: bool,
    gap: str,
    short: bool,
) -> None:
    """The comparison adds it to the household's own year, where it stood
    unsaid: a contract with cards from May on was billed on them from January."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held("eneco", "power_flex", solar_regime="none")
    card = make_snapshot(energy=energy)
    hold_month_cards(hass, "eneco", "power_flex", card, months)

    async def deltas(
        _h: Any, entity_id: str, first: date, last: date, period: str
    ) -> list[tuple[datetime, float]]:
        hours = 1 if period == "hour" else 24
        slot = dt_util.start_of_local_day(first).astimezone(UTC)
        stop = dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC)
        rows = []
        while entity_id == "sensor.cons" and slot < stop:
            rows.append((slot, 0.4 * hours))
            slot += timedelta(hours=hours)
        return rows

    with patch.object(energy_meters, "_recorder_deltas", new=deltas):
        row = await _priced_until_september(
            hass, held, own=card, published=card if published else None
        )
    assert (row.gap, row.short, row.stand_in) == (gap, short, not published)
    assert row.cost


async def test_a_stand_in_card_grants_the_old_contract_no_credit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The entry's own card stands in for a supplier with no card and no
    archive (DATS 24 today), and it was walked with the OLD contract's start
    date, so the old contract was credited whatever the current card grants a
    new customer: 259 EUR of Mega ristourne on a DATS 24 year, plus the
    first-year feed-in bonus. Nor is it owed what the current card takes off
    for a customer it keeps. The stand-in prices the days, not the offer."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held("dats24", "dats24_groen_variabel", contract_start_date="2025-04-01")
    plain = make_snapshot(energy=FixedRates(single=0.30))
    without = await _cost_until_september(hass, held, own=plain)
    assert without[1]
    for offer in (
        {"welcome_credit_eur": 200.0, "welcome_credit_after_months": 12},
        {"loyalty_discounts": (LoyaltyDiscount(after_months=12, pct_of_energy=0.05),)},
    ):
        own = dataclasses.replace(plain, **offer)
        assert await _cost_until_september(hass, held, own=own) == without


@pytest.mark.parametrize(
    ("regime", "credited"),
    [
        # The year's 250 EUR by the day.
        ("none", 250.0 * 20 / 365),
        # What September charged for its energy and the standing charge.
        ("compensation", 20 * 2.0 * 0.10 + 20.0 * 20 / 365),
    ],
)
async def test_the_month_of_a_switch_takes_its_share_of_the_old_credit(
    hass: HomeAssistant, freezer: Any, regime: str, credited: float
) -> None:
    """A contract left on 21 September whose card holds its credit to what it
    charged. The month took the credit capped on those twenty days, 5,10 EUR,
    where the year had credited 13,70 over them, so the month of a switch read
    8,60 EUR more than the year rose by. Under compensation the month keeps
    the credit of its own netted window, as the entry's own contract does."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held(
        "eneco", "power_fix", solar_regime=regime, contract_start_date="2026-07-10"
    )
    plain = make_snapshot(energy=FixedRates(single=0.10, yearly_fixed_fee=20.0))
    card = dataclasses.replace(
        plain, welcome_credit_eur=250.0, welcome_credit_lump_capped=True
    )
    until_september, _ = await _cost_until_september(
        hass, held, own=None, published=card
    )
    left, bare = [
        await _priced_until_september(
            hass, held, own=None, published=each, until="2026-09-21", in_september=2.0
        )
        for each in (card, plain)
    ]
    assert left.cost is not None and left.month_cost is not None
    assert bare.month_cost is not None
    assert bare.month_cost - left.month_cost == pytest.approx(credited)
    if regime == "none":
        assert left.month_cost == pytest.approx(left.cost - until_september)


@pytest.mark.parametrize("renewed", [True, False])
@pytest.mark.parametrize("direct_debit", [True, False, None])
async def test_an_earlier_contract_keeps_its_own_loyalty_discount(
    hass: HomeAssistant, freezer: Any, direct_debit: bool | None, renewed: bool
) -> None:
    """A contract left during the year is owed what its own card takes off, on
    its own answer and from the day the household became its customer: 5 % of
    the energy to 31 March, 10 % from the second anniversary on, whether or not
    its renewal in between was recorded as a switch. One left before anything
    asked how it was paid is owed none."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held("luminus", "luminus_comfy", contract_start_date="2024-04-01")
    if direct_debit is not None:
        held["direct_debit"] = direct_debit
    before: tuple[dict[str, Any], ...] = ()
    if renewed:
        before = ({"until": "2025-04-01", "data": held},)
        held = {**held, "contract_start_date": "2025-04-01"}
    plain = make_snapshot(
        supplier="luminus", contract="luminus_comfy", energy=FixedRates(single=0.30)
    )
    clauses = (
        LoyaltyDiscount(after_months=12, pct_of_energy=0.05),
        LoyaltyDiscount(after_months=24, pct_of_energy=0.10),
    )
    loyal = dataclasses.replace(plain, loyalty_discounts=clauses)
    without, stood_in = await _cost_until_september(
        hass, held, own=None, published=plain, before=before
    )
    assert not stood_in
    cost, _ = await _cost_until_september(
        hass, held, own=None, published=loyal, before=before
    )
    owed = 10.0 * 0.30 * (90 * 0.05 + 153 * 0.10) if direct_debit else 0.0
    assert without - cost == pytest.approx(owed)


async def test_an_old_card_published_as_page_images_prices_on_the_archive_reading(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Ecofix publishes its cards as page images, so every fetch of an earlier
    Ecofix contract's card raised and the period was priced on the NEW
    supplier's card, every day. The live tick and the compare page price such
    a card on the archive's OCR reading, and so does an earlier contract."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    ocr_card = make_snapshot(
        supplier="ecofix", contract="ecofix_flexy", energy=FixedRates(single=0.15)
    )
    coordinator = SimpleNamespace(
        _snapshot=make_snapshot(energy=FixedRates(single=0.25)),
        entry=make_entry(),
        _billed_peak_kw=lambda: 0.0,
    )
    period = ContractPeriod(
        date(2026, 1, 1), date(2026, 7, 31), _held("ecofix", "ecofix_flexy")
    )

    async def images(*_a: Any) -> Any:
        raise CardNotReadableError("Ecofix card has no text layer")

    asked: list[date] = []

    async def archive(*args: Any) -> ArchivedCard:
        asked.append(args[4])
        return ArchivedCard(snapshot=ocr_card, read_by_ocr=True)

    async def cost(*args: Any, **_k: Any) -> float:
        return round(args[3].energy.single * 2000, 2)

    ecofix = dataclasses.replace(EXTRACTORS["ecofix"], fetch=images)
    with (
        patch.object(period_cards, "get_extractor", lambda _id: ecofix),
        patch.object(snapshot_months, "_archived_card_from_github", new=archive),
        patch.object(contract_periods, "_compute_current_year_cost", new=cost),
    ):
        rows = await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            [period],
            month_start=date(2026, 9, 1),
        )
    assert asked[0] == date(2026, 9, 1)
    assert (rows[0].cost, rows[0].stand_in, rows[0].read_by_ocr) == (300.0, False, True)
    priced = PricedPeriods(
        key=periods_key([period]),
        day=date(2026, 9, 24),
        month=date(2026, 9, 1),
        rows=(rows[0],),
    )
    assert previous_rows(priced, [period])[0]["card_read_by_ocr"] is True
    assert priced_from_dict(priced_to_dict(priced)) == priced


async def test_an_earlier_contract_s_month_keeps_the_index_its_card_names(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Luminus BasicFlex left the profile-weighted Belpex on its November 2026
    card. The earlier contract was asked for the profile its last card names,
    none, so its October billed on the plain mean where the same contract
    kept bills it weighted. The month's card may not have been read yet."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    plain = SpotMonthlyRates(factor=1.0, base=0.0)
    weighted = dataclasses.replace(plain, rlp_indexed=True, rlp_blend="columns")
    card = make_snapshot(energy=plain)
    curves = {"distinct": _profile(1.0, 1.0), "columns": _profile(0.5, 1.5)}
    coordinator = SimpleNamespace(
        _snapshot=card,
        _historical_spots={datetime(2026, 10, 1, tzinfo=UTC): 0.1},
        _rlp_weights=curves["distinct"],
        rlp_weights_for_blend=curves.get,
        entry=make_entry(),
        _billed_peak_kw=lambda: 0.0,
    )
    old = _held("luminus", "luminus_basicflex", api_key="k", card_archive=False)
    period = ContractPeriod(date(2026, 1, 1), date(2026, 12, 9), old)

    async def for_month(_s: Any, _c: str, _r: str, month: date) -> Any:
        return make_snapshot(energy=weighted if month.month == 10 else plain)

    luminus = dataclasses.replace(
        EXTRACTORS["luminus"],
        fetch=AsyncMock(return_value=card),
        fetch_for_month=for_month,
        settle_month=None,
    )
    walk = AsyncMock(return_value=100.0)
    with (
        patch.object(period_cards, "get_extractor", lambda _id: luminus),
        patch.object(contract_periods, "_compute_current_year_cost", walk),
    ):
        await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            [period],
            month_start=date(2026, 12, 1),
        )
    assert walk.await_count == 2
    for call in walk.await_args_list:
        assert call.kwargs["rlp_index_weights"] is curves["columns"]


async def test_a_flemish_pricing_is_redone_when_the_billed_peak_moves(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The earlier contracts' capacity term is priced on the billed peak. It
    stood for the day, so a peak that moved restated the entry's own days on
    the next tick and the old contract's only at the next day's pricing,
    then stepped. The pricing stands only on the peak it was priced on, and
    on each closed month's own (#203); a Walloon one carries no peak and is
    not redone."""
    freezer.move_to("2026-10-14 23:30:00+02:00")
    today = date(2026, 10, 14)
    flemish: dict[str, Any] = {"region": "flanders", "dso": "fluvius_imewo"}
    entry = make_entry(
        **flemish,
        previous_contracts=[
            {"until": "2026-03-01", "data": _held("eneco", "power_fix", **flemish)}
        ],
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    periods = previous_periods(entry.data, date(2026, 1, 1), today)
    row = PricedPeriod(
        start=date(2026, 1, 1),
        end=date(2026, 2, 28),
        supplier="eneco",
        contract="power_fix",
        cost=180.0,
        month_cost=None,
        stand_in=False,
    )
    peak = 3.1
    coord._billed_peak_kw = lambda: peak  # type: ignore[method-assign]
    pricing = AsyncMock(return_value=[row])
    with patch(f"{_COSTS}.price_previous_periods", pricing):
        coord._schedule_previous_pricing(periods, today)
        assert coord._previous_pricing is not None
        await coord._previous_pricing
        assert coord._previous_priced is not None
        # The same peak: the day's pricing stands.
        coord._schedule_previous_pricing(periods, today)
        assert pricing.await_count == 1
        # A higher one minutes later is priced at once.
        freezer.tick(timedelta(minutes=5))
        peak = 3.4
        coord._schedule_previous_pricing(periods, today)
        assert coord._previous_pricing is not None
        await coord._previous_pricing
        assert pricing.await_count == 2
        # A month's own mean moving, at a rollover, is priced again too.
        coord._billed_peaks_by_month = lambda: {"2026-09-01": 3.9}  # type: ignore[method-assign]
        coord._schedule_previous_pricing(periods, today)
        assert coord._previous_pricing is not None
        await coord._previous_pricing
        assert pricing.await_count == 3
    assert coord._previous_priced.peak_kw == 3.4
    assert coord._previous_priced.monthly_peaks == (("2026-09-01", 3.9),)
    # Stored and read back with it; a blob from before it reads no peak.
    stored = priced_to_dict(coord._previous_priced)
    assert priced_from_dict(stored) == coord._previous_priced
    del stored["peak_kw"], stored["monthly_peaks"]
    restored = priced_from_dict(stored)
    assert restored is not None and restored.peak_kw == 0.0
    assert restored.monthly_peaks == ()
    # An earlier contract on an analog meter is billed the minimum whatever
    # the months hold, so they are not watched and a rising peak reprices
    # nothing (#203).
    analog = make_entry(
        **flemish,
        previous_contracts=[
            {
                "until": "2026-03-01",
                "data": _held("eneco", "power_fix", analog_meter=True, **flemish),
            }
        ],
    )
    analog.add_to_hass(hass)
    held = BePricesCoordinator(hass, analog)
    held._billed_peaks_by_month = lambda: {"2026-09-01": 3.9}  # type: ignore[method-assign]
    analog_periods = previous_periods(analog.data, date(2026, 1, 1), today)
    assert held._previous_monthly_peaks(analog_periods) == ()
    assert coord._previous_monthly_peaks(periods) == (("2026-09-01", 3.9),)
    # Outside Flanders the peak prices nothing and is not watched.
    walloon = make_entry(
        previous_contracts=[
            {"until": "2026-03-01", "data": _held("eneco", "power_fix")}
        ]
    )
    walloon.add_to_hass(hass)
    other = BePricesCoordinator(hass, walloon)
    other._billed_peak_kw = lambda: peak  # type: ignore[method-assign]
    assert (
        other._previous_peak_kw(previous_periods(walloon.data, date(2026, 1, 1), today))
        == 0.0
    )


async def test_a_stand_in_keeps_the_pricing_on_its_own_cards_and_is_asked_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """One timeout on the old supplier's site priced the period on the new
    supplier's card, and that was kept for the whole day and written over
    yesterday's pricing on its own cards in the store."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        previous_contracts=[
            {
                "until": "2026-08-01",
                "data": _held("totalenergies", "totalenergies_electricite_fixe"),
            }
        ]
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.25))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    today = date(2026, 9, 24)
    periods = previous_periods(entry.data, date(2026, 1, 1), today)
    own = PricedPeriod(
        start=date(2026, 1, 1),
        end=date(2026, 7, 31),
        supplier="totalenergies",
        contract="totalenergies_electricite_fixe",
        cost=300.0,
        month_cost=None,
        stand_in=False,
    )
    stand_in = PricedPeriod(
        **{**own.__dict__, "cost": 500.0, "stand_in": True, "read_failed": True}
    )
    # Yesterday's pricing, as the store restores it after a restart.
    coord._previous_priced = PricedPeriods(
        key=periods_key(periods),
        day=date(2026, 9, 23),
        month=date(2026, 9, 1),
        rows=(own,),
    )
    with patch(f"{_COSTS}.price_previous_periods", AsyncMock(return_value=[stand_in])):
        coord._schedule_previous_pricing(periods, today)
        assert coord._previous_pricing is not None
        await coord._previous_pricing
    assert coord._previous_priced.rows == (own,)
    assert coord._previous_priced.day == today
    # With nothing better to keep, the stand-in is served, and asked again on
    # the next hourly tick rather than kept for the day.
    coord._previous_priced = PricedPeriods(
        key=periods_key(periods), day=today, month=date(2026, 9, 1), rows=(stand_in,)
    )
    coord._previous_pricing = None
    coord._previous_tried = None
    priced_again = AsyncMock()
    coord._price_previous = priced_again  # type: ignore[method-assign]
    coord._schedule_previous_pricing(periods, today)
    assert coord._previous_pricing is not None
    await coord._previous_pricing
    priced_again.assert_awaited_once()


async def test_a_pricing_the_recorder_did_not_answer_keeps_the_one_before(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A busy recorder answers each read with nothing, which priced the
    earlier contract at its fees alone and passed for settled: kept for the
    day and in the store over the good pricing before it, a contract left on
    1 July read 130,36 EUR where it cost 602,79, and the year 472 EUR low until
    the next day. The pricing before it is served, and the next tick asks again
    once the wait has passed, as it does for a stand-in."""
    from custom_components.be_electricity_prices import energy_meters

    freezer.move_to("2026-10-24 00:30:00+02:00")
    entry = make_entry(
        previous_contracts=[
            {
                "until": "2026-07-01",
                "data": _held("totalenergies", "totalenergies_electricite_fixe"),
            }
        ]
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.25))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    today = date(2026, 10, 24)
    periods = previous_periods(entry.data, date(2026, 1, 1), today)
    good = PricedPeriod(
        start=date(2026, 1, 1),
        end=date(2026, 6, 30),
        supplier="totalenergies",
        contract="totalenergies_electricite_fixe",
        cost=602.79,
        month_cost=None,
        stand_in=False,
    )
    fees_only = dataclasses.replace(good, cost=130.36)
    yesterday = PricedPeriods(
        key=periods_key(periods),
        day=date(2026, 10, 23),
        month=date(2026, 10, 1),
        rows=(good,),
    )
    coord._previous_priced = yesterday

    async def busy(*_a: Any, **_k: Any) -> list[PricedPeriod]:
        energy_meters._note_failed_read("sensor.cons")
        return [fees_only]

    with patch(f"{_COSTS}.price_previous_periods", new=busy):
        coord._schedule_previous_pricing(periods, today)
        assert coord._previous_pricing is not None
        await coord._previous_pricing
    assert coord._previous_priced is yesterday
    coord.async_request_refresh.assert_not_awaited()
    # The next tick within the wait does not ask again; the one after it does,
    # and keeps what the recorder answered.
    answered = AsyncMock(return_value=[good])
    with patch(f"{_COSTS}.price_previous_periods", new=answered):
        freezer.move_to("2026-10-24 01:00:00+02:00")
        coord._schedule_previous_pricing(periods, today)
        answered.assert_not_awaited()
        freezer.move_to("2026-10-24 01:30:00+02:00")
        coord._schedule_previous_pricing(periods, today)
        assert coord._previous_pricing is not None
        await coord._previous_pricing
    assert coord._previous_priced.day == today
    assert coord._previous_priced.rows == (good,)
    # With no pricing before it, the year stays unknown rather than short.
    coord._previous_priced = None
    coord._previous_tried = None
    with patch(f"{_COSTS}.price_previous_periods", new=busy):
        coord._schedule_previous_pricing(periods, today)
        assert coord._previous_pricing is not None
        await coord._previous_pricing
    assert coord._previous_priced is None


async def test_a_stand_in_for_cards_no_archive_kept_is_priced_once_a_day(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A supplier that dropped the product and whose cards no archive kept
    cannot be priced on its own cards within the hour, and the stand-in was
    fetched and walked again every 50 minutes, for good. It settles for the
    day as the live sensor bills it, and still gives way to a pricing on its
    own cards."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        previous_contracts=[
            {
                "until": "2026-08-01",
                "data": _held("totalenergies", "totalenergies_electricite_fixe"),
            }
        ]
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.25))
    coord.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    today = date(2026, 9, 24)
    periods = previous_periods(entry.data, date(2026, 1, 1), today)
    stand_in = PricedPeriod(
        start=date(2026, 1, 1),
        end=date(2026, 7, 31),
        supplier="totalenergies",
        contract="totalenergies_electricite_fixe",
        cost=500.0,
        month_cost=None,
        stand_in=True,
    )
    priced = AsyncMock(return_value=[stand_in])
    with patch(f"{_COSTS}.price_previous_periods", priced):
        coord._schedule_previous_pricing(periods, today)
        assert coord._previous_pricing is not None
        await coord._previous_pricing
        assert coord._previous_priced is not None
        assert coord._previous_priced.rows == (stand_in,)
        freezer.tick(timedelta(hours=1))
        coord._schedule_previous_pricing(periods, today)
        await coord._previous_pricing
        assert priced.await_count == 1
    own = PricedPeriod(**{**stand_in.__dict__, "cost": 300.0, "stand_in": False})
    assert keep_settled(
        PricedPeriods(key=periods_key(periods), day=today, month=today, rows=(own,)),
        periods_key(periods),
        [stand_in],
    ) == (own,)


async def test_the_backfill_bills_a_stand_in_as_the_live_sensor_does(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An earlier contract none of whose cards any archive kept was left out
    of the price series, the running bill with it, on every run: the anchor
    probe never found its row, so each restart ran the whole year again, and
    the cost series was never imported. Its days bill on the stand-in the live
    sensor shows, and the response says so. A read that failed just now is
    not a stand-in: the live sensor keeps what it last priced on the period's
    own cards, so those days are left out of every run, a service call's too,
    and the running bill is imported whole all the same."""
    freezer.move_to("2026-05-02 12:00:00+02:00")
    held = _held("totalenergies", "totalenergies_electricite_fixe", solar_regime="none")
    entry = make_entry(
        solar_regime="none", previous_contracts=[{"until": "2026-05-01", "data": held}]
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    ids = {
        key: registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_{key}",
            suggested_object_id=f"switch_{key}",
            config_entry=entry,
        ).entity_id
        for key in ("current_price", "current_year_cost")
    }
    card = make_snapshot(energy=FixedRates(single=0.25))
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=card,
        _session=None,
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
        _ensure_previous_spots=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
        _spot_prune_holds=0,
    )
    entry.runtime_data = coordinator
    proxy: Any = _QuoteEntry(data=held, runtime_data=coordinator)
    captured: dict[str, list[Any]] = {}

    def fake_import(_h: Any, metadata: Any, stats: Any) -> None:
        captured[metadata["statistic_id"]] = list(stats)

    instance = make_recorder()

    async def run(
        read_failed: bool, retry_later: bool, older: date | None = None
    ) -> dict[str, Any]:
        captured.clear()
        with (
            patch.object(bf, "BePricesCoordinator", SimpleNamespace),
            patch.object(
                backfill_window,
                "period_card",
                AsyncMock(
                    return_value=period_cards.PeriodCard(
                        proxy,
                        make_stub_extractor(),
                        card,
                        stand_in=True,
                        read_failed=read_failed,
                        older=older,
                    )
                ),
            ),
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                new=fake_import,
            ),
            patch(
                "homeassistant.components.recorder.get_instance", return_value=instance
            ),
        ):
            return await bf.backfill_range(
                hass,
                entry,
                datetime(2026, 4, 30, tzinfo=dt_util.get_default_time_zone()),
                datetime(2026, 5, 2, tzinfo=dt_util.get_default_time_zone()),
                retry_later=retry_later,
            )

    def days() -> set[date]:
        return {
            dt_util.as_local(r["start"]).date() for r in captured[ids["current_price"]]
        }

    # A lasting stand-in is imported at once, on either path.
    for retry_later in (False, True):
        result = await run(False, retry_later)
        assert days() == {date(2026, 4, 30), date(2026, 5, 1)}
        assert captured[ids["current_year_cost"]]
        assert result["stand_in"] == [
            "2026-01-01..2026-04-30: no card of the totalenergies contract held"
            " then could be read, billed on today's card"
        ]
        assert "retry" not in result
        assert "skipped" not in result
    result = await run(False, False, date(2025, 12, 1))
    assert days() == {date(2026, 4, 30), date(2026, 5, 1)}
    assert result["stand_in"][0].endswith("billed on its 2025-12 card")
    # A read that failed just now waits for a later run on either path, and a
    # service call is told to call again.
    for retry_later in (False, True):
        result = await run(True, retry_later)
        assert days() == {date(2026, 5, 1)}
        assert captured[ids["current_year_cost"]]
        assert "totalenergies" in result["retry"][0]
        assert ("call the service again" in result["retry"][0]) is not retry_later
        assert "billed on" not in result["retry"][0]
        assert "stand_in" not in result


@pytest.mark.parametrize(
    "kept", [{"api_key": "OLDKEY"}, {"keyless_spots": True}], ids=["key", "keyless"]
)
async def test_the_backfill_fetches_the_day_ahead_on_the_source_an_old_contract_kept(
    hass: HomeAssistant, freezer: Any, caplog: Any, kept: dict[str, Any]
) -> None:
    """A household left a dynamic contract for a fixed one and typed no key on
    it. The day's pricing of the old contract fetched the day-ahead with the
    key kept with it, and a restart drops that from the cache for an entry with
    no source of its own: a backfill then imported the old contract's days
    without their energy. The rows are those of an entry holding the source
    itself, and a window after the switch asks for nothing."""
    freezer.move_to("2026-05-02 12:00:00+02:00")
    caplog.set_level(logging.DEBUG)
    zone = dt_util.get_default_time_zone()
    held = _held("engie", "engie_dynamic", meter="dynamic", solar_regime="none", **kept)
    own = make_snapshot(energy=FixedRates(single=0.25))
    old_card = make_snapshot(energy=DynamicRates(factor=1.1, base=0.02))
    asked: list[tuple[str, date, date]] = []

    def answers(source: str) -> Any:
        async def _fetch(
            client: Any, start: datetime, end: datetime, **_k: Any
        ) -> dict[datetime, float]:
            asked.append(
                (
                    source or client._api_key,
                    dt_util.as_local(start).date(),
                    dt_util.as_local(end).date(),
                )
            )
            hours = (end - start) // timedelta(hours=1)
            slots = [start + timedelta(hours=n) for n in range(hours)]
            return {slot: 0.05 + slot.day / 1e3 + slot.hour / 1e4 for slot in slots}

        return _fetch

    async def drawn(
        _h: Any, entity_id: str, first: date, last: date
    ) -> dict[datetime, float]:
        if entity_id != "sensor.cons_total":
            return {}
        start = dt_util.start_of_local_day(first).astimezone(UTC)
        hours = ((last - first).days + 1) * 24
        return {start + timedelta(hours=n): 0.4 for n in range(hours)}

    async def rows_of(first: date, **source: Any) -> dict[str, list[Any]]:
        entry = make_entry(
            solar_regime="none",
            consumption_kwh="sensor.cons_total",
            previous_contracts=[
                {
                    "until": "2026-05-01",
                    "data": {**held, "consumption_kwh": "sensor.cons_total"},
                }
            ],
            **source,
        )
        entry.add_to_hass(hass)
        registry = er.async_get(hass)
        ids = {
            registry.async_get_or_create(
                "sensor", DOMAIN, f"{entry.entry_id}_{key}", config_entry=entry
            ).entity_id: key
            for key in ("current_price", "current_year_cost")
        }
        coord = BePricesCoordinator(hass, entry)
        coord._snapshot = own
        entry.runtime_data = coord
        proxy: Any = _QuoteEntry(
            data=dict(previous_periods(entry.data, date(2026, 1, 1), first)[0].data),
            runtime_data=coord,
        )
        captured: dict[str, list[Any]] = {}

        def fake_import(_h: Any, metadata: Any, stats: Any) -> None:
            captured[ids[metadata["statistic_id"]]] = [
                (r["start"], r.get("mean", r.get("sum"))) for r in stats
            ]

        found = period_cards.PeriodCard(proxy, make_stub_extractor(), old_card)
        with (
            patch.object(energy_meters, "_recorder_hourly_kwh", new=drawn),
            patch.object(backfill_window, "period_card", AsyncMock(return_value=found)),
            patch.object(
                backfill_window, "get_extractor", lambda _s: make_stub_extractor()
            ),
            patch(f"{_SPOTS}.EntsoeClient.fetch_day_ahead", new=answers("")),
            patch(f"{_API}.EnergyChartsClient.fetch_day_ahead", new=answers("keyless")),
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                new=fake_import,
            ),
            patch(
                "homeassistant.components.recorder.get_instance",
                return_value=make_recorder(),
            ),
        ):
            await bf.backfill_range(
                hass,
                entry,
                datetime.combine(first, datetime.min.time(), zone),
                datetime(2026, 5, 2, tzinfo=zone),
                prices_only=first == date(2026, 5, 1),
            )
        return captured

    on_its_own = await rows_of(date(2026, 1, 1), api_key="NEWKEY")
    assert {source for source, *_days in asked} == {"NEWKEY"}
    asked.clear()
    assert await rows_of(date(2026, 1, 1)) == on_its_own
    assert {source for source, *_days in asked} == {kept.get("api_key", "keyless")}
    assert min(first for _source, first, _last in asked) == date(2026, 1, 1)
    # Each hour the old contract supplied is priced at its own spot.
    assert len(on_its_own["current_price"]) == (31 + 28 + 31 + 30 + 1) * 24 - 1
    asked.clear()
    assert await rows_of(date(2026, 5, 1))
    assert not asked
    assert "OLDKEY" not in caplog.text


async def test_the_automatic_backfill_imports_the_year_once(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An earlier contract whose product is gone and whose cards no archive
    kept, and closed months the card archive cannot serve (GitHub unreachable
    from the house for a while). The cost series was never imported, and
    since the price series had no row at 1 January either, every restart ran
    the whole year twice. One run, a second once the archive answers again
    for the failed reads, and the year is in, as the live sensor bills it."""
    freezer.move_to("2026-09-26 12:00:00+02:00")
    held = _held("totalenergies", "totalenergies_pixel", solar_regime="none")
    entry = make_entry(
        solar_regime="none", previous_contracts=[{"until": "2026-07-01", "data": held}]
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    ids = {
        key: registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_{key}",
            suggested_object_id=f"switch_{key}",
            config_entry=entry,
        ).entity_id
        for key in ("current_price", "current_year_cost")
    }
    entry.runtime_data = SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=make_snapshot(energy=FixedRates(single=0.25)),
        _session=None,
        _historical_spots={},
        _historical_spot_quarters={},
        _ensure_historical_spots=AsyncMock(),
        _ensure_previous_spots=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
        _spot_prune_holds=0,
        _backfill_retry_from=None,
        _save_persistent=AsyncMock(),
    )

    async def gone(*_a: Any) -> Any:
        raise ExtractorError("HTTP 404 fetching the totalenergies card")

    up = False

    async def blocked(_session: Any, supplier: str, *_a: Any) -> Any:
        if not up:
            raise aiohttp.ClientConnectionError("Cannot connect to host")
        if supplier == "totalenergies":
            return None
        return ArchivedCard(
            snapshot=make_snapshot(energy=FixedRates(single=0.2)), read_by_ocr=False
        )

    real_sleep = asyncio.sleep

    async def answers_again(delay: float, *args: Any) -> None:
        # The retry's wait, past the half hour a failed month read is kept;
        # the day-by-day turns the passes hand the loop still pass.
        nonlocal up
        if delay < 60:
            await real_sleep(delay, *args)
            return
        up = True
        freezer.tick(timedelta(hours=1))

    extractors = {
        "totalenergies": dataclasses.replace(EXTRACTORS["totalenergies"], fetch=gone),
        "eneco": dataclasses.replace(
            EXTRACTORS["eneco"], fetch_for_month=AsyncMock(return_value=None)
        ),
    }
    store: dict[str, list[Any]] = {}

    def fake_import(_h: Any, metadata: Any, stats: Any) -> None:
        store.setdefault(metadata["statistic_id"], []).extend(stats)

    async def executor(
        _fn: Any, _h: Any, start: Any, end: Any, sids: Any, *_r: Any
    ) -> Any:
        sid = next(iter(sids))
        return {sid: [r for r in store.get(sid, []) if start <= r["start"] < end]}

    instance = make_recorder(executor)
    runs = AsyncMock(side_effect=bf.backfill_range)
    with (
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch.object(period_cards, "get_extractor", extractors.__getitem__),
        patch.object(backfill_window, "get_extractor", extractors.__getitem__),
        patch.object(snapshot_months, "_archived_card_from_github", new=blocked),
        patch.object(bf.asyncio, "sleep", answers_again),
        patch.object(bf, "backfill_range", runs),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        result = await bf.backfill_if_missing(hass, entry)
        assert runs.await_count == 2
        for _restart in range(2):
            assert await bf.backfill_if_missing(hass, entry) is None
    assert runs.await_count == 2
    assert result is not None
    assert "retry" not in result
    assert "totalenergies" in " ".join(result["stand_in"])
    days = {dt_util.as_local(r["start"]).date() for r in store[ids["current_price"]]}
    assert min(days) == date(2026, 1, 1)
    assert len(days) == (date(2026, 9, 26) - date(2026, 1, 1)).days + 1
    assert store[ids["current_year_cost"]]


async def test_a_stand_in_says_whether_a_read_failed_or_the_cards_are_gone(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A timeout on the old supplier's site may clear within the hour; a card
    withdrawn with no archive holding any month of the period never will."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    period = ContractPeriod(
        date(2026, 1, 1),
        date(2026, 6, 30),
        _held("totalenergies", "totalenergies_pixel"),
    )
    coordinator = SimpleNamespace(_snapshot=make_snapshot(), entry=make_entry())

    async def answer(message: str) -> tuple[bool, bool]:
        async def fetch(*_a: Any) -> Any:
            raise ExtractorError(message)

        te = dataclasses.replace(EXTRACTORS["totalenergies"], fetch=fetch)
        with patch.object(period_cards, "get_extractor", lambda _id: te):
            got = await contract_periods.period_card(
                hass,
                None,  # type: ignore[arg-type]
                coordinator,
                period,
            )
        return got.stand_in, got.read_failed

    assert await answer("network error fetching the card: timeout") == (True, True)
    assert await answer("HTTP 404 fetching the card") == (True, False)


@pytest.mark.parametrize("fails", [False, True])
async def test_an_earlier_contract_whose_signing_card_was_not_read_is_asked_again(
    hass: HomeAssistant, freezer: Any, fails: bool
) -> None:
    """An earlier fixed contract signed on November 2025's card, held until
    February. Where that card's read fails just now, the walk bills January
    on its own card until it works: the row says the read failed, so it is
    not kept for the day nor over a pricing on the signing card."""
    freezer.move_to("2026-03-20 12:00:00+01:00")
    card = make_snapshot(energy=FixedRates(single=0.30))

    async def fetch_for_month(_s: Any, _c: str, _r: str, month: date) -> Any:
        if month == date(2025, 11, 1):
            if fails:
                raise ExtractorError("network error fetching the card: timeout")
            return dataclasses.replace(card, energy=FixedRates(single=0.20))
        return card

    extractor = dataclasses.replace(
        make_stub_extractor(), fetch_for_month=fetch_for_month
    )
    held = _held(
        "eneco",
        "power_fix_one",
        consumption_kwh="sensor.cons",
        card_archive=False,
        tariff_card_date="2025-11-15",
    )
    entry = make_entry(
        contract="power_flex_one",
        consumption_kwh="sensor.cons",
        card_archive=False,
        previous_contracts=[{"until": "2026-02-01", "data": held}],
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(card)
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 3, 20))

    async def period_card(
        _hass: Any, _session: Any, coordinator: Any, period: Any, _o: Any = None
    ) -> Any:
        proxy: Any = _QuoteEntry(data=dict(period.data), runtime_data=coordinator)
        return period_cards.PeriodCard(proxy, extractor, card, raw=card)

    async def daily(_h: Any, _eid: str, start: date, end: date) -> dict[date, float]:
        return {start + timedelta(days=n): 10.0 for n in range((end - start).days + 1)}

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(contract_periods, "period_card", new=period_card),
    ):
        rows = await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coord,
            periods,
            month_start=date(2026, 3, 1),
        )
    assert [(row.read_failed, row.settled) for row in rows] == [(fails, not fails)]


def _withdrawn_mega() -> tuple[Any, Any, Any]:
    """Mega Off-peak Fixed, withdrawn on 30 October 2026 with its address
    gone, the archive holding its October card and no later one, and a
    household whose card is now another supplier's."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    async def gone(*_a: Any, **_k: Any) -> Any:
        raise ExtractorError("HTTP 404 fetching the card")

    async def no_month(*_a: Any, **_k: Any) -> Any:
        return None

    mega = dataclasses.replace(
        EXTRACTORS["mega"], fetch=gone, fetch_for_month=no_month, probe=None
    )
    october = make_snapshot(
        supplier="mega",
        contract="mega_offpeak_fixed",
        energy=FixedRates(single=0.2061),
        publication_label="octobre 2026",
    )

    async def archive(
        _session: Any, _s: str, _c: str, _r: str, month: date
    ) -> ArchivedCard | None:
        if month != date(2026, 10, 1):
            return None
        return ArchivedCard(snapshot=october, read_by_ocr=False)

    own = make_snapshot(
        supplier="engie", contract="engie_easy_fixed", publication_label="own"
    )
    coordinator = SimpleNamespace(_snapshot=own, _snapshot_raw=own, entry=make_entry())
    return mega, archive, coordinator


async def test_an_earlier_contract_on_a_withdrawn_product_bills_its_last_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Once a withdrawn product's address is gone an earlier contract on it
    found no card after its last card month and was priced on the
    household's current card, another supplier's, where the entry's own
    contract on the product is priced on that last card."""
    mega, archive, coordinator = _withdrawn_mega()
    freezer.move_to("2027-02-15 12:00:00+01:00")
    period = ContractPeriod(
        date(2027, 1, 1), date(2027, 1, 31), _held("mega", "mega_offpeak_fixed")
    )
    with (
        patch.object(snapshot_months, "_archived_card_from_github", archive),
        patch.object(period_cards, "get_extractor", lambda _id: mega),
    ):
        got = await period_cards.period_card(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            period,
        )
    assert got.card is not None and got.raw is not None
    assert (got.card.supplier, got.card.publication_label) == ("mega", "octobre 2026")
    assert got.raw.publication_label == "octobre 2026"
    assert not got.stand_in and not got.read_failed


@pytest.mark.parametrize(
    ("live", "december", "months", "want"),
    [
        # Its January card is late, or the product went with the year.
        ("HTTP 404 fetching the card", None, [12, 11], (True, False, 12)),
        # The supplier does not answer: the same card, and asked again.
        ("network error fetching the card", None, [12, 11], (True, True, 12)),
        # December was never captured: the newest there is.
        ("HTTP 404 fetching the card", None, [10], (True, False, 10)),
        # Nothing held: the household's own card, as before.
        ("HTTP 404 fetching the card", None, [], (True, False, None)),
        # The archive does not answer about December: nothing is settled.
        (
            "HTTP 404 fetching the card",
            "network error fetching",
            [11],
            (True, True, None),
        ),
        # It answers with no row: November's, and December is asked again.
        ("HTTP 404 fetching the card", "no card archive row", [11], (True, True, 11)),
        ("HTTP 404 fetching the card", "no card archive row", [], (True, True, None)),
        # A card inside the days is no stand-in.
        ("HTTP 404 fetching the card", None, [1, 12], (False, False, None)),
    ],
)
async def test_an_earlier_contract_with_no_card_of_its_days_bills_its_last_one(
    hass: HomeAssistant,
    freezer: Any,
    live: str,
    december: str | None,
    months: list[int],
    want: tuple[bool, bool, int | None],
) -> None:
    """A contract left on 15 January has that month's card alone inside its
    days. With none to be had they billed on the household's current card,
    another supplier's, though the archive held the contract's December one."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    async def fails(*_a: Any, **_k: Any) -> Any:
        raise ExtractorError(live)

    asked: list[date] = []

    async def archive(
        _session: Any, _s: str, _c: str, _r: str, month: date
    ) -> ArchivedCard | None:
        asked.append(month)
        if month.month == 12 and december is not None:
            raise ExtractorError(f"{december} x")
        if month.month not in months:
            return None
        card = make_snapshot(
            supplier="mega",
            contract="mega_smart_flex",
            energy=VariableRates(current=0.2, index_realised=0.1),
            publication_label=f"{month:%Y-%m}",
        )
        return ArchivedCard(snapshot=card, read_by_ocr=month.month == 10)

    async def no_month(*_a: Any, **_k: Any) -> Any:
        return None

    mega = dataclasses.replace(
        EXTRACTORS["mega"], fetch=fails, fetch_for_month=no_month, probe=None
    )
    own = make_snapshot(
        supplier="engie", contract="engie_easy_fixed", publication_label="own"
    )
    coordinator = SimpleNamespace(_snapshot=own, _snapshot_raw=own, entry=make_entry())
    sheets = AsyncMock()
    freezer.move_to("2027-02-03 12:00:00+01:00")
    period = ContractPeriod(
        date(2027, 1, 1), date(2027, 1, 15), _held("mega", "mega_smart_flex")
    )
    with (
        patch.object(snapshot_months, "_archived_card_from_github", archive),
        patch.object(period_cards, "get_extractor", lambda _id: mega),
        patch.object(period_cards, "ensure_delivery_year_sheet", sheets),
    ):
        got = await period_cards.period_card(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            period,
        )
    # Each month once, back from the period's own.
    assert asked[:2] == [date(2027, 1, 1), date(2026, 12, 1)][: len(asked)]
    stand_in, read_failed, older = want
    assert (got.stand_in, got.read_failed) == (stand_in, read_failed)
    assert got.older == (None if older is None else date(2026, older, 1))
    assert got.card is not None and got.raw is not None
    if stand_in and older is None:
        assert got.card.publication_label == "own"
        return
    label = "2027-01" if older is None else f"2026-{older:02}"
    assert (got.card.supplier, got.raw.publication_label) == ("mega", label)
    assert got.read_by_ocr == (older == 10)
    # The index December settled at is not January's, and January bills the
    # network of its own year.
    assert isinstance(got.raw.energy, VariableRates)
    assert got.raw.energy.index_realised is None
    assert [call.args[3] for call in sheets.await_args_list] == [2027]


@pytest.mark.parametrize(
    ("live", "today", "held", "want"),
    [
        # The supplier took its card down, the archive had read it.
        ("HTTP 404 fetching the card", "2027-01-20", [1, 12], ("2027-01", False)),
        # It does not answer: the same card, and asked again.
        ("network error fetching the card", "2027-01-20", [1, 12], ("2027-01", True)),
        # January's row is not in yet.
        ("HTTP 404 fetching the card", "2027-01-20", [12], ("2026-12", False)),
        # The archive does not answer about it: December's, and asked again.
        ("HTTP 404 fetching the card", "2027-01-20", [-1, 12], ("2026-12", True)),
        # A closed month's row, and never the one of the month that runs.
        ("HTTP 404 fetching the card", "2027-02-03", [2, 1, 12], ("2027-01", False)),
    ],
)
async def test_an_earlier_contract_left_this_month_bills_the_archive_s_card_of_it(
    hass: HomeAssistant,
    freezer: Any,
    live: str,
    today: str,
    held: list[int],
    want: tuple[str, bool],
) -> None:
    """All January the archive was asked for the months behind only, so a
    contract left on the 15th billed its December card with January's there."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    asked: list[date] = []

    async def archive(
        _session: Any, _s: str, _c: str, _r: str, month: date
    ) -> ArchivedCard | None:
        asked.append(month)
        if -month.month in held:
            raise ExtractorError("network error fetching the row")
        if month.month not in held:
            return None
        card = make_snapshot(
            supplier="mega",
            contract="mega_smart_flex",
            energy=VariableRates(current=0.2),
            publication_label=f"{month:%Y-%m}",
        )
        return ArchivedCard(snapshot=card, read_by_ocr=False)

    mega = dataclasses.replace(
        EXTRACTORS["mega"],
        fetch=AsyncMock(side_effect=ExtractorError(live)),
        fetch_for_month=AsyncMock(return_value=None),
        probe=None,
    )
    own = make_snapshot(supplier="engie", contract="engie_easy_fixed")
    coordinator = SimpleNamespace(_snapshot=own, _snapshot_raw=own, entry=make_entry())
    freezer.move_to(f"{today} 12:00:00+01:00")
    with (
        patch.object(snapshot_months, "_archived_card_from_github", archive),
        patch.object(period_cards, "get_extractor", lambda _id: mega),
        patch.object(period_cards, "ensure_delivery_year_sheet", AsyncMock()),
    ):
        got = await period_cards.period_card(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            ContractPeriod(
                date(2027, 1, 1), date(2027, 1, 15), _held("mega", "mega_smart_flex")
            ),
        )
    label, read_failed = want
    assert got.raw is not None and got.raw.publication_label == label
    assert got.read_failed == read_failed
    assert got.stand_in == (label == "2026-12")
    assert got.older == (date(2026, 12, 1) if got.stand_in else None)
    # Each month asked once, and the running one only for a contract left in it.
    assert len(asked) == len(set(asked)) and date(2027, 2, 1) not in asked


async def test_an_earlier_contract_on_an_older_card_says_which(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The row names the month of the card its days were billed on, through a
    restart too, and gives way to a pricing on a card of those days."""
    freezer.move_to("2027-02-03 12:00:00+01:00")
    period = ContractPeriod(
        date(2027, 1, 1), date(2027, 1, 15), _held("mega", "mega_smart_flex")
    )
    card = make_snapshot(energy=FixedRates(single=0.2))
    coordinator = SimpleNamespace(
        _snapshot=card, entry=make_entry(), _billed_peak_kw=lambda: 0.0
    )

    async def price(older: date | None, stand_in: bool) -> PricedPeriod:
        found = period_cards.PeriodCard(
            cast(Any, _QuoteEntry(data=dict(period.data), runtime_data=coordinator)),
            make_stub_extractor(),
            card,
            stand_in=stand_in,
            older=older,
        )
        with (
            patch.object(
                contract_periods, "period_card", AsyncMock(return_value=found)
            ),
            patch.object(
                contract_periods,
                "_compute_current_year_cost",
                AsyncMock(return_value=30.0),
            ),
        ):
            [row] = await contract_periods.price_previous_periods(
                hass,
                None,  # type: ignore[arg-type]
                coordinator,
                [period],
                month_start=date(2027, 2, 1),
            )
        return row

    def said(row: PricedPeriod) -> tuple[Any, Any]:
        priced = _priced([period], row, month=date(2027, 2, 1))
        stored = priced_from_dict(json.loads(json.dumps(priced_to_dict(priced))))
        assert stored == priced
        [shown] = previous_rows(stored, [period])
        return shown["priced_on_card_of"], shown["priced_on_current_card"]

    december = await price(date(2026, 12, 1), True)
    current = await price(None, True)
    january = await price(None, False)
    assert said(december) == ("2026-12", False)
    assert said(current) == (None, True)
    assert said(january) == (None, False)
    # A pricing on the days' own card stands, and one on the contract's
    # December card takes the place of one on another supplier's, the
    # supplier not answering included: a store from before knew no December.
    key = periods_key([period])
    down = dataclasses.replace(december, read_failed=True)
    own_down = dataclasses.replace(january, read_failed=True)
    current_down = dataclasses.replace(current, read_failed=True)
    unpriced = dataclasses.replace(december, cost=None)
    # The archive's December row unreadable for a day, and the walk past it.
    november = dataclasses.replace(december, older_card="2026-11")
    for old, new, kept in (
        (january, december, january),
        (december, january, january),
        (current, december, december),
        (current, down, down),
        (current, own_down, own_down),
        (december, down, december),
        (december, current, december),
        (current, unpriced, current),
        # Nor does a second failure bring another supplier's card back.
        (own_down, current_down, own_down),
        (own_down, unpriced, own_down),
        (down, current_down, down),
        (down, current, down),
        (current_down, current, current),
        (december, november, december),
        (november, december, december),
        (november, current, november),
        (january, november, january),
    ):
        held = _priced([period], old, month=date(2027, 2, 1))
        assert keep_settled(held, key, [new]) == (kept,)


async def test_an_earlier_contract_s_months_after_its_archived_card_bill_their_levies(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An archived card inside the period came back resolved for its own
    month, with no card as parsed to resolve the months after it for, so a
    November no archive holds billed October's excise. It bills November's,
    as the entry's own contract does."""
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _proxy_for_month,
        _resolve_snapshot,
    )

    mega, archive, coordinator = _withdrawn_mega()
    freezer.move_to("2026-12-02 12:00:00+01:00")
    period = ContractPeriod(
        date(2026, 1, 1), date(2026, 11, 30), _held("mega", "mega_offpeak_fixed")
    )
    november = date(2026, 11, 1)
    with (
        patch.object(snapshot_months, "_archived_card_from_github", archive),
        patch.object(period_cards, "get_extractor", lambda _id: mega),
    ):
        got = await period_cards.period_card(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            period,
        )
        proxy, card, raw = got.proxy, got.card, got.raw
        assert card is not None and raw is not None and not got.stand_in
        billed = await snapshot_months._snapshot_for_month(
            hass,
            None,  # type: ignore[arg-type]
            mega,
            "mega_offpeak_fixed",
            "wallonia",
            november,
            card,
            proxy,
            current_raw=raw,
        )
    as_own = _proxy_for_month(proxy, _resolve_snapshot(proxy, raw), raw, november)
    in_october = _resolve_snapshot(proxy, raw, delivery_month=date(2026, 10, 1))
    # The levies moved, or this proves nothing.
    assert in_october.taxes.federal_excise != as_own.taxes.federal_excise
    assert billed.taxes.federal_excise == pytest.approx(as_own.taxes.federal_excise)


async def test_an_archived_card_standing_in_for_later_months_carries_no_settled_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The live card of an earlier Mega Smart Flex contract answers 503 and
    the archive's November card is the newest inside the period. It stood in
    for December with November's settled index, which a month-indexed card
    bills ahead of December's own mean. November still bills on its own row,
    and the period is retried since the live read failed just now."""
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard

    async def blip(*_a: Any, **_k: Any) -> Any:
        raise ExtractorError("HTTP 503 fetching the card")

    async def no_month(*_a: Any, **_k: Any) -> Any:
        return None

    mega = dataclasses.replace(
        EXTRACTORS["mega"], fetch=blip, fetch_for_month=no_month, probe=None
    )
    november = make_snapshot(
        supplier="mega",
        contract="mega_smart_flex",
        energy=VariableRates(
            current=0.2897,
            month_indexed=True,
            formula_factor=1.17607,
            formula_base=0.0101,
            index_realised=0.2378,
            settled_as_stated=True,
        ),
        publication_label="novembre 2026",
    )

    async def archive(
        _session: Any, _s: str, _c: str, _r: str, month: date
    ) -> ArchivedCard | None:
        if month != date(2026, 11, 1):
            return None
        return ArchivedCard(snapshot=november, read_by_ocr=False)

    own = make_snapshot(supplier="engie", contract="engie_easy_fixed")
    coordinator = SimpleNamespace(_snapshot=own, _snapshot_raw=own, entry=make_entry())
    freezer.move_to("2026-12-20 12:00:00+01:00")
    period = ContractPeriod(
        date(2026, 6, 1), date(2026, 12, 10), _held("mega", "mega_smart_flex")
    )
    with (
        patch.object(snapshot_months, "_archived_card_from_github", archive),
        patch.object(period_cards, "get_extractor", lambda _id: mega),
    ):
        got = await period_cards.period_card(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            period,
        )
        proxy, card, raw = got.proxy, got.card, got.raw
        assert card is not None and raw is not None
        assert not got.stand_in and got.read_failed
        walked = {
            month: await snapshot_months._snapshot_for_month(
                hass,
                None,  # type: ignore[arg-type]
                mega,
                "mega_smart_flex",
                "wallonia",
                month,
                card,
                proxy,
                current_raw=raw,
            )
            for month in (date(2026, 11, 1), date(2026, 12, 1))
        }
    own_month = walked[date(2026, 11, 1)].energy
    december = walked[date(2026, 12, 1)].energy
    assert isinstance(raw.energy, VariableRates)
    assert isinstance(own_month, VariableRates)
    assert isinstance(december, VariableRates)
    assert raw.energy.index_realised is None
    assert own_month.index_realised == 0.2378
    assert december.index_realised is None
    assert not december.settled_as_stated


async def test_the_compare_page_adds_the_earlier_contracts_under_its_what_if(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        previous_contracts=[
            {"until": "2026-06-15", "data": _held("engie", "engie_easy_fixed")}
        ]
    )
    period = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    row = PricedPeriod(
        start=date(2026, 1, 1),
        end=date(2026, 6, 14),
        supplier="engie",
        contract="engie_easy_fixed",
        cost=250.0,
        month_cost=None,
        stand_in=False,
    )
    coordinator = SimpleNamespace(
        _previous_priced=_priced(period, row, month=date(2026, 9, 1))
    )
    as_it_is = cast(ConfigEntry, _QuoteEntry(data=entry.data))
    fresh = AsyncMock(return_value=[PricedPeriod(**{**row.__dict__, "cost": 90.0})])
    with patch.object(contract_periods, "price_previous_periods", new=fresh):
        rows = await previous_as_quoted(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            entry,
            as_it_is,
            window_start=date(2026, 1, 1),
            today=date(2026, 9, 24),
        )
        assert [added.cost for added in rows] == [250.0]
        assert fresh.await_count == 0, "the household as it is reads the day's pricing"
        # How it pays, asked on the page for the contract held, is no answer
        # of the ones before.
        what_if = cast(
            ConfigEntry,
            _QuoteEntry(
                data={**entry.data, CONF_SOLAR_REGIME: "none", "direct_debit": True}
            ),
        )
        entry_with_solar = make_entry(
            solar_regime="compensation",
            previous_contracts=entry.data[CONF_PREVIOUS_CONTRACTS],
        )
        rows = await previous_as_quoted(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            entry_with_solar,
            what_if,
            window_start=date(2026, 1, 1),
            today=date(2026, 9, 24),
        )
    assert [added.cost for added in rows] == [90.0]
    assert fresh.await_args is not None
    assert fresh.await_args.kwargs["overrides"] == {CONF_SOLAR_REGIME: "none"}


# The backfill.


@pytest.mark.parametrize(
    ("flemish", "lump", "capped", "owing"),
    [
        (False, 0.0, False, False),
        (True, 0.0, False, False),
        (False, 5.0, False, False),
        (False, 300.0, True, False),
        (False, 0.0, False, True),
        # A credit by the day, held to what the window charged: the charge
        # owed is one it may come off.
        (False, 9000.0, True, True),
    ],
)
async def test_the_backfilled_year_ends_on_what_the_two_contracts_cost_live(
    hass: HomeAssistant, flemish: bool, lump: float, capped: bool, owing: bool
) -> None:
    """Each hour on the contract that supplied it, one running total across the
    switch, and the last row equal to the two live windows added up. In
    Flanders each contract's closed months bill their own means, as both live
    windows do: Fluvius bills the connection's peak, whoever supplied it
    (#203). A credit the old card pays after a year lands on the last day of
    that year in both, on a contract left the day after, and held to what that
    year charged where the card says so. So does what it owes of its standing
    charge for leaving within a term, eighteen months here."""
    area: dict[str, Any] = (
        {"region": "flanders", "dso": "fluvius_antwerpen", "solar_regime": "none"}
        if flemish
        else {}
    )
    dsos = {
        "fluvius_antwerpen": DsoOverlay(
            distribution_single=0.05, transport=0.0, capacity_eur_per_kw_year=52.0
        )
    }
    old_card = make_snapshot(
        energy=DynamicRates(factor=1.2, base=0.03, yearly_fixed_fee=60.0),
        dsos=dsos if flemish else None,
    )
    if lump:
        old_card = dataclasses.replace(
            old_card,
            welcome_credit_eur=lump,
            welcome_credit_kind="pro_rata" if owing else "anniversary",
            welcome_credit_lump_capped=capped,
        )
    if owing:
        old_card = dataclasses.replace(
            old_card,
            supplier="eneco",
            contract="power_fix",
            minimum_fee=MinimumFee(months=18),
        )
    new_card = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=48.0),
        dsos=dsos if flemish else None,
    )
    # The credit by the day's contract ends on the 23-hour day of March.
    switch = date(2026, 3, 30) if owing and lump else date(2026, 2, 15)
    entry = make_entry(
        supplier="ebem",
        contract="ebem_dynamic",
        meter="dynamic",
        api_key="k",
        consumption_kwh="sensor.cons_total",
        previous_contracts=[
            {
                "until": switch.isoformat(),
                "data": _held(
                    "eneco",
                    "power_fix",
                    meter="dynamic",
                    consumption_kwh="sensor.cons_total",
                    contract_start_date="2025-02-15" if lump or owing else None,
                    **area,
                ),
            }
        ],
        **area,
    )
    peak = 4.0 if flemish else 0.0
    peaks = {"2026-01-01": 7.0, "2026-02-01": 6.0} if flemish else {}
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_current_year_cost",
        suggested_object_id="switch_current_year_cost",
        config_entry=entry,
    )
    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    stop = (
        dt_util.start_of_local_day(date(2026, 3, 31)) + timedelta(days=1)
    ).astimezone(UTC)
    hours: list[datetime] = []
    when = start
    while when < stop:
        hours.append(when)
        when += timedelta(hours=1)
    # The year before drew a quarter of what this one does.
    before = [start - timedelta(hours=n) for n in range(1, 330 * 24)]
    spots = {h: 0.06 for h in (*before, *hours)}
    per_hour = {h: 0.1 for h in before} | {h: 0.4 for h in hours}
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=new_card,
        _session=None,
        _historical_spots=dict(spots),
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights={},
        _ensure_historical_spots=AsyncMock(),
        _ensure_spp_weights=AsyncMock(),
        _ensure_rlp_weights=AsyncMock(),
        _billed_peak_kw=lambda: peak,
        _billed_peaks_by_month=lambda: dict(peaks),
    )
    entry.runtime_data = coordinator
    old_entry = cast(
        ConfigEntry,
        _QuoteEntry(
            data=previous_periods(entry.data, date(2026, 1, 1), switch)[0].data,
            runtime_data=coordinator,
        ),
    )

    async def fake_hourly(
        _h: Any, entity_id: str, first: date, last: date
    ) -> dict[datetime, float]:
        if entity_id != "sensor.cons_total":
            return {}
        return {
            h: kwh
            for h, kwh in per_hour.items()
            if first <= dt_util.as_local(h).date() <= last
        }

    def own_card(*args: Any, **_k: Any) -> Any:
        # Every month on the card of the contract being walked, whose standing
        # charge rises each month where some of it is still owed: the last
        # month's is.
        card, month = args[6], args[5]
        if not (owing and isinstance(month, date)):
            return card
        fee = card.energy.yearly_fixed_fee * month.month
        energy = dataclasses.replace(card.energy, yearly_fixed_fee=fee)
        return dataclasses.replace(card, energy=energy)

    captured: list[list[dict[str, Any]]] = []

    def fake_import(_h: Any, _meta: Any, stats: Any) -> None:
        captured.append(list(stats))

    instance = make_recorder()
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=fake_hourly),
        patch.object(ytd_energy, "_top_up_today_hourly", new=AsyncMock()),
        patch.object(
            cohort, "_effective_snapshot_for_month", new=AsyncMock(side_effect=own_card)
        ),
        patch.object(
            ytd_cost,
            "_effective_snapshot_for_month",
            new=AsyncMock(side_effect=own_card),
        ),
        patch.object(
            ytd_legs,
            "_effective_snapshot_for_month",
            new=AsyncMock(side_effect=own_card),
        ),
        patch.object(
            ytd_cost, "_cohort_legs", AsyncMock(return_value=_CohortLegs(None, None))
        ),
        patch.object(
            backfill_window,
            "period_card",
            AsyncMock(
                return_value=period_cards.PeriodCard(
                    old_entry, make_stub_extractor(), old_card
                )
            ),
        ),
        patch.object(
            backfill_window,
            "signing_month_snapshot",
            new=AsyncMock(side_effect=own_card),
        ),
        patch.object(
            ytd_cost, "signing_month_snapshot", new=AsyncMock(side_effect=own_card)
        ),
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        patch(
            "homeassistant.util.dt.now",
            lambda: (
                dt_util.start_of_local_day(date(2026, 3, 31))
                + timedelta(hours=23, minutes=59)
            ),
        ),
    ):
        await bf._backfill_cost_sensor(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            hours,
            dict(spots),
            {},
        )
        breakdown: dict[str, float] = {}
        old_live = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            old_card,
            old_entry,
            historical_spots=dict(spots),
            billed_peak_kw=peak,
            monthly_peaks=peaks,
            window_start_override=date(2026, 1, 1),
            window_end=switch - timedelta(days=1),
            breakdown=breakdown,
        )
        new_live = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            new_card,
            entry,
            historical_spots=dict(spots),
            billed_peak_kw=peak,
            monthly_peaks=peaks,
            window_start_override=switch,
        )
    rows = [row for batch in captured for row in batch]
    assert len(rows) == len(hours)
    assert old_live is not None and new_live is not None
    # One running total: nothing falls back at the switch, and the credit is
    # taken off once, on the old contract's last day.
    credited = breakdown["welcome_credit_eur"]
    assert 0.0 < credited < lump if capped else credited == lump
    falls = [
        dt_util.as_local(row["start"]).date()
        for earlier, row in itertools.pairwise(rows)
        if row["sum"] < earlier["sum"]
    ]
    lands = lump and not owing
    assert falls == ([switch - timedelta(days=1)] if lands else [])
    assert rows[-1]["sum"] == pytest.approx(old_live + new_live, abs=1e-3)
    if owing and not lump:
        # Every day costs the same, but for the six months owed on the last.
        closing = {dt_util.as_local(row["start"]).date(): row["sum"] for row in rows}
        *_, two, one, last = (closing[d] for d in sorted(closing) if d < switch)
        assert last - one - (one - two) == pytest.approx(0.5 * 120.0, abs=1e-3)


async def test_an_earlier_contracts_months_bill_their_own_federal_levies(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month no archive holds bills on the current card with that month's
    federal levies. An earlier contract's walk was never handed the card as
    parsed, so its January to July bill took October's levies, and the
    backfill dropped it to agree with the live sensor."""
    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )

    freezer.move_to("2026-10-14 23:30:00+02:00")
    # No archive holds these months: TotalEnergies without the cards it keeps,
    # and the project's starts in August.
    supplier = "totalenergies"
    no_archive = dataclasses.replace(EXTRACTORS[supplier], fetch_for_month=None)
    old_raw = make_snapshot(supplier=supplier, energy=FixedRates(single=0.16))
    new_raw = make_snapshot(supplier=supplier, energy=FixedRates(single=0.14))
    held = _held(
        supplier,
        "totalenergies_myessential_fixed",
        consumption_kwh="sensor.cons",
        card_archive=False,
    )
    entry = make_entry(
        supplier=supplier,
        contract="totalenergies_myessential",
        consumption_kwh="sensor.cons",
        card_archive=False,
        previous_contracts=[{"until": "2026-08-01", "data": held}],
    )
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_current_year_cost",
        suggested_object_id="te_current_year_cost",
        config_entry=entry,
    )
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=_resolve_snapshot(entry, new_raw),
        _snapshot_raw=new_raw,
        _session=None,
        _historical_spots={},
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights={},
        _ensure_historical_spots=AsyncMock(),
        _ensure_spp_weights=AsyncMock(),
        _ensure_rlp_weights=AsyncMock(),
        _billed_peak_kw=lambda: 0.0,
    )
    entry.runtime_data = coordinator
    old_entry = cast(ConfigEntry, _QuoteEntry(data=held, runtime_data=coordinator))
    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    stop = dt_util.start_of_local_day(date(2026, 10, 15)).astimezone(UTC)
    hours = [
        start + timedelta(hours=h)
        for h in range(int((stop - start).total_seconds() // 3600))
    ]

    async def fake_deltas(
        _h: Any, entity_id: str, first: date, last: date, period: str
    ) -> list[tuple[datetime, float]]:
        if entity_id != "sensor.cons":
            return []
        lo = dt_util.start_of_local_day(first).astimezone(UTC)
        hi = dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC)
        rows = [(h, 0.4) for h in hours if lo <= h < hi]
        if period == "hour":
            return rows
        days: dict[datetime, float] = {}
        for h, kwh in rows:
            day = dt_util.start_of_local_day(dt_util.as_local(h)).astimezone(UTC)
            days[day] = days.get(day, 0.0) + kwh
        return sorted(days.items())

    captured: list[dict[str, Any]] = []
    instance = make_recorder()
    fetched = SimpleNamespace(
        row=SimpleNamespace(snapshot=old_raw), error=None, error_message=""
    )
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 10, 14))
    with (
        patch.dict(EXTRACTORS, {supplier: no_archive}),
        patch.object(energy_meters, "_read_deltas", new=fake_deltas),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
        patch.object(period_cards, "fetch_shared", AsyncMock(return_value=fetched)),
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=lambda _h, _m, stats: captured.extend(stats),
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        (row,) = await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,
            periods,
            month_start=date(2026, 10, 1),
        )

        async def alone(raw: Any) -> float | None:
            return await ytd_cost._compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                get(supplier),
                _resolve_snapshot(old_entry, old_raw),
                old_entry,
                window_start_override=date(2026, 1, 1),
                window_end=date(2026, 7, 31),
                snapshot_raw=raw,
            )

        # The same card priced as the entry's own contract over those days.
        own, on_todays_levies = await alone(old_raw), await alone(None)
        await bf._backfill_cost_sensor(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            hours,
            {},
            {},
        )
        current = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            get(supplier),
            coordinator._snapshot,
            entry,
            window_start_override=date(2026, 8, 1),
            snapshot_raw=new_raw,
        )
    assert row.cost is not None and own is not None and current is not None
    assert row.cost == pytest.approx(own, abs=1e-6)
    # The levies moved, or this proves nothing.
    assert on_todays_levies is not None
    assert own - on_todays_levies > 1.0
    assert captured[-1]["sum"] == pytest.approx(row.cost + current, abs=1e-3)


def _profile(slope: float, evening: float) -> dict[tuple[int, int, int], float]:
    """A 2026 load profile keyed like Synergrid's, summing to one: ``slope``
    sets how much each month outweighs the one before, ``evening`` how much of
    each day falls from 17:00 to 21:00."""
    weights: dict[tuple[int, int, int], float] = {}
    day = date(2026, 1, 1)
    while day.year == 2026:
        for hour in range(24):
            weights[(day.month, day.day, hour)] = (
                evening if 17 <= hour <= 21 else 1.0
            ) * (1.0 + slope * day.month)
        day += timedelta(days=1)
    total = sum(weights.values())
    return {key: value / total for key, value in weights.items()}


async def test_an_earlier_card_on_another_blend_nets_on_the_entrys_profile(
    hass: HomeAssistant,
) -> None:
    """An earlier contract's month index resolves on its card's own RLP blend,
    and its compensation net is spread over the household's profile, on the
    backfill as on the live pricing.

    The backfill handed the old card's blend to both, so where the two
    differ (Eneco's distinct mean against the Fluvius curve EnergyVision
    names) the earlier contract's netted energy was spread differently and
    the imported series ended off the live sensor."""
    curves = {"distinct": _profile(0.5, 1.5), "flanders": _profile(0.0, 3.0)}
    old_card = make_snapshot(
        energy=SpotMonthlyRates(
            factor=1.1, base=0.02, rlp_indexed=True, rlp_blend="flanders"
        )
    )
    new_card = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=48.0)
    )
    switch = date(2026, 4, 1)
    last = date(2026, 5, 31)
    household: dict[str, Any] = {
        "solar_regime": "compensation",
        "solar_kva": 5.0,
        "consumption_kwh": "sensor.cons_total",
        "injection_kwh": "sensor.inj_total",
        "api_key": "x",
    }
    entry = make_entry(
        previous_contracts=[
            {
                "until": switch.isoformat(),
                "data": _held("eneco", "power_flex", **household),
            }
        ],
        **household,
    )
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_current_year_cost",
        suggested_object_id="blend_current_year_cost",
        config_entry=entry,
    )
    hours = bf._hour_iter(
        dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC),
        dt_util.start_of_local_day(last + timedelta(days=1)).astimezone(UTC),
    )

    def local_hour(h: datetime) -> int:
        return dt_util.as_local(h).hour

    # A price that climbs month by month, so how the net is spread over the
    # months moves the bill, and peaks in the evening, so the two blends
    # resolve different month indices.
    spots = {
        h: 0.04 + 0.02 * dt_util.as_local(h).month + 0.04 * (17 <= local_hour(h) <= 21)
        for h in hours
    }
    cons = {h: 0.3 + 0.5 * (17 <= local_hour(h) <= 21) for h in hours}
    inj = {h: 0.9 if 10 <= local_hour(h) <= 15 else 0.0 for h in hours}
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=new_card,
        _session=None,
        _historical_spots=dict(spots),
        _historical_spot_quarters={},
        _spp_weights={},
        _rlp_weights=curves["distinct"],
        rlp_weights_for_blend=curves.get,
        _ensure_historical_spots=AsyncMock(),
        _ensure_spp_weights=AsyncMock(),
        _ensure_rlp_weights=AsyncMock(),
        rlp_weights_for_year=AsyncMock(side_effect=lambda _year, blend: curves[blend]),
        _billed_peak_kw=lambda: 0.0,
    )
    entry.runtime_data = coordinator
    old_entry = cast(
        ConfigEntry,
        _QuoteEntry(
            data=entry.data[CONF_PREVIOUS_CONTRACTS][0]["data"],
            runtime_data=coordinator,
        ),
    )

    async def fake_hourly(
        _h: Any, entity_id: str, first: date, end: date
    ) -> dict[datetime, float]:
        side = {"sensor.cons_total": cons, "sensor.inj_total": inj}.get(entity_id, {})
        return {
            h: kwh
            for h, kwh in side.items()
            if first <= dt_util.as_local(h).date() <= end
        }

    def own_card(*args: Any, **_k: Any) -> Any:
        return args[6]

    captured: list[dict[str, Any]] = []

    def fake_import(_h: Any, _meta: Any, stats: Any) -> None:
        captured.extend(stats)

    old = AsyncMock(
        return_value=period_cards.PeriodCard(old_entry, make_stub_extractor(), old_card)
    )
    instance = make_recorder()
    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=fake_hourly),
        patch.object(ytd_energy, "_top_up_today_hourly", new=AsyncMock()),
        patch.object(
            cohort, "_effective_snapshot_for_month", new=AsyncMock(side_effect=own_card)
        ),
        patch.object(
            ytd_cost,
            "_effective_snapshot_for_month",
            new=AsyncMock(side_effect=own_card),
        ),
        patch.object(
            ytd_cost, "_cohort_legs", AsyncMock(return_value=_CohortLegs(None, None))
        ),
        patch.object(backfill_window, "period_card", old),
        patch.object(contract_periods, "period_card", old),
        patch.object(bf, "BePricesCoordinator", SimpleNamespace),
        patch(
            "homeassistant.components.recorder.statistics.async_import_statistics",
            new=fake_import,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        patch(
            "homeassistant.util.dt.now",
            lambda: dt_util.start_of_local_day(last) + timedelta(hours=23, minutes=59),
        ),
    ):
        await bf._backfill_cost_sensor(
            hass,
            entry,
            coordinator,  # type: ignore[arg-type]
            hours,
            dict(spots),
            {},
        )
        priced = await contract_periods.price_previous_periods(
            hass,
            None,  # type: ignore[arg-type]
            coordinator,  # type: ignore[arg-type]
            contract_periods.previous_periods(entry.data, date(2026, 1, 1), last),
            month_start=date(2026, 5, 1),
        )
        own = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            new_card,
            entry,
            historical_spots=dict(spots),
            rlp_weights=curves["distinct"],
            window_start_override=switch,
        )
    assert len(priced) == 1 and priced[0].cost is not None and own is not None
    assert captured[-1]["sum"] == pytest.approx(priced[0].cost + own, abs=1e-3)


async def test_the_backfilled_cost_leaves_out_days_no_contract_supplied(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The first contract began on 1 March and billed its year from then. The
    sensor bills January and February to nobody, so the cost series must not
    put them on the entry's current contract either."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    before = dict(
        make_entry(contract_start_date="2026-03-01", ytd_from_contract_start=True).data
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data=_record_switch(before, date(2026, 7, 1)), title="x"
    )
    start = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    hours = [start + timedelta(hours=h) for h in range(24 * 250)]
    stand_in = make_entry(supplier="bolt", contract="bolt_variable")
    card = make_snapshot()
    with patch.object(
        backfill_window,
        "period_card",
        AsyncMock(
            return_value=period_cards.PeriodCard(stand_in, make_stub_extractor(), card)
        ),
    ):
        billed = await backfill_window._contract_segments(
            hass,
            entry,
            SimpleNamespace(_session=None),  # type: ignore[arg-type]
            hours,
            billed_only=True,
        )
        every = await backfill_window._contract_segments(
            hass,
            entry,
            SimpleNamespace(_session=None),  # type: ignore[arg-type]
            hours,
        )

    def _first_day(segment: Any) -> date:
        return dt_util.as_local(segment[3][0]).date()

    assert [_first_day(s) for s in billed] == [date(2026, 3, 1), date(2026, 7, 1)]
    assert billed[0][1] is card and billed[1][1] is None
    # The price rows still cover every hour.
    assert _first_day(every[0]) == date(2026, 1, 1)
    assert sum(len(s[3]) for s in every) == len(hours)


def test_an_earlier_contract_takes_only_the_household_facts_it_left_blank() -> None:
    """The inverter's kVA entered when the Repairs card asked for it, after
    the switch was recorded, never reached the contract held before it, which
    billed no prosumer fee; nor did a day-ahead key taken out for the new
    contract. A value the earlier contract kept is its own, and so are the
    meter and direct debit, which a switch is often when they change."""
    held = _held(
        "mega",
        "mega_online_flex",
        solar_regime="compensation",
        solar_kva=0.0,
        direct_debit=False,
    )
    entry = make_entry(
        supplier="engie",
        contract="engie_dynamic",
        meter="bi",
        solar_regime="compensation",
        solar_kva=5.0,
        api_key="LIVEKEY",
        connection_kva_tier="le9_6",
        direct_debit=True,
        previous_contracts=[{"until": "2026-06-15", "data": held}],
    )
    [period] = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    assert period.data["solar_kva"] == 5.0
    assert period.data["api_key"] == "LIVEKEY"
    assert period.data["connection_kva_tier"] == "le9_6"
    assert period.data["direct_debit"] is False
    assert period.data["meter"] == "mono"
    # With the key the walk re-prices the old flex card on its month's mean,
    # so the old contract's spots are fetched.
    assert contract_periods.periods_need_spots([period])
    kept = {**held, "solar_kva": 3.0, "api_key": "OLDKEY"}
    entry = make_entry(
        solar_kva=5.0,
        api_key="LIVEKEY",
        previous_contracts=[{"until": "2026-06-15", "data": kept}],
    )
    [period] = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    assert (period.data["solar_kva"], period.data["api_key"]) == (3.0, "OLDKEY")


def test_an_earlier_contract_recorded_before_the_double_flow_question_takes_it() -> (
    None
):
    """A switch recorded before the setup flow asked whether the meter counts
    draw and injection apart left the copy with no answer, and the months
    before the switch lost the article 81 cap on the gross draws. A copy that
    answered keeps its own answer: the meter may have changed with the
    contract."""
    from custom_components.be_electricity_prices.fees import (
        bills_gross_network,
    )

    held = _held(
        "engie", "engie_easy_variable", solar_regime="compensation", solar_kva=5.0
    )

    def _entry(earlier: dict[str, Any]) -> MockConfigEntry:
        return make_entry(
            supplier="eneco",
            contract="power_flex",
            solar_regime="compensation",
            solar_kva=5.0,
            double_flow_meter=True,
            previous_contracts=[{"until": "2026-07-01", "data": earlier}],
        )

    [period] = previous_periods(_entry(held).data, date(2026, 1, 1), date(2026, 9, 30))
    assert bills_gross_network(period.data)
    answered = {**held, "double_flow_meter": False}
    [period] = previous_periods(
        _entry(answered).data, date(2026, 1, 1), date(2026, 9, 30)
    )
    assert not bills_gross_network(period.data)


async def test_an_earlier_mono_contract_stays_mono_after_the_entry_moves_to_bi(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The meter is the contract's own: moving to a day/night meter with the
    new supplier must not re-bill the months before it on two registers."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held("eneco", "power_fix", consumption_kwh="sensor.total")
    card = make_snapshot(energy=FixedRates(single=0.25, peak=0.40, offpeak=0.10))

    async def daily(_h: Any, entity_id: str, start: date, end: date) -> Any:
        out: dict[date, float] = {}
        day = start
        while day <= end and day < date(2026, 9, 24):
            out[day] = 10.0
            day += timedelta(days=1)
        return out

    async def cost_with(entry_meter: dict[str, Any]) -> float | None:
        entry = make_entry(
            previous_contracts=[{"until": "2026-06-15", "data": held}], **entry_meter
        )
        coordinator = SimpleNamespace(
            _snapshot=card,
            entry=entry,
            _historical_spots=None,
            _rlp_weights=None,
            _spp_weights=None,
            _billed_peak_kw=lambda: 0.0,
        )
        periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
        assert periods[0].data["meter"] == "mono"
        with (
            patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
            patch.object(
                period_cards,
                "_current_card",
                AsyncMock(return_value=(card and ArchivedCard(card, False), False)),
            ),
            patch.object(
                period_cards, "get_extractor", lambda _s: make_stub_extractor()
            ),
        ):
            rows = await contract_periods.price_previous_periods(
                hass,
                None,  # type: ignore[arg-type]
                coordinator,
                periods,
                month_start=date(2026, 9, 1),
            )
        return rows[0].cost

    mono = await cost_with({"consumption_kwh": "sensor.total"})
    bi = await cost_with(
        {
            "meter": "bi",
            "day_consumption_kwh": "sensor.p1_t1",
            "night_consumption_kwh": "sensor.p1_t2",
        }
    )
    assert mono is not None and mono > 0
    assert bi == pytest.approx(mono)


@contextlib.contextmanager
def _spans(spans: dict[str, tuple[date, date]]) -> Iterator[None]:
    """Patch the daily and hourly readers with 5 kWh a day per sensor over
    its (first, last) days, nothing outside them."""

    async def daily(_h: Any, entity_id: str, start: date, end: date) -> Any:
        first, last = spans.get(entity_id, (end, start))
        out: dict[date, float] = {}
        day = max(start, first)
        while day <= min(end, last):
            out[day] = 5.0
            day += timedelta(days=1)
        return out

    async def hourly(_h: Any, entity_id: str, start: date, end: date) -> Any:
        return {
            datetime.combine(day, datetime.min.time(), UTC): 5.0
            for day in (await daily(_h, entity_id, start, end))
        }

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(contract_periods, "_recorder_daily_kwh", new=daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=hourly),
    ):
        yield


async def test_meters_gone_together_are_named(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A meter integration replaced in the year takes every meter with it, so
    none is left to compare the others with: the running cost stood still
    with no notice, though Home Assistant recorded nothing for them. A meter
    the bill does not read is not named, nor one whose integration is not up
    yet."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    year = date(2026, 1, 1)
    gone, today = date(2026, 6, 30), date(2026, 12, 22)
    pair = {
        "meter": "bi",
        "day_consumption_kwh": "sensor.t1",
        "night_consumption_kwh": "sensor.t2",
    }
    spans = {
        "sensor.old": (year, gone),
        "sensor.feed": (year, gone),
        "sensor.t1": (year, today),
        "sensor.t2": (year, today),
    }
    hass.states.async_set("sensor.t1", "1")
    hass.states.async_set("sensor.t2", "1")
    hass.config.components.add("recorder")
    with (
        _spans(spans),
        patch(
            "homeassistant.components.recorder.get_instance",
            return_value=SimpleNamespace(entity_filter=None),
        ),
    ):

        async def named(**data: Any) -> str | None:
            coord = BePricesCoordinator(hass, make_entry(**data))
            found = await coord._find_meter_faults(today)
            return coord._register_pair_fault if found else None

        assert await named(consumption_kwh="sensor.old") == "sensor.old"
        solar = {"solar_regime": "injection", "injection_kwh": "sensor.feed"}
        both = await named(consumption_kwh="sensor.old", **solar)
        assert both == "sensor.old, sensor.feed"
        # The totals sensor beside a pair that bills the year.
        assert await named(**pair, consumption_kwh="sensor.old") == ""
        hass.set_state(CoreState.starting)
        assert await named(consumption_kwh="sensor.old") is None
        assert await named(**pair) == ""


async def test_the_register_card_reads_the_entry_from_its_own_contract(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A night register rewired at the switch: the earlier contract billed
    its own sensor until then and the current one the new sensor since, both
    whole. The entry's wiring was read from 1 January, over the earlier
    contract's days as well, and named the new register for not reporting
    before it was wired."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held(
        "engie",
        "engie_easy_fixed",
        meter="bi",
        day_consumption_kwh="sensor.t1",
        night_consumption_kwh="sensor.t2_old",
    )
    entry = make_entry(
        meter="bi",
        day_consumption_kwh="sensor.t1",
        night_consumption_kwh="sensor.t2",
        previous_contracts=[{"until": "2026-06-01", "data": held}],
    )
    yesterday = date(2026, 9, 23)
    coord = BePricesCoordinator(hass, entry)
    with _spans(
        {
            "sensor.t1": (date(2025, 1, 1), yesterday),
            "sensor.t2_old": (date(2025, 1, 1), date(2026, 5, 31)),
            "sensor.t2": (date(2026, 6, 1), yesterday),
        }
    ):
        await coord._find_meter_faults(date(2026, 9, 24))
    assert coord._register_pair_fault == ""


async def test_an_earlier_contract_names_only_the_meters_it_can_fix(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A dead night register made the earlier contract's pair record nothing,
    and the check for a meter that recorded nothing named its healthy day
    register beside it. A meter whose statistics begin after the earlier
    contract ended, one added to Home Assistant since, was named too, though
    no sensor holds those days and no rewiring clears the card, and beside a
    feed-in meter the comparison of the two sides named it again. A feed-in
    meter added since, because the panels came later, was named as the
    silent side; one that never recorded still is."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    yesterday = date(2026, 9, 23)
    pair = make_entry(
        meter="bi",
        day_consumption_kwh="sensor.t1",
        night_consumption_kwh="sensor.t2",
        previous_contracts=[
            {
                "until": "2026-06-01",
                "data": _held(
                    "engie",
                    "engie_easy_fixed",
                    meter="bi",
                    day_consumption_kwh="sensor.t1",
                    night_consumption_kwh="sensor.t2_old",
                ),
            }
        ],
    )
    younger = make_entry(
        consumption_kwh="sensor.total",
        previous_contracts=[
            {
                "until": "2026-06-01",
                "data": _held(
                    "engie", "engie_easy_fixed", consumption_kwh="sensor.total"
                ),
            }
        ],
    )
    solar: dict[str, Any] = {
        "consumption_kwh": "sensor.total",
        "injection_kwh": "sensor.inj",
        "solar_regime": "injection",
    }
    younger_solar = make_entry(
        **solar,
        previous_contracts=[
            {"until": "2026-06-01", "data": _held("engie", "engie_easy_fixed", **solar)}
        ],
    )

    def _feed_in(injection: str) -> Any:
        wiring: dict[str, Any] = {
            "consumption_kwh": "sensor.t1",
            "injection_kwh": injection,
            "solar_regime": "injection",
        }
        return make_entry(
            **wiring,
            previous_contracts=[
                {
                    "until": "2026-06-01",
                    "data": _held("engie", "engie_easy_fixed", **wiring),
                }
            ],
        )

    with _spans(
        {
            "sensor.t1": (date(2025, 1, 1), yesterday),
            "sensor.t2": (date(2026, 6, 1), yesterday),
            "sensor.total": (date(2026, 6, 5), yesterday),
            "sensor.inj": (date(2025, 1, 1), yesterday),
            "sensor.inj_new": (date(2026, 6, 5), yesterday),
        }
    ):
        assert await contract_periods.previous_meter_faults(
            hass, pair, date(2026, 9, 24)
        ) == ["sensor.t2_old (engie, 2026-01-01 to 2026-05-31)"]
        assert (
            await contract_periods.previous_meter_faults(
                hass, younger, date(2026, 9, 24)
            )
            == []
        )
        assert (
            await contract_periods.previous_meter_faults(
                hass, younger_solar, date(2026, 9, 24)
            )
            == []
        )
        assert (
            await contract_periods.previous_meter_faults(
                hass, _feed_in("sensor.inj_new"), date(2026, 9, 24)
            )
            == []
        )
        assert await contract_periods.previous_meter_faults(
            hass, _feed_in("sensor.inj_dead"), date(2026, 9, 24)
        ) == ["sensor.inj_dead (engie, 2026-01-01 to 2026-05-31)"]


async def test_an_earlier_contracts_dead_meters_raise_the_register_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A rename moves the statistics to the new sensor, so the earlier
    contract's own sensors record nothing and it was billed its fees alone,
    with no card: the register checks read the entry's wiring only."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    new = ("sensor.p1_t1", "sensor.p1_t2")
    old = ("sensor.old_t1", "sensor.old_t2")
    held = _held(
        "engie",
        "engie_easy_fixed",
        meter="bi",
        day_consumption_kwh=old[0],
        night_consumption_kwh=old[1],
    )
    entry = make_entry(
        meter="bi",
        day_consumption_kwh=new[0],
        night_consumption_kwh=new[1],
        previous_contracts=[{"until": "2026-06-15", "data": held}],
    )
    live = set(new)

    async def daily(_h: Any, entity_id: str, start: date, end: date) -> Any:
        if entity_id not in live:
            return {}
        out: dict[date, float] = {}
        day = start
        while day <= end and day < date(2026, 9, 24):
            out[day] = 5.0
            day += timedelta(days=1)
        return out

    async def hourly(_h: Any, entity_id: str, start: date, end: date) -> Any:
        if entity_id not in live:
            return {}
        return {
            datetime.combine(day, datetime.min.time(), UTC): 5.0
            for day in (await daily(_h, entity_id, start, end))
        }

    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(contract_periods, "_recorder_daily_kwh", new=daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=hourly),
    ):
        faults = await contract_periods.previous_meter_faults(
            hass, entry, date(2026, 9, 24)
        )
        assert faults == [
            "sensor.old_t1, sensor.old_t2 (engie, 2026-01-01 to 2026-06-14)"
        ]
        # The period keeps its own sensors; they only need to report.
        live |= set(old)
        assert (
            await contract_periods.previous_meter_faults(hass, entry, date(2026, 9, 24))
            == []
        )
        coord = BePricesCoordinator(hass, entry)
        live -= set(old)
        await coord._ensure_annual_volume()
    assert "sensor.old_t1" in coord._register_pair_fault


def test_a_switch_takes_the_signing_day_off_the_new_contract() -> None:
    """The day a contract was signed is the contract left's, which its copy
    keeps, so it still picks that contract's signing card."""
    from custom_components.be_electricity_prices.const import CONF_SIGNED_ON_CARD_DATE

    before = dict(
        make_entry(
            supplier="bolt",
            contract="bolt_fix",
            region="flanders",
            dso="fluvius_antwerpen",
            tariff_card_date="2026-03-20",
            signed_on_card_date=True,
        ).data
    )
    data = _record_switch(before, date(2026, 7, 1))
    assert CONF_SIGNED_ON_CARD_DATE not in data
    held = data[CONF_PREVIOUS_CONTRACTS][0]["data"]
    assert held[CONF_SIGNED_ON_CARD_DATE] is True
    assert held["tariff_card_date"] == "2026-03-20"
