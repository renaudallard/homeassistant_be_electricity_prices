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

"""The loyalty discount: a share of the energy cost a card takes off for a
customer it keeps, who pays by direct debit. Luminus's Comfy, Comfy+, ComfyFlex
and ComfyFlex+ print one for the second contract year and one from the third."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    cohort,
    energy_meters,
    signing_card,
)
from custom_components.be_electricity_prices.compare_quote import (
    _candidate_welcome_credit,
    _own_credits,
)
from custom_components.be_electricity_prices.compare_weighting import (
    _netting_rates,
)
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.entry_answers import resolve_loyalty
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    all_extractors,
    offers_direct_debit,
    rewards_loyalty,
)
from custom_components.be_electricity_prices.providers._luminus_promo import (
    _extract_loyalty,
)
from custom_components.be_electricity_prices.providers._rates import (
    FixedRates,
    TimeOfUseRates,
)
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    LoyaltyDiscount,
    SupplierSnapshot,
    TaxOverlay,
)
from custom_components.be_electricity_prices.providers.luminus import parse_snapshot
from custom_components.be_electricity_prices.snapshot_codec import (
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.snapshot_store import (
    _month_key,
    _monthly_snapshots,
)
from custom_components.be_electricity_prices.spot_stats import _NetAllocation
from custom_components.be_electricity_prices.welcome_credit import (
    CreditTally,
    loyalty_share,
    loyalty_share_ahead,
    loyalty_steps,
)
from tests import (
    fixture_text,
    hold_month_cards,
    make_entry,
    make_snapshot,
    make_stub_extractor,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import live_check as lc  # type: ignore[import-not-found]

from tests.test_options_flow import (
    _compare_placeholders,
    _enter_edit_branch,
    _real_coordinator,
    _shown_values,
    _stub_snapshot,
)

COMFY = "luminus_comfy"
SECOND_YEAR = LoyaltyDiscount(after_months=12, pct_of_energy=0.05)
THIRD_YEAR = LoyaltyDiscount(after_months=24, pct_of_energy=0.10)


def _comfy(*discounts: LoyaltyDiscount, **over: Any) -> SupplierSnapshot:
    """A Comfy card at 0,20 €/kWh, printing both discounts unless told."""
    return make_snapshot(
        supplier="luminus",
        contract=COMFY,
        energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
        taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.002),
        loyalty_discounts=discounts or (SECOND_YEAR, THIRD_YEAR),
        **over,
    )


def _household(start: str | None = "2024-03-10", **over: Any) -> Any:
    data: dict[str, Any] = {
        "supplier": "luminus",
        "contract": COMFY,
        "title": "Luminus - Luminus Comfy (Wallonia)",
        "direct_debit": True,
        "solar_regime": "none",
        **({"contract_start_date": start} if start else {}),
        **over,
    }
    return make_entry(**data)


@pytest.mark.parametrize(
    ("fixture", "contract", "region", "excludes_night"),
    [
        # "12 mois après la date de début, une réduction de 5 % sur les coûts
        # énergétiques de votre consommation annuelle, non-valable sur un
        # compteur exclusif nuit, applicable au tarif Luminus Comfy ...".
        ("luminus_comfy_w.pdf", COMFY, "wallonia", True),
        ("luminus_comfy_w_may.pdf", COMFY, "wallonia", True),
        ("luminus_comfyflex_v.pdf", "luminus_comfyflex", "flanders", True),
        ("luminus_comfyflex_plus_w.pdf", "luminus_comfyflex_plus", "wallonia", True),
        # "Si vous êtes client Luminus ComfyFlex Electricité sans interruption
        # depuis au moins 12 mois ... une remise de 5 %", since October 2026,
        # which leaves the exclusive-night exclusion out.
        ("luminus_comfyflex_w_oct.pdf", "luminus_comfyflex", "wallonia", False),
        (
            "luminus_comfyflex_plus_w_oct.pdf",
            "luminus_comfyflex_plus",
            "wallonia",
            False,
        ),
    ],
)
def test_a_comfy_card_states_both_discounts(
    fixture: str, contract: str, region: str, excludes_night: bool
) -> None:
    snap = parse_snapshot(contract, fixture_text(fixture), region)
    assert snap.loyalty_discounts == (
        replace(SECOND_YEAR, excludes_night_meter=excludes_night),
        replace(THIRD_YEAR, excludes_night_meter=excludes_night),
    )
    # And the registry says so, which is what the flow asks on.
    assert rewards_loyalty("luminus", contract)


@pytest.mark.parametrize(
    ("fixture", "contract", "region"),
    [
        # "Cette remise est accordée 12 mois après la date de début via un
        # cashback" pays a campaign out.
        ("luminus_maxxfix_v_oct.pdf", "luminus_maxxfix", "flanders"),
        ("luminus_maxxflex_w_oct.pdf", "luminus_maxxflex", "wallonia"),
        ("luminus_basicflex_w_oct.pdf", "luminus_basicflex", "wallonia"),
        ("luminus_smartflex_w_oct.pdf", "luminus_smartflex", "wallonia"),
        ("luminus_dynamic_w_oct.pdf", "luminus_dynamic", "wallonia"),
    ],
)
def test_a_card_without_the_clause_grants_none(
    fixture: str, contract: str, region: str
) -> None:
    snap = parse_snapshot(contract, fixture_text(fixture), region)
    assert snap.loyalty_discounts == ()
    assert not rewards_loyalty("luminus", contract)


def test_only_the_four_comfy_products_are_flagged() -> None:
    flagged = {
        (extractor.id, contract.id)
        for extractor in all_extractors()
        for contract in extractor.contracts
        if contract.loyalty_discount
    }
    assert flagged == {
        ("luminus", "luminus_comfy"),
        ("luminus", "luminus_comfy_plus"),
        ("luminus", "luminus_comfyflex"),
        ("luminus", "luminus_comfyflex_plus"),
    }
    # A new customer's quote never depends on the answer, so the comparison
    # page must not ask for one.
    assert not any(offers_direct_debit(*product) for product in flagged)


@pytest.mark.parametrize(
    ("day", "region", "allowed"),
    [
        ("2027-01-15", "wallonia", True),
        ("2027-01-15", "flanders", False),
        ("2027-02-15", "wallonia", False),
    ],
)
def test_a_walloon_card_of_january_may_state_none(
    monkeypatch: pytest.MonkeyPatch, freezer: Any, day: str, region: str, allowed: bool
) -> None:
    """January 2027's Walloon Comfy cards dropped the page of discounts. The
    Flemish ones have it, and in February the live check asks again."""
    freezer.move_to(f"{day} 12:00:00+01:00")
    monkeypatch.setattr(lc, "CHECKS", [])
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {c.id: c for c in EXTRACTORS["luminus"].contracts},
    )
    card = SimpleNamespace(loyalty_discounts=())
    for contract in ("comfy", "comfy_plus", "comfyflex", "comfyflex_plus"):
        name = f"luminus_{contract}"
        lc._expect_loyalty_discounts(f"luminus/{name}/{region}", name, card)
    assert [(row.ok, row.expected) for row in lc.CHECKS] == [(False, allowed)] * 4


@pytest.mark.parametrize(
    "piece",
    [
        "12 mois après la date de début, une réduction ",
        "12 mois après la date de début, une réduction de 5 % sur les coûts"
        " énergétiques ",
        "client Luminus ",
        "client Luminus Comfy Electricité sans interruption depuis au moins 12 mois ",
        "client Luminus Comfy Electricité sans interruption depuis au moins 12 mois"
        " remise de 5",
    ],
)
def test_the_reader_costs_a_cards_length(piece: str) -> None:
    """A hostile text of nothing but unfinished clauses, with no full stop to
    end one, takes a time that grows with its length and not with its square."""

    def cost(copies: int) -> float:
        text = piece * copies
        began = time.perf_counter()
        _extract_loyalty(text)
        return time.perf_counter() - began

    small = min(cost(500) for _ in range(3))
    # Sixteen times the text: the square of it would be 256 times the time.
    assert min(cost(8000) for _ in range(2)) < max(small, 0.002) * 80


@pytest.mark.parametrize(
    ("over", "owed"),
    [
        ({}, 2),
        ({"direct_debit": False}, 0),
        ({"direct_debit": None}, 0),
        # Another contract, quoted through a proxy carrying these settings, is
        # one the household would be new to.
        ({"contract": "luminus_comfy_plus"}, 0),
        ({"supplier": "eneco", "contract": "power_fix_one"}, 0),
    ],
)
def test_only_the_own_contract_of_a_direct_debit_payer_is_owed(
    over: dict[str, Any], owed: int
) -> None:
    entry = _household(**over)
    if entry.data["direct_debit"] is None:
        data = {k: v for k, v in entry.data.items() if k != "direct_debit"}
        entry = make_entry(**data)
        assert "direct_debit" not in entry.data
    card = _comfy()
    assert len(resolve_loyalty(entry, card).loyalty_discounts) == owed


def test_an_exclusive_night_meter_is_denied_what_the_card_denies_it() -> None:
    entry = _household(meter="exclusive_night")
    until_september = _comfy(replace(SECOND_YEAR, excludes_night_meter=True))
    assert resolve_loyalty(entry, until_september).loyalty_discounts == ()
    since_october = _comfy()
    assert resolve_loyalty(entry, since_october) == since_october


def test_the_discount_steps_up_on_each_anniversary() -> None:
    steps = loyalty_steps((SECOND_YEAR, THIRD_YEAR), date(2024, 3, 10))
    assert steps == ((date(2026, 3, 10), 0.10), (date(2025, 3, 10), 0.05))
    assert loyalty_share(steps, date(2025, 3, 9)) == 0.0
    assert loyalty_share(steps, date(2025, 3, 10)) == 0.05
    assert loyalty_share(steps, date(2026, 3, 9)) == 0.05
    # In place of the other, not on top of it.
    assert loyalty_share(steps, date(2026, 3, 10)) == 0.10
    assert loyalty_share(steps, date(2031, 1, 1)) == 0.10
    # No start date, no anniversary.
    assert loyalty_steps((SECOND_YEAR, THIRD_YEAR), None) == ()
    assert loyalty_share((), date(2030, 1, 1)) == 0.0


def test_the_year_ahead_takes_the_mean_of_its_days() -> None:
    steps = loyalty_steps((SECOND_YEAR, THIRD_YEAR), date(2024, 3, 10))
    # 100 days at 5 % and then 265 at 10 %.
    today = date(2026, 3, 10) - timedelta(days=100)
    assert loyalty_share_ahead(steps, today) == pytest.approx(
        (100 * 0.05 + 265 * 0.10) / 365
    )
    assert loyalty_share_ahead(steps, date(2026, 3, 10)) == pytest.approx(0.10)
    # Signed today, the second year opens the day after the one quoted, a leap
    # day aside.
    signed_today = loyalty_steps((SECOND_YEAR, THIRD_YEAR), date(2026, 12, 25))
    assert loyalty_share_ahead(signed_today, date(2026, 12, 25)) == 0.0


def test_each_day_is_discounted_on_the_terms_of_the_card_it_is_billed_on() -> None:
    """The walks hand each day the card its month is billed on. The share is
    that card's, so one that refuses the household grants its days nothing."""
    since = date(2024, 3, 10)
    tally = CreditTally(since, since)
    refusing = replace(_comfy(), loyalty_discounts=())
    for day, card, share in (
        (date(2026, 3, 9), _comfy(), 0.05),
        (date(2026, 3, 10), _comfy(), 0.10),
        (date(2026, 9, 30), refusing, 0.0),
        (date(2026, 10, 1), _comfy(), 0.10),
    ):
        assert tally.loyalty_share(day, card) == share
        tally.add(day, 20.0, 100.0, share)
    assert tally.loyalty_eur == pytest.approx(20.0 * (0.05 + 0.10 + 0.10))


