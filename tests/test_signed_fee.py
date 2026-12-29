"""A yearly fee typed on a contract whose prices take no signing rate (#224):
a variable, time-of-use or Tarif Impact card, whose fee follows no index.

The Flow figures are those of Engie's Walloon cards of June and December 2026.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices.cohort import (
    _cohort_legs,
    _effective_snapshot_for_month,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.fees import (
    _compute_prosumer,
    yearly_fixed_fee_for_meter,
)
from custom_components.be_electricity_prices.flow_schemas import _signed_rate_schema
from custom_components.be_electricity_prices.flow_wizard import _WizardStepsMixin
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers._rates import (
    ImpactRates,
    SpotMonthlyRates,
    TimeOfUseRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    SupplierSnapshot,
    TaxOverlay,
)
from tests import make_entry, make_snapshot
from tests.harness import MockConfigEntry

_JUNE = VariableRates(
    current=0.16609173920000003,
    peak=0.1806045596,
    offpeak=0.1448865664,
    formula_factor=1.2338400000000003,
    formula_base=0.027741260000000004,
    month_indexed=True,
    index_realised=0.11213,
    yearly_fixed_fee=59.0,
)
_DECEMBER = VariableRates(
    current=0.31027,
    peak=0.3389,
    offpeak=0.2658,
    formula_factor=1.2433800000000002,
    formula_base=0.0207389,
    month_indexed=True,
    yearly_fixed_fee=59.0,
)


def _flow(**data: Any) -> MockConfigEntry:
    return make_entry(
        supplier="engie",
        contract="engie_flow",
        **{"contract_start_date": "2026-06-01", **data},
    )


def _card(energy: Any) -> SupplierSnapshot:
    return make_snapshot(supplier="engie", contract="engie_flow", energy=energy)


async def _billed(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    today: Any,
    *,
    signing: Any = _JUNE,
    month: tuple[date, Any] | None = None,
) -> SupplierSnapshot:
    """``today``'s card, or ``month``'s, as ``entry`` is billed on it, with
    ``signing`` the archived card of the signing month."""
    current = _card(today)
    args = (hass, MagicMock(), EXTRACTORS["engie"], entry.data["contract"], "wallonia")
    with (
        patch(
            "custom_components.be_electricity_prices.cohort.month_card",
            AsyncMock(return_value=None if signing is None else _card(signing)),
        ),
        patch(
            "custom_components.be_electricity_prices.cohort._snapshot_for_month",
            AsyncMock(return_value=None if month is None else _card(month[1])),
        ),
    ):
        if month is None:
            return (await _cohort_legs(*args, entry, current)).splice(current)
        return await _effective_snapshot_for_month(*args, month[0], current, entry)


@pytest.mark.parametrize("api_key", [None, "k"])
@pytest.mark.parametrize("signing", [None, _JUNE])
@pytest.mark.parametrize(
    "month",
    [None, (date(2026, 6, 1), _JUNE), (date(2026, 9, 1), _DECEMBER)],
)
@pytest.mark.parametrize("fee", [0.0, 25.0])
async def test_the_fee_is_replaced_and_nothing_else(
    hass: HomeAssistant,
    freezer: Any,
    api_key: str | None,
    signing: Any,
    month: Any,
    fee: float,
) -> None:
    """With or without a day-ahead source and an archived signing card, on
    the live tick, the signing month and a later one. 0 is a fee."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    key = {} if api_key is None else {"api_key": api_key}
    card = await _billed(hass, _flow(**key), _DECEMBER, signing=signing, month=month)
    typed = await _billed(
        hass,
        _flow(manual_yearly_fee=fee, **key),
        _DECEMBER,
        signing=signing,
        month=month,
    )
    assert card.energy.yearly_fixed_fee == 59.0
    assert typed.energy.yearly_fixed_fee == fee
    assert replace(typed.energy, yearly_fixed_fee=59.0) == card.energy
    assert replace(typed, energy=card.energy) == card


