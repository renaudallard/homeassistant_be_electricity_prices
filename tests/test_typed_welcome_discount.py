"""A welcome discount typed on the signing-rate step (#234): the percentage a
contract states for its first year where its card prints another offer.

The reporter's Luminus Comfy contract takes 43 % off the energy price, in the
month the card said 30.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices import cohort
from custom_components.be_electricity_prices.config_flow import _card_figures
from custom_components.be_electricity_prices.const import (
    WELCOME_CREDIT_ANNIVERSARY,
    WELCOME_CREDIT_PRO_RATA,
)
from custom_components.be_electricity_prices.contract_periods import previous_periods
from custom_components.be_electricity_prices.flow_schemas import _signed_rate_schema
from custom_components.be_electricity_prices.flow_switch import _record_switch
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers._rates import FixedRates
from custom_components.be_electricity_prices.providers.base import (
    LoyaltyDiscount,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.signing_month import (
    credited_from,
    with_typed_discount,
)
from custom_components.be_electricity_prices.snapshot_resolve import _resolve_snapshot
from custom_components.be_electricity_prices.welcome_credit import (
    _welcome_credit_eur,
    grants_a_welcome_credit,
)
from tests import make_entry, make_snapshot
from tests.harness import MockConfigEntry
from tests.test_compare_own_contract import (
    _compare_placeholders,
    _real_coordinator,
    _stub_snapshot,
)

_LOYALTY = (LoyaltyDiscount(after_months=12, pct_of_energy=0.05),)


def _comfy(**data: Any) -> MockConfigEntry:
    return make_entry(
        supplier="luminus",
        contract="luminus_comfy",
        **{"contract_start_date": "2026-10-12", **data},
    )


def _card(contract: str = "luminus_comfy", **credit: Any) -> SupplierSnapshot:
    """October's Comfy card: 30 % for a new customer signing in October."""
    offer: dict[str, Any] = {
        "welcome_credit_pct_of_energy": 0.3,
        "welcome_credit_signing_month": date(2026, 10, 1),
        **credit,
    }
    card = make_snapshot(
        supplier="luminus", contract=contract, energy=FixedRates(single=0.2443)
    )
    return replace(card, loyalty_discounts=_LOYALTY, **offer)


async def _signing(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    card: SupplierSnapshot,
    *,
    archived: SupplierSnapshot | None = None,
    contract: str = "luminus_comfy",
    cached_only: bool = False,
) -> SupplierSnapshot:
    with patch.object(cohort, "month_card", AsyncMock(return_value=archived)):
        return await cohort.signing_month_snapshot(
            hass,
            MagicMock(),
            EXTRACTORS["luminus"],
            contract,
            "wallonia",
            entry,
            card,
            cached_only=cached_only,
        )