def test_a_reversing_meter_is_discounted_on_what_each_register_bills() -> None:
    """Day and night net on their own, and a register that ran backwards bills
    nothing: what the others bill is discounted, no more and no less."""
    netting = _NetAllocation()
    for register, net, energy, weight in (
        ("peak", 30.0, 0.25, 1.0),
        ("peak", -80.0, 0.25, 1.0),
        ("offpeak", 60.0, 0.20, 1.0),
        ("offpeak", -10.0, 0.20, 1.0),
    ):
        netting.add(register, net, energy + 0.15, weight, loyalty=0.10 * energy)
    for allocated in (False, True):
        assert netting.billed(allocated=allocated) == pytest.approx(50.0 * 0.35)
        assert netting.loyalty(allocated=allocated) == pytest.approx(0.10 * 50.0 * 0.20)


def test_a_register_billed_nothing_is_discounted_nothing() -> None:
    """One that ran backwards over the year, though it drew more than it fed
    back since the discount began."""
    netting = _NetAllocation()
    netting.add("single", -100.0, 0.35, None, loyalty=0.0)
    netting.add("single", 40.0, 0.35, None, loyalty=0.02)
    assert netting.billed(allocated=False) == 0.0
    assert netting.loyalty(allocated=False) == 0.0


def test_a_discount_never_adds_to_a_reversing_meters_bill() -> None:
    """A register billed over the year whose net since the discount began is
    an export: a share of that would be a charge."""
    netting = _NetAllocation()
    netting.add("single", 100.0, 0.35, None, loyalty=0.0)
    netting.add("single", -40.0, 0.35, None, loyalty=0.02)
    assert netting.billed(allocated=False) == pytest.approx(60.0 * 0.35)
    assert netting.loyalty(allocated=False) == 0.0