async def test_a_signing_month_its_supplier_settled_takes_the_fee_too(
    hass: HomeAssistant, freezer: Any
) -> None:
    """That month bills the rates its supplier states rather than the leg."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    stated = replace(_JUNE, current=0.2, settled_as_stated=True)
    billed = await _billed(
        hass,
        _flow(manual_yearly_fee=0.0, api_key="k"),
        _DECEMBER,
        month=(date(2026, 6, 1), stated),
    )
    assert billed.energy == replace(stated, yearly_fixed_fee=0.0)


async def test_a_month_before_the_contract_keeps_its_card_s_fee(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-12-22 12:00:00+01:00")
    billed = await _billed(
        hass, _flow(manual_yearly_fee=0.0), _DECEMBER, month=(date(2026, 5, 1), _JUNE)
    )
    assert billed.energy.yearly_fixed_fee == 59.0


async def test_a_fee_left_with_another_contract_s_rates_is_not_billed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry moved off a dynamic contract before the flow dropped its
    figures still holds them all, and none is this contract's."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    entry = _flow(
        manual_yearly_fee=42.4, manual_energy_factor=1.05, manual_energy_base=0.0135
    )
    assert (await _billed(hass, entry, _DECEMBER)).energy.yearly_fixed_fee == 59.0


@pytest.mark.parametrize(
    ("supplier", "contract", "energy"),
    [
        (
            "engie",
            "engie_empower_flextime",
            TimeOfUseRates(
                peak=0.3, transition=0.25, offpeak=0.2, yearly_fixed_fee=59.0
            ),
        ),
        (
            "octaplus",
            "octaplus_fixed_impact",
            ImpactRates(pic=0.3, medium=0.2, eco=0.1, yearly_fixed_fee=59.0),
        ),
    ],
)
async def test_a_banded_contract_takes_the_fee(
    hass: HomeAssistant, freezer: Any, supplier: str, contract: str, energy: Any
) -> None:
    freezer.move_to("2026-12-22 12:00:00+01:00")
    entry = make_entry(
        supplier=supplier,
        contract=contract,
        contract_start_date="2026-06-01",
        manual_yearly_fee=0.0,
    )
    billed = await _billed(hass, entry, energy, signing=None)
    assert billed.energy == replace(energy, yearly_fixed_fee=0.0)


async def test_a_night_circuit_bills_the_typed_fee(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card's own exclusive-night charge would be billed instead of it."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    energy = replace(_DECEMBER, yearly_fixed_fee_exclusive_night=20.0)
    billed = await _billed(hass, _flow(manual_yearly_fee=5.0), energy, signing=None)
    assert yearly_fixed_fee_for_meter(billed.energy, "exclusive_night") == 5.0


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_an_edit_does_not_offer_a_fee_left_with_another_contract_s_rates(
    hass: HomeAssistant,
) -> None:
    """Saved as shown it lost the figures beside it, the one sign that it is
    not this contract's, and was billed from then on."""
    entry = _flow(
        manual_yearly_fee=42.4, manual_energy_factor=1.05, manual_energy_base=0.0135
    )
    entry.add_to_hass(hass)
    configure = hass.config_entries.options.async_configure
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await configure(result["flow_id"], {"next_step_id": "edit"})
    result = await configure(
        result["flow_id"], {"supplier": "engie", "region": "wallonia"}
    )
    result = await configure(
        result["flow_id"],
        {"contract": "engie_flow", "contract_start_date": "2026-06-01"},
    )
    assert result["step_id"] == "signed_rate"
    schema = result["data_schema"]
    assert schema is not None
    fee, discount = schema.schema
    assert fee == "manual_yearly_fee" and fee.description is None
    assert discount == "manual_welcome_discount" and discount.description is None


@pytest.mark.parametrize(("deducts", "fee"), [(True, 100.0), (False, 121.0)])
async def test_a_business_that_deducts_vat_bills_the_fee_without_it(
    hass: HomeAssistant, freezer: Any, deducts: bool, fee: float
) -> None:
    """The box asks for the fee VAT included."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    entry = make_entry(
        supplier="engie",
        contract="engie_pro_flow",
        contract_start_date="2026-06-01",
        manual_yearly_fee=121.0,
        include_vat=not deducts,
    )
    card = make_snapshot(
        supplier="engie",
        contract="engie_pro_flow",
        energy=_DECEMBER,
        taxes=TaxOverlay(
            federal_excise=0.05, energy_contribution=0.0, published_vat_rate=0.21
        ),
    )
    with patch(
        "custom_components.be_electricity_prices.cohort.month_card",
        AsyncMock(return_value=None),
    ):
        legs = await _cohort_legs(
            hass,
            MagicMock(),
            EXTRACTORS["engie"],
            "engie_pro_flow",
            "wallonia",
            entry,
            card,
        )
    assert legs.energy is not None
    assert legs.energy.yearly_fixed_fee == pytest.approx(fee)


@pytest.mark.parametrize(
    ("supplier", "asked"), [("engie", True), ("social", False), ("custom", False)]
)
def test_the_social_tariff_and_a_custom_entry_are_not_asked(
    supplier: str, asked: bool
) -> None:
    flow = SimpleNamespace(
        _data={"supplier": supplier, "contract_start_date": "2026-06-01"}
    )
    assert _WizardStepsMixin._needs_manual_rate(flow) is asked  # type: ignore[arg-type]


def test_only_the_fee_is_asked_of_such_a_contract() -> None:
    asked = {
        contract: [
            str(key)
            for key in _signed_rate_schema(
                make_entry(supplier=supplier, contract=contract).data
            ).schema
        ]
        for supplier, contract in (
            ("engie", "engie_flow"),
            ("engie", "engie_empower_flextime"),
            ("octaplus", "octaplus_fixed_impact"),
            ("eneco", "power_fix"),
        )
    }
    assert asked.pop("power_fix")[0] == "manual_energy_single"
    assert set(map(tuple, asked.values())) == {("manual_yearly_fee",)}


@pytest.mark.parametrize("api_key", [None, "k"])
@pytest.mark.parametrize(
    ("month", "held"),
    [
        # The live tick, a month after the signing one, and a month before.
        (None, True),
        (date(2026, 9, 1), True),
        (date(2026, 3, 1), False),
    ],
)
@pytest.mark.parametrize("signed", [70.2, None])
async def test_the_supplier_s_solar_charge_is_held_with_the_standing_charge(
    hass: HomeAssistant,
    freezer: Any,
    api_key: str | None,
    month: date | None,
    held: bool,
    signed: float | None,
) -> None:
    """Mega and OCTA+ print a charge per kVA of a compensation install in the
    price box, "valables pour tout contrat signé en 11/2025", under the
    standing charge. It followed each month's card: Smart Flex moved from
    70,20 EUR per kVA in November 2025 to 116,40 in December 2026. A signing
    card asking none owes none: Mega's Walloon Dynamic cards of May and June
    2026 print no such line, and those of July on do."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    key = {} if api_key is None else {"api_key": api_key}
    entry = _flow(**key)
    current = replace(_card(_DECEMBER), supplier_prosumer_eur_per_kva_year=116.4)
    signing = replace(_card(_JUNE), supplier_prosumer_eur_per_kva_year=signed)
    args = (hass, MagicMock(), EXTRACTORS["engie"], entry.data["contract"], "wallonia")
    with (
        patch(
            "custom_components.be_electricity_prices.cohort.month_card",
            AsyncMock(return_value=signing),
        ),
        patch(
            "custom_components.be_electricity_prices.cohort._snapshot_for_month",
            AsyncMock(return_value=current),
        ),
    ):
        if month is None:
            billed = (await _cohort_legs(*args, entry, current)).splice(current)
        else:
            billed = await _effective_snapshot_for_month(*args, month, current, entry)
    assert billed.supplier_prosumer_eur_per_kva_year == (
        (signed or 0.0) if held else 116.4
    )