async def test_the_typed_discount_takes_the_place_of_the_cards(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Off the archived signing card, with nothing else on it moved."""
    freezer.move_to("2026-12-29 12:00:00+01:00")
    december = _card(
        welcome_credit_pct_of_energy=0.2, welcome_credit_signing_month=date(2026, 12, 1)
    )
    blank = await _signing(hass, _comfy(), december, archived=_card())
    typed = await _signing(
        hass, _comfy(manual_welcome_discount=43.0), december, archived=_card()
    )
    assert blank == _card()
    assert typed.welcome_credit_pct_of_energy == pytest.approx(0.43)
    assert typed.loyalty_discounts == _LOYALTY
    assert replace(typed, welcome_credit_pct_of_energy=0.3) == blank


@pytest.mark.parametrize("start", ["2026-10-12", "2026-12-12"])
async def test_a_discount_of_0_grants_nothing(
    hass: HomeAssistant, freezer: Any, start: str
) -> None:
    freezer.move_to("2026-12-29 12:00:00+01:00")
    entry = _comfy(contract_start_date=start, manual_welcome_discount=0.0)
    card = _card(welcome_credit_signing_month=None)
    signed = await _signing(hass, entry, card, archived=card)
    assert grants_a_welcome_credit(card)
    assert not grants_a_welcome_credit(signed)


async def test_what_withholds_the_cards_offer_leaves_the_typed_discount(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card of another signing month, one not read yet and a household its
    supplier had already."""
    freezer.move_to("2026-12-29 12:00:00+01:00")
    december = _card(welcome_credit_signing_month=date(2026, 12, 1))
    before = {
        "supplier": "luminus",
        "contract": "luminus_comfy_plus",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
    }
    moved = _record_switch(before, date(2026, 10, 12))
    known = {"previous_contracts": moved["previous_contracts"]}
    for data, cached_only in (
        ({}, False),
        ({}, True),
        ({**known, "contract_start_date": "2026-12-01"}, False),
    ):
        for typed, granted in ((None, None), (43.0, 0.43)):
            entry = _comfy(
                **data,
                **({} if typed is None else {"manual_welcome_discount": typed}),
            )
            new = replace(december, welcome_credit_new_customers=True)
            card = _resolve_snapshot(entry, new)
            signed = await _signing(hass, entry, card, cached_only=cached_only)
            assert signed.welcome_credit_pct_of_energy == granted, (data, cached_only)


async def test_a_start_before_the_product_was_sold_places_no_first_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Mega's Zen Fixed, first sold in February 2026: the household moved to it
    on a day nothing names, until it types the card month."""
    freezer.move_to("2026-12-29 12:00:00+01:00")
    entry = make_entry(
        supplier="mega",
        contract="mega_zen_fixed",
        contract_start_date="2025-11-01",
        manual_welcome_discount=43.0,
    )
    assert credited_from(entry) is None
    entry = make_entry(
        supplier="mega",
        contract="mega_zen_fixed",
        contract_start_date="2025-11-01",
        tariff_card_date="2026-03-01",
        manual_welcome_discount=43.0,
    )
    assert credited_from(entry) == date(2026, 3, 1)


async def test_a_contract_left_keeps_it_on_a_card_standing_in(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The entry's present card, of another supplier, where the one left gives
    none: the yearly fee typed beside the discount is billed on it too."""
    freezer.move_to("2026-12-29 12:00:00+01:00")
    entry = _comfy(manual_welcome_discount=43.0)
    stand_in = make_snapshot(supplier="eneco", contract="power_fix")
    signed = await _signing(hass, entry, stand_in)
    assert signed.supplier == "eneco"
    assert signed.welcome_credit_pct_of_energy == pytest.approx(0.43)


def test_a_ceiling_left_without_its_credit_does_not_hold_it() -> None:
    entry = _comfy(manual_welcome_discount=43.0)
    card = _card(welcome_credit_pct_of_energy=None, welcome_credit_cap_eur=10.0)
    signed = with_typed_discount(card, entry, "luminus_comfy")
    assert signed.welcome_credit_cap_eur is None


async def test_it_replaces_an_offer_of_another_shape_and_when_it_is_paid(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Free kWh or a lump after a year become a share of what each kWh of the
    first year was billed, owed whoever pays by direct debit. The bonus on the
    feed-in is no discount on the energy drawn and stays, over the year."""
    freezer.move_to("2026-12-29 12:00:00+01:00")
    lump = replace(
        _card(
            welcome_credit_pct_of_energy=None,
            welcome_credit_eur=100.0,
            welcome_credit_kwh=750.0,
            welcome_credit_injection_eur_per_kwh=0.01,
            welcome_credit_cap_eur=120.0,
            welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
            welcome_credit_lump_capped=True,
            welcome_credit_requires_direct_debit=True,
        )
    )
    entry = _comfy(manual_welcome_discount=43.0)
    signed = await _signing(hass, entry, lump, archived=lump)
    assert signed.welcome_credit_kind == WELCOME_CREDIT_PRO_RATA
    assert signed.welcome_credit_requires_direct_debit is False
    credit = _welcome_credit_eur(
        signed,
        date(2026, 10, 12),
        date(2026, 1, 1),
        date(2026, 12, 29),
        10.0,
        3500.0,
        0.2443,
        3000.0,
        drawn_kwh=790.0,
    )
    bonus = 0.01 * 3000.0 * 79 / 365
    assert credit == pytest.approx(0.43 * 790.0 * 0.2443 + bonus)


async def test_another_contract_keeps_its_cards_offer(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A candidate on the comparison page is priced on the entry's settings."""
    freezer.move_to("2026-10-29 12:00:00+01:00")
    other = _card("luminus_comfyflex", welcome_credit_pct_of_energy=0.27)
    entry = _comfy(manual_welcome_discount=43.0)
    signed = await _signing(hass, entry, other, contract="luminus_comfyflex")
    assert signed == other


@pytest.mark.usefixtures("quiet_recorder")
async def test_the_comparison_page_quotes_the_own_contract_with_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The own row and the own contract quoted as another alike."""
    freezer.move_to("2026-10-29 12:00:00+01:00")
    card = replace(
        _stub_snapshot("luminus", "luminus_comfy", 0.2),
        welcome_credit_pct_of_energy=0.3,
    )
    quoted = []
    for typed in ({}, {"manual_welcome_discount": 43.0}):
        entry = _comfy(contract_start_date="2026-10-29", **typed)
        entry.add_to_hass(hass)
        entry.runtime_data = _real_coordinator(hass, entry, card)
        p = await _compare_placeholders(
            hass,
            entry,
            supplier="luminus",
            contract="luminus_comfy",
            target_snapshot=card,
            meter="mono",
        )
        assert p["error"] == ""
        assert p["current_annual"] == p["compare_annual"]
        quoted.append(float(p["current_annual"]))
    # 13 points more of 3.500 kWh at 0,20.
    assert quoted[0] - quoted[1] == pytest.approx(0.13 * 3500.0 * 0.2, abs=0.02)


def test_a_recorded_switch_keeps_it_with_the_contract_left() -> None:
    entry = _comfy(contract_start_date="2026-02-01", manual_welcome_discount=43.0)
    moved = _record_switch(dict(entry.data), date(2026, 9, 1))
    assert "manual_welcome_discount" not in moved
    [left] = previous_periods(moved, date(2026, 1, 1), date(2026, 12, 29))
    assert left.data["manual_welcome_discount"] == 43.0


@pytest.mark.parametrize(
    ("contract", "supplier"),
    [("power_fix", "eneco"), ("engie_flow", "engie"), ("luminus_dynamic", "luminus")],
)
def test_it_is_asked_with_a_start_date_alone(contract: str, supplier: str) -> None:
    """The first year counts from it: beside a card month alone it would
    credit nothing."""
    dated: tuple[tuple[dict[str, Any], bool], ...] = (
        ({"contract_start_date": "2026-10-12"}, True),
        ({"tariff_card_date": "2026-10-01"}, False),
    )
    for data, asked in dated:
        entry = make_entry(supplier=supplier, contract=contract, **data)
        shown = [str(key) for key in _signed_rate_schema(dict(entry.data)).schema]
        assert ("manual_welcome_discount" in shown) is asked
        assert "manual_yearly_fee" in shown


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_box_is_checked_kept_and_cleared(hass: HomeAssistant) -> None:
    entry = _comfy()
    entry.add_to_hass(hass)
    configure = hass.config_entries.options.async_configure

    async def _step() -> Any:
        result: Any = await hass.config_entries.options.async_init(entry.entry_id)
        result = await configure(result["flow_id"], {"next_step_id": "edit"})
        result = await configure(
            result["flow_id"], {"supplier": "luminus", "region": "wallonia"}
        )
        result = await configure(
            result["flow_id"],
            {"contract": "luminus_comfy", "contract_start_date": "2026-10-12"},
        )
        assert result["step_id"] == "signed_rate"
        return result

    async def _save(result: Any) -> None:
        answers = {
            "dso": "ores",
            "meter": "mono",
            "dso_tariff_mode": "simple",
            "direct_debit": False,
            "solar_kva": "0",
            "solar_regime": "none",
        }
        while result["type"] == "form":
            asked = {str(key) for key in result["data_schema"].schema}
            given = {key: answers.pop(key) for key in asked & answers.keys()}
            result = await configure(result["flow_id"], given)
        assert result["type"] == "create_entry" and not answers

    result = await _step()
    for wrong in ("100,5", "-1", "43 %"):
        result = await configure(result["flow_id"], {"manual_welcome_discount": wrong})
        assert result["errors"] == {"manual_welcome_discount": "invalid_number"}
    result = await configure(result["flow_id"], {"manual_welcome_discount": "43,5"})
    await _save(result)
    assert entry.data["manual_welcome_discount"] == 43.5

    result = await _step()
    [box] = [k for k in result["data_schema"].schema if k == "manual_welcome_discount"]
    assert box.description == {"suggested_value": "43.5"}
    await _save(await configure(result["flow_id"], {}))
    assert "manual_welcome_discount" not in entry.data


async def test_the_cards_own_offer_is_shown_beside_the_box(
    hass: HomeAssistant,
) -> None:
    """In whatever shape: a lump the box is about to replace read "-"."""
    entry = _comfy()
    none: dict[str, Any] = {"welcome_credit_pct_of_energy": None}
    shown = []
    for card in (
        _card(),
        _card(**none),
        _card(**none, welcome_credit_eur=100.0, welcome_credit_eur_per_kwh=0.0477),
        _card(**none, welcome_credit_kwh=750.0),
    ):
        entry.runtime_data = _real_coordinator(hass, entry, card)
        shown.append(_card_figures(entry, entry.data)["card_welcome_offer"])
    assert shown == ["30 %", "-", "100 EUR + 0.0477 EUR/kWh", "750 kWh"]