def test_a_walk_records_the_discount_only_where_there_is_one() -> None:
    stats: dict[str, float] = {}
    start = date(2026, 1, 1)
    first_year = CreditTally(start, start)
    day = date(2026, 3, 1)
    first_year.add(day, 10.0, 50.0, first_year.loyalty_share(day, _comfy()))
    first_year.record(stats, first_year.loyalty_eur)
    assert stats == {
        "credit_energy_component_eur": 10.0,
        "credit_consumption_kwh": 50.0,
    }
    first_year.record(stats, 1.5)
    assert stats["loyalty_discount_eur"] == 1.5


BRUSSELS = ZoneInfo("Europe/Brussels")


async def _credits(
    hass: HomeAssistant,
    entry: Any,
    card: SupplierSnapshot,
    credited: SupplierSnapshot | None = None,
    **over: Any,
) -> tuple[float, float]:
    return await _own_credits(
        hass,
        entry,
        card,
        credited or resolve_loyalty(entry, card),
        datetime(2026, 6, 1, 12, tzinfo=BRUSSELS),
        "ores",
        "wallonia",
        None,
        "mono",
        "bi_horaire",
        None,
        3500.0,
        **{"regime": "none", "inj_hour_weights": None, **over},
    )


async def test_the_year_ahead_of_the_own_contract_takes_the_discount(
    hass: HomeAssistant,
) -> None:
    """On the coming year's energy at the card's own energy price: the levies,
    the network and the standing charge are no energy cost."""
    entry = _household()
    entry.add_to_hass(hass)
    with patch.object(dt_util, "DEFAULT_TIME_ZONE", BRUSSELS):
        welcome, loyalty = await _credits(hass, entry, _comfy())
        assert welcome == 0.0
        assert loyalty == pytest.approx(0.10 * 0.20 * 3500.0)
        # Netted under compensation, and gross where the export is sold.
        _, netted = await _credits(
            hass, entry, _comfy(), injection_kwh=1500.0, regime="compensation"
        )
        assert netted == pytest.approx(0.10 * 0.20 * 2000.0)
        _, sold = await _credits(
            hass, entry, _comfy(), injection_kwh=1500.0, regime="injection"
        )
        assert sold == pytest.approx(loyalty)
        # Of the card the year is billed on, whatever the one the welcome
        # credit is read off grants.
        _, billed = await _credits(
            hass, entry, _comfy(), credited=replace(_comfy(), loyalty_discounts=())
        )
        assert billed == loyalty