@pytest.mark.parametrize("api_key", [None, "k"])
@pytest.mark.parametrize("month", [None, date(2026, 9, 1)])
async def test_a_signing_card_without_a_formula_keeps_its_two_charges(
    hass: HomeAssistant, freezer: Any, api_key: str | None, month: date | None
) -> None:
    """Mega's Online Flex card of April 2025 prints a price and no formula, so
    each month bills the rate of its own card. The standing charge and the solar
    charge became that card's too: 45,00 EUR a year for the 21,20 signed, and
    116,40 EUR per kVA for 88,08."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    key = {} if api_key is None else {"api_key": api_key}
    current = replace(
        _card(replace(_DECEMBER, yearly_fixed_fee=45.0)),
        supplier_prosumer_eur_per_kva_year=116.4,
    )
    signing = replace(
        _card(VariableRates(current=0.1099, yearly_fixed_fee=21.2)),
        supplier_prosumer_eur_per_kva_year=88.08,
    )

    async def billed(entry: MockConfigEntry) -> SupplierSnapshot:
        args = (hass, MagicMock(), EXTRACTORS["engie"], "engie_flow", "wallonia")
        with (
            patch(
                "custom_components.be_electricity_prices.cohort.month_card",
                AsyncMock(return_value=signing),
            ),
            patch(
                "custom_components.be_electricity_prices.cohort._snapshot_for_month",
                AsyncMock(return_value=current),
            ),
        ):
            if month is None:
                return (await _cohort_legs(*args, entry, current)).splice(current)
            return await _effective_snapshot_for_month(*args, month, current, entry)

    unsigned = await billed(_flow(contract_start_date=None, **key))
    assert unsigned.energy.yearly_fixed_fee == 45.0
    assert isinstance(unsigned.energy, SpotMonthlyRates) == (api_key is not None)
    assert await billed(_flow(**key)) == replace(
        unsigned,
        energy=replace(unsigned.energy, yearly_fixed_fee=21.2),
        supplier_prosumer_eur_per_kva_year=88.08,
    )


async def test_the_solar_charge_sensor_shows_what_the_bill_counts(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The sensor kept the charge of the running card: a Mega Cosy Fixed
    signed in January 2026 showed 84,25 EUR a month in December, and its bill
    counts 65,80."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    entry = _flow(solar_regime="compensation", solar_kva=5.0)
    entry.add_to_hass(hass)
    current = replace(_card(_DECEMBER), supplier_prosumer_eur_per_kva_year=116.4)
    signing = replace(_card(_JUNE), supplier_prosumer_eur_per_kva_year=70.2)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._set_snapshot(current)
    # Setup's own tick, which reads no month's card.
    coordinator._meter_reads_deferred = True
    with (
        patch.object(coordinator, "_fill_profiles", AsyncMock()),
        patch.object(coordinator, "_maybe_refresh_snapshot", AsyncMock()),
        patch.object(coordinator, "_track_monthly_peak", AsyncMock()),
        patch.object(coordinator, "_save_persistent", AsyncMock()),
        patch(
            "custom_components.be_electricity_prices.cohort.month_card",
            AsyncMock(return_value=signing),
        ),
    ):
        data = await coordinator._update_body()
    held = replace(current, supplier_prosumer_eur_per_kva_year=70.2)
    assert _compute_prosumer(held, entry) != _compute_prosumer(current, entry)
    assert data.prosumer_cost_eur == _compute_prosumer(held, entry)