async def test_the_year_ahead_counts_from_the_first_contract_renewed(
    hass: HomeAssistant,
) -> None:
    """A customer since March 2024 whose renewal of March 2026 was recorded as
    a switch is in the third year on 1 June 2026, not in the first."""
    first = dict(_household("2024-03-10").data)
    entry = _household(
        "2026-03-10", previous_contracts=[{"until": "2026-03-10", "data": first}]
    )
    entry.add_to_hass(hass)
    with patch.object(dt_util, "DEFAULT_TIME_ZONE", BRUSSELS):
        _, loyalty = await _credits(hass, entry, _comfy())
    assert loyalty == pytest.approx(0.10 * 0.20 * 3500.0)


async def test_a_first_year_quote_carries_no_discount(hass: HomeAssistant) -> None:
    """Started a month ago, the coming year holds eleven months of the first
    contract year and one of the second."""
    entry = _household("2026-05-01")
    entry.add_to_hass(hass)
    with patch.object(dt_util, "DEFAULT_TIME_ZONE", BRUSSELS):
        _, loyalty = await _credits(hass, entry, _comfy())
    # 1 May to 31 May 2027 is 31 of the 365 days from 1 June 2026.
    assert loyalty == pytest.approx(0.05 * 31 / 365 * 0.20 * 3500.0)


def test_a_candidate_is_quoted_as_a_new_customer() -> None:
    """The candidate's quote prices the welcome credit alone, so a card with a
    loyalty discount and no welcome credit grants it nothing."""
    today = datetime(2026, 6, 1, 12, tzinfo=BRUSSELS)
    quoted = _candidate_welcome_credit(
        _comfy(),
        today.date(),
        today,
        "ores",
        "wallonia",
        None,
        "mono",
        "bi_horaire",
        None,
        3500.0,
        regime="none",
    )
    assert quoted == 0.0


def test_a_stored_card_keeps_its_discounts() -> None:
    now = datetime(2026, 12, 25, tzinfo=BRUSSELS)
    card = _comfy(SECOND_YEAR, replace(THIRD_YEAR, excludes_night_meter=True))
    row = json.loads(json.dumps(_snapshot_to_dict(card, now)))
    assert _snapshot_from_dict(row).loyalty_discounts == card.loyalty_discounts
    # A row written before the field was read states none.
    del row["loyalty_discounts"]
    assert _snapshot_from_dict(row).loyalty_discounts == ()


@pytest.mark.parametrize(
    ("start", "contract", "asked"),
    [
        # Its second year opened in June.
        ("2025-06-01", COMFY, True),
        # Still in its first, but the year ahead runs into the second.
        ("2026-06-01", COMFY, True),
        # No anniversary to count to.
        (None, COMFY, False),
        ("2020-01-01", "luminus_maxxfix", False),
    ],
)
async def test_a_kept_customer_never_asked_about_direct_debit_is_told(
    hass: HomeAssistant, freezer: Any, start: str | None, contract: str, asked: bool
) -> None:
    """An entry from before the question has no answer: it is billed without
    the discount a direct-debit payer is owed from the second contract year,
    and its projected cost leaves it out from the first."""
    freezer.move_to("2026-12-25 12:00:00+01:00")
    entry = _household(start, contract=contract)
    data = {k: v for k, v in entry.data.items() if k != "direct_debit"}
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data=data)
    coord = BePricesCoordinator(hass, entry)
    card = coord._snapshot_raw = replace(_comfy(), contract=contract)
    if contract != COMFY:
        card = coord._snapshot_raw = replace(card, loyalty_discounts=())
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"

    coord._sync_direct_debit_unanswered_issue(card)
    raised = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert (raised is not None) is asked

    # An answer of either value settles it.
    hass.config_entries.async_update_entry(entry, data={**data, "direct_debit": False})
    coord._sync_direct_debit_unanswered_issue(card)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    ("read", "retrievable", "asked"),
    [
        # A month asked for that no archive has, and one none can be asked for.
        (True, True, True),
        (False, False, True),
        # The card of the month may still come, and grant nothing.
        (False, True, False),
    ],
)
async def test_a_customer_whose_signing_card_no_archive_has_is_told_too(
    hass: HomeAssistant, freezer: Any, read: bool, retrievable: bool, asked: bool
) -> None:
    """Such a contract is billed on today's card, loyalty discount included,
    and today's campaign is no credit of it. The tick took that for a signing
    card still on its way and never asked: 86 EUR a year left unsaid."""
    freezer.move_to("2026-12-25 12:00:00+01:00")
    entry = _household("2019-05-10")
    data = {k: v for k, v in entry.data.items() if k != "direct_debit"}
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data=data)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot_raw = replace(
        _comfy(welcome_credit_eur=60.0),
        welcome_credit_signing_month=date(2026, 12, 1),
    )
    coord._snapshot = coord._snapshot_raw
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    hold_month_cards(hass, "luminus", COMFY, coord._snapshot_raw, ())
    if read:
        signed = _month_key("luminus", COMFY, "wallonia", date(2019, 5, 1))
        _monthly_snapshots(hass)[signed] = None
    may_have = Mock(return_value=retrievable)
    with (
        patch.object(cohort, "_month_card_retrievable", may_have),
        patch.object(signing_card, "_month_card_retrievable", may_have),
        patch.object(cohort, "month_card", AsyncMock(return_value=None)),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        await coord._update_body()
    issue_id = f"direct_debit_unanswered_{entry.entry_id}"
    raised = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert (raised is not None) is asked


@pytest.mark.parametrize(
    ("contract", "asked"), [(COMFY, True), ("luminus_maxxfix", False)]
)
async def test_the_flow_asks_a_comfy_household_how_it_pays(
    hass: HomeAssistant, contract: str, asked: bool
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    answers: list[dict[str, Any]] = [
        {"supplier": "luminus", "region": "wallonia"},
        {"contract": contract},
        {"dso": "ores"},
        {"meter": "mono"},
    ]
    for answer in answers:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], answer
        )
    assert (result["step_id"] == "direct_debit") is asked


@pytest.mark.parametrize("answer", [True, False])
async def test_editing_an_entry_from_before_the_question_asks_it(
    hass: HomeAssistant, answer: bool
) -> None:
    """The box comes up unticked, and what is answered is stored, which is
    what the notice sends a household there for."""
    data = {k: v for k, v in _household().data.items() if k != "direct_debit"}
    entry = make_entry(**data)
    entry.add_to_hass(hass)
    result = await _enter_edit_branch(hass, entry)
    asked = False
    answers: dict[str, dict[str, Any]] = {
        "edit": {"supplier": "luminus", "region": "wallonia"},
        "contract": {"contract": COMFY, "contract_start_date": "2024-03-10"},
        "dso": {"dso": "ores"},
        "meter": {"meter": "mono"},
        "direct_debit": {"direct_debit": answer},
    }
    for _ in range(12):
        if result["type"] != "form":
            break
        if result["step_id"] == "direct_debit":
            asked = True
            assert _shown_values(result) == {"direct_debit": False}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], answers.get(result["step_id"] or "", {})
        )
    assert result["type"] == "create_entry" and asked
    assert entry.data["direct_debit"] is answer


async def test_the_projection_shows_what_the_discount_takes_off(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The rolling year's figure falls by the discount its breakdown names, and
    a household that has not answered sees neither."""
    from custom_components.be_electricity_prices.projected_cost import (
        _compute_projected_year_cost,
    )

    freezer.move_to("2026-12-25 12:00:00+01:00")
    card = _comfy(dsos={"ores": DsoOverlay(distribution_single=0.10, transport=0.0145)})

    async def projected(entry: Any) -> tuple[float, dict[str, Any]]:
        breakdown: dict[str, Any] = {}
        snap = resolve_loyalty(entry, card)
        cost = await _compute_projected_year_cost(
            hass,
            entry,
            snap,
            snap,
            billed_peak_kw=0.0,
            today=date(2026, 12, 25),
            signing=snap,
            breakdown=breakdown,
        )
        assert cost is not None
        return cost, breakdown

    with patch.object(energy_meters, "_recorder_daily_kwh", return_value={}):
        paying, with_it = await projected(_household(annual_consumption_kwh=3500.0))
        other, without = await projected(
            _household(annual_consumption_kwh=3500.0, direct_debit=False)
        )
    assert with_it["loyalty_discount_eur"] == pytest.approx(0.10 * 0.20 * 3500.0)
    assert other - paying == pytest.approx(with_it["loyalty_discount_eur"])
    assert "loyalty_discount_eur" not in without


ENECO = ("eneco", "power_fix_one")
COMFY_HELD = ("luminus", COMFY)


@pytest.mark.parametrize(
    ("held", "quoted", "own_side", "target_side"),
    [
        # The household's own row carries it, and no other card's does.
        (COMFY_HELD, ENECO, 1, 0),
        # Quoted on the contract it holds, both sides do.
        (COMFY_HELD, COMFY_HELD, 1, 1),
        # A household new to the card is owed none, however it pays.
        (ENECO, COMFY_HELD, 0, 0),
    ],
)
async def test_the_comparison_page_takes_it_off_the_contract_held(
    hass: HomeAssistant,
    freezer: Any,
    held: tuple[str, str],
    quoted: tuple[str, str],
    own_side: int,
    target_side: int,
) -> None:
    freezer.move_to("2026-04-29 13:00:00+02:00")
    pages = []
    for discounts in ((SECOND_YEAR, THIRD_YEAR), ()):
        entry = _household(supplier=held[0], contract=held[1])
        entry.add_to_hass(hass)
        cards = {
            product: replace(
                _stub_snapshot(*product, 0.20),
                loyalty_discounts=discounts if product == COMFY_HELD else (),
            )
            for product in (held, quoted)
        }
        entry.runtime_data = _real_coordinator(hass, entry, cards[held])
        page = await _compare_placeholders(
            hass,
            entry,
            supplier=quoted[0],
            contract=quoted[1],
            target_snapshot=cards[quoted],
        )
        assert page["error"] == ""
        pages.append(page)
    with_it, without = pages

    def taken_off(token: str) -> float:
        return float(without[token]) - float(with_it[token])

    # A year at 10 % of 0,20 €/kWh, the household having turned two in March.
    a_year = 0.10 * 0.20 * float(with_it["annual_kwh"])
    assert taken_off("current_annual") == pytest.approx(own_side * a_year, abs=0.01)
    assert taken_off("compare_annual") == pytest.approx(target_side * a_year, abs=0.01)
    # The price per kWh stays the card's.
    assert taken_off("current_per_kwh") == taken_off("compare_per_kwh") == 0.0


def _register_card(scale: float, *discounts: LoyaltyDiscount) -> SupplierSnapshot:
    """A Comfy card with day and night prices at ``scale`` of the printed ones,
    on a network area with a price per register."""
    return replace(
        _stub_snapshot("luminus", COMFY, 0.20 * scale),
        energy=FixedRates(
            single=0.20 * scale,
            peak=0.24 * scale,
            offpeak=0.17 * scale,
            yearly_fixed_fee=60.0,
        ),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.11,
                distribution_offpeak=0.08,
                distribution_pic=0.20,
                distribution_medium=0.12,
                distribution_eco=0.05,
                transport=0.03,
            )
        },
        loyalty_discounts=discounts,
    )


def test_each_side_is_netted_at_the_prices_of_its_own_hours() -> None:
    """A register can hold hours of two prices: Wallonia's day one counts 7:00
    to 11:00, at this card's middle price, and 17:00 to 22:00, at its highest.
    Drawn from round the clock it costs the mean of those nine hours, and fed
    at ten it is worth the middle price."""
    card = replace(
        _register_card(1.0),
        energy=TimeOfUseRates(
            peak=0.30, transition=0.20, offpeak=0.10, weekend_rule="daily_bands"
        ),
    )

    def rates(component: str) -> tuple[Any, Any, Any]:
        return _netting_rates(
            card,
            "ores",
            "wallonia",
            datetime(2026, 6, 1, 12, tzinfo=BRUSSELS),
            None,
            "dynamic",
            "bi_horaire",
            dict.fromkeys(range(24), 1.0),
            {hour: float(hour == 10) for hour in range(24)},
            component,
        )

    export, weights, (drawn, fed) = rates("energy")
    assert export == pytest.approx(0.20)
    assert drawn[0] == pytest.approx((4 * 0.20 + 5 * 0.30) / 9)
    assert fed[0] == pytest.approx(0.20)
    assert weights[0][0] / sum(weights[0]) == pytest.approx(9 / 24)
    assert weights[1][0] > weights[1][1] == 0.0
    # The network and the levies are the register's own, whichever way it turns.
    export_all, _, (drawn_all, fed_all) = rates("all_in")
    rest = drawn_all[0] - drawn[0]
    assert rest >= 0.11 + 0.03
    assert fed_all[0] - fed[0] == pytest.approx(rest)
    assert export_all - export == pytest.approx(rest)


async def _sunny_midday(
    _hass: Any, entity_id: str, start: date, end: date, period: str
) -> list[tuple[datetime, float]]:
    """An evening draw, and more sun from ten to four than the register it
    shines in draws all year."""
    rows: dict[datetime, float] = {}
    moment = dt_util.as_utc(dt_util.start_of_local_day(start))
    until = dt_util.as_utc(dt_util.start_of_local_day(end + timedelta(days=1)))
    while moment < until:
        local = dt_util.as_local(moment)
        kwh = (
            0.3 + 0.3 * (18 <= local.hour <= 21)
            if entity_id == "sensor.cons"
            else 1.2 * (10 <= local.hour <= 15)
        )
        row = (
            moment
            if period == "hour"
            else dt_util.as_utc(dt_util.start_of_local_day(local))
        )
        rows[row] = rows.get(row, 0.0) + kwh
        moment += timedelta(hours=1)
    return sorted(rows.items())


REVERSING = {
    "solar_regime": "compensation",
    "solar_kva": 5.0,
    "consumption_kwh": "sensor.cons",
    "injection_kwh": "sensor.inj",
}


@pytest.mark.parametrize(
    ("meter", "mode"),
    [
        ("mono", "bi_horaire"),
        ("bi", "bi_horaire"),
        ("mono", "impact"),
        ("bi", "impact"),
    ],
)
async def test_the_year_ahead_nets_each_register_before_the_discount(
    hass: HomeAssistant, freezer: Any, meter: str, mode: str
) -> None:
    """A register that runs backwards over the year bills nothing and shelters
    no other, so a tenth off what the others bill is the bill of a card whose
    energy costs a tenth less: the projection and the year-end cost."""
    from custom_components.be_electricity_prices.projected_cost import (
        _compute_projected_year_cost,
    )
    from custom_components.be_electricity_prices.year_end_cost import (
        _compute_year_end_cost,
    )

    freezer.move_to("2026-12-25 23:59:00+01:00")
    today = date(2026, 12, 25)

    async def figures(card: SupplierSnapshot) -> tuple[float, float]:
        entry = _household("2022-06-01", meter=meter, dso_tariff_mode=mode, **REVERSING)
        snap = resolve_loyalty(entry, card)
        projected = await _compute_projected_year_cost(
            hass, entry, snap, snap, billed_peak_kw=0.0, today=today, signing=snap
        )
        year_end = await _compute_year_end_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            snap,
            today,
            energy_index=None,
            previous_eur=0.0,
            breakdown={},
        )
        assert projected is not None and year_end is not None
        return projected, year_end

    with (
        patch.object(energy_meters, "_read_deltas", new=_sunny_midday),
        patch.object(energy_meters, "_live_today_kwh", AsyncMock(return_value=None)),
    ):
        full = await figures(_register_card(1.0))
        discounted = await figures(_register_card(1.0, SECOND_YEAR, THIRD_YEAR))
        lower = await figures(_register_card(0.9))
    assert discounted == pytest.approx(lower, abs=0.01)
    assert all(a - b > 5.0 for a, b in zip(full, discounted, strict=True))


@pytest.mark.parametrize("what_if", ["compensation", "none"])
async def test_every_figure_of_the_page_takes_it_off_what_each_register_bills(
    hass: HomeAssistant, freezer: Any, what_if: str
) -> None:
    """The contract held on both sides of the page, and beside another regime
    the contract as configured, which the note gives: each is what a card whose
    energy costs a tenth less would quote."""
    freezer.move_to("2026-04-29 13:00:00+02:00")

    async def page(card: SupplierSnapshot) -> dict[str, str]:
        entry = _household("2022-06-01", meter="bi", **REVERSING)
        entry.add_to_hass(hass)
        entry.runtime_data = _real_coordinator(hass, entry, card)
        with (
            patch.object(energy_meters, "_read_deltas", new=_sunny_midday),
            patch.object(
                energy_meters, "_live_today_kwh", AsyncMock(return_value=None)
            ),
        ):
            quoted = await _compare_placeholders(
                hass,
                entry,
                supplier="luminus",
                contract=COMFY,
                target_snapshot=card,
                meter="bi",
                solar_regime=what_if,
            )
        assert quoted["error"] == ""
        return {
            token: quoted[token]
            for token in ("current_annual", "compare_annual", "solar_note")
        }

    full = await page(_register_card(1.0))
    discounted = await page(_register_card(1.0, SECOND_YEAR, THIRD_YEAR))
    assert discounted == await page(_register_card(0.9))
    assert float(full["current_annual"]) - float(discounted["current_annual"]) > 10.0
    # The contract as configured is only named beside another regime.
    assert (full["solar_note"] != discounted["solar_note"]) is (what_if == "none")
