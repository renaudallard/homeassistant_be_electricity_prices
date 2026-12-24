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

"""End-to-end test that the OptionsFlow can change every parameter."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import data_entry_flow
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    compare_household,
    snapshot_resolve,
)
from custom_components.be_electricity_prices.compare_table import RankedRow
from custom_components.be_electricity_prices.const import (
    CONF_ANNUAL_CONSUMPTION_KWH,
    CONF_CONTRACT_END_DATE,
    CONF_CONTRACT_START_DATE,
    CONF_INCLUDE_VAT,
    CONF_TARIFF_CARD_DATE,
    DOMAIN,
)
from custom_components.be_electricity_prices.flow_switch import _validate_contract_dates
from custom_components.be_electricity_prices.signing_month import _parse_iso_date
from tests import FakeBody, as_the_frontend_fills, dats24_leaving, make_entry
from tests.harness import MockConfigEntry


@pytest.fixture(autouse=True)
def _bypass_setup() -> Iterator[MagicMock]:
    with patch(
        "custom_components.be_electricity_prices.async_setup_entry",
        return_value=True,
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def _bypass_entsoe_validation() -> Iterator[MagicMock]:
    """Default to a passing ENTSO-E key check so the dynamic flow doesn't
    actually hit transparency.entsoe.eu in tests. Individual tests can
    re-patch this to assert the error paths."""
    # Patch BOTH bindings. flow_schemas defines the validator, but config_flow
    # and compare_flow each imported it BY VALUE, so patching the definition
    # site reaches neither: the install step would go unpatched and the compare
    # API-key step would make a live request to transparency.entsoe.eu.
    with (
        patch(
            "custom_components.be_electricity_prices.flow_wizard._validate_entsoe_key",
            return_value=None,
        ) as mock,
        patch(
            "custom_components.be_electricity_prices.compare_flow._validate_entsoe_key",
            return_value=None,
        ),
    ):
        yield mock


def _make_entry() -> MockConfigEntry:
    return make_entry()


async def _enter_edit_branch(
    hass: HomeAssistant, entry: MockConfigEntry
) -> ConfigFlowResult:
    """Open OptionsFlow and select the 'edit' branch from the init menu.

    The menu is the new top-level surface that gates the existing
    edit flow vs the one-off compare quote. Returns the form result
    for the supplier+region step (step_id="edit"), which existing
    tests then drive as before.
    """
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == data_entry_flow.FlowResultType.MENU
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit"}
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "edit"
    return result


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_edit_branch_offers_a_withdrawn_supplier_it_already_has(
    hass: HomeAssistant,
) -> None:
    """A withdrawn supplier is hidden from new setups but must stay in the
    dropdown of an entry that already uses it: HA's SelectSelector rejects a
    default outside its options, which would make the entry uneditable."""
    entry = make_entry(
        supplier="dats24", contract="dats24_groen_variabel", region="flanders"
    )
    entry.add_to_hass(hass)

    with dats24_leaving():
        result = await _enter_edit_branch(hass, entry)
    data_schema = result["data_schema"]
    assert data_schema is not None
    schema = data_schema.schema
    marker = next(k for k in schema if str(k) == "supplier")
    selector = schema[marker]
    assert marker.default() == "dats24"
    assert "dats24" in {o["value"] for o in selector.config["options"]}
    # The selector must accept its own default. This is the real failure
    # mode: an out-of-options default raises InInvalid and the step dies.
    assert selector(marker.default()) == "dats24"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_edit_branch_offers_a_withdrawn_contract_it_already_has(
    hass: HomeAssistant,
) -> None:
    """The contract twin of the test above: the entry on a product its
    supplier stopped selling keeps it as the default it can be submitted
    with."""
    entry = make_entry(supplier="octaplus", contract="octaplus_flux", region="wallonia")
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "octaplus", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    data_schema = result["data_schema"]
    assert data_schema is not None
    marker = next(k for k in data_schema.schema if str(k) == "contract")
    selector = data_schema.schema[marker]
    options = {o["value"] for o in selector.config["options"]}
    assert marker.default() == "octaplus_flux"
    assert "octaplus_flux" in options
    assert selector(marker.default()) == "octaplus_flux"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_an_impact_product_is_not_asked_which_tariff_mode(
    hass: HomeAssistant,
) -> None:
    """An Impact card bands its ENERGY on the CWaPE incitative schedule, which
    exists only under that tariff configuration. Offering the standard mode
    pre-selected let a user bill the two legs off different structures: the
    energy routed by Impact band while the network took the standard jour and
    nuit columns, and the Walloon fixed term charged on top of both."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "octaplus", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "octaplus_boostfix_impact"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    # An Impact card requires a smart meter, so the meter step offers one.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "dynamic"}
    )
    # Straight past the question to the solar step, with the mode decided.
    assert result["step_id"] == "solar"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert entry.data["dso_tariff_mode"] == "impact"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_meters_step_refuses_one_sensor_in_two_fields(
    hass: HomeAssistant,
) -> None:
    """Every reader takes the six kWh fields at their word: one sensor as both
    the day and the night register is a healthy pair, so each day was billed
    twice, and nothing on the form or in the log said so."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "cociter_variable"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "bi"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "day_consumption_kwh": "sensor.meter_total",
            "night_consumption_kwh": "sensor.meter_total",
        },
    )
    assert result["step_id"] == "meters"
    assert result["errors"] == {"night_consumption_kwh": "meter_sensor_reused"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "day_consumption_kwh": "sensor.meter_day",
            "night_consumption_kwh": "sensor.meter_night",
        },
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_walks_every_step(hass: HomeAssistant) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)

    # Step 1: switch supplier to cociter, region to wallonia (kept).
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"supplier": "cociter", "region": "wallonia"},
    )
    assert result["step_id"] == "contract"

    # Step 2: pick cociter's variable contract.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "cociter_variable"}
    )
    assert result["step_id"] == "dso"

    # Step 3: keep ores.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    assert result["step_id"] == "meter"

    # Step 4: switch to bi-hourly meter.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "bi"}
    )
    # Wallonia entries get a DSO tariff mode question after meter.
    assert result["step_id"] == "dso_tariff_mode"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    # Solar step.
    assert result["step_id"] == "solar"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    # The Cociter variable card is month-indexed, so the optional ENTSO-E key
    # is offered on every regime; left blank here.
    assert result["step_id"] == "injection_api_key"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    # Then the meters step (current_year_cost inputs); skipped here.
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    # Verify the entry was rewritten end-to-end.
    assert entry.data["supplier"] == "cociter"
    assert entry.data["contract"] == "cociter_variable"
    assert entry.data["meter"] == "bi"
    assert "Cociter" in entry.title


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        (
            "Eneco - Eneco Zon & Wind Vast (Wallonia)",
            "Eneco - Eneco Zon & Wind Vast (Flanders)",
        ),
        ("Home", "Home"),
    ],
)
async def test_an_edit_keeps_a_title_the_user_typed(
    hass: HomeAssistant, title: str, expected: str
) -> None:
    """The title the wizard made follows the contract; one the user renamed
    the entry to is theirs and stays."""
    entry = make_entry(title=title, solar_kva=0.0, solar_regime="none")
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    answers: dict[str, dict[str, Any]] = {
        "edit": {"supplier": "eneco", "region": "flanders"},
        "contract": {"contract": "power_fix"},
        "dso": {"dso": "fluvius_antwerpen"},
        "meter": {"meter": "mono"},
        "capacity": {"capacity_mode": "fixed", "capacity_fixed_kw": "0.0"},
        "solar": {"solar_kva": "0.0", "solar_regime": "none"},
    }
    while result["type"] == data_entry_flow.FlowResultType.FORM:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], answers.get(result["step_id"], {})
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["region"] == "flanders"
    assert entry.title == expected


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("key", "default"),
    [("card_archive", True), ("ev_home_charging_rate", False)],
)
async def test_meters_step_offers_its_boxes_with_their_defaults(
    hass: HomeAssistant, key: str, default: bool
) -> None:
    """The archive opt-out and the CREG rate opt-in sit on the meters step,
    default to on and off for an entry that never saw them, and a flipped box
    lands in the entry."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "cociter_variable"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "bi"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "meters"
    schema = result["data_schema"]
    assert schema is not None
    box = next(k for k in schema.schema if k == key)
    assert box.default() is default
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {key: not default}
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data[key] is (not default)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_settlement_step_appears_only_where_the_choice_is_sold(
    hass: HomeAssistant,
) -> None:
    """Two suppliers let the customer settle per quarter-hour and every other
    card fixes its own grid, so the step has to follow the contract.

    It runs directly after the contract, which is where it has to be: on Bolt
    the answer decides which meters the product is sold on and whether the
    ENTSO-E key is mandatory, and the signing-rate step in between offers a
    coefficient pair or per-meter rates depending on it.
    """
    entry = make_entry(
        supplier="frank",
        contract="frank_dynamic",
        region="flanders",
        dso="fluvius_zenne_dijle",
        meter="dynamic",
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "frank", "region": "flanders"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "frank_dynamic"}
    )
    assert result["step_id"] == "settlement"
    schema = result["data_schema"]
    assert schema is not None
    assert "quarter_hourly" in {str(k) for k in schema.schema}

    # Bolt's variable card offers the same choice, and there the answer moves
    # the contract kind rather than just the grid.
    bolt = make_entry(
        supplier="bolt",
        contract="bolt_plenty_online",
        region="flanders",
        dso="fluvius_zenne_dijle",
        meter="mono",
    )
    bolt.add_to_hass(hass)
    result = await _enter_edit_branch(hass, bolt)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "bolt", "region": "flanders"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "bolt_plenty_online"}
    )
    assert result["step_id"] == "settlement"

    # A supplier that prices per clock hour with no choice skips it entirely.
    other = make_entry(
        supplier="mega",
        contract="mega_dynamic",
        region="wallonia",
        meter="dynamic",
    )
    other.add_to_hass(hass)
    result = await _enter_edit_branch(hass, other)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "mega", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "mega_dynamic"}
    )
    assert result["step_id"] == "dso"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_ticking_the_settlement_box_makes_the_key_mandatory(
    hass: HomeAssistant,
) -> None:
    """On Bolt the answer moves the contract kind, and everything the flow
    decides before it has ever seen a card reads that kind.

    Unticked the card is variable: the meter step offers the full list and no
    ENTSO-E key is demanded. Ticked it is dynamic, so the meter narrows to the
    smart-meter option and the key step becomes mandatory.
    """

    async def _walk(quarter_hourly: bool) -> list[str]:
        entry = make_entry(
            supplier="bolt",
            contract="bolt_plenty",
            region="flanders",
            dso="fluvius_zenne_dijle",
            meter="mono",
        )
        entry.add_to_hass(hass)
        result = await _enter_edit_branch(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "bolt", "region": "flanders"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "bolt_plenty"}
        )
        assert result["step_id"] == "settlement"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"quarter_hourly": quarter_hourly}
        )
        assert result["step_id"] == "dso"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"dso": "fluvius_zenne_dijle"}
        )
        assert result["step_id"] == "meter"
        schema = result["data_schema"]
        assert schema is not None
        meters = next(iter(schema.schema.values())).config["options"]
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": meters[0]}
        )
        # Asked once of a Flemish entry that never answered it, left blank.
        assert result["step_id"] == "analog_replaced"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        assert result["step_id"] == "domicile"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        return [*meters, result["step_id"]]

    assert await _walk(False) == [
        "mono",
        "bi",
        "dynamic",
        "exclusive_night",
        "capacity",
    ]
    assert await _walk(True) == ["dynamic", "api_key"]


@pytest.mark.parametrize(
    ("supplier", "contract", "shown"),
    [("bolt", "bolt_variable", False), ("frank", "frank_dynamic_hv", True)],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_another_supplier_asks_the_settlement_afresh(
    hass: HomeAssistant, supplier: str, contract: str, shown: bool
) -> None:
    """The answer belongs to the household's account with its supplier, Frank's
    app or Bolt's settlement on request. Carried to another supplier, the box
    came up ticked where a new setup leaves it unticked, and submitted as shown
    it made a Bolt variable card dynamic. Another product of the same supplier
    keeps it, since the account's grid does not change with the product."""
    entry = make_entry(
        supplier="frank",
        contract="frank_dynamic",
        region="flanders",
        dso="fluvius_zenne_dijle",
        meter="dynamic",
        quarter_hourly=True,
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": supplier, "region": "flanders"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": contract}
    )
    assert result["step_id"] == "settlement"
    assert _shown_values(result)["quarter_hourly"] is shown


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_switching_off_frank_drops_a_stored_quarter_hourly_answer(
    hass: HomeAssistant,
) -> None:
    """The box is not on the form for the new contract, so nothing would
    overwrite the stored True. Left behind it is inert until the day the user
    comes back to a supplier that does offer the choice, and then it silently
    moves their bill."""
    entry = make_entry(
        supplier="frank",
        contract="frank_dynamic",
        region="flanders",
        dso="fluvius_zenne_dijle",
        meter="dynamic",
        quarter_hourly=True,
        solar_regime="none",
        solar_kva=0.0,
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "luminus", "region": "flanders"}
    )
    # Comfyflex rather than Luminus Dynamisch: a dynamic contract stops on the
    # mandatory ENTSO-E key step, and this test is about the meter step.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "luminus_comfyflex"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "fluvius_zenne_dijle"}
    )
    assert result["step_id"] == "meter"
    # The box is gone with the contract, so nothing on this form can clear the
    # stored answer; the step has to drop it itself.
    schema = result["data_schema"]
    assert schema is not None
    assert "quarter_hourly" not in {str(k) for k in schema.schema}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    # Walk the rest of the wizard on its defaults. Bounded rather than a plain
    # while: a step that re-shows itself on an empty answer would otherwise
    # hang the suite instead of failing it, and the trail says which one did.
    seen: list[str] = []
    for _ in range(12):
        if result["type"] != data_entry_flow.FlowResultType.FORM:
            break
        seen.append(result["step_id"])
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY, seen
    assert "quarter_hourly" not in entry.data


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_invalid_api_key_keeps_user_on_form(
    hass: HomeAssistant,
    _bypass_entsoe_validation: MagicMock,
) -> None:
    """A bad token from ENTSO-E shows an error and reopens the same step."""
    _bypass_entsoe_validation.return_value = "invalid_api_key"

    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "engie", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "engie_dynamic"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "dynamic"}
    )
    # Engie Dynamic prices a green option, asked right after the meter.
    assert result["step_id"] == "green_option"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"green_option": False}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    assert result["step_id"] == "api_key"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": "wrong"}
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "api_key"
    assert result["errors"] == {"api_key": "invalid_api_key"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_dynamic_branch_asks_api_key(
    hass: HomeAssistant,
) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "engie", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "engie_dynamic"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "dynamic"}
    )
    # Engie Dynamic prices a green option, asked right after the meter.
    assert result["step_id"] == "green_option"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"green_option": True}
    )
    # Wallonia: DSO tariff mode question first.
    assert result["step_id"] == "dso_tariff_mode"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "impact"}
    )
    # Then dynamic contract -> api_key step.
    assert result["step_id"] == "api_key"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": "new-key-456"}
    )
    assert result["step_id"] == "solar"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["api_key"] == "new-key-456"
    # The Wallonia DSO tariff mode chosen mid-flow is persisted on the
    # entry, ready for the coordinator to pass into compute_breakdown.
    assert entry.data["dso_tariff_mode"] == "impact"
    assert entry.data["green_option"] is True


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_keeps_an_unchanged_required_key_unasked(
    hass: HomeAssistant, _bypass_entsoe_validation: MagicMock
) -> None:
    """A dynamic entry's key step is required, so every options edit walks
    through it with the stored key. Sending that key to ENTSO-E again meant
    that while it answers an exhausted quota or maintenance, which reads as an
    invalid key, no setting of a dynamic or spot-monthly entry could be saved.
    The stored key goes through unasked, as on the optional step."""
    _bypass_entsoe_validation.return_value = "invalid_api_key"
    entry = make_entry(
        supplier="engie",
        contract="engie_dynamic",
        region="wallonia",
        dso="ores",
        meter="dynamic",
        api_key="kept-key",
        solar_regime="none",
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "engie", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "engie_dynamic"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "dynamic"}
    )
    # Engie Dynamic prices a green option, asked right after the meter.
    assert result["step_id"] == "green_option"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"green_option": False}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    assert result["step_id"] == "api_key"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": "kept-key"}
    )
    assert result["step_id"] == "solar"
    _bypass_entsoe_validation.assert_not_called()
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["api_key"] == "kept-key"
    assert entry.data["dso_tariff_mode"] == "bi_horaire"


async def _walk_to_solar_cociter_variable(
    hass: HomeAssistant, entry: MockConfigEntry
) -> ConfigFlowResult:
    """Drive the edit flow to the solar step for Cociter Variable
    (Wallonia, variable energy, spot-indexed injection)."""
    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "cociter_variable"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    assert result["step_id"] == "dso_tariff_mode"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    assert result["step_id"] == "solar"
    return result


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_spot_injection_offers_optional_api_key(
    hass: HomeAssistant,
) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)
    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "2.0", "solar_regime": "injection"}
    )
    # Variable energy + spot-indexed injection on the injection regime ->
    # the optional ENTSO-E key step appears (no key collected earlier).
    assert result["step_id"] == "injection_api_key"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": "inj-key-789"}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["api_key"] == "inj-key-789"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_spot_injection_api_key_is_skippable(
    hass: HomeAssistant,
) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)
    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "2.0", "solar_regime": "injection"}
    )
    assert result["step_id"] == "injection_api_key"
    # Submit blank -> skip; setup completes without a key.
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert not entry.data.get("api_key")


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_trades_the_key_for_the_keyless_box(
    hass: HomeAssistant,
) -> None:
    """A month-indexed card's key can be dropped for the keyless setting on
    the optional step, and unticked again later."""
    entry = make_entry(
        supplier="cociter", contract="cociter_variable", api_key="old-key"
    )
    entry.add_to_hass(hass)
    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "injection_api_key"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": "", "keyless_spots": True}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert "api_key" not in entry.data
    assert entry.data["keyless_spots"] is True

    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    schema = result["data_schema"]
    assert schema is not None
    box = next(k for k in schema.schema if str(k) == "keyless_spots")
    assert box.default() is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"keyless_spots": False}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert "keyless_spots" not in entry.data


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_lets_a_stored_optional_key_be_replaced(
    hass: HomeAssistant, _bypass_entsoe_validation: MagicMock
) -> None:
    """A month-indexed card collects its key on the optional step, so that
    step is the only place the key can ever be replaced. It used to be
    skipped as soon as a key was stored, while the entsoe_auth_failed Repairs
    card sends the user to the options to replace a rejected one."""
    entry = make_entry(
        supplier="cociter",
        contract="cociter_variable",
        api_key="rejected-key",
    )
    entry.add_to_hass(hass)
    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "injection_api_key"
    schema = result["data_schema"]
    assert schema is not None
    marker = next(k for k in schema.schema if str(k) == "api_key")
    assert (marker.description or {}).get("suggested_value") == "rejected-key"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": "fresh-key"}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["api_key"] == "fresh-key"
    _bypass_entsoe_validation.assert_called_once()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_keeps_an_unchanged_optional_key_unasked(
    hass: HomeAssistant, _bypass_entsoe_validation: MagicMock
) -> None:
    """Clicking through with the stored key must not ask ENTSO-E again: an
    edit of an unrelated setting would otherwise fail while ENTSO-E is down.
    Blanking the box still removes the key, as on install."""
    entry = make_entry(
        supplier="cociter", contract="cociter_variable", api_key="kept-key"
    )
    entry.add_to_hass(hass)
    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": "kept-key"}
    )
    assert result["step_id"] == "meters"
    _bypass_entsoe_validation.assert_not_called()
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert entry.data["api_key"] == "kept-key"

    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert not entry.data.get("api_key")


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_month_indexed_energy_offers_the_key_on_every_regime(
    hass: HomeAssistant,
) -> None:
    """Cociter Variable's ENERGY is indexed on the delivery month's BELIX, so
    the optional key is worth offering with no solar at all: it is what lets
    the running month be billed on its own mean rather than last month's. The
    step stays skippable."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "injection_api_key"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "meters"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_solar_step_refuses_compensation_without_an_inverter(
    hass: HomeAssistant,
) -> None:
    """The compensation regime bills a prosumer fee per kVA of inverter, and a
    household on it has one. Leaving the pre-filled 0 in place dropped the fee
    from every cost path with nothing to say so, about 429 EUR a year at
    5 kVA on ORES."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    result = await _walk_to_solar_cociter_variable(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "compensation"}
    )
    assert result["step_id"] == "solar"
    assert result["errors"] == {"solar_kva": "compensation_kva_missing"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "5.0", "solar_regime": "compensation"}
    )
    assert result["step_id"] != "solar"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_spot_injection_skipped_when_not_injection_regime(
    hass: HomeAssistant,
) -> None:
    """A card whose energy is fixed and only whose feed-in credit is
    index-linked (Eneco Zon & Wind Vast) has nothing for a key to buy off the
    injection regime, so the step is not offered there."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "power_fix"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    assert result["step_id"] == "dso_tariff_mode"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    assert result["step_id"] == "solar"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "meters"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_flanders_branch_asks_capacity(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "capacity_mode": "fixed",
            "capacity_fixed_kw": 2.5,
        },
        title="Eneco - Power Fix (Flanders)",
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "flanders"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "power_fix"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "fluvius_antwerpen"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    # Asked once of a Flemish entry that never answered it, left blank.
    assert result["step_id"] == "analog_replaced"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    # A Flemish residential card asks for the domicile, kept at its default.
    assert result["step_id"] == "domicile"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "capacity"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "capacity_mode": "fixed",
            "capacity_fixed_kw": "4.0",
        },
    )
    assert result["step_id"] == "solar"
    # User has solar this time - 5 kVA inverter on the injection tariff (this
    # entry is in Flanders so compensation regime doesn't apply anyway).
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "5.0", "solar_regime": "injection"}
    )
    # Power Fix indexes its feed-in credit on the monthly Belpex-injectie, so
    # the injection regime now offers the optional ENTSO-E key. Skipped here.
    assert result["step_id"] == "injection_api_key"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": ""}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["capacity_fixed_kw"] == 4.0
    assert entry.data["solar_kva"] == 5.0
    assert entry.data["solar_regime"] == "injection"


def test_the_direct_debit_help_names_no_count_of_mega_products() -> None:
    """The help said Mega had seventeen such products after the two Dynamic
    cards made it nineteen. The count moves with the range, and the box is
    only shown where a card asks, so the text names none."""
    import json
    import re
    from pathlib import Path

    patterns = {
        "strings.json": r"Mega's (\S+ )?products",
        "translations/en.json": r"Mega's (\S+ )?products",
        "translations/fr.json": r"les (\S+ )?produits de Mega",
        "translations/nl.json": r"de (\S+ )?producten van Mega",
        "translations/de.json": r"Megas (\S+ )?Produkten",
    }
    root = Path("custom_components/be_electricity_prices")
    for name, pattern in patterns.items():
        data = json.loads((root / name).read_text(encoding="utf-8"))
        for flow in ("config", "options"):
            text = data[flow]["step"]["direct_debit"]["data_description"][
                "direct_debit"
            ]
            found = re.search(pattern, text)
            assert found is not None, (name, flow)
            assert found.group(1) is None, (name, flow, found.group(0))


def test_the_settlement_help_bills_bolt_variable_on_its_month() -> None:
    """Bolt's variable cards bill each month on its own RLP-weighted index
    per meter register (docs/providers/bolt.md, Quarterly index, issue #223),
    where the help on the settlement box said the quarter's, and only with a
    day-ahead source: without one the printed rates stand."""
    import json
    from pathlib import Path

    english = (
        "its own RLP-weighted average for each meter register (with day-ahead"
        " prices fetched; without them, on the printed rates)"
    )
    words = {
        "strings.json": english,
        "translations/en.json": english,
        "translations/fr.json": "sa propre moyenne pondérée RLP, registre par registre"
        " (avec les prix day-ahead récupérés ; sans eux, sur les prix imprimés",
        "translations/nl.json": "zijn eigen RLP-gewogen gemiddelde per register (met"
        " opgehaalde day-ahead prijzen; zonder, op de prijzen die de tariefkaart",
        "translations/de.json": "seinem eigenen RLP-gewichteten Mittel je Register"
        " abgerechnet wird (mit abgerufenen Day-Ahead-Preisen; ohne sie zu den"
        " Preisen der Tarifkarte)",
    }
    root = Path("custom_components/be_electricity_prices")
    for name, quarter in words.items():
        data = json.loads((root / name).read_text(encoding="utf-8"))
        for flow, step in (
            ("config", "settlement"),
            ("options", "settlement"),
            ("options", "compare_settlement"),
        ):
            text = data[flow]["step"][step]["data_description"]["quarter_hourly"]
            assert text.startswith("[%key:") or quarter in text, (name, flow, step)


def test_the_vat_help_says_the_feed_in_leaves_vat_out() -> None:
    """The professional step said the feed-in follows the VAT box, where it is
    credited as the card prints it whatever the box says."""
    import json
    from pathlib import Path

    root = Path("custom_components/be_electricity_prices")
    for name, words in (
        ("strings.json", "excluding VAT, either way"),
        ("translations/en.json", "excluding VAT, either way"),
        ("translations/fr.json", "hors TVA, dans les deux cas"),
        ("translations/nl.json", "in beide gevallen"),
        ("translations/de.json", "in beiden Fällen"),
    ):
        data = json.loads((root / name).read_text(encoding="utf-8"))
        for flow in ("config", "options"):
            text = data[flow]["step"]["professional"]["data_description"]["include_vat"]
            assert text.startswith("[%key:") or words in text, (name, flow)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_brussels_branch_asks_connection_power(
    hass: HomeAssistant,
) -> None:
    # A Brussels connection pays a Brugel OSP fee scaled by connection power,
    # so the flow must ask the tier between the meter and solar steps.
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "mega",
            "contract": "mega_smart_fixed",
            "region": "brussels",
            "dso": "sibelga",
            "meter": "mono",
        },
        title="Mega - Smart Fixed (Brussels)",
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "mega", "region": "brussels"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "mega_smart_fixed"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "sibelga"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    # Smart Fixed grants its whole ristourne only to a direct-debit payer, so
    # the flow asks that first.
    assert result["step_id"] == "direct_debit"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"direct_debit": True}
    )
    # Brussels has no Wallonia tariff-mode / Flanders capacity step, so the
    # connection-power step comes next.
    assert result["step_id"] == "connection_power"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"connection_kva_tier": "le9_6"}
    )
    assert result["step_id"] == "solar"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["connection_kva_tier"] == "le9_6"


# ---- compare-another-supplier branch ---------------------------------------


def _real_coordinator(
    hass: HomeAssistant, entry: MockConfigEntry, snapshot: Any, peak_kw: float = 2.5
) -> Any:
    """A real BePricesCoordinator instance with attributes pre-set so the
    compare flow can read snapshot / peak_kw / spot cache without a
    real refresh tick. The compare path uses isinstance against the
    real class, so a SimpleNamespace doesn't suffice."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )

    coord = BePricesCoordinator(hass, entry)
    # Through _set_snapshot, as every production path does, so the household
    # side of a quote is resolved the way the target side is. Assigning
    # _snapshot directly skipped the VAT choice, the excise band and the levy
    # a delivery month no longer owes, which showed up as a compare delta that
    # only one side had paid.
    coord._set_snapshot(snapshot)
    coord._peak_kw = peak_kw
    coord._spot_cache = {}
    return coord


def _stub_snapshot(supplier: str, contract: str, single_rate: float) -> Any:
    """Minimal SupplierSnapshot the compare flow can run compute_breakdown
    on. Walloon DSO with a typical distribution / transport / tax stack
    so the all-in number is in a realistic range without depending on
    fixture PDFs."""
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from tests import make_snapshot

    return make_snapshot(
        supplier=supplier,
        contract=contract,
        energy=FixedRates(single=single_rate, yearly_fixed_fee=60.0),
        source_url="test://stub",
        publication_label="april 2026",
    )


async def _pass_compare_solar(
    hass: HomeAssistant, entry: MockConfigEntry, result: Any
) -> Any:
    """Submit the entry's own solar settings on the what-if step, so a
    test that is not about the regime override walks straight through it.
    The step is only shown for an entry that has solar at all."""
    if result["step_id"] != "compare_solar":
        return result
    return await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"solar_regime": entry.data.get("solar_regime", "none")},
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_branch_quotes_against_other_supplier(
    hass: HomeAssistant,
) -> None:
    """Picking 'compare' from the menu walks supplier -> contract ->
    result. The result form's description placeholders carry both the
    per-kWh and the projected annual bill for both suppliers."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )

    other_snap = _stub_snapshot("cociter", "cociter_variable", 0.16)

    # SupplierExtractor is a frozen dataclass, so we can't patch its
    # .fetch directly. Replace the registry entry with a clone whose
    # fetch returns our stub snapshot, and put it back on tear-down.
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    cociter_ext = EXTRACTORS["cociter"]
    fake_cociter = replace(
        cociter_ext, fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with patch.dict(EXTRACTORS, {"cociter": fake_cociter}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] == data_entry_flow.FlowResultType.MENU
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["step_id"] == "compare"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        assert result["step_id"] == "compare_contract"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        # Static contracts now ask for the meter type; default to mono.
        assert result["step_id"] == "compare_meter"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        assert result["step_id"] == "compare_result"
        ph = result["description_placeholders"]
        assert ph is not None
        assert ph["current_supplier"] == "Eneco"
        assert ph["compare_supplier"] == "Cociter"
        # Per-kWh non-trivial: stub eneco at 0.18 EUR/kWh + DSO + taxes;
        # stub cociter at 0.16 EUR/kWh same overlay.
        assert ph["current_per_kwh"] != "-"
        assert ph["compare_per_kwh"] != "-"
        assert float(ph["compare_per_kwh"]) < float(ph["current_per_kwh"])
        # Annual bill = per_kwh * 3500 + yearly_fixed_fee + ... ; cociter
        # cheaper energy => lower annual.
        assert float(ph["compare_annual"]) < float(ph["current_annual"])
        # Sign convention: delta = other - current; cociter < eneco => negative
        assert ph["delta_annual"].startswith("-")
        # Submitting the (empty) result form ends the flow without saving.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        assert result["type"] == data_entry_flow.FlowResultType.ABORT
        assert result["reason"] == "compare_done"
    # Entry data must be untouched by the compare flow.
    assert entry.data["supplier"] == "eneco"
    assert entry.data["contract"] == "power_fix"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_branch_supplier_picker_lists_all_in_region(
    hass: HomeAssistant,
) -> None:
    """The compare flow now allows cross-kind quotes (static <->
    dynamic), so the supplier picker is filtered by region, by 'has at least
    one contract here', and by segment -- not by kind. The kind switch happens
    at the contract picker (via _compare_contract_schema) and the api_key step
    kicks in when the user crosses into dynamic territory without a saved
    key."""
    from custom_components.be_electricity_prices.compare_flow import (
        _compare_supplier_options,
    )

    # Static-side caller still gets every Walloon supplier.
    static_options = _compare_supplier_options("wallonia", "fixed", False)
    static_ids = {o["value"] for o in static_options}
    assert "eneco" in static_ids
    assert "cociter" in static_ids
    # Dynamic-side caller gets the same set: cross-kind is allowed.
    dynamic_options = _compare_supplier_options("wallonia", "dynamic", False)
    dynamic_ids = {o["value"] for o in dynamic_options}
    assert dynamic_ids == static_ids


async def test_a_supplier_selling_only_the_own_contract_is_offered(
    hass: HomeAssistant,
) -> None:
    """Every DATS 24 product is withdrawn, so a DATS 24 household found its
    supplier missing from the picker and could not quote its own contract on
    another meter or solar regime. Its own supplier stays listed for it, and
    for nobody else."""

    async def _offered(supplier: str, contract: str) -> list[str]:
        entry = make_entry(
            supplier=supplier,
            contract=contract,
            region="flanders",
            dso="fluvius_zenne_dijle",
        )
        entry.add_to_hass(hass)
        entry.runtime_data = _real_coordinator(
            hass, entry, _stub_snapshot(supplier, contract, 0.18)
        )
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        assert result["step_id"] == "compare"
        schema = result["data_schema"]
        assert schema is not None
        selector = next(iter(schema.schema.values()))
        offered = [o["value"] for o in selector.config["options"]]
        if "dats24" not in offered:
            return []
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "dats24"}
        )
        assert result["step_id"] == "compare_contract"
        schema = result["data_schema"]
        assert schema is not None
        selector = next(iter(schema.schema.values()))
        return [o["value"] for o in selector.config["options"]]

    assert await _offered("eneco", "power_flex") == []
    assert await _offered("dats24", "dats24_groen_variabel") == [
        "dats24_groen_variabel"
    ]


def _static_to_dynamic_compare(hass: HomeAssistant) -> tuple[Any, Any]:
    """A static entry and a patched cociter_dynamic target to compare it to.

    Returns the entry and the not-yet-entered EXTRACTORS patch, so the caller
    keeps the fake extractor in place for as long as it drives the flow.
    """
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
    )
    from tests import make_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    other_snap = make_snapshot(
        supplier="cociter",
        contract="cociter_dynamic",
        energy=DynamicRates(factor=1.0, base=0.0, yearly_fixed_fee=60.0),
        injection=InjectionRates(current=0.05),
        source_url="test://stub",
        publication_label="april 2026",
    )
    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    return entry, patch.dict(EXTRACTORS, {"cociter": fake})


async def _drive_to_compare_api_key(hass: HomeAssistant, entry: Any) -> Any:
    """Walk the compare branch as far as the ENTSO-E key prompt."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    assert result["step_id"] == "compare"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter"}
    )
    assert result["step_id"] == "compare_contract"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "cociter_dynamic"}
    )
    # Dynamic locks the meter to dynamic and skips compare_meter, then routes
    # to compare_api_key because the static entry has no saved api_key. The
    # solar what-if step sits in between: it is shown for a dynamic target
    # too, so the key gate can see the regime the quote will be priced on.
    result = await _pass_compare_solar(hass, entry, result)
    assert result["step_id"] == "compare_api_key"
    return result


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_branch_static_to_dynamic_prompts_for_api_key(
    hass: HomeAssistant,
) -> None:
    """A static-contract user comparing against a dynamic contract
    needs an ENTSO-E spot for the dynamic side. When their entry has
    no api_key yet, the compare flow detours through compare_api_key
    after the contract pick (meter is auto-locked to dynamic)."""
    entry, extractors = _static_to_dynamic_compare(hass)
    with extractors:
        result = await _drive_to_compare_api_key(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"api_key": "valid-token"}
        )
        # _validate_entsoe_key is auto-bypassed by the test fixture; the
        # next step is the result page.
        assert result["step_id"] == "compare_result"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_api_key_is_skippable_when_left_blank(
    hass: HomeAssistant,
) -> None:
    """Blank means skip, like the injection key step, and asks ENTSO-E nothing.

    A comparison is a one-off quote, so a user without a token should still
    see every other line of it rather than be stopped on a page they cannot
    get past. Before this the step was Required and always validated, which
    while ENTSO-E is unreachable meant a cannot_connect the user could do
    nothing about.
    """
    entry, extractors = _static_to_dynamic_compare(hass)
    with extractors:
        result = await _drive_to_compare_api_key(hass, entry)
        with patch(
            "custom_components.be_electricity_prices.compare_flow._validate_entsoe_key",
            side_effect=AssertionError("a blank key must not be validated"),
        ):
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"api_key": "   "}
            )
        assert result["step_id"] == "compare_result"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_quotes_a_dynamic_target_on_the_keyless_sources(
    hass: HomeAssistant,
) -> None:
    """A dynamic target is quoted on today's day-ahead. An entry on the
    keyless setting is asked for no key and fetches it with none, so it
    comes from energy-charts or SMARD."""
    entry, extractors = _static_to_dynamic_compare(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "keyless_spots": True}
    )
    fetch = AsyncMock(return_value=({}, "energy-charts"))

    async def _no_history(*_a: Any, **_kw: Any) -> None:
        return None

    with (
        extractors,
        patch(
            "custom_components.be_electricity_prices.api.fetch_day_ahead_or_fallback",
            fetch,
        ),
        patch.object(type(entry.runtime_data), "_ensure_historical_spots", _no_history),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_dynamic"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_result"
    assert fetch.await_args is not None
    assert fetch.await_args.args[0] is None
    # Today's local day, as the live fetch asks for it: from UTC midnight the
    # day came back short of its first hours.
    start, end = fetch.await_args.args[2:4]
    day = dt_util.as_local(start).date()
    assert start == dt_util.start_of_local_day(day)
    assert end == dt_util.start_of_local_day(day + timedelta(days=1))


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_api_key_offers_the_keyless_box_for_one_quote(
    hass: HomeAssistant,
) -> None:
    """A household without a key can still quote a dynamic contract: the box
    on the compare page fetches the day-ahead without one, for this quote
    only, and leaves the entry's settings alone."""
    entry, extractors = _static_to_dynamic_compare(hass)
    fetch = AsyncMock(return_value=({}, "energy-charts"))

    async def _no_history(*_a: Any, **_kw: Any) -> None:
        return None

    with (
        extractors,
        patch(
            "custom_components.be_electricity_prices.api.fetch_day_ahead_or_fallback",
            fetch,
        ),
        patch.object(type(entry.runtime_data), "_ensure_historical_spots", _no_history),
    ):
        result = await _drive_to_compare_api_key(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"api_key": "", "keyless_spots": True}
        )
        assert result["step_id"] == "compare_result"
    assert fetch.await_args is not None
    assert fetch.await_args.args[0] is None
    assert "keyless_spots" not in entry.data


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_branch_spot_injection_target_prompts_for_api_key(
    hass: HomeAssistant,
) -> None:
    """On the injection regime, comparing a non-spot static contract
    against a spot-indexed-injection target (Cociter Variable) needs an
    ENTSO-E spot for the target's feed-in credit. When the user's entry
    has no api_key, the compare flow detours through compare_api_key
    after the meter step instead of dropping the credit silently."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
        },
        title="Eneco injection",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    other_snap = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.925, base=-0.0125),
        source_url="test://stub",
        publication_label="april 2026",
    )
    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with patch.dict(EXTRACTORS, {"cociter": fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        # Variable contract shows the meter step; the api-key gate fires
        # after it because the target's injection is spot-indexed.
        assert result["step_id"] == "compare_meter"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_api_key"


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("typed", "fetched", "borrowed"),
    [
        # A key typed and the fetch answering: the window is borrowed fresh
        # for the target.
        ("TESTKEY", True, True),
        # A key typed but nothing came back: the stale cache is kept.
        ("TESTKEY", False, False),
        # No key typed: the own row keeps the stale cache, the target reads
        # it as none.
        ("", False, False),
    ],
)
async def test_compare_borrows_the_typed_key_over_a_keyless_stale_cache(
    hass: HomeAssistant, freezer: Any, typed: str, fetched: bool, borrowed: bool
) -> None:
    """An entry whose key was removed keeps the spots it collected while it
    had one, and nothing brings them up to date. Read as present, they made
    the quote skip the key typed on the page and credit the target's per-slot
    feed-in only up to the day the key went. A stale cache on a keyless entry
    now counts as none for the target, so a typed key is borrowed for the
    window, and with none typed the target's credit is left out whole, as the
    ranking does and as the token step and the annual note say. The own row
    reads none of it whatever is typed, as its current_year_cost sensor does
    for an entry with no day-ahead source."""
    from dataclasses import replace
    from datetime import UTC, datetime

    freezer.move_to("2026-06-15 12:00:00+02:00")

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "mega",
            "contract": "mega_online_fixed",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
        },
        title="Mega injection, key removed",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(
        hass, entry, _stub_snapshot("mega", "mega_online_fixed", 0.18)
    )
    # What an earlier key left behind: the first day of the year and nothing
    # since.
    stale = {datetime(2026, 1, 1, 11, tzinfo=UTC): 0.05}
    # What a fetch that ran short brings back: a later hour, not the window,
    # and a new figure for an hour the stale cache also holds, which wins.
    fresh = {
        datetime(2026, 1, 1, 11, tzinfo=UTC): 0.06,
        datetime(2026, 6, 1, 11, tzinfo=UTC): 0.07,
    }
    coord._historical_spots = dict(stale)
    entry.runtime_data = coord
    other_snap = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.925, base=-0.0125),
        source_url="test://stub",
        publication_label="april 2026",
    )
    calls: list[tuple[Any, Any]] = []

    async def _fake_ensure(
        self: Any, start: Any, end: Any, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        calls.append((start, api_key))
        if fetched and api_key:
            self._historical_spots.update(fresh)

    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with (
        patch.dict(EXTRACTORS, {"cociter": fake}),
        patch.object(type(coord), "_ensure_historical_spots", _fake_ensure),
        patch(
            "custom_components.be_electricity_prices.ytd_cost._compute_current_year_cost",
            AsyncMock(return_value=123.0),
        ) as engine,
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_api_key"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"api_key": typed}
        )
        assert result["step_id"] == "compare_result"

    year_start = date(dt_util.now().year, 1, 1)
    window_fetches = [call for call in calls if call[0] == year_start]
    assert window_fetches == ([(year_start, typed)] if typed else [])
    # What was fetched is laid over the stale cache, never in place of it, so
    # a short fetch keeps every hour the cache covered.
    own = [
        c.kwargs.get("historical_spots")
        for c in engine.call_args_list
        if "contract_override" not in c.kwargs
    ]
    target = [
        c.kwargs.get("historical_spots")
        for c in engine.call_args_list
        if "contract_override" in c.kwargs
    ]
    assert own and target
    expected = {**stale, **fresh} if borrowed else stale
    # The own row is the sensor's, on the entry's own day-ahead: none.
    assert all(spots == {} for spots in own)
    assert all(spots == (expected if typed else {}) for spots in target)


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_borrows_the_window_from_the_first_day_of_its_quarter(
    hass: HomeAssistant, freezer: Any, held: bool
) -> None:
    """A household billing its year from 20 May borrows the day-ahead for the
    target from 1 April, the first day of the window's quarter, as the tick
    fetches its own: a target indexed on the month or the quarter reads the
    whole period the window opens in, and borrowed from the start date its
    May was the mean of 20 to 31 May. So does one holding the days from the
    start date that an earlier contract's key fetched."""
    from dataclasses import replace
    from datetime import timedelta

    freezer.move_to("2026-06-15 12:00:00+02:00")

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "mega",
            "contract": "mega_online_fixed",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "contract_start_date": "2026-05-20",
            "ytd_from_contract_start": True,
        },
        title="Mega injection, billed from 20 May",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(
        hass, entry, _stub_snapshot("mega", "mega_online_fixed", 0.18)
    )
    entry.runtime_data = coord
    if held:
        opened = dt_util.start_of_local_day(date(2026, 5, 20)).astimezone(UTC)
        coord._historical_spots = {
            opened + timedelta(hours=h): 0.1 for h in range(27 * 24)
        }
    other_snap = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.925, base=-0.0125),
        source_url="test://stub",
        publication_label="mai 2026",
    )
    calls: list[tuple[Any, Any]] = []

    async def _fake_ensure(
        self: Any, start: Any, end: Any, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        calls.append((start, api_key))

    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with (
        patch.dict(EXTRACTORS, {"cociter": fake}),
        patch.object(type(coord), "_ensure_historical_spots", _fake_ensure),
        patch(
            "custom_components.be_electricity_prices.ytd_cost._compute_current_year_cost",
            AsyncMock(return_value=123.0),
        ),
        # No signing card is held for May, on either side.
        patch(
            "custom_components.be_electricity_prices.cohort.month_card",
            AsyncMock(return_value=None),
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_api_key"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"api_key": "TESTKEY"}
        )
        assert result["step_id"] == "compare_result"

    assert (date(2026, 4, 1), "TESTKEY") in calls
    assert not [call for call in calls if call[0] == date(2026, 5, 20)]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_on_the_keyless_setting_asks_for_no_key(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry on the keyless setting can fetch the day-ahead itself, so the
    page goes straight to the result and the target's spot-indexed feed-in
    is credited on a window fetched from the keyless sources."""
    from dataclasses import replace

    freezer.move_to("2026-06-15 12:00:00+02:00")

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "mega",
            "contract": "mega_online_fixed",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "keyless_spots": True,
        },
        title="Mega injection, keyless",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(
        hass, entry, _stub_snapshot("mega", "mega_online_fixed", 0.18)
    )
    entry.runtime_data = coord
    other_snap = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.925, base=-0.0125),
        source_url="test://stub",
        publication_label="april 2026",
    )
    calls: list[tuple[Any, Any, bool]] = []

    async def _fake_ensure(
        self: Any, start: Any, end: Any, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        calls.append((start, api_key, keyless))

    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with (
        patch.dict(EXTRACTORS, {"cociter": fake}),
        patch.object(type(coord), "_ensure_historical_spots", _fake_ensure),
        patch(
            "custom_components.be_electricity_prices.ytd_cost._compute_current_year_cost",
            AsyncMock(return_value=123.0),
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_result"

    year_start = date(dt_util.now().year, 1, 1)
    assert (year_start, None, True) in calls


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_keyless_entry_keeps_its_own_row_on_the_sensor_under_a_typed_key(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A keyless entry whose feed-in follows the spot per slot credits none of
    it in its current_year_cost sensor, the card printing no rate to fall back
    on. A key typed on the page fetched the window and priced the own row on
    it too, crediting what the sensor does not: on this stand-in engine the
    row read 805,75 against a sensor of 1000,00. The own row is now the
    sensor's figure, priced on the entry's own day-ahead, while the
    alternative, here the same contract on the same meter, keeps the fetched
    window."""
    from dataclasses import replace
    from datetime import UTC, datetime

    freezer.move_to("2026-06-15 12:00:00+02:00")

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
        },
        title="Cociter Variable, keyless",
    )
    entry.add_to_hass(hass)
    card = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.925, base=-0.0125),
        source_url="test://stub",
        publication_label="june 2026",
    )
    coord = _real_coordinator(hass, entry, card)
    assert not coord._historical_spots
    entry.runtime_data = coord
    fresh = {datetime(2026, 6, 1, 11, tzinfo=UTC): 0.07}

    async def _fake_ensure(
        self: Any, start: Any, end: Any, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        if api_key:
            self._historical_spots.update(fresh)

    async def _engine(*_args: Any, **kwargs: Any) -> float:
        # 3000 kWh exported, credited at 0,925 x the window's mean spot: the
        # one input the two rows can differ on.
        spots = kwargs.get("historical_spots") or {}
        mean = sum(spots.values()) / len(spots) if spots else 0.0
        return 1000.0 - 3000 * 0.925 * mean

    # What the current_year_cost sensor bills: the same engine on the
    # entry's own day-ahead, which coordinator_costs passes it.
    sensor = await _engine(historical_spots=coord._historical_spots)
    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=card), probe=None
    )
    with (
        patch.dict(EXTRACTORS, {"cociter": fake}),
        patch.object(type(coord), "_ensure_historical_spots", _fake_ensure),
        patch(
            "custom_components.be_electricity_prices.ytd_cost._compute_current_year_cost",
            AsyncMock(side_effect=_engine),
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_api_key"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"api_key": "TESTKEY"}
        )
        assert result["step_id"] == "compare_result"

    shown = result["description_placeholders"]
    assert shown is not None
    assert sensor == pytest.approx(1000.0)
    assert shown["current_ytd"] == f"{sensor:.2f}"
    assert shown["compare_ytd"] == "805.75"
    # The page never writes what it fetched back into the entry.
    assert not coord._historical_spots


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_prices_the_earlier_contracts_on_the_entrys_own_spots(
    hass: HomeAssistant, freezer: Any
) -> None:
    """After a recorded switch the own row is the current contract plus the
    earlier ones, all on the entry's own day-ahead as the current_year_cost
    sensor prices them. A key typed on the page fetches the window for the
    alternative alone: the earlier contracts were priced on it too, one row
    the sensor beside it could not reproduce."""
    from dataclasses import replace
    from datetime import UTC, datetime

    from custom_components.be_electricity_prices import contract_periods
    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = {
        "supplier": "engie",
        "contract": "engie_easy_fixed",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "solar_regime": "injection",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **held,
            "supplier": "mega",
            "contract": "mega_online_fixed",
            "contract_start_date": "2026-06-15",
            "previous_contracts": [{"until": "2026-06-15", "data": held}],
        },
        title="Mega injection, after a switch",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(
        hass, entry, _stub_snapshot("mega", "mega_online_fixed", 0.18)
    )
    coord._historical_spots = {}
    entry.runtime_data = coord
    other_snap = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.925, base=-0.0125),
        source_url="test://stub",
        publication_label="april 2026",
    )
    fetched = {datetime(2026, 3, 1, 11, tzinfo=UTC): 0.07}

    async def _fake_ensure(
        self: Any, start: Any, end: Any, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        if api_key:
            self._historical_spots.update(fetched)

    seen: list[dict[Any, float]] = []

    async def _earlier(
        _hass: Any, _session: Any, coordinator: Any, *_a: Any, **kw: Any
    ):
        seen.append(dict(coordinator._historical_spots))
        return []

    earlier = AsyncMock(side_effect=_earlier)
    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with (
        patch.dict(EXTRACTORS, {"cociter": fake}),
        patch.object(type(coord), "_ensure_historical_spots", _fake_ensure),
        patch.object(contract_periods, "price_previous_periods", new=earlier),
        patch(
            "custom_components.be_electricity_prices.ytd_cost._compute_current_year_cost",
            AsyncMock(return_value=123.0),
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_api_key"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"api_key": "TESTKEY"}
        )
        assert result["step_id"] == "compare_result"

    assert earlier.await_args is not None
    assert "spots" not in earlier.await_args.kwargs
    assert seen == [{}]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_does_not_mutate_live_historical_spots(
    hass: HomeAssistant,
) -> None:
    """Quoting a spot-indexed-injection target with a borrowed key must
    not leave the borrowed historical spots on the live coordinator (the
    next tick would persist them), since the user's own entry never
    needed them."""
    from dataclasses import replace
    from datetime import UTC, datetime

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
        },
        title="Eneco injection",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    coord._historical_spots = {}
    entry.runtime_data = coord
    other_snap = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=VariableRates(current=0.17),
        injection=InjectionRates(current=None, factor=0.925, base=-0.0125),
        source_url="test://stub",
        publication_label="april 2026",
    )

    async def _fake_ensure(
        self: Any, start: Any, end: Any, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        # Simulate a fetch populating the (temporary) caches. Both of them: a
        # fetch fills whichever the borrowing entry replays from, and an
        # assertion against a dict the fake never touches proves nothing.
        self._historical_spots[datetime(2026, 1, 1, tzinfo=UTC)] = 0.05
        self._historical_spot_quarters[datetime(2026, 1, 1, tzinfo=UTC)] = [
            0.04,
            0.05,
            0.05,
            0.06,
        ]

    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with (
        patch.dict(EXTRACTORS, {"cociter": fake}),
        patch.object(type(coord), "_ensure_historical_spots", _fake_ensure),
        patch(
            "custom_components.be_electricity_prices.ytd_cost._compute_current_year_cost",
            AsyncMock(return_value=123.0),
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_api_key"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"api_key": "TESTKEY"}
        )
        assert result["step_id"] == "compare_result"

    # The throwaway quote borrowed spots into a local dict; the live
    # coordinator cache must be left empty so the next tick won't persist
    # them into the user's store. Both caches: the fetch fills whichever the
    # borrowing entry needs, and leaving one behind persists a year of slots
    # onto an entry whose hourly cache is back to empty.
    assert coord._historical_spots == {}
    assert coord._historical_spot_quarters == {}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_branch_spot_injection_current_prompts_for_api_key(
    hass: HomeAssistant,
) -> None:
    """The gate must be symmetric: when the user's OWN entry is a keyless
    spot-indexed-injection contract (Cociter Variable on the injection
    regime) and they compare against a plain static target, the flow must
    still prompt for a key so the current side's feed-in credit is valued,
    not silently dropped (which would bias the quote toward switching)."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "cociter",
            "contract": "cociter_variable",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
        },
        title="Cociter Variable injection (no key)",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("cociter", "cociter_variable", 0.17)
    )
    other_snap = make_snapshot(
        supplier="mega",
        contract="mega_online_fixed",
        energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
        injection=InjectionRates(current=0.05),
        source_url="test://stub",
        publication_label="april 2026",
    )
    fake = replace(
        EXTRACTORS["mega"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with patch.dict(EXTRACTORS, {"mega": fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "mega"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "mega_online_fixed"}
        )
        result = await _answer_direct_debit(hass, result)
        assert result["step_id"] == "compare_meter"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        # The target is a plain static contract, but the CURRENT entry is
        # spot-indexed Cociter Variable with no saved key -> still prompt.
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_api_key"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_result_aborts_when_coordinator_not_ready(
    hass: HomeAssistant,
) -> None:
    """If the user opens 'compare' while the entry is mid-reload,
    runtime_data is HA's UNDEFINED sentinel and there is nothing to quote.
    The step aborts with a translated reason: rendering the page instead put
    English prose ("default (entry reloading)") into every language's
    template around a page of dashes."""
    from homeassistant import data_entry_flow

    entry = _make_entry()
    entry.add_to_hass(hass)
    # Deliberately do NOT assign entry.runtime_data.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "cociter_variable"}
    )
    # Static contracts add a meter step before the result.
    if result["step_id"] == "compare_meter":
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "compare_all_entry_reloading"


def test_compare_result_injects_no_meter_slug() -> None:
    """The meter used to be rendered as its raw slug ("bi",
    "exclusive_night") in every language. The template now says in its own
    words which meter the target is quoted on, and the placeholder is gone."""
    import json
    from pathlib import Path

    base = Path("custom_components/be_electricity_prices")
    for path in (
        base / "strings.json",
        *sorted((base / "translations").glob("*.json")),
    ):
        desc = json.loads(path.read_text(encoding="utf-8"))["options"]["step"][
            "compare_result"
        ]["description"]
        assert "{meter_used}" not in desc, path


async def _drive_compare(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    other_snap: Any,
    other_supplier: str = "cociter",
    other_contract: str = "cociter_variable",
    meter: str = "mono",
    regime: str | None = None,
    whatif_kwh: tuple[float, float] | None = None,
) -> dict[str, str]:
    """Walk the compare flow end-to-end and return the result form's
    description placeholders. Replaces the alternative supplier's
    fetch with a stub returning ``other_snap`` (SupplierExtractor is
    a frozen dataclass, so we swap the registry entry instead of
    patching .fetch directly).

    ``regime`` / ``whatif_kwh`` drive the solar what-if step;
    left unset it submits the entry's own values, which quotes exactly as
    the flow did before that step existed."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    fake = replace(
        EXTRACTORS[other_supplier], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with patch.dict(EXTRACTORS, {other_supplier: fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": other_supplier}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": other_contract}
        )
        result = await _answer_direct_debit(hass, result)
        if result["step_id"] == "compare_meter":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"meter": meter}
            )
        if result["step_id"] == "compare_solar":
            payload: dict[str, Any] = {
                "solar_regime": regime or entry.data.get("solar_regime", "none")
            }
            if whatif_kwh is not None:
                payload["whatif_consumption_kwh"] = whatif_kwh[0]
                payload["whatif_injection_kwh"] = whatif_kwh[1]
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], payload
            )
        if result["step_id"] == "compare_api_key":
            # A target whose feed-in credit indexes on a monthly mean is now
            # offered the optional ENTSO-E key, like a spot-indexed one always
            # was. Skipped here: these cases assert the quote, not the key.
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"api_key": ""}
            )
        assert result["step_id"] == "compare_result"
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    return dict(placeholders)


@pytest.mark.usefixtures("enable_custom_integrations")
def _spread(total: float, start: Any, end: Any) -> dict[Any, float]:
    """Spread a period total evenly across every day of ``[start, end]``.

    The compare path judges a window by how many distinct days the recorder
    returned a bucket for, so the single synthetic day these fakes used to
    return now reads as one day of history and is refused as too thin to
    annualise. Spreading keeps every sum identical while giving the window
    real coverage.
    """
    days = (end - start).days + 1
    per_day = total / days
    return {start + timedelta(days=i): per_day for i in range(days)}


async def test_compare_uses_measured_rolling_year_kwh(
    hass: HomeAssistant, freezer: Any
) -> None:
    """When a consumption sensor is configured and the recorder has
    history, the annual estimate must use the measured rolling-year
    kWh instead of the 3500 kWh fallback."""
    # The fake recorder tells the two windows apart by their length, and at
    # the end of December the year to date is as long as the rolling year.
    freezer.move_to("2026-10-23 13:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.house_total",
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    other_snap = _stub_snapshot("cociter", "cociter_variable", 0.16)

    measured_rolling = 7000.0  # double the 3500 default; isolates the path
    measured_ytd = 2400.0

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id != "sensor.house_total":
            return {}
        # Compress the period total into a single synthetic day so the
        # caller's sum() picks it up. The compare path scopes by
        # (rolling_year_start vs jan1) so we can branch on the gap.
        delta = (end - start).days
        if delta >= 360:
            return _spread(measured_rolling, start, end)
        return _spread(measured_ytd, start, end)

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(hass, entry, other_snap=other_snap)
    # 7000 kWh, not 3500.
    assert ph["annual_kwh"] == "7000"
    assert ph["ytd_kwh"] == "2400"
    assert "measured" in ph["consumption_source"]
    # Bar chart placeholders are populated with both supplier labels
    # and unicode block characters; the result page renders them as a
    # side-by-side visual.
    assert "Eneco" in ph["annual_chart"]
    assert "Cociter" in ph["annual_chart"]
    assert "█" in ph["annual_chart"]
    # Annual at 7000 kWh > annual at 3500 kWh, sanity check the helper
    # actually used the measured value (compare_annual is rate * 7000
    # + fees, which for cociter@0.16 alone is > 1000 EUR).
    assert float(ph["compare_annual"]) > 1000.0


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_scales_a_full_year_of_feed_in_across_a_recorder_gap(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A trailing year the recorder covers but for a few days counts as a full
    year, and consumption is scaled across the gap. The feed-in leg was left on
    the raw sum, so under netting a whole year of draw was netted against 96%
    of a year of export: 14 missing days in June put the own row 54 EUR above
    the rolling-year cost sensor, which scales both. The same days missing
    from both meters must move nothing."""
    freezer.move_to("2026-10-23 13:00:00+02:00")
    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)
    per_day = {"sensor.cons": 5000.0 / 365, "sensor.inj": 4000.0 / 365}

    async def _quote(gap: set[date]) -> dict[str, str]:
        async def _fake_recorder_daily_kwh(
            _hass: HomeAssistant, entity_id: str, start: Any, end: Any
        ) -> dict[Any, float]:
            kwh = per_day.get(entity_id)
            if kwh is None:
                return {}
            days = (end - start).days + 1
            return {
                day: kwh
                for day in (start + timedelta(days=i) for i in range(days))
                if day not in gap
            }

        with patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
            new=_fake_recorder_daily_kwh,
        ):
            return await _drive_compare(
                hass,
                entry,
                other_snap=other_snap,
                other_supplier="mega",
                other_contract="mega_online_fixed",
            )

    whole = await _quote(set())
    short = await _quote({date(2026, 6, 10) + timedelta(days=i) for i in range(14)})
    assert short["consumption_source"] == "measured (351 days)"
    assert short["solar_note"] == whole["solar_note"]
    assert "consumption -= 4000 kWh" in short["solar_note"]
    assert short["current_annual"] == whole["current_annual"]
    assert short["compare_annual"] == whole["compare_annual"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_rolling_window_is_365_days_not_366(
    hass: HomeAssistant,
) -> None:
    """The rolling window must cover 365 days, not 366.

    ``energy_meters._recorder_rows`` anchors its end on the NEXT local
    midnight, so the window is end-inclusive. Subtracting a full 365 days from
    today therefore read 366 buckets under a "365 days" label, quoting one
    extra day of consumption every year."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.house_total",
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    seen: list[int] = []

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id != "sensor.house_total":
            return {}
        seen.append((end - start).days + 1)
        return _spread(3500.0, start, end)

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        await _drive_compare(
            hass, entry, other_snap=_stub_snapshot("cociter", "cociter_variable", 0.16)
        )
    assert max(seen) == 365


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_refuses_to_annualise_a_thin_window(
    hass: HomeAssistant,
) -> None:
    """A few weeks of history must not be presented as a year.

    A six-week sum used as the annual volume understates the bill by roughly
    the ratio of the window to the year, and it looked measured while doing
    it. Below the floor the quote falls back to the household default and the
    source line says how little history there actually is."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.house_total",
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id != "sensor.house_total":
            return {}
        # 42 days of history, wherever the window starts.
        return {end - timedelta(days=i): 10.0 for i in range(42)}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass, entry, other_snap=_stub_snapshot("cociter", "cociter_variable", 0.16)
        )
    # 420 kWh of real history, but the year is not 420 kWh.
    assert ph["annual_kwh"] == "3500"
    assert "42 days" in ph["consumption_source"]
    assert "measured" not in ph["consumption_source"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_scales_a_partial_window_and_says_so(
    hass: HomeAssistant,
) -> None:
    """Between the floor and a full year the window is scaled up, and the
    source line says it is scaled rather than measured, because the result
    carries whichever season the window happened to cover."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.house_total",
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id != "sensor.house_total":
            return {}
        # 200 days at 10 kWh: 2000 measured, 3650 annualised.
        return {end - timedelta(days=i): 10.0 for i in range(200)}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass, entry, other_snap=_stub_snapshot("cociter", "cociter_variable", 0.16)
        )
    assert ph["annual_kwh"] == "3650"
    assert "scaled from 200 days" in ph["consumption_source"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_scales_compensation_with_no_feed_in_meter(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A compensation entry with no feed-in meter has no injection leg to keep
    on the consumption window's basis, so consumption is scaled to a year as
    the projection scales it. Quoted on the raw window instead, 121 days of
    history priced every row on a third of a year."""
    from custom_components.be_electricity_prices.compare_quote import _annual_volume
    from custom_components.be_electricity_prices.projected_cost import (
        _compute_projected_year_cost,
    )

    freezer.move_to("2026-12-02 13:00:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.house_total",
            "solar_regime": "compensation",
            "solar_kva": 5.0,
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id != "sensor.house_total":
            return {}
        # 121 days at 10 kWh: 1210 measured, 3650 annualised.
        return {end - timedelta(days=i): 10.0 for i in range(121)}

    today = dt_util.now().date()
    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass, entry, other_snap=_stub_snapshot("cociter", "cociter_variable", 0.16)
        )
        volume = await _annual_volume(hass, entry, today - timedelta(days=364), today)
        projected = await _compute_projected_year_cost(
            hass,
            entry,
            coord._snapshot,
            coord._snapshot,
            billed_peak_kw=0.0,
            today=today,
        )
    assert volume.kwh == pytest.approx(3650.0)
    assert ph["annual_kwh"] == "3650"
    assert "scaled from 121 days" in ph["consumption_source"]
    assert "injection" not in ph["consumption_source"]
    assert projected is not None
    assert float(ph["current_annual"]) == pytest.approx(projected, abs=0.01)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_falls_back_to_the_entry_typed_annual_volume(
    hass: HomeAssistant,
) -> None:
    """A professional entry types its own yearly volume for the excise band.
    With too little history to annualise, that figure beats the household
    default, which is a residential assumption."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.house_total",
            "annual_consumption_kwh": 12000.0,
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass, entry, other_snap=_stub_snapshot("cociter", "cociter_variable", 0.16)
        )
    assert ph["annual_kwh"] == "12000"
    assert "entered on the entry" in ph["consumption_source"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_credits_a_short_injection_window(
    hass: HomeAssistant,
) -> None:
    """A recently commissioned injection sensor must still be credited.

    The consumption leg is annualised from its coverage; the injection leg is
    deliberately NOT. Routing injection through the same resolver zeroed any
    window under the floor, which made the page print "no injection sensor
    wired" for a sensor that was wired and producing, drop the credit from both
    quoted sides, and contradict the YTD injected figure printed just above it.
    Scaling it instead is no better: PV is far more seasonal than consumption,
    so a spring window scaled by a bare day count can over-credit enough to
    drive the compensation net to its zero clamp."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "solar_kva": 5.0,
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    current_snap = _stub_snapshot("eneco", "power_fix", 0.18)
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)
    # A fixed target with a monthly indicative credit: a spot-indexed one
    # would detour through the api-key gate instead of the result page.
    other_snap = make_snapshot(
        supplier="mega",
        contract="mega_online_fixed",
        energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
        dsos=current_snap.dsos,
        taxes=current_snap.taxes,
        injection=InjectionRates(current=0.10),
        source_url="test://stub",
        publication_label="april 2026",
    )

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(4000.0, start, end)
        if entity_id == "sensor.inj":
            # Wired 60 days ago, well under the annualisation floor.
            return {end - timedelta(days=i): 15.0 for i in range(60)}
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )
    # The 900 kWh actually measured is credited, not discarded.
    assert "900 kWh credited" in ph["solar_note"]
    assert "no injection sensor wired" not in ph["solar_note"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_compensation_regime_nets_consumption(
    hass: HomeAssistant,
) -> None:
    """Walloon compensation regime users have their meter netted 1:1
    on consumption vs injection. The compare quote must reflect that:
    a household consuming 5000 kWh and injecting 5000 kWh pays for
    roughly zero net energy + fees, not 5000 kWh worth."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
            "solar_regime": "compensation",
            "solar_kva": 5.0,
        },
        title="Eneco - Wallonia compensation",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    other_snap = _stub_snapshot("cociter", "cociter_variable", 0.16)

    # Equal consumption and injection -> netted to 0 billable kWh; the
    # bill collapses to fees only.
    cons = 5000.0
    inj = 5000.0

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(cons, start, end)
        if entity_id == "sensor.inj":
            return _spread(inj, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(hass, entry, other_snap=other_snap)
    # Per-kWh × annual_kwh is zero (netted), so the annual bill equals
    # the fees-only floor. For the stub eneco snapshot fees are
    # yearly_fixed_fee=60 + energy_fund=0 + capacity=0 + prosumer (no
    # prosumer_eur_per_kva_year on the stub DSO) = 60 EUR. Same for
    # cociter. The delta should be ~0.
    assert abs(float(ph["compare_annual"]) - 60.0) < 1.0
    assert abs(float(ph["current_annual"]) - 60.0) < 1.0


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_credits_a_per_slot_feed_in_on_the_year_held(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A static card whose feed-in follows the spot price per slot is quoted on
    the closed days of day-ahead the coordinator holds, each hour weighted by
    the household's own export in it, the window the projection credits the
    same contract on, so the page's annual row no longer moves with the day
    the dialog is opened. Short of a full year held it leaves the credit out,
    as the projection does, and says so: the day-ahead in front of the page
    moved the same year of export by hundreds of euro from one day to the
    next."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    freezer.move_to("2026-07-01 12:00:00+02:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "injection",
            "solar_kva": 5.0,
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
            "api_key": "valid-token",
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    stub = _stub_snapshot("eneco", "power_fix", 0.18)
    own = make_snapshot(
        supplier="eneco",
        contract="power_fix",
        energy=FixedRates(single=0.18, yearly_fixed_fee=60.0),
        dsos=stub.dsos,
        taxes=stub.taxes,
        injection=InjectionRates(
            current=0.053, factor=0.9, base=-0.01, slot_indexed=True
        ),
        source_url="test://stub",
    )
    entry.runtime_data = _real_coordinator(hass, entry, own)
    coord = entry.runtime_data
    other_snap = make_snapshot(
        supplier="mega",
        contract="mega_online_fixed",
        energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
        dsos=stub.dsos,
        taxes=stub.taxes,
        injection=InjectionRates(current=0.10),
        source_url="test://stub",
        publication_label="april 2026",
    )
    today = dt_util.now().date()
    today_start = dt_util.start_of_local_day().astimezone(UTC)

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(4000.0, start, end)
        if entity_id == "sensor.inj":
            return _spread(3000.0, start, end)
        return {}

    async def _fake_recorder_hourly_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[datetime, float]:
        # Midday export on every day asked for, the hours HA records it in.
        if entity_id != "sensor.inj":
            return {}
        out: dict[datetime, float] = {}
        day = start
        while day <= end:
            first = dt_util.start_of_local_day(day).astimezone(UTC)
            out.update({first + timedelta(hours=h): 1.0 for h in range(9, 15)})
            day += timedelta(days=1)
        return out

    async def _quote(live: float, held_days: int) -> tuple[str, str]:
        held: dict[datetime, float] = {}
        for back in range(1, held_days + 1):
            day = dt_util.start_of_local_day(today - timedelta(days=back))
            start = day.astimezone(UTC)
            held.update({start + timedelta(hours=h): 0.10 for h in range(24)})
        coord._historical_spots = held
        coord._spot_cache = {today_start + timedelta(hours=h): live for h in range(24)}
        with (
            patch(
                "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
                new=_fake_recorder_daily_kwh,
            ),
            patch(
                "custom_components.be_electricity_prices.energy_meters._recorder_hourly_kwh",
                new=_fake_recorder_hourly_kwh,
            ),
        ):
            ph = await _drive_compare(
                hass,
                entry,
                other_snap=other_snap,
                other_supplier="mega",
                other_contract="mega_online_fixed",
            )
        return ph["current_annual"], ph["solar_note"]

    # Two very different days in front of the dialog, the same year held.
    year_high, year_note = await _quote(0.90, 365)
    assert (year_high, year_note) == await _quote(-0.30, 365)
    assert "not enough day-ahead" not in year_note
    # Short of a full year: left out whatever the day in front of it, and the
    # page names it, so the annual row carries no credit the projection lacks.
    short_high, short_note = await _quote(0.90, 200)
    assert (short_high, short_note) == await _quote(-0.30, 200)
    assert "not enough day-ahead is held" in short_note
    assert float(short_high) > float(year_high)


def test_uncredited_note_names_the_rule_that_left_the_credit_out() -> None:
    """The year rule is only a static card's. A dynamic card's credit is
    priced on the window its energy is, so it is left out when there is no
    window, and saying it wanted a year of day-ahead would be false."""
    from custom_components.be_electricity_prices.compare_table import (
        _uncredited_note,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    formula = InjectionRates(current=None, factor=0.9, base=-0.01)
    static = make_snapshot(
        energy=FixedRates(single=0.18), injection=formula, source_url="test://"
    )
    dynamic = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02),
        injection=formula,
        source_url="test://",
    )
    assert "a year of it and of your export" in _uncredited_note(static, "Bolt")
    note = _uncredited_note(dynamic, "Engie")
    assert "no day-ahead price was available" in note
    assert "year" not in note


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_injection_regime_credits_injection_price(
    hass: HomeAssistant,
) -> None:
    """Injection regime users get a per-kWh credit for energy fed to
    the grid at each supplier's printed injection_price. The annual
    bill for the alternative must subtract that credit, so a
    higher-credit supplier shows a lower bill even at the same
    consumption rate."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
            "solar_regime": "injection",
            "solar_kva": 5.0,
        },
        title="Eneco - Wallonia injection",
    )
    entry.add_to_hass(hass)

    # Equal energy rates so the only difference is the injection
    # credit.
    current_snap = _stub_snapshot("eneco", "power_fix", 0.20)
    object.__setattr__(
        current_snap, "injection", InjectionRates(current=0.05)
    )  # 5 c€/kWh credited
    # Target is a non-spot fixed contract so its injection is the printed
    # monthly indicative; Cociter Variable is spot-indexed and would
    # instead detour through the api-key gate (tested separately).
    other_snap = make_snapshot(
        supplier="mega",
        contract="mega_online_fixed",
        energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
        dsos=current_snap.dsos,
        taxes=current_snap.taxes,
        injection=InjectionRates(current=0.10),  # higher credit
        source_url="test://stub",
        publication_label="april 2026",
    )
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    cons = 5000.0
    inj = 4000.0

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(cons, start, end)
        if entity_id == "sensor.inj":
            return _spread(inj, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )
    # Both suppliers price energy the same; alternative credits 0.10
    # vs current 0.05. Difference = (0.10 - 0.05) * 4000 = 200 EUR
    # cheaper for the alternative.
    diff = float(ph["current_annual"]) - float(ph["compare_annual"])
    assert abs(diff - 200.0) < 1.0


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_names_the_side_that_credits_no_injection(
    hass: HomeAssistant,
) -> None:
    """A card that publishes no injection tariff credits nothing, and
    _annual_bill folds that into the same branch as the no-solar case. The
    page stated the injected kWh were "credited at each supplier's
    injection price" either way, so a supplier that genuinely pays nothing
    was indistinguishable from one the quote could not price. The note now
    names the side and the reason."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
            "solar_regime": "injection",
            "solar_kva": 5.0,
        },
        title="Eneco - Wallonia injection",
    )
    entry.add_to_hass(hass)

    current_snap = _stub_snapshot("eneco", "power_fix", 0.20)
    object.__setattr__(current_snap, "injection", InjectionRates(current=0.05))
    # No injection block at all on the target's card.
    other_snap = make_snapshot(
        supplier="mega",
        contract="mega_online_fixed",
        energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
        dsos=current_snap.dsos,
        taxes=current_snap.taxes,
        injection=None,
        source_url="test://stub",
        publication_label="april 2026",
    )
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(5000.0, start, end)
        if entity_id == "sensor.inj":
            return _spread(4000.0, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )
    assert "Mega publishes no injection tariff" in ph["solar_note"]
    # The user's own side prices its injection fine, so it must not be
    # named alongside it.
    assert "Eneco publishes no injection tariff" not in ph["solar_note"]
    # The credit really is absent on that side: same energy rate, same
    # fees, so the alternative costs exactly the credit the current side
    # gets (0.05 * 4000 = 200 EUR).
    diff = float(ph["compare_annual"]) - float(ph["current_annual"])
    assert abs(diff - 200.0) < 1.0


def _prosumer_entry_and_snapshots(hass: HomeAssistant) -> tuple[Any, Any, Any]:
    """A Walloon compensation entry whose DSO actually publishes a prosumer
    rate, plus both sides' snapshots. The stubs used elsewhere leave that
    rate None, which zeroes the term the regime what-if turns on and off."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from custom_components.be_electricity_prices.providers.base import (
        DsoOverlay,
        TaxOverlay,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.cons",
            "injection_kwh": "sensor.inj",
            "solar_regime": "compensation",
            "solar_kva": 5.0,
        },
        title="Eneco - Wallonia compensation",
    )
    entry.add_to_hass(hass)
    dsos = {
        "ores": DsoOverlay(
            distribution_single=0.10,
            transport=0.0145,
            prosumer_eur_per_kva_year=82.0,
        )
    }
    taxes = TaxOverlay(federal_excise=0.0, energy_contribution=0.0)
    current_snap = make_snapshot(
        supplier="eneco",
        contract="power_fix",
        energy=FixedRates(single=0.20, yearly_fixed_fee=0.0),
        dsos=dsos,
        taxes=taxes,
        injection=InjectionRates(current=0.05),
        source_url="test://stub",
        publication_label="april 2026",
    )
    other_snap = make_snapshot(
        supplier="mega",
        contract="mega_online_fixed",
        energy=FixedRates(single=0.20, yearly_fixed_fee=0.0),
        dsos=dsos,
        taxes=taxes,
        injection=InjectionRates(current=0.05),
        source_url="test://stub",
        publication_label="april 2026",
    )
    return entry, current_snap, other_snap


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_whatif_reprices_both_sides(
    hass: HomeAssistant,
) -> None:
    """Quoting a compensation entry on the injection tariff has to move
    three things at once: the Walloon prosumer fee stops being billed, the
    meter stops netting, and the injected kWh start earning a credit. The
    regime reaches those through entry.data, so a picker that only changed
    a local variable would leave every euro exactly where it was."""
    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    cons = 5000.0
    inj = 4000.0

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(cons, start, end)
        if entity_id == "sensor.inj":
            return _spread(inj, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        as_configured = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )
        whatif = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            regime="injection",
        )

    # The regime is an arithmetic wrapper around the bill, never a
    # re-pricing: the all-in EUR/kWh must not move.
    assert whatif["current_per_kwh"] == as_configured["current_per_kwh"]
    assert whatif["compare_per_kwh"] == as_configured["compare_per_kwh"]

    per_kwh = float(whatif["current_per_kwh"])
    # Leaving compensation drops 5 kVA * 82 EUR/kVA/year of prosumer fee,
    # stops netting the 4000 injected kWh off the consumption, and credits
    # them at 0.05 instead.
    expected = -5.0 * 82.0 + inj * per_kwh - 0.05 * inj
    moved = float(whatif["current_annual"]) - float(as_configured["current_annual"])
    assert moved == pytest.approx(expected, abs=0.5)
    # Both sides move together: the regime belongs to the connection, so
    # the supplier-vs-supplier delta is what must stay put.
    assert whatif["delta_annual"] == as_configured["delta_annual"]
    # The year-to-date legs price through the same proxy, so they move with
    # the regime as well. Prorated by the elapsed year, hence compared
    # against the other run rather than a fixed figure.
    assert whatif["current_ytd"] != as_configured["current_ytd"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_whatif_prints_the_own_contract_baseline(
    hass: HomeAssistant,
) -> None:
    """The compare branch cannot quote a user against their own contract,
    and a regime override moves both sides equally, so the printed supplier
    delta answers nothing about the regime. The note has to carry the
    user's own contract priced both ways or the question is unanswerable
    on the page."""
    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(5000.0, start, end)
        if entity_id == "sensor.inj":
            return _spread(4000.0, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        as_configured = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )
        whatif = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            regime="injection",
        )

    note = whatif["solar_note"]
    assert note.startswith("what-if: both sides quoted on the injection tariff")
    assert "your entry is on the compensation regime" in note
    assert "Your entry is unchanged." in note
    # The baseline is the same contract, same volumes, under the entry's
    # own regime, so it must equal what the unmodified quote printed.
    assert f"{as_configured['current_annual']} EUR/year as configured" in note
    assert f"{whatif['current_annual']} EUR/year under the injection tariff" in note
    # An unmodified quote keeps the plain note it always had.
    assert as_configured["solar_note"].startswith("compensation regime:")


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("stored", "whatif"),
    [("compensation", "injection"), ("injection", "compensation")],
)
async def test_compare_solar_whatif_baseline_keeps_the_configured_welcome_credit(
    hass: HomeAssistant, stored: str, whatif: str
) -> None:
    """The baseline is the own contract as configured, welcome credit
    included. The credit was taken under the what-if regime, which decides
    whether the per-kWh ristourne is netted, so the baseline stopped matching
    the unmodified quote by the whole difference the what-if asks about."""
    from dataclasses import replace

    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    current_snap = replace(current_snap, welcome_credit_eur_per_kwh=0.05)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "solar_regime": stored,
            "contract_start_date": "2026-09-15",
        },
    )
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(5000.0, start, end)
        if entity_id == "sensor.inj":
            return _spread(4000.0, start, end)
        return {}

    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
            new=_fake_recorder_daily_kwh,
        ),
        patch.object(
            compare_household,
            "signing_month_snapshot",
            AsyncMock(return_value=current_snap),
        ),
    ):
        as_configured = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )
        moved = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            regime=whatif,
        )

    assert (
        f"{as_configured['current_annual']} EUR/year as configured"
        in (moved["solar_note"])
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_requires_volumes_without_an_injection_meter(
    hass: HomeAssistant,
) -> None:
    """A compensation meter may net injection against consumption in one
    register, and that reading is not what the injection tariff bills. With
    no injection sensor to separate the two, the step must refuse rather
    than quote the override off the netted figure. Silently dropping the
    override instead would look exactly like the picker not working, which
    is the complaint this step exists to answer."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.cons",
            "solar_regime": "compensation",
            "solar_kva": 5.0,
        },
        title="Eneco - no injection meter",
    )
    entry.add_to_hass(hass)
    current_snap = _stub_snapshot("eneco", "power_fix", 0.20)
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)
    other_snap = make_snapshot(
        supplier="mega",
        contract="mega_online_fixed",
        energy=FixedRates(single=0.20, yearly_fixed_fee=60.0),
        dsos=current_snap.dsos,
        taxes=current_snap.taxes,
        injection=InjectionRates(current=0.05),
        source_url="test://stub",
        publication_label="april 2026",
    )

    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    fake = replace(
        EXTRACTORS["mega"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with patch.dict(EXTRACTORS, {"mega": fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "mega"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "mega_online_fixed"}
        )
        result = await _answer_direct_debit(hass, result)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        assert result["step_id"] == "compare_solar"
        # The volume fields are offered precisely because no injection
        # sensor is wired.
        data_schema = result["data_schema"]
        assert data_schema is not None
        schema = data_schema.schema
        assert {"whatif_consumption_kwh", "whatif_injection_kwh"} <= {
            str(k) for k in schema
        }
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"solar_regime": "injection"}
        )
        assert result["step_id"] == "compare_solar"
        assert result["errors"] == {"whatif_consumption_kwh": "whatif_volumes_required"}
        # A NaN, which a number field's bounds let through from a client other
        # than the frontend, is refused rather than quoted.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "solar_regime": "injection",
                "whatif_consumption_kwh": "nan",
                "whatif_injection_kwh": 1000,
            },
        )
        assert result["step_id"] == "compare_solar"
        assert result["errors"] == {"whatif_consumption_kwh": "invalid_number"}
        # One volume alone was dropped without a word on the entry's own regime.
        for alone in ("whatif_consumption_kwh", "whatif_injection_kwh"):
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"solar_regime": "compensation", alone: 4000}
            )
            assert result["step_id"] == "compare_solar"
            assert result["errors"] == {
                "whatif_consumption_kwh": "whatif_volumes_required"
            }
        # Keeping the entry's own regime needs no volumes.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"solar_regime": "compensation"}
        )
        assert result["step_id"] == "compare_result"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_typed_volumes_blank_the_year_to_date(
    hass: HomeAssistant,
) -> None:
    """Typed volumes are a yearly hypothesis with no meter history behind
    them, and the year-to-date legs replay exactly that history, recorded
    under the configured regime. Mixing the two would print a what-if
    annual next to a measured YTD and invite reading them as one bill."""
    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    # Drop the injection sensor: this is the netted-register wiring.
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != "injection_kwh"}
    )
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(3500.0, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            regime="injection",
            whatif_kwh=(6160.0, 2660.0),
        )

    assert ph["annual_kwh"] == "6160"
    assert ph["consumption_source"] == "entered for the what-if"
    assert ph["current_ytd"] == "-"
    assert ph["compare_ytd"] == "-"
    assert ph["delta_ytd"] == "-"
    assert ph["ytd_kwh"] == "-"
    assert ph["ytd_injection_kwh"] == "-"
    assert ph["ytd_chart"] == ""
    assert "year-to-date rows are left blank" in ph["solar_note"]
    # The gross pair is what got billed, not the netted 3500 the sensor
    # reports: consumption at the full rate, injection credited.
    per_kwh = float(ph["current_per_kwh"])
    expected = 6160.0 * per_kwh - 2660.0 * 0.05
    assert float(ph["current_annual"]) == pytest.approx(expected, abs=0.5)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_own_row_credits_the_signed_feed_in_leg(
    hass: HomeAssistant,
) -> None:
    """A signing cohort's feed-in leg locks with its energy leg (issue #85),
    and the live tick and the year-to-date walks bill it. The page's own row
    spliced the energy leg only, so "your contract" was quoted on the signed
    energy formula beside today's feed-in one: 34,98 EUR a year off on an Engie
    Direct Online household signed in August, and every gap the page and the
    daily ranking print was measured from that figure.

    The raw card the credit is handed stays the one published, resolved for
    the entry quoted: only its energy kind is read off it, and the year-to-date
    walk it also goes to resolves the cohort per month, so a signed leg laid on
    it billed the months before the signing month on the signed formula."""
    from custom_components.be_electricity_prices import cohort, compare_placeholders
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    # The netted-register wiring, which is what offers the typed volumes.
    data = {k: v for k, v in entry.data.items() if k != "injection_kwh"}
    hass.config_entries.async_update_entry(
        entry, data={**data, "contract_start_date": "2026-01-15"}
    )
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)
    signed = InjectionRates(current=0.02, fixed_for_term=True)
    raw_cards: list[Any] = []
    credit = compare_placeholders._compare_injection_credit

    def _spy(*args: Any, **kwargs: Any) -> Any:
        raw_cards.append(kwargs.get("raw_snapshot"))
        return credit(*args, **kwargs)

    async def _no_rows(
        _hass: HomeAssistant, _entity_id: str, _start: Any, _end: Any
    ) -> dict[Any, float]:
        return {}

    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
            new=_no_rows,
        ),
        patch.object(compare_placeholders, "_compare_injection_credit", _spy),
        patch.object(
            compare_household,
            "signing_month_snapshot",
            AsyncMock(return_value=current_snap),
        ),
        patch.object(
            cohort,
            "_cohort_legs",
            AsyncMock(return_value=cohort._CohortLegs(None, signed)),
        ),
    ):
        ph = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            regime="injection",
            whatif_kwh=(6160.0, 2660.0),
        )
    per_kwh = float(ph["current_per_kwh"])
    # Credited at the signed 0,02, not today's card's 0,05.
    expected = 6160.0 * per_kwh - 2660.0 * 0.02
    assert float(ph["current_annual"]) == pytest.approx(expected, abs=0.5)
    raw = [card for card in raw_cards if card is not None]
    assert any(card.supplier == "eneco" for card in raw)
    assert all(card.injection != signed for card in raw)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_whatif_to_none_keeps_the_baseline_netted(
    hass: HomeAssistant,
) -> None:
    """Quoting "no solar" must not zero the injected volume for the
    BASELINE leg, which is still priced on the entry's own regime. Reading
    the injection sensor only when the quoted regime has solar un-netted
    the compensation baseline and printed the user's own contract as
    costing hundreds more than an ordinary quote says it does."""
    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(5000.0, start, end)
        if entity_id == "sensor.inj":
            return _spread(4000.0, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        as_configured = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )
        whatif = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            regime="none",
        )

    # The baseline is the same contract under the same regime as the plain
    # quote, so it has to print the same euro figure.
    assert (
        f"{as_configured['current_annual']} EUR/year as configured"
        in (whatif["solar_note"])
    )
    # And the what-if leg really did drop both the netting and the prosumer
    # fee: full consumption billed, no 5 kVA * 82 EUR/kVA/year.
    per_kwh = float(whatif["current_per_kwh"])
    assert float(whatif["current_annual"]) == pytest.approx(5000.0 * per_kwh, abs=0.5)


@pytest.mark.parametrize("regime", ["injection", "none"])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_whatif_baseline_nets_each_register(
    hass: HomeAssistant, regime: str
) -> None:
    """On a bi-hourly meter a compensation entry nets each register at its own
    rate, weighted by when the panels export. The what-if baseline was handed
    no export rate off the compensation regime and netted the annual totals
    instead, so the note's figure as configured was not the entry's own: 30
    to 36 EUR a year apart on the Walloon fixed cards."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers._rates import FixedRates

    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "meter": "bi"})
    dsos = {
        "ores": replace(
            current_snap.dsos["ores"], distribution_peak=0.14, distribution_offpeak=0.06
        )
    }
    current_snap = replace(
        current_snap, energy=FixedRates(single=0.20, peak=0.24, offpeak=0.15), dsos=dsos
    )
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)
    # Midday export against an evening-heavy draw.
    export_shape = {h: (1.0 if 11 <= h <= 15 else 0.0) for h in range(24)}
    draw_shape = {h: (2.0 if 17 <= h <= 21 else 1.0) for h in range(24)}

    async def _weights(*_a: Any, side: str = "consumption", **_k: Any) -> Any:
        shape = export_shape if side == "injection" else draw_shape
        total = sum(shape.values())
        return {h: v / total for h, v in shape.items()}

    async def _hourly(
        _hass: HomeAssistant, _entry: Any, start: Any, end: Any, **kw: Any
    ) -> Any:
        if kw.get("side") != "injection":
            return None
        first = dt_util.as_utc(datetime.combine(start, datetime.min.time()))
        return {
            first + timedelta(hours=i): export_shape[
                dt_util.as_local(first + timedelta(hours=i)).hour
            ]
            for i in range(((end - start).days + 1) * 24)
        }

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(5000.0, start, end)
        if entity_id == "sensor.inj":
            return _spread(4000.0, start, end)
        return {}

    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
            new=_fake_recorder_daily_kwh,
        ),
        patch.object(compare_household, "_measured_hour_weights", _weights),
        patch.object(compare_household, "_measured_hourly", _hourly),
    ):
        as_configured = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            meter="bi",
        )
        whatif = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            meter="bi",
            regime=regime,
        )

    assert (
        f"{as_configured['current_annual']} EUR/year as configured"
        in whatif["solar_note"]
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_typed_volumes_explain_themselves_without_a_flip(
    hass: HomeAssistant,
) -> None:
    """Typed volumes blank the year-to-date rows on their own, with no
    regime change involved, so the sentence explaining the blank rows must
    not hang off the regime having moved."""
    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != "injection_kwh"}
    )
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(3500.0, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        ph = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            whatif_kwh=(6160.0, 2660.0),
        )

    assert ph["current_ytd"] == "-"
    assert "year-to-date rows are left blank" in ph["solar_note"]
    # No regime moved, so no what-if framing.
    assert "what-if:" not in ph["solar_note"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_error_reshow_keeps_a_typed_volume(
    hass: HomeAssistant,
) -> None:
    """Filling one volume box and submitting must not wipe it: the form
    comes back with the error, and a user who has to retype what they
    already entered reasonably concludes the step is broken."""
    entry, current_snap, other_snap = _prosumer_entry_and_snapshots(hass)
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != "injection_kwh"}
    )
    entry.runtime_data = _real_coordinator(hass, entry, current_snap)

    from dataclasses import replace as dc_replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    fake = dc_replace(
        EXTRACTORS["mega"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with patch.dict(EXTRACTORS, {"mega": fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "mega"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "mega_online_fixed"}
        )
        result = await _answer_direct_debit(hass, result)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        assert result["step_id"] == "compare_solar"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"solar_regime": "injection", "whatif_consumption_kwh": 6160.0},
        )
        assert result["step_id"] == "compare_solar"
        assert result["errors"]
        data_schema = result["data_schema"]
        assert data_schema is not None
        marker = next(
            k for k in data_schema.schema if str(k) == "whatif_consumption_kwh"
        )
        assert marker.description == {"suggested_value": 6160.0}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_step_narrows_compensation_to_wallonia(
    hass: HomeAssistant,
) -> None:
    """Same regional narrowing as the install step. A Flemish entry quoted
    on the compensation regime would net injection 1:1 while still paying
    the capacity tariff and no prosumer fee: a bill no Belgian contract can
    issue."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius",
            "meter": "mono",
            "solar_regime": "injection",
            "solar_kva": 5.0,
        },
        title="Eneco - Flanders injection",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.20)
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "mega"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "mega_online_fixed"}
    )
    result = await _answer_direct_debit(hass, result)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    assert result["step_id"] == "compare_solar"
    data_schema = result["data_schema"]
    assert data_schema is not None
    schema = data_schema.schema
    marker = next(k for k in schema if str(k) == "solar_regime")
    options = set(schema[marker].config["options"])
    assert options == {"none", "injection"}
    # No injection sensor is wired, so the volume fields are offered.
    assert "whatif_consumption_kwh" in {str(k) for k in schema}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_whatif_resolves_the_custom_rebuild(
    hass: HomeAssistant,
) -> None:
    """The expert custom supplier is the one whose snapshot is built out of
    entry.data, so it is the only one a regime what-if has to rebuild. Two
    things have to hold for that rebuild: it goes through the same resolver
    the coordinator applies (build_snapshot returns the card ex-VAT and
    nothing else grosses the fixed fees), and the baseline leg keeps being
    priced on the card the entry is configured on, which is the only one
    that still carries the injection block."""
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.custom import build_snapshot
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import make_snapshot

    data = {
        "supplier": "custom",
        "contract": "custom_fixed",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "consumption_kwh": "sensor.cons",
        "injection_kwh": "sensor.inj",
        "solar_regime": "injection",
        "solar_kva": 5.0,
        "custom_energy_single": 0.20,
        "custom_yearly_fixed_fee": 100.0,
        "custom_dso_distribution_single": 0.10,
        "custom_injection_mode": "current",
        "custom_injection_current": 0.05,
        "custom_vat_rate": 0.06,
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="custom injection")
    entry.add_to_hass(hass)
    # What the live coordinator holds: built from entry.data, then resolved.
    stored_snap = _resolve_snapshot(entry, build_snapshot(data, "wallonia", "ores"))
    entry.runtime_data = _real_coordinator(hass, entry, stored_snap)
    other_snap = make_snapshot(
        supplier="mega",
        contract="mega_online_fixed",
        energy=FixedRates(single=0.20, yearly_fixed_fee=100.0),
        dsos=stored_snap.dsos,
        taxes=stored_snap.taxes,
        injection=None,
        source_url="test://stub",
        publication_label="april 2026",
    )

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(5000.0, start, end)
        if entity_id == "sensor.inj":
            return _spread(4000.0, start, end)
        return {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        as_configured = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )
        whatif = await _drive_compare(
            hass,
            entry,
            other_snap=other_snap,
            other_supplier="mega",
            other_contract="mega_online_fixed",
            regime="compensation",
        )

    # The rebuilt card is VAT-resolved: the entered 100 EUR yearly fee is
    # billed at 106, not 100. An unresolved rebuild shows up here directly.
    per_kwh = float(whatif["current_per_kwh"])
    # Compensation nets 5000 - 4000 and adds no prosumer fee (the custom
    # DSO overlay publishes no prosumer rate).
    assert float(whatif["current_annual"]) == pytest.approx(
        106.0 + 1000.0 * per_kwh, abs=0.5
    )
    # And the baseline still credits the injection the configured card
    # carries, which the rebuilt one drops (it is not on that regime).
    assert (
        f"{as_configured['current_annual']} EUR/year as configured"
        in (whatif["solar_note"])
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_solar_step_skipped_without_solar(
    hass: HomeAssistant,
) -> None:
    """An entry with no panels gains no click: the what-if step is for
    households that have a regime to wonder about."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    assert entry.data.get("solar_regime") in (None, "none")

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "cociter_variable"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    assert result["step_id"] == "compare_result"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_meter_override_changes_per_kwh(
    hass: HomeAssistant,
) -> None:
    """The compare flow lets static-contract users override the meter
    type. Picking 'bi' must route compute_breakdown through the
    peak/offpeak rates, producing a different per-kWh number than
    the user's mono setup would."""
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot

    # Snapshot with distinct peak / offpeak rates so meter=bi yields a
    # different per-kWh than meter=mono.
    bi_aware_snap = make_snapshot(
        supplier="cociter",
        contract="cociter_variable",
        energy=FixedRates(single=0.20, peak=0.25, offpeak=0.10, yearly_fixed_fee=60.0),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.12,
                distribution_offpeak=0.08,
                transport=0.0145,
            )
        },
        source_url="test://stub",
        publication_label="april 2026",
    )
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    ph_mono = await _drive_compare(hass, entry, other_snap=bi_aware_snap, meter="mono")
    ph_bi = await _drive_compare(hass, entry, other_snap=bi_aware_snap, meter="bi")
    # Mono uses the single-rate column; bi routes through peak/offpeak
    # depending on the current hour. Either way the two should not
    # produce the same compare_per_kwh.
    assert ph_mono["compare_per_kwh"] != ph_bi["compare_per_kwh"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_prices_a_tarif_impact_target_on_its_own_configuration(
    hass: HomeAssistant,
) -> None:
    """A Tarif Impact product is sold only on the CWaPE incitative
    configuration, so it must be quoted on that whatever the household is on.

    Its energy carries three band rates and no mono/bi structure, so the band
    schedule prices it regardless of the mode. The network leg and the Walloon
    terme fixe do follow the mode, so quoting the target on the household's
    own bi-horaire settings banded the energy while billing the network off
    the standard jour/nuit columns and charging a fixed term the tariff does
    not have. The install flow forces the mode for exactly this reason.

    The invariant: the target's price does not depend on what the household
    next door is configured as."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.providers._rates import ImpactRates
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot

    # A Walloon overlay carrying BOTH structures, as the real cards do: the
    # jour/nuit pair the standard tariff bills and the CWaPE triplet the
    # incitative one bills, plus a terme fixe that Impact does not charge.
    overlay = DsoOverlay(
        distribution_single=0.10,
        distribution_peak=0.12,
        distribution_offpeak=0.08,
        distribution_pic=0.15,
        distribution_medium=0.10,
        distribution_eco=0.06,
        transport=0.0145,
        data_management_per_year=19.49,
    )
    # The OCTA+ Wallonia card's bands, which tests/test_octaplus.py pins.
    impact_snap = make_snapshot(
        supplier="octaplus",
        contract="octaplus_boostfix_impact",
        energy=ImpactRates(
            pic=0.1972, medium=0.1683, eco=0.1284, yearly_fixed_fee=65.0
        ),
        dsos={"ores": overlay},
        source_url="test://stub",
        publication_label="april 2026",
    )

    on_bi = _make_entry()
    on_bi.add_to_hass(hass)
    on_bi.runtime_data = _real_coordinator(
        hass, on_bi, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    quoted_from_bi = await _drive_compare(
        hass,
        on_bi,
        other_snap=impact_snap,
        other_supplier="octaplus",
        other_contract="octaplus_boostfix_impact",
    )

    # The same target, quoted by a household already on the incitative
    # configuration. Nothing about the product changed, so nothing about its
    # price may either.
    on_impact = make_entry(dso_tariff_mode="impact")
    on_impact.add_to_hass(hass)
    on_impact.runtime_data = _real_coordinator(
        hass, on_impact, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    quoted_from_impact = await _drive_compare(
        hass,
        on_impact,
        other_snap=impact_snap,
        other_supplier="octaplus",
        other_contract="octaplus_boostfix_impact",
    )

    assert quoted_from_bi["compare_per_kwh"] == quoted_from_impact["compare_per_kwh"]
    assert quoted_from_bi["compare_annual"] == quoted_from_impact["compare_annual"]

    # And it is the incitative price that both quote, not the standard one.
    # Without this the assertion above would pass on two identically wrong
    # numbers if the modes ever priced alike.
    now = dt_util.as_local(dt_util.utcnow())
    # Off the card as the page prices it, not as it was parsed: the page
    # quotes a resolved snapshot, and this card carries a federal energy
    # contribution that the delivery month no longer owes.
    priced = snapshot_resolve._resolve_snapshot(on_impact, impact_snap)
    on_bands = _tou_weighted_per_kwh(
        priced, "ores", "wallonia", now, None, "dynamic", "impact"
    )
    off_bands = _tou_weighted_per_kwh(
        priced, "ores", "wallonia", now, None, "dynamic", "bi_horaire"
    )
    assert on_bands is not None and off_bands is not None
    assert on_bands != pytest.approx(off_bands)
    assert float(quoted_from_bi["compare_per_kwh"]) == pytest.approx(on_bands, abs=5e-5)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_tou_uses_weighted_average_across_slots(
    hass: HomeAssistant,
) -> None:
    """A TOU contract's per-kWh number for the annual estimate must
    be a time-weighted average across peak / transition / offpeak
    slots, not whichever slot the user happens to be in when they
    open the dialog. The helper prices the coming year once per kind of
    day, so the slot durations are weighted by how many weekdays, weekend
    days and public holidays the year actually holds."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.providers._rates import TimeOfUseRates
    from tests import make_snapshot

    snap = make_snapshot(
        supplier="luminus",
        contract="luminus_smartflex",
        energy=TimeOfUseRates(
            peak=0.30,
            transition=0.20,
            offpeak=0.10,
            yearly_fixed_fee=60.0,
            weekend_rule="weekend_offpeak",
        ),
        source_url="test://stub",
        publication_label="april 2026",
    )
    # Run at 14:00 on a Wednesday so compute_breakdown's "live" call
    # would land in peak slot (0.30). The weighted average must come
    # out lower, between offpeak and peak.
    weekday_peak = datetime(2026, 4, 29, 14, 0, tzinfo=UTC)
    avg = _tou_weighted_per_kwh(
        snap, "ores", "wallonia", weekday_peak, None, "dynamic", "bi_horaire"
    )
    assert avg is not None
    # Derived from the calendar, not from the helper: a weekday under the
    # weekend_offpeak rule bills 9h peak, 9h transition and 6h offpeak; a
    # weekend day or a public holiday bills 24h offpeak. Count the days of
    # each kind over the coming year and weight the published slot
    # durations by them. A representative week put the ten weekday
    # holidays at their weekday mix, 0,0026 EUR/kWh high on this card.
    from custom_components.be_electricity_prices.day_night import is_belgian_holiday

    weekday_day = 9 * 0.30 + 9 * 0.20 + 6 * 0.10
    offpeak_day = 24 * 0.10
    total = 0.0
    for offset in range(365):
        day = weekday_peak.date() + timedelta(days=offset)
        total += (
            offpeak_day
            if day.weekday() >= 5 or is_belgian_holiday(day)
            else weekday_day
        )
    expected_energy = total / (365 * 24)
    # Live peak rate would be 0.30 + ... ~0.466 EUR/kWh; weighted
    # average must be materially lower.
    assert avg < 0.40
    # And the energy component of the weighted avg matches the hand
    # calculation: avg minus the constants leaves the energy term.
    constants = 0.10 + 0.0145 + (0.05 + 0.002)
    assert abs((avg - constants) - expected_energy) < 1e-6


def test_impact_stays_on_offer_for_a_mono_meter() -> None:
    """A mono meter beside Impact is not a contradiction.

    The meter step answers for the SUPPLIER's register configuration and the
    mode for the DSO's. TotalEnergies Impact is exactly that pair: it
    registers as ``variable``, so the meter step offers all four and defaults
    to mono, while its card prints only the CWaPE bands, which is why the
    mode step pre-selects Impact for it.

    Filtering Impact out for a mono meter removed the mode from the one
    product that pre-selection is for, landing the entry on bi_horaire and
    costing EUR 113 a year at 3500 kWh on that card. The products that truly
    cannot take another meter register as ``tou_impact``, and the meter step
    offers those the dynamic meter alone, so the mode never needs to.
    """
    from custom_components.be_electricity_prices.const import (
        CONF_CONTRACT,
        CONF_DSO_TARIFF_MODE,
        CONF_METER,
        DSO_MODE_BI_HORAIRE,
        DSO_MODE_IMPACT,
    )
    from custom_components.be_electricity_prices.flow_schemas import (
        _dso_tariff_mode_schema,
        _meter_schema,
    )

    def _mode(defaults: dict[str, object]) -> tuple[list[str], str]:
        schema = _dso_tariff_mode_schema(defaults)
        for key, value in schema.schema.items():
            if str(key) == CONF_DSO_TARIFF_MODE:
                return list(value.config["options"]), key.default()
        raise AssertionError("the mode key is missing from the schema")

    # TE Impact: the meter step really does hand this step a mono answer...
    meters = _meter_schema("totalenergies", "totalenergies_impact", {})
    for key, value in meters.schema.items():
        if str(key) == CONF_METER:
            assert key.default() == "mono"
            assert "mono" in value.config["options"]

    # ...and Impact has to survive it, pre-selected.
    options, default = _mode(
        {CONF_CONTRACT: "totalenergies_impact", CONF_METER: "mono"}
    )
    assert DSO_MODE_IMPACT in options
    assert default == DSO_MODE_IMPACT

    # An ordinary Walloon card still opens on the standard configuration.
    options, default = _mode({CONF_CONTRACT: "power_flex", CONF_METER: "mono"})
    assert DSO_MODE_IMPACT in options
    assert default == DSO_MODE_BI_HORAIRE

    # The products that cannot take another meter are gated at the METER
    # step instead, which is where that belongs.
    for supplier, contract in (
        ("mega", "mega_offpeak_impact_var"),
        ("octaplus", "octaplus_fixed_impact"),
    ):
        schema = _meter_schema(supplier, contract, {})
        for key, value in schema.schema.items():
            if str(key) == CONF_METER:
                assert list(value.config["options"]) == ["dynamic"]


def test_compensation_clamps_each_register_not_the_annual_total() -> None:
    """A reversing meter forfeits a register that ends the year negative.

    ``spot_stats._NetAllocation.billed`` sums ``max(0, ...)`` per register,
    which is what the meter does: a day register running backwards is not
    carried across to pay off the night one. The annual estimate netted the
    two totals and clamped once, so a day surplus sheltered the night
    consumption, quoting an ordinary pre-2024 net-metering install about
    345 EUR a year under what it accrues.
    """
    from custom_components.be_electricity_prices.compare_quote import _annual_bill
    from tests import make_entry, make_snapshot

    snap = make_snapshot()
    entry = make_entry(
        region="flanders", dso="fluvius_antwerpen", solar_regime="compensation"
    )

    # Half the consumption and nearly all the export on the day register, so
    # day nets negative while night stays positive.
    weights = ((1.0, 1.0), (9.0, 1.0))

    def _bill(register_weights: object) -> float:
        return _annual_bill(
            snap,
            entry,
            0.0,
            0.30,  # consumption rate
            3000.0,  # kWh drawn
            2500.0,  # kWh exported
            export_per_kwh=0.30,
            meter="bi",
            include_capacity=False,
            register_weights=register_weights,  # type: ignore[arg-type]
        )

    single = _bill(None)
    per_register = _bill(weights)

    # day: 1500 * 0,30 - 2250 * 0,30 = -225 -> forfeited, billed 0
    # night: 1500 * 0,30 -  250 * 0,30 = +375
    assert per_register - single == pytest.approx(225.0)
    assert per_register > single

    # A single-register meter has nothing to split, so both clamps agree.
    # Built the way the callers build them, because that is what decides how
    # many registers there are: a mono meter on the day/night schedule has
    # one, so the pair the clamp iterates is a pair of one.
    from custom_components.be_electricity_prices.compare_weighting import (
        _register_weights,
    )

    mono_weights = (
        _register_weights("flanders", None, meter="mono"),
        _register_weights("flanders", None, meter="mono"),
    )
    assert len(mono_weights[0]) == 1
    assert _annual_bill(
        snap,
        entry,
        0.0,
        0.30,
        3000.0,
        2500.0,
        export_per_kwh=0.30,
        meter="mono",
        include_capacity=False,
        register_weights=mono_weights,
    ) == pytest.approx(single)


def test_tarif_impact_clamps_the_three_cwape_bands_the_engine_bills() -> None:
    """Under Impact the meter counts per CWaPE band, whatever the supplier
    registers.

    ``spot_stats._register_for`` puts an hour in ``pic`` / ``medium`` / ``eco``
    whenever the DSO mode is Impact, so that is what nets and what is
    forfeited. The estimate asked the METER instead: a mono meter beside
    Impact, which is exactly what TotalEnergies Impact is, got no per-register
    clamp at all and let a midday band running backwards pay off the evening
    one, and a bi-hourly one split its year day/night where the engine split
    it three ways.

    Measured on a matched 3500 kWh install with an evening-heavy draw and a
    midday export: the mono entry forfeited its whole energy term, and the
    bi-hourly one was 85,79 EUR out.
    """
    from custom_components.be_electricity_prices.compare_quote import _annual_bill
    from custom_components.be_electricity_prices.compare_weighting import (
        _register_weights,
    )
    from custom_components.be_electricity_prices.spot_stats import _register_for
    from tests import make_entry, make_snapshot

    cons_shape = {h: (2.0 if 17 <= h < 22 else 1.0) for h in range(24)}
    inj_shape = {h: (4.0 if 11 <= h < 17 else 0.2) for h in range(24)}

    # The registers have to be the ones the engine bills, or the clamp
    # forfeits a different quantity than the meter does.
    for meter in ("mono", "bi", "dynamic", "exclusive_night"):
        for mode in ("impact", "bi_horaire", "simple"):
            engine = {
                _register_for(datetime(2026, 1, 1, hour), meter, mode, "wallonia")
                for hour in range(24)
            }
            weights = _register_weights("wallonia", None, meter=meter, dso_mode=mode)
            assert len(weights) == len(engine), (meter, mode, engine, weights)

    snap = make_snapshot()
    entry = make_entry(
        region="wallonia",
        dso="ores",
        solar_regime="compensation",
        dso_tariff_mode="impact",
    )

    def _bill(meter: str, mode: str) -> float:
        return _annual_bill(
            snap,
            entry,
            0.0,
            0.30,
            3500.0,
            3500.0,
            export_per_kwh=0.30,
            meter=meter,
            include_capacity=False,
            register_weights=(
                _register_weights("wallonia", cons_shape, meter=meter, dso_mode=mode),
                _register_weights("wallonia", inj_shape, meter=meter, dso_mode=mode),
            ),
        )

    banded = _bill("mono", "impact")
    # Same three bands whatever the supplier registers.
    assert _bill("bi", "impact") == pytest.approx(banded)
    assert _bill("dynamic", "impact") == pytest.approx(banded)
    # A mono entry used to get one register, so nothing was ever forfeited
    # and a matched install billed no energy at all.
    assert _bill("mono", "bi_horaire") == pytest.approx(0.0)
    assert banded > 0.0
    # And a bi-hourly one split the year the wrong way.
    assert banded - _bill("bi", "bi_horaire") == pytest.approx(85.79, abs=0.01)


def test_compare_ytd_bills_capacity_per_day_like_the_live_sensor() -> None:
    """The Flanders capacity leg accrues per day of the year (#203).

    _ytd_capacity bills each day its year's charge over the year's days, the
    days_elapsed / days_in_year the what-if already scales its fee block by,
    so the two meet without the per-month override the prosumer term needs."""
    from custom_components.be_electricity_prices.compare_quote import _annual_bill
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_entry, make_snapshot

    snap = make_snapshot(
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                capacity_eur_per_kw_year=50.0,
            )
        },
    )
    entry = make_entry(region="flanders", dso="fluvius_antwerpen", solar_regime="none")

    # End of February: 59 days of 50 * 4.5 = 225 EUR a year, 36.37.
    quoted = _annual_bill(
        snap,
        entry,
        4.5,  # billed peak kW
        0.0,  # per-kWh isolated away
        0.0,
        fee_proration=59 / 365,
    )
    assert quoted == pytest.approx(225.0 * 59 / 365)


def test_the_ytd_quote_takes_each_months_own_peak() -> None:
    """The year-to-date quote takes one peak, so it is the window's: each day
    on its month's own mean where the household has one, the current mean on
    the rest, which is what the walk beside it bills (#203)."""
    from custom_components.be_electricity_prices.compare_inputs import (
        _window_peak_kw,
    )

    peaks = {"2026-01-01": 3.0, "2026-02-01": 5.0}
    jan, today = date(2026, 1, 1), date(2026, 3, 14)
    assert _window_peak_kw(peaks, 4.0, jan, today) == (
        pytest.approx((31 * 3.0 + 28 * 5.0 + 14 * 4.0) / 73)
    )
    assert _window_peak_kw(peaks, 4.0, date(2026, 1, 20), date(2026, 1, 31)) == 3.0
    assert _window_peak_kw({}, 4.0, jan, today) == 4.0


def test_compare_injection_credit_weights_slots_by_export_shape() -> None:
    """A per-slot feed-in credit must be weighted by what the panels export.

    Slot duration is the right weighting for a quantity that flows evenly
    through the day and the wrong one for solar. The 01:00-07:00 off-peak
    block is about a third of the clock and exports nothing, so averaging the
    triplet by hours always credits less than the year-to-date walk pays,
    which resolves each hour's own slot and multiplies by that hour's exported
    kWh. Measured over a year of modelled Brussels export on this card the gap
    was 11,22 EUR on 3500 kWh, and always in the same direction."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        TimeOfUseRates,
    )
    from tests import make_entry, make_snapshot

    # The Engie Empower Flextime triplet tests/test_engie.py asserts.
    snap = make_snapshot(
        supplier="engie",
        contract="engie_empower_flextime",
        energy=TimeOfUseRates(
            peak=0.30, transition=0.20, offpeak=0.10, weekend_rule="weekend_no_peak"
        ),
        injection=InjectionRates(peak=0.08417, transition=0.04834, offpeak=0.01465),
    )
    entry = make_entry(solar_regime="injection", injection_kwh="sensor.inj")

    by_duration = _compare_injection_credit(snap, entry, {}, None)
    # A daylight export shape: nothing overnight, concentrated around midday.
    daylight = {
        h: w
        for h, w in {
            7: 0.02,
            8: 0.05,
            9: 0.08,
            10: 0.11,
            11: 0.13,
            12: 0.14,
            13: 0.13,
            14: 0.11,
            15: 0.08,
            16: 0.06,
            17: 0.05,
            18: 0.03,
            19: 0.01,
        }.items()
    }
    by_export = _compare_injection_credit(snap, entry, {}, None, None, daylight)

    assert by_duration is not None and by_export is not None
    # The duration mean is dragged down by an off-peak block that exports
    # nothing, so it must credit strictly less.
    assert by_export > by_duration
    # An empty profile is refused rather than dividing by zero.
    assert _compare_injection_credit(snap, entry, {}, None, None, {}) == pytest.approx(
        by_duration
    )


def test_compare_injection_credit_averages_a_register_pair_over_the_year(
    freezer: Any,
) -> None:
    """Trevion Groene Energie Vast prints one feed-in rate per meter register.
    The live helper answers the register the clock is in, which is right for
    a sensor and wrong for a rate that multiplies a whole year's export: the
    compare page and projected_year_cost went through it and so credited the
    day rate on a weekday afternoon and the night rate on a Sunday, 25 % apart
    on the same card. Average the two registers over the year on the region's
    own schedule, by the export shape when the household has one."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.day_night import is_offpeak
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_entry, make_snapshot

    # The September 2026 card tests/test_trevion.py asserts.
    snap = make_snapshot(
        supplier="trevion",
        contract="groene_energie_vast",
        energy=FixedRates(single=0.1146, peak=0.1244, offpeak=0.1041),
        injection=InjectionRates(
            current=0.057615, peak=0.063329, offpeak=0.04333, bi_hourly=True
        ),
    )
    entry = make_entry(
        supplier="trevion",
        contract="groene_energie_vast",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        solar_regime="injection",
        injection_kwh="sensor.inj",
    )
    freezer.move_to("2026-09-16 13:00:00+02:00")  # a Wednesday, day register
    weekday = _compare_injection_credit(snap, entry, {}, None)
    freezer.move_to("2026-09-20 13:00:00+02:00")  # a Sunday, night register
    sunday = _compare_injection_credit(snap, entry, {}, None)
    assert weekday is not None and weekday == sunday

    # The duration mean: the year's hours in each register, counted here off
    # the schedule itself so the expectation does not come from the helper.
    day_hours = night_hours = 0
    when = datetime(2026, 1, 1)
    while when.year == 2026:
        if is_offpeak(when, "flanders"):
            night_hours += 1
        else:
            day_hours += 1
        when += timedelta(hours=1)
    assert weekday == pytest.approx(
        (0.063329 * day_hours + 0.04333 * night_hours) / (day_hours + night_hours)
    )

    # Panels export by daylight, which is mostly the day register on weekdays,
    # so a measured shape moves the credit up from the clock mean.
    daylight = {h: 1.0 for h in range(8, 18)}
    shaped = _compare_injection_credit(snap, entry, {}, None, None, daylight)
    assert shaped is not None and shaped > weekday

    # A single-register meter is credited what the card prints for it, and the
    # one-to-one page's meter override is honoured over the entry's own.
    mono = make_entry(
        supplier="trevion",
        contract="groene_energie_vast",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="mono",
        solar_regime="injection",
        injection_kwh="sensor.inj",
    )
    assert _compare_injection_credit(snap, mono, {}, None) == pytest.approx(0.057615)
    assert _compare_injection_credit(
        snap, entry, {}, None, meter="mono"
    ) == pytest.approx(0.057615)
    assert _compare_injection_credit(snap, mono, {}, None, meter="dynamic") == weekday


def test_compare_tou_weights_by_measured_consumption_not_clock_hours() -> None:
    """A time-of-use estimate must weight the slots by the kWh they bill.

    Averaging the slot rates over clock hours assumes a household that
    consumes uniformly around the clock. None does: an evening-heavy
    residential profile puts far more of its kWh in the peak band than the
    share of the week those hours occupy, so a peak-expensive card was quoted
    well under what the sensor beside it bills. The live year-to-date has
    always weighted each hour by its own kWh."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.providers._rates import TimeOfUseRates
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        supplier="engie",
        contract="engie_empower_flextime",
        energy=TimeOfUseRates(
            peak=0.30, transition=0.20, offpeak=0.10, weekend_rule="weekend_no_peak"
        ),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.14,
                distribution_offpeak=0.06,
                transport=0.0145,
            )
        },
    )
    when = datetime(2026, 4, 29, 12, 0, tzinfo=UTC)
    args = (snap, "ores", "wallonia", when, None, "dynamic", "bi_horaire")

    flat = _tou_weighted_per_kwh(*args)
    # All consumption in the evening peak block.
    evening = _tou_weighted_per_kwh(*args, {h: 0.25 for h in (18, 19, 20, 21)})
    # All consumption overnight.
    night = _tou_weighted_per_kwh(*args, {h: 0.25 for h in (1, 2, 3, 4)})

    assert flat is not None and evening is not None and night is not None
    # The profile has to move the number, and in the right direction.
    assert night < flat < evening
    # A uniform profile is the clock-hour weighting, so it must not move it.
    uniform = _tou_weighted_per_kwh(*args, {h: 1.0 / 24 for h in range(24)})
    assert uniform == pytest.approx(flat)


def test_compare_tou_weights_bihoraire_network_over_full_week() -> None:
    # For a TOU contract on a bi-horaire DSO network, the annual estimate
    # must stay independent of the dialog-open hour and blend the network
    # bands across the week (the energy TOU slots and the bi-horaire network
    # bands don't align, so a single sample per energy slot mis-prices the
    # network).
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.providers._rates import TimeOfUseRates
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        supplier="engie",
        contract="engie_empower_flextime",
        energy=TimeOfUseRates(
            peak=0.30, transition=0.20, offpeak=0.10, weekend_rule="weekend_no_peak"
        ),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                distribution_peak=0.14,
                distribution_offpeak=0.06,
                transport=0.0145,
            )
        },
    )
    at_night = datetime(2026, 4, 29, 3, 0, tzinfo=UTC)
    at_peak = datetime(2026, 4, 29, 18, 0, tzinfo=UTC)
    a = _tou_weighted_per_kwh(
        snap, "ores", "wallonia", at_night, None, "dynamic", "bi_horaire"
    )
    b = _tou_weighted_per_kwh(
        snap, "ores", "wallonia", at_peak, None, "dynamic", "bi_horaire"
    )
    assert a is not None and b is not None
    assert a == pytest.approx(b)  # independent of the dialog-open hour
    # The network band is blended, not pinned to one sample: the result sits
    # strictly between the all-offpeak and all-peak network extremes.
    taxes = 0.05 + 0.002 + 0.015  # federal + contribution + wallonia renewables
    lo = 0.10 + (0.06 + 0.0145) + taxes  # cheapest hour (offpeak energy+net)
    hi = 0.30 + (0.14 + 0.0145) + taxes  # dearest hour (peak energy+net)
    assert lo < a < hi


def test_compare_smartflex_seasonal_is_dialog_time_invariant() -> None:
    # SmartFlex's seasonal per-kWh estimate must not depend on the hour the
    # user opened the dialog, and must sit between the pure-offpeak and
    # pure-peak all-in (a season/hour-blended average).
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.providers._rates import TimeOfUseRates
    from tests import make_snapshot

    snap = make_snapshot(
        supplier="luminus",
        contract="luminus_smartflex",
        energy=TimeOfUseRates(
            peak=0.30,
            transition=0.20,
            offpeak=0.10,
            yearly_fixed_fee=60.0,
            weekend_rule="smartflex_seasonal",
        ),
        source_url="test://stub",
        publication_label="april 2026",
    )
    at_night = datetime(2026, 2, 1, 3, 0, tzinfo=UTC)
    at_peak = datetime(2026, 2, 1, 18, 0, tzinfo=UTC)
    a = _tou_weighted_per_kwh(
        snap, "ores", "wallonia", at_night, None, "dynamic", "bi_horaire"
    )
    b = _tou_weighted_per_kwh(
        snap, "ores", "wallonia", at_peak, None, "dynamic", "bi_horaire"
    )
    assert a is not None and b is not None
    assert a == pytest.approx(b)  # independent of the dialog-open hour
    # Constants (dist + transport + taxes, no VAT in the stub) common to
    # every hour; the blended energy term must land strictly between the
    # cheapest and dearest band.
    constants = 0.10 + 0.0145 + (0.05 + 0.002)
    assert 0.10 < (a - constants) < 0.30


def test_compare_smartflex_weights_each_season_on_its_own_load() -> None:
    """SmartFlex's cheap midday is a summer band, so the kWh it gets has to
    be the summer days' own. One hour-of-day shape for the year gave it a
    winter day's midday too, and quoted the card under what the same load is
    billed hour by hour: about 13 EUR a year on the Synergrid profile."""
    from datetime import time

    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.meter_hourly import (
        _hour_of_day_shares,
    )
    from custom_components.be_electricity_prices.pricing import (
        _is_smartflex_summer,
        compute_breakdown,
    )
    from custom_components.be_electricity_prices.providers._rates import TimeOfUseRates
    from tests import make_snapshot

    snap = make_snapshot(
        supplier="luminus",
        contract="luminus_smartflex",
        energy=TimeOfUseRates(
            peak=0.30,
            transition=0.20,
            offpeak=0.10,
            yearly_fixed_fee=60.0,
            weekend_rule="smartflex_seasonal",
        ),
        source_url="test://stub",
        publication_label="april 2026",
    )
    zone = dt_util.get_default_time_zone()

    def load(day: date, hour: int) -> float:
        # A winter day draws more, and most of it at midday.
        if _is_smartflex_summer(day):
            return 0.4 + (0.2 if 11 <= hour < 17 else 0.0)
        return 1.0 + (1.0 if 11 <= hour < 17 else 0.0)

    def hours(first: date) -> Iterator[tuple[date, int, datetime]]:
        for offset in range(365):
            day = first + timedelta(days=offset)
            midnight = datetime.combine(day, time(), tzinfo=zone)
            for hour in range(24):
                yield day, hour, midnight + timedelta(hours=hour)

    measured = {
        when.astimezone(UTC): load(day, hour)
        for day, hour, when in hours(date(2025, 10, 1))
    }
    now = datetime(2026, 10, 1, 12, 0, tzinfo=zone)
    quoted = _tou_weighted_per_kwh(
        snap,
        "ores",
        "wallonia",
        now,
        None,
        "dynamic",
        "bi_horaire",
        _hour_of_day_shares(measured),
    )
    billed = 0.0
    kwh = 0.0
    for day, hour, when in hours(now.date()):
        rate = compute_breakdown(
            snap, "ores", "wallonia", when, None, "dynamic", "bi_horaire"
        ).all_in
        billed += load(day, hour) * rate
        kwh += load(day, hour)
    assert quoted == pytest.approx(billed / kwh, rel=1e-5)


def test_compare_bihourly_meter_weights_peak_offpeak() -> None:
    # A Fixed/Variable contract compared on a bi-hourly meter must time-
    # weight peak vs off-peak, not return whichever slot the dialog opened
    # in, so the per-kWh is independent of when_now.
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.20, peak=0.30, offpeak=0.10, yearly_fixed_fee=60.0),
    )
    at_peak = _tou_weighted_per_kwh(
        snap,
        "ores",
        "wallonia",
        datetime(2026, 4, 29, 9, 0, tzinfo=UTC),
        None,
        "bi",
        "",
    )
    at_offpeak = _tou_weighted_per_kwh(
        snap,
        "ores",
        "wallonia",
        datetime(2026, 4, 29, 3, 0, tzinfo=UTC),
        None,
        "bi",
        "",
    )
    assert at_peak is not None and at_offpeak is not None
    # Time-invariant: the weighted average does not depend on the slot the
    # dialog opened in (the bug returned the single-instant rate).
    assert at_peak == pytest.approx(at_offpeak)
    # Strictly between the pure-offpeak (~0.267) and pure-peak (~0.467)
    # instant all-in, i.e. a genuine weighted average.
    assert 0.267 < at_peak < 0.467


def test_solar_schema_offers_compensation_only_in_wallonia() -> None:
    # Compensation is a Walloon-only regime; offering it in Flanders/Brussels
    # would let a user double-count the capacity tariff with the prosumer fee.
    from custom_components.be_electricity_prices.const import CONF_SOLAR_REGIME
    from custom_components.be_electricity_prices.flow_schemas_meters import (
        _solar_schema,
    )

    def _regimes(region: str) -> list[str]:
        schema = _solar_schema({"region": region})
        for key, sel in schema.schema.items():
            if getattr(key, "schema", key) == CONF_SOLAR_REGIME:
                return list(sel.config["options"])
        raise AssertionError("solar_regime key missing from schema")

    assert "compensation" in _regimes("wallonia")
    assert "compensation" not in _regimes("flanders")
    assert "compensation" not in _regimes("brussels")


def test_solar_schema_asks_for_the_meter_only_where_compensation_is_offered() -> None:
    """Whether the meter counts draw and injection apart decides how CWaPE
    bills a compensation install's network (fees.bills_gross_network), so it
    is asked beside the regime, in Wallonia alone, and keeps its answer."""
    from custom_components.be_electricity_prices.const import (
        CONF_DOUBLE_FLOW_METER,
    )
    from custom_components.be_electricity_prices.flow_schemas_meters import (
        _solar_schema,
    )

    def _default(defaults: dict[str, object]) -> object:
        schema = _solar_schema(defaults)
        for key in schema.schema:
            if getattr(key, "schema", key) == CONF_DOUBLE_FLOW_METER:
                return key.default()
        return None

    assert _default({"region": "wallonia"}) is False
    assert _default({"region": "wallonia", CONF_DOUBLE_FLOW_METER: True}) is True
    assert _default({"region": "flanders"}) is None
    assert _default({"region": "brussels"}) is None


def test_compare_spot_indexed_injection_weights_the_window_by_export() -> None:
    """A spot-indexed credit is priced over the whole window, never at the slot
    the dialog happened to open in, and averaged by when the panels export.

    The annual bill multiplies one rate by the year's exported kWh, and export
    is not spread evenly around the clock: it is nothing all night and peaks
    at midday, which on a day-ahead curve is the trough. Weighting by the
    household's own measured shape is the basis the TOU branch beside it uses
    and the one current_year_cost bills on.

    The window is a dynamic card's, the one its energy leg is priced on. A
    card whose energy is not dynamic is credited on a year of day-ahead and
    of export or not at all, which the last assertion pins."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    snap = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0),
        injection=InjectionRates(current=None, factor=0.97, base=-0.021, formula="x"),
    )
    entry = SimpleNamespace(data={"solar_regime": "injection"})
    curve = [
        0.078, 0.070, 0.065, 0.062, 0.065, 0.072, 0.085, 0.095,
        0.080, 0.040, 0.020, 0.010, 0.008, 0.006, 0.010, 0.020,
        0.035, 0.050, 0.070, 0.095, 0.120, 0.135, 0.110, 0.090,
    ]  # fmt: skip
    spot_dict = {
        datetime(2026, 4, 29, h, 0, tzinfo=UTC): v for h, v in enumerate(curve)
    }
    avg_spot = sum(curve) / len(curve)

    # No measured export shape: every slot weighs the same, which for this
    # affine formula is exactly the formula at the window mean, so an entry
    # with no injection history is quoted what it always was.
    assert _compare_injection_credit(
        snap, entry, spot_dict, avg_spot=avg_spot
    ) == pytest.approx(0.97 * avg_spot - 0.021)

    # A daylight export shape, keyed by LOCAL hour (April is CEST, so local
    # hour h reads UTC h-2).
    shape = {8: 0.1, 10: 0.2, 12: 0.4, 14: 0.2, 16: 0.1}
    weighted = sum(w * (0.97 * curve[h - 2] - 0.021) for h, w in shape.items())
    credit = _compare_injection_credit(
        snap, entry, spot_dict, avg_spot=avg_spot, inj_hour_weights=shape
    )
    assert credit is not None
    assert credit == pytest.approx(weighted)
    # Midday is the cheap end of the curve, so the shape has to pull the
    # credit below the clock mean rather than leave it alone.
    assert credit < 0.97 * avg_spot - 0.021
    # And never the slot the dialog opened in.
    assert credit != pytest.approx(0.97 * curve[0] - 0.021)

    # The same feed-in on a variable card: no year held, nothing credited.
    variable = make_snapshot(
        energy=VariableRates(current=0.20),
        injection=InjectionRates(current=None, factor=0.97, base=-0.021, formula="x"),
    )
    assert (
        _compare_injection_credit(
            variable, entry, spot_dict, avg_spot=avg_spot, inj_hour_weights=shape
        )
        is None
    )


def test_compare_prices_a_dynamic_energy_leg_on_the_consumption_shape() -> None:
    """A dynamic bill is the sum over slots of kWh times that slot's rate, so
    the one spot that stands for the year is the mean weighted by when the
    household actually draws.

    The clock mean assumes a household that consumes uniformly around the
    clock. It does not: consumption is evening-heavy while the day-ahead curve
    troughs at midday, so the clock mean under-quotes the energy leg."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _consumption_weighted_spot,
    )

    curve = [
        0.078, 0.070, 0.065, 0.062, 0.065, 0.072, 0.085, 0.095,
        0.080, 0.040, 0.020, 0.010, 0.008, 0.006, 0.010, 0.020,
        0.035, 0.050, 0.070, 0.095, 0.120, 0.135, 0.110, 0.090,
    ]  # fmt: skip
    spot_dict = {
        datetime(2026, 4, 29, h, 0, tzinfo=UTC): v for h, v in enumerate(curve)
    }
    clock_mean = sum(curve) / len(curve)

    # No measured shape: the clock mean, exactly as every quote had it.
    assert _consumption_weighted_spot(spot_dict, None) == pytest.approx(clock_mean)

    # An evening-heavy residential shape, keyed by LOCAL hour (April is CEST,
    # so local hour h reads UTC h-2), landing on the evening peak of the curve.
    shape = {21: 0.3, 22: 0.4, 23: 0.3}
    weighted = sum(w * curve[h - 2] for h, w in shape.items())
    got = _consumption_weighted_spot(spot_dict, shape)
    assert got == pytest.approx(weighted)
    # Those are the expensive hours, so the leg is quoted ABOVE the clock mean.
    assert got is not None and got > clock_mean

    # An empty window still has no answer.
    assert _consumption_weighted_spot({}, shape) is None


def test_compare_floors_a_slot_or_register_rate_too() -> None:
    """The live and historical credits floor a slot triplet or a register pair
    like any other rate, and the page's triplet and register branches averaged
    the raw rates: a card pairing either with a floor was quoted below what
    the entry bills, 2,03 EUR/MWh of export on Flextime's coefficients at a
    -5 EUR/MWh month. The band sensors published the raw pair beside a
    floored injection_price."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
        _tou_slot_weights,
    )
    from custom_components.be_electricity_prices.injection import (
        _static_injection_bands,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
        TimeOfUseRates,
    )
    from tests import make_snapshot

    entry = SimpleNamespace(
        data={"solar_regime": "injection", "region": "flanders", "meter": "bi"}
    )
    energy = TimeOfUseRates(
        peak=0.20, transition=0.15, offpeak=0.10, weekend_rule="weekend_no_peak"
    )
    triplet = InjectionRates(
        current=0.05,
        peak=-0.004705,
        transition=-0.001945,
        offpeak=0.000295,
        floor_at_zero=True,
    )
    wp, wt, wo = _tou_slot_weights("weekend_no_peak", None)
    credit = _compare_injection_credit(
        make_snapshot(energy=energy, injection=triplet), entry, {}, None
    )
    assert credit == pytest.approx(0.000295 * wo / (wp + wt + wo))

    pair = InjectionRates(
        current=0.05, peak=-0.01, offpeak=-0.02, bi_hourly=True, floor_at_zero=True
    )
    fixed = FixedRates(single=0.20, peak=0.22, offpeak=0.18)
    assert _compare_injection_credit(
        make_snapshot(energy=fixed, injection=pair), entry, {}, None
    ) == pytest.approx(0.0)
    assert _static_injection_bands(pair) == (0.0, 0.0)
    unfloored = InjectionRates(current=0.05, peak=0.06, offpeak=0.04, bi_hourly=True)
    assert _static_injection_bands(unfloored) == (0.06, 0.04)
    assert _static_injection_bands(InjectionRates(current=0.05)) == (None, None)


def test_compare_floored_injection_averages_the_slot_rates() -> None:
    """A never-negative feed-in formula is convex, so the window mean does not
    price it.

    Flooring once at the mean pays nothing for a day whose spot only went
    under the floor around midday, which is when the panels export, while the
    entry's own injection_price sensor and its year-to-date credit both floor
    per slot. The page has to quote the number the entry bills."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
        SpotMonthlyRates,
    )
    from tests import make_snapshot

    inj = InjectionRates(
        current=None, factor=0.96, base=-0.009, formula="x", floor_at_zero=True
    )
    entry = SimpleNamespace(data={"solar_regime": "injection"})
    # A plain spring day: a negative midday block, positive shoulders.
    curve = [
        0.078, 0.070, 0.065, 0.062, 0.065, 0.072, 0.085, 0.095,
        0.080, 0.040, 0.005, -0.010, -0.025, -0.030, -0.028, -0.015,
        0.002, 0.025, 0.060, 0.095, 0.120, 0.135, 0.110, 0.090,
    ]  # fmt: skip
    spot_dict = {
        datetime(2026, 4, 29, h, 0, tzinfo=UTC): v for h, v in enumerate(curve)
    }
    avg_spot = sum(curve) / len(curve)
    per_slot = sum(max(0.96 * v - 0.009, 0.0) for v in curve) / len(curve)

    snap = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0), injection=inj)
    credit = _compare_injection_credit(snap, entry, spot_dict, avg_spot=avg_spot)
    assert credit is not None
    assert credit == pytest.approx(per_slot)
    # Strictly better than flooring the mean, which is the bug being fixed.
    assert credit > max(0.96 * avg_spot - 0.009, 0.0)

    # A month-mean contract keeps the other order: its card publishes ONE
    # tariff for the delivery month and the guarantee is written against that
    # number, so flooring after the mean is what it actually bills.
    monthly = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.0), injection=inj
    )
    assert _compare_injection_credit(
        monthly, entry, spot_dict, avg_spot=avg_spot
    ) == pytest.approx(max(0.96 * avg_spot - 0.009, 0.0))

    # Without the floor the formula is affine and both orders agree, so every
    # existing quote is unchanged.
    unfloored = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.0),
        injection=InjectionRates(current=None, factor=0.96, base=-0.009, formula="x"),
    )
    assert _compare_injection_credit(
        unfloored, entry, spot_dict, avg_spot=avg_spot
    ) == pytest.approx(0.96 * avg_spot - 0.009)

    # No curve and no mean: the credit stays unresolved rather than guessed.
    assert _compare_injection_credit(snap, entry, {}, avg_spot=None) is None

    # And the export shape applies to the clamped rates too, which is where it
    # matters most: the clamp bites in the midday hours the panels export into.
    shape = {8: 0.1, 10: 0.2, 12: 0.4, 14: 0.2, 16: 0.1}
    weighted = sum(w * max(0.96 * curve[h - 2] - 0.009, 0.0) for h, w in shape.items())
    assert _compare_injection_credit(
        snap, entry, spot_dict, avg_spot=avg_spot, inj_hour_weights=shape
    ) == pytest.approx(weighted)
    assert weighted < per_slot


def test_compare_prices_a_slot_indexed_credit_off_the_window_not_the_clock(
    freezer: Any,
) -> None:
    """A card that settles per slot beside a printed illustration is quoted
    from the window, not from whichever hour the dialog opened in.

    Every Bolt fixed and variable card carries this shape: a printed
    indicative kept only as the fallback for an entry with no ENTSO-E key,
    beside the Belpex formula the card says it really bills. The branch that
    prices a spot formula used to ask only "is the energy dynamic, or is
    there no printed figure", so these cards fell past it into the live
    helper, which resolves the credit at the current slot. That valued a
    whole year of export at one hour's spot, and the answer moved every time
    the page was reopened.

    Such a card is now credited on the year of day-ahead and of export the
    household holds (``CreditYear``), so the curve below stands for that year,
    and without one it is left out rather than quoted on the page's window."""
    from custom_components.be_electricity_prices.compare_inputs import CreditYear
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import InjectionRates
    from tests import make_entry, make_snapshot

    # The Bolt shape tests/test_bolt.py pins: factor < 1, a negative base and
    # the printed figure kept beside them.
    inj = InjectionRates(
        current=0.0531,
        factor=0.94,
        base=-0.01133,
        formula="Belpex * 0,94 - 11,33",
        slot_indexed=True,
    )
    snap = make_snapshot(supplier="bolt", contract="bolt_variable", injection=inj)
    entry = make_entry(solar_regime="injection", injection_kwh="sensor.inj")

    curve = [
        0.078, 0.070, 0.065, 0.062, 0.065, 0.072, 0.085, 0.095,
        0.080, 0.040, 0.005, -0.010, -0.025, -0.030, -0.028, -0.015,
        0.002, 0.025, 0.060, 0.095, 0.120, 0.135, 0.110, 0.090,
    ]  # fmt: skip
    spot_dict = {
        datetime(2026, 4, 29, h, 0, tzinfo=UTC): v for h, v in enumerate(curve)
    }
    avg_spot = sum(curve) / len(curve)

    year = CreditYear(spot_dict, {when: 1.0 for when in spot_dict})

    # Unfloored and exported evenly, the mean of the slot rates is exactly the
    # formula at the mean spot.
    expected = 0.94 * avg_spot - 0.01133
    freezer.move_to("2026-04-29 13:00:00+02:00")
    midday = _compare_injection_credit(
        snap, entry, spot_dict, avg_spot=avg_spot, credit_year=year
    )
    assert midday is not None
    assert midday == pytest.approx(expected)

    # The whole point: reopening the page at a different hour must not move
    # the yearly credit. The midday block of this curve is negative and the
    # evening peak is the day's highest, so before the fix these two differed
    # by more than 15 c/kWh.
    freezer.move_to("2026-04-29 21:00:00+02:00")
    evening = _compare_injection_credit(
        snap, entry, spot_dict, avg_spot=avg_spot, credit_year=year
    )
    assert evening == pytest.approx(midday)

    # And it is the formula that is quoted, not the illustration beside it.
    assert midday != pytest.approx(0.0531)

    # Each hour weighted by what was exported in it (local 12:00 and 13:00,
    # UTC 10 and 11 in April).
    shaped = CreditYear(
        spot_dict, {when: 1.0 for when in spot_dict if when.hour in (10, 11)}
    )
    weighted = sum(0.5 * (0.94 * curve[h - 2] - 0.01133) for h in (12, 13))
    assert _compare_injection_credit(
        snap, entry, spot_dict, avg_spot=avg_spot, credit_year=shaped
    ) == pytest.approx(weighted)

    # No year held: left out, whatever the window in front of the page.
    assert _compare_injection_credit(snap, entry, spot_dict, avg_spot=avg_spot) is None


def test_compare_prices_an_spp_indexed_credit_on_the_solar_weighted_mean() -> None:
    """energie.be Variabel and Vast index the feed-in on Belpex_SPP.

    Quoting the card's printed indicative here made the compare page
    contradict the user's own injection_price sensor, which resolves the
    formula against the solar-weighted month mean.
    """
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.1826),
        injection=InjectionRates(
            current=0.0343, factor=0.6, base=-0.008, spp_indexed=True
        ),
    )
    entry = SimpleNamespace(data={"solar_regime": "injection"})
    spot_dict = {datetime(2026, 4, 29, h, 0, tzinfo=UTC): 0.20 for h in range(24)}
    credit = _compare_injection_credit(
        snap, entry, spot_dict, avg_spot=0.20, month_spot=0.0292
    )
    assert credit == pytest.approx(0.6 * 0.0292 - 0.008)


def test_compare_keeps_the_indicative_when_the_spp_profile_is_missing() -> None:
    """The plain window mean is a DIFFERENT index, not a coarser one: pricing
    an SPP formula off it roughly doubles the credit in a sunny month. With no
    profile the card's own printed indicative is the honest answer."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.1826),
        injection=InjectionRates(
            current=0.0343, factor=0.6, base=-0.008, spp_indexed=True
        ),
    )
    entry = SimpleNamespace(data={"solar_regime": "injection"})
    credit = _compare_injection_credit(snap, entry, {}, avg_spot=0.20, month_spot=None)
    assert credit == pytest.approx(0.0343)


def test_compare_tou_injection_uses_weighted_average_across_slots() -> None:
    # A per-slot TOU injection credit (Engie Empower Flextime) must be
    # time-averaged over the published slot durations, not returned as the
    # live current-slot rate the way the live helper would.
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        TimeOfUseRates,
    )
    from tests import make_snapshot

    snap = make_snapshot(
        energy=TimeOfUseRates(
            peak=0.20, transition=0.16, offpeak=0.12, weekend_rule="weekend_no_peak"
        ),
        injection=InjectionRates(peak=0.06, transition=0.04, offpeak=0.02),
    )
    entry = SimpleNamespace(data={"solar_regime": "injection"})
    # The weights are counted off tou_slot itself over a year, so holidays sit
    # in the weekend slot the cards give them; the triple written out by hand
    # here used to ignore them and covered only two of the three rules.
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_slot_weights,
    )

    wp, wt, wo = _tou_slot_weights("weekend_no_peak")
    expected = (0.06 * wp + 0.04 * wt + 0.02 * wo) / (wp + wt + wo)
    credit = _compare_injection_credit(snap, entry, {}, avg_spot=None)
    assert credit == pytest.approx(expected)
    # The credit reflects the weighted mix, never a single slot rate.
    assert credit not in (0.06, 0.04, 0.02)


def test_tou_slot_weights_cover_every_weekend_rule() -> None:
    """The weights were a hand-written weekly triple that knew two rules and
    answered the generic one for anything else. Luminus SmartFlex carries a
    third, smartflex_seasonal, whose 11:00-17:00 block is super-creuses only
    from 21 March to 20 September, so it was weighted as though that block were
    creuses all year and as though weekends were fully off-peak, which its card
    does not say. The midday block is when a solar household exports."""
    from typing import get_args

    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_slot_weights,
    )
    from custom_components.be_electricity_prices.providers._rates import WeekendRule

    weights = {rule: _tou_slot_weights(rule) for rule in get_args(WeekendRule)}
    # No two rules share a shape, which is what having a rule at all means.
    assert len({tuple(w) for w in weights.values()}) == len(weights)
    # SmartFlex has no off-peak at all in winter and a whole midday block of it
    # in summer, so over a year it is a minority slot rather than the largest
    # one the generic rule gives.
    peak, transition, offpeak = weights["smartflex_seasonal"]
    assert offpeak > 0, "the summer super-creuses block must be counted"
    assert offpeak < transition
    assert peak == pytest.approx(63.0 / 168.0 * sum(weights["smartflex_seasonal"]))
    # The generic rule puts its off-peak above everything else; the seasonal one
    # must not have been answered with that.
    assert weights["weekend_offpeak"][2] > weights["weekend_offpeak"][1]


def test_tou_slot_weights_follow_the_measured_export_shape() -> None:
    """A household exporting only at midday must weight the slot the midday
    block is in, which on SmartFlex is off-peak in summer and transition in
    winter. A week anchored in January answered transition for the whole year."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_slot_weights,
    )

    midday_only = {hour: (1.0 if 11 <= hour < 17 else 0.0) for hour in range(24)}
    peak, transition, offpeak = _tou_slot_weights("smartflex_seasonal", midday_only)
    assert peak == 0.0
    assert offpeak > 0.0, "summer midday is super-creuses, not creuses"
    assert transition > 0.0, "winter midday is creuses"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_branch_aborts_when_no_alternative(
    hass: HomeAssistant,
) -> None:
    """If the picked region+kind has no compatible supplier (degenerate
    case after a registry change), the compare flow aborts cleanly
    rather than rendering an empty dropdown the user can't submit."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )

    with patch(
        "custom_components.be_electricity_prices.compare_flow._compare_supplier_options",
        return_value=[],
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        assert result["type"] == data_entry_flow.FlowResultType.ABORT
        assert result["reason"] == "compare_no_alternative"


def test_annual_fees_include_data_management() -> None:
    # The digital-meter data-management fee (databeheer) is a fixed
    # EUR/year DSO charge that must be billed alongside the supplier
    # subscription (re-audit F22).
    from custom_components.be_electricity_prices.compare_quote import _annual_fees
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.20, yearly_fixed_fee=70.0),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                data_management_per_year=15.0,
            )
        },
    )
    # _make_entry is Wallonia / mono / no solar -> only the yearly fee and
    # the databeheer fee contribute.
    fees = _annual_fees(snap, _make_entry(), 0.0, "mono")
    assert fees == pytest.approx(70.0 + 15.0)


def test_annual_fees_exclude_capacity_for_ytd() -> None:
    # The YTD what-if excludes the Flanders capacity tariff (billed as a
    # separate sensor by current_year_cost); the full annual estimate keeps
    # it. include_capacity toggles just that term.
    from custom_components.be_electricity_prices.compare_quote import _annual_fees
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.20, yearly_fixed_fee=70.0),
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                capacity_eur_per_kw_year=40.0,
            )
        },
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
        },
    )
    with_cap = _annual_fees(snap, entry, 5.0, "mono", include_capacity=True)
    without_cap = _annual_fees(snap, entry, 5.0, "mono", include_capacity=False)
    # 5 kW * 40 EUR/kW/yr = 200 EUR/yr of capacity present only in the full
    # annual figure.
    assert with_cap - without_cap == pytest.approx(200.0)
    assert without_cap == pytest.approx(70.0)


def test_the_ytd_what_if_accrues_capacity_like_the_live_sensor() -> None:
    """The year-to-date what-if is meant to match current_year_cost to the
    cent, and the capacity leg is what pulled the two apart.

    _annual_fees used to hold the charge under the VREG ceiling against the
    volume its caller happened to pass, and the YTD caller passes the WINDOW's
    kWh: in March that measured a full year's capacity charge against a
    quarter of a year's consumption, so the cap bit where it does not belong.
    The per-month proration correction then re-added the UNCAPPED figure, so
    the two terms stopped cancelling and the page quoted about half the
    capacity leg. The ceiling now belongs to _compute_capacity, on the year
    the entry states, and the leg is that year's figure prorated by day.
    """
    from custom_components.be_electricity_prices.compare_quote import _annual_bill
    from custom_components.be_electricity_prices.fees import (
        _capped_capacity_year_eur,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import (
        DsoOverlay,
        TaxOverlay,
    )
    from tests import make_snapshot

    overlay = DsoOverlay(
        distribution_single=0.1128,
        transport=0.0184,
        capacity_eur_per_kw_year=52.0,
        network_ceiling_eur_per_kwh=0.3473,
    )
    snap = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=0.0),
        dsos={"fluvius_antwerpen": overlay},
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
    )
    days_in_month = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    peak_kw = 5.0

    # Two households: one ordinary, one small enough for the ceiling to bind.
    for annual_kwh in (3500.0, 400.0):
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "supplier": "eneco",
                "contract": "power_fix",
                "region": "flanders",
                "dso": "fluvius_antwerpen",
                "meter": "mono",
                "solar_regime": "none",
                "annual_consumption_kwh": annual_kwh,
            },
        )
        annual = _capped_capacity_year_eur(overlay, entry, peak_kw)
        for months in range(1, 13):
            fee_proration = sum(days_in_month[:months]) / 365
            quoted = _annual_bill(
                snap,
                entry,
                peak_kw,
                0.0,
                annual_kwh * months / 12.0,
                fee_proration=fee_proration,
                prosumer_proration=float(months),
            )
            # _ytd_capacity accrues each elapsed day its share of the year.
            assert quoted == pytest.approx(annual * fee_proration), (annual_kwh, months)
    # And the small household really is capped, or the loop above proves
    # nothing about the ceiling.
    small = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "annual_consumption_kwh": 400.0,
        },
    )
    assert _capped_capacity_year_eur(overlay, small, peak_kw) < peak_kw * 52.0


# --- Contract start/end date (discussion #38) ---------------------------------


def test_parse_iso_date_helper() -> None:
    assert _parse_iso_date("2025-11-15") == date(2025, 11, 15)
    assert _parse_iso_date(None) is None
    assert _parse_iso_date("") is None
    assert _parse_iso_date("not-a-date") is None


def test_validate_contract_dates_helper() -> None:
    # Nothing entered, or a plainly-past start, is fine.
    assert _validate_contract_dates({}) == {}
    assert _validate_contract_dates({CONF_CONTRACT_START_DATE: "2020-01-01"}) == {}
    # A future start date is rejected.
    assert _validate_contract_dates({CONF_CONTRACT_START_DATE: "2099-01-01"}) == {
        CONF_CONTRACT_START_DATE: "start_date_in_future"
    }
    # End must be strictly after start.
    assert _validate_contract_dates(
        {CONF_CONTRACT_START_DATE: "2026-01-01", CONF_CONTRACT_END_DATE: "2025-12-01"}
    ) == {CONF_CONTRACT_END_DATE: "end_before_start"}
    assert _validate_contract_dates(
        {CONF_CONTRACT_START_DATE: "2026-01-01", CONF_CONTRACT_END_DATE: "2026-01-01"}
    ) == {CONF_CONTRACT_END_DATE: "end_before_start"}
    # An end date without a start date is a bare renewal reminder, allowed.
    assert _validate_contract_dates({CONF_CONTRACT_END_DATE: "2025-12-01"}) == {}
    # A future tariff card month is rejected the same way a start date is: no
    # supplier has published it yet, so nothing could ever resolve it.
    assert _validate_contract_dates({CONF_TARIFF_CARD_DATE: "2099-01-01"}) == {
        CONF_TARIFF_CARD_DATE: "card_date_in_future"
    }
    assert _validate_contract_dates({CONF_TARIFF_CARD_DATE: "2020-01-01"}) == {}
    # And it is NOT ordered against the start date in either direction. A
    # switcher signs before supply begins; a renewal re-signs a supply years
    # old onto a recent card. Both are ordinary, so neither may be an error.
    assert (
        _validate_contract_dates(
            {
                CONF_CONTRACT_START_DATE: "2026-07-01",
                CONF_TARIFF_CARD_DATE: "2026-06-18",
            }
        )
        == {}
    )
    assert (
        _validate_contract_dates(
            {
                CONF_CONTRACT_START_DATE: "2024-03-01",
                CONF_TARIFF_CARD_DATE: "2026-08-04",
            }
        )
        == {}
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_contract_dates_round_trip(hass: HomeAssistant) -> None:
    """Start/end dates entered at the contract step persist on the entry, and
    so does a yearly fee of 0, all a variable contract is asked to sign (#224)."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "contract": "cociter_variable",
            "contract_start_date": "2025-11-15",
            "contract_end_date": "2027-11-14",
        },
    )
    assert result["step_id"] == "signed_rate"
    schema = result["data_schema"]
    assert schema is not None
    assert [str(key) for key in schema.schema] == ["manual_yearly_fee"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"manual_yearly_fee": "0"}
    )
    assert result["step_id"] == "dso"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "bi"}
    )
    assert result["step_id"] == "dso_tariff_mode"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    assert result["step_id"] == "solar"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    # Month-indexed card: the optional key step is offered, left blank.
    assert result["step_id"] == "injection_api_key"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    assert entry.data["contract_start_date"] == "2025-11-15"
    assert entry.data["contract_end_date"] == "2027-11-14"
    assert entry.data["manual_yearly_fee"] == 0.0


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_signing_rate_is_dropped_when_the_new_contract_is_variable(
    hass: HomeAssistant,
) -> None:
    """A rate typed for a fixed or dynamic contract belongs to that contract.

    Moving the entry to a variable card used to skip the signing-rate step,
    and nothing popped the keys: only the step itself did. The variable card's
    signing cohort is re-priced to a spot-monthly leg, which the old rate then
    overlaid, billing a Mega Smart Flex household on its old Mega Dynamic
    coefficients. The step now asks for the yearly fee, not offering the old
    contract's."""
    entry = make_entry(
        manual_energy_factor=1.05,
        manual_energy_base=0.0135,
        manual_yearly_fee=42.4,
        contract_start_date="2025-06-01",
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "cociter", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": "cociter_variable", "contract_start_date": "2026-03-01"},
    )
    assert result["step_id"] == "signed_rate"
    schema = result["data_schema"]
    assert schema is not None
    [fee] = schema.schema
    assert fee == "manual_yearly_fee" and fee.description is None
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "dso"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "bi"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "bi_horaire"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    for key in ("manual_energy_factor", "manual_energy_base", "manual_yearly_fee"):
        assert key not in entry.data, key


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_tariff_card_date_round_trip(hass: HomeAssistant) -> None:
    """The card month persists beside the start date, and clears on its own.

    Issue #96: the two are a month apart for anyone who switched supplier, so
    the card month has to be storable without disturbing the start date the
    year-to-date window counts from.
    """
    entry = _make_entry()
    entry.add_to_hass(hass)

    async def _walk(contract_step: dict[str, object]) -> None:
        result = await _enter_edit_branch(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
        )
        assert result["step_id"] == "contract"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], contract_step
        )
        # Fixed contract with a cohort date: the signing-rate step comes first.
        assert result["step_id"] == "signed_rate"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"dso": "ores"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"dso_tariff_mode": "simple"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
        )
        assert result["step_id"] == "meters"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    await _walk(
        {
            "contract": "power_fix",
            "contract_start_date": "2026-07-01",
            "tariff_card_date": "2026-06-18",
        }
    )
    assert entry.data["contract_start_date"] == "2026-07-01"
    assert entry.data["tariff_card_date"] == "2026-06-18"

    # Blanking the picker omits the key, which has to REMOVE it rather than
    # leave the stored month quietly addressing the archive for ever.
    await _walk({"contract": "power_fix", "contract_start_date": "2026-07-01"})
    assert entry.data["contract_start_date"] == "2026-07-01"
    assert "tariff_card_date" not in entry.data


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_contract_step_rejects_future_card_date(hass: HomeAssistant) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": "power_fix", "tariff_card_date": "2099-01-01"},
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "contract"
    assert result["errors"] == {"tariff_card_date": "card_date_in_future"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_card_date_later_this_month_is_this_months_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Any date in the card's month names it, as the field's help says, so
    a day still to come in this month was refused as a month in the future.
    Where the date is the day signed, Bolt's box, that day is refused."""
    freezer.move_to("2026-12-08 12:00:00+01:00")
    cfg = hass.config_entries.options.async_configure

    async def contract(entry: MockConfigEntry, answer: dict[str, Any]) -> Any:
        result = await _enter_edit_branch(hass, entry)
        data = entry.data
        result = await cfg(
            result["flow_id"], {"supplier": data["supplier"], "region": data["region"]}
        )
        assert result["step_id"] == "contract"
        return await cfg(result["flow_id"], answer)

    eneco = make_entry(contract="power_fix_one")
    eneco.add_to_hass(hass)
    result = await contract(
        eneco, {"contract": "power_fix_one", "tariff_card_date": "2026-12-20"}
    )
    assert result["step_id"] != "contract", result
    bolt = make_entry(
        supplier="bolt", contract="bolt_fix", region="flanders", dso="fluvius_antwerpen"
    )
    bolt.add_to_hass(hass)
    signed = {
        "contract": "bolt_fix",
        "tariff_card_date": "2026-12-20",
        "signed_on_card_date": True,
    }
    result = await contract(bolt, signed)
    assert result["errors"] == {"tariff_card_date": "signing_day_in_future"}
    result = await contract(bolt, {**signed, "signed_on_card_date": False})
    assert result["step_id"] != "contract", result


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_card_date_alone_offers_the_signing_rate_step(
    hass: HomeAssistant,
) -> None:
    """A household that knows its card month and not the day supply began is
    on a signing cohort too, so it gets the same rate override."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": "power_fix", "tariff_card_date": "2026-06-18"},
    )
    assert result["step_id"] == "signed_rate"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_signing_rate_step_shows_the_card_it_would_override(
    hass: HomeAssistant,
) -> None:
    """Under each box, the figure the current card gives it (issue #107): a
    household on a promotion its supplier publishes as a card sees there is
    nothing to type, and anyone who does type sees the scale and basis the
    box reads."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.2071)
    )

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": "power_fix", "tariff_card_date": "2026-06-18"},
    )
    assert result["step_id"] == "signed_rate"
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["card_month"] == "april 2026"
    assert placeholders["card_single"] == "0.2071 EUR/kWh"
    assert placeholders["card_fee"] == "60 EUR"
    # A fixed card has no spot pair; the box is not shown, and its
    # placeholder is still filled so nothing renders as a raw token.
    assert placeholders["card_factor"] == "-"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_signing_rate_step_without_a_loaded_entry_shows_dashes(
    hass: HomeAssistant,
) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": "power_fix", "tariff_card_date": "2026-06-18"},
    )
    assert result["step_id"] == "signed_rate"
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert set(placeholders.values()) == {"-"}


@pytest.mark.parametrize(
    ("supplier", "contract", "kept"),
    [
        ("eneco", "power_fix", True),
        ("engie", "engie_easy_fixed", False),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_signing_rate_is_offered_only_for_the_contract_it_was_typed_for(
    hass: HomeAssistant, supplier: str, contract: str, kept: bool
) -> None:
    """A rate typed for the stored contract is pre-filled while the edit keeps
    that contract. Moved to another one, the boxes start empty: pre-filled,
    the old rate and fee were billed on the new card when the step was
    submitted as shown."""
    entry = make_entry(
        contract_start_date="2026-03-01",
        manual_energy_single=0.1234,
        manual_yearly_fee=50.0,
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": supplier, "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": contract, "contract_start_date": "2026-03-01"},
    )
    assert result["step_id"] == "signed_rate"
    schema = result["data_schema"]
    assert schema is not None
    suggested = {
        str(marker): marker.description["suggested_value"]
        for marker in schema.schema
        if (marker.description or {}).get("suggested_value") is not None
    }
    expected = {"manual_energy_single": "0.1234", "manual_yearly_fee": "50.0"}
    assert suggested == (expected if kept else {})


async def test_card_fee_is_shown_with_vat_for_a_deducting_business(
    hass: HomeAssistant,
) -> None:
    """The fee box asks for the fee including VAT. A business that deducts VAT
    holds its card's fee without it, so the figure shown beside the box is
    grossed back, or it would read 21% low against what the box wants."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.config_flow import _card_figures
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )

    entry = _make_entry()
    snapshot = _stub_snapshot("engie", "engie_pro_easy_fixed", 0.15)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = replace(
        snapshot,
        taxes=replace(snapshot.taxes, vat_rate=0.0, published_vat_rate=0.21),
    )
    entry.runtime_data = coord
    figures = _card_figures(entry, entry.data)
    assert figures["card_fee"] == "72.6 EUR"
    # A per-kWh figure is shown as held, which is how a typed one is read.
    assert figures["card_single"] == "0.15 EUR/kWh"


@pytest.mark.parametrize(
    ("signed", "shown"),
    [
        # On today's card, on one that prints it so too, on one that prints
        # it beside the price, and on one not read yet.
        (None, "0.2274"),
        (True, "0.2274"),
        (False, "0.2117"),
        ("unread", "0.2117"),
    ],
)
async def test_card_figures_show_the_price_the_contract_states(
    hass: HomeAssistant, signed: Any, shown: str
) -> None:
    """TotalEnergies prints its prices since October 2026 with the green
    contribution in them, which the entry holds apart. A contract states its
    price as the card it was signed on does, and a typed one is read so."""
    from dataclasses import replace

    from custom_components.be_electricity_prices import snapshot_store
    from custom_components.be_electricity_prices.config_flow import _card_figures
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )

    entry = make_entry(
        region="flanders",
        dso="fluvius_antwerpen",
        contract_start_date=None if signed is None else "2026-03-01",
    )
    snapshot = _stub_snapshot("engie", "engie_easy_fixed", 0.2117)
    coord = BePricesCoordinator(hass, entry)
    today = replace(
        snapshot,
        taxes=replace(
            snapshot.taxes, flanders_renewables=0.0157, renewables_signed=True
        ),
    )
    coord._snapshot = today
    entry.runtime_data = coord
    if isinstance(signed, bool):
        key = snapshot_store._month_key(
            entry.data["supplier"],
            entry.data["contract"],
            entry.data["region"],
            date(2026, 3, 1),
        )
        snapshot_store._monthly_snapshots(hass)[key] = replace(
            today, taxes=replace(today.taxes, renewables_signed=signed)
        )
    figures = _card_figures(entry, entry.data)
    assert figures["card_single"] == f"{shown} EUR/kWh"
    assert figures["card_factor"] == "-"


async def test_card_figures_show_the_pair_a_tiered_card_prints(
    hass: HomeAssistant,
) -> None:
    """EnergyVision's 1.800 kWh card bills that first volume at a flat rate and
    the rest on 1,12 x Belpex-RLP-M + 20 EUR/MWh. The entry holds the two folded
    into one pair against its yearly volume, 0,5766 and 0,0648 at 3.500 kWh,
    which the card prints nowhere, or, for a home inside the first 1.800, no
    formula at all; the boxes take the card's own pair."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.config_flow import _card_figures
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from tests import make_entry

    tiered = replace(
        _stub_snapshot("eneco", "power_fix", 0.15),
        energy=SpotMonthlyRates(
            factor=1.1872, base=0.0212, tier_kwh=1800.0, tier_rate=0.106
        ),
    )
    for drawn, formula in ((3500, True), (1500, False)):
        entry = make_entry(annual_consumption_kwh=drawn)
        coord = BePricesCoordinator(hass, entry)
        coord._snapshot_raw = tiered
        entry.runtime_data = coord
        coord._reresolve_snapshot()
        assert coord._snapshot is not None
        assert isinstance(coord._snapshot.energy, SpotMonthlyRates) is formula
        figures = _card_figures(entry, entry.data)
        assert (figures["card_factor"], figures["card_base"]) == (
            "1.1872",
            "0.0212 EUR/kWh",
        )


async def test_card_figures_are_what_the_entrys_meter_bills_on(
    hass: HomeAssistant,
) -> None:
    """A figure shown and typed back changes nothing. The base came with the
    green option already in, which a typed base gets on top: 37,10 EUR a year
    twice on Engie's Dynamic. A night circuit was shown the ordinary fee, 70
    EUR against EBEM's 35,04, and the single-rate formula of Energy Knights
    Essentia, which prints one per meter: a digital one is billed the pair."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.cohort_legs import _manual_energy_leg
    from custom_components.be_electricity_prices.config_flow import _card_figures
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        SpotMonthlyRates,
    )
    from tests import make_entry

    essentia = SpotMonthlyRates(
        factor=1.0918,
        base=0.00742,
        factor_peak=1.1024,
        base_peak=0.00742,
        factor_offpeak=1.0706,
        base_offpeak=0.00742,
        factor_exclusive_night=1.05682,
        base_exclusive_night=0.00848,
        yearly_fixed_fee=70.0,
        yearly_fixed_fee_exclusive_night=35.04,
    )
    green = DynamicRates(
        factor=1.1, base=0.018162, yearly_fixed_fee=60.0, green_option_base=0.0106
    )
    for meter, energy, expected in (
        ("dynamic", green, ("1.1", "0.007562 EUR/kWh", "60 EUR")),
        ("mono", essentia, ("1.0918", "0.00742 EUR/kWh", "70 EUR")),
        ("bi", essentia, ("1.1024 / 1.0706", "0.00742 EUR/kWh", "70 EUR")),
        ("dynamic", essentia, ("1.1024 / 1.0706", "0.00742 EUR/kWh", "70 EUR")),
        ("exclusive_night", essentia, ("1.05682", "0.00848 EUR/kWh", "35.04 EUR")),
    ):
        entry = make_entry(meter=meter)
        coord = BePricesCoordinator(hass, entry)
        coord._snapshot = replace(
            _stub_snapshot("eneco", "power_fix", 0.15), energy=energy
        )
        entry.runtime_data = coord
        figures = _card_figures(entry, entry.data)
        shown = tuple(figures[k] for k in ("card_factor", "card_base", "card_fee"))
        assert shown == expected, meter

    typed = make_entry(manual_energy_base=0.007562)
    leg = _manual_energy_leg(typed, green)
    assert isinstance(leg, DynamicRates)
    assert leg.base == pytest.approx(green.base)


async def test_card_figures_are_only_shown_for_the_contract_they_belong_to(
    hass: HomeAssistant,
) -> None:
    """The loaded card is the entry's current contract. An edit that moves the
    entry elsewhere, which recording a switch always does, must not present
    the card being left as the current one of the contract being chosen."""
    from custom_components.be_electricity_prices.config_flow import _card_figures

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.2071)
    )
    assert _card_figures(entry, entry.data)["card_single"] == "0.2071 EUR/kWh"
    for key, other in (
        ("supplier", "engie"),
        ("contract", "power_flex"),
        ("region", "flanders"),
    ):
        moved = {**entry.data, key: other}
        assert set(_card_figures(entry, moved).values()) == {"-"}, key


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_contract_step_rejects_future_start_date(hass: HomeAssistant) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": "power_fix", "contract_start_date": "2099-01-01"},
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "contract"
    assert result["errors"] == {"contract_start_date": "start_date_in_future"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_contract_step_rejects_end_before_start(hass: HomeAssistant) -> None:
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "contract": "power_fix",
            "contract_start_date": "2026-01-01",
            "contract_end_date": "2025-12-01",
        },
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "contract"
    assert result["errors"] == {"contract_end_date": "end_before_start"}


def _shown_values(result: ConfigFlowResult) -> dict[str, Any]:
    """What a form puts in its boxes: the suggestion, else the default."""
    shown: dict[str, Any] = {}
    schema = result["data_schema"]
    assert schema is not None
    for marker in schema.schema:
        suggested = (marker.description or {}).get("suggested_value")
        default = marker.default() if callable(marker.default) else None
        shown[str(marker.schema)] = suggested if suggested is not None else default
    return shown


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_rejected_contract_form_comes_back_with_what_was_typed(
    hass: HomeAssistant,
) -> None:
    """The frontend fills a re-shown form from its schema, so the error
    re-show has to carry the answers or the user retypes all of them."""
    entry = _make_entry()
    entry.add_to_hass(hass)
    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    typed = {
        "contract": "power_flex",
        "contract_start_date": "2026-01-01",
        "tariff_card_date": "2025-12-01",
        "contract_end_date": "2025-12-01",
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], typed)
    assert result["errors"] == {"contract_end_date": "end_before_start"}
    shown = _shown_values(result)
    assert {key: shown.get(key) for key in typed} == typed


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_rejected_switch_date_comes_back_as_typed(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "switch"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"switch_date": "2026-10-01"}
    )
    assert result["errors"] == {"switch_date": "switch_date_outside_year"}
    assert _shown_values(result)["switch_date"] == "2026-10-01"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_signed_rate_step_for_fixed_with_start_date(
    hass: HomeAssistant,
) -> None:
    """A start date on a fixed contract inserts the optional signing-rate step,
    and the typed rate round-trips onto the entry."""
    entry = _make_entry()  # eneco / power_fix (fixed) / wallonia
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": "power_fix", "contract_start_date": "2025-11-10"},
    )
    # Fixed + start date -> the signing-rate override step.
    assert result["step_id"] == "signed_rate"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"manual_energy_single": "0.22", "manual_yearly_fee": "60.0"},
    )
    assert result["step_id"] == "dso"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    assert result["step_id"] == "dso_tariff_mode"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "simple"}
    )
    assert result["step_id"] == "solar"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    assert entry.data["contract_start_date"] == "2025-11-10"
    assert entry.data["manual_energy_single"] == 0.22
    assert entry.data["manual_yearly_fee"] == 60.0


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_ytd_window_flag_needs_a_start_date(
    hass: HomeAssistant,
) -> None:
    """The flag round-trips beside a start date, and is dropped without one.

    A stored True with no date would sit inert until a start date was added
    back at some later edit, and then move the bill for a reason the user had
    long forgotten agreeing to.
    """
    entry = _make_entry()  # eneco / power_fix (fixed) / wallonia
    entry.add_to_hass(hass)

    async def _finish(result: Any, **contract: Any) -> None:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "power_fix", **contract}
        )
        if result["step_id"] == "signed_rate":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {}
            )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"dso": "ores"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"dso_tariff_mode": "simple"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    await _finish(
        result, contract_start_date="2026-06-30", ytd_from_contract_start=True
    )
    assert entry.data["contract_start_date"] == "2026-06-30"
    assert entry.data["ytd_from_contract_start"] is True

    # Blank the date on a second pass: the flag goes with it.
    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    await _finish(result, ytd_from_contract_start=True)
    assert "contract_start_date" not in entry.data
    assert "ytd_from_contract_start" not in entry.data


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_no_signed_rate_step_without_start_date(
    hass: HomeAssistant,
) -> None:
    """No start date -> the signing-rate step is skipped entirely."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "power_fix"}
    )
    # Straight to the DSO step, no signing-rate detour.
    assert result["step_id"] == "dso"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_clears_contract_dates_when_blanked(
    hass: HomeAssistant,
) -> None:
    """Blanking the start/end date pickers on the options edit flow removes the
    stored dates (turns signing-cohort pricing / the reminder back off), rather
    than re-injecting the old value."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "contract_start_date": "2025-11-15",
            "contract_end_date": "2027-11-14",
        },
        title="Eneco - power_fix (Wallonia)",
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    # Submit the contract with the date pickers left blank (cleared): the keys
    # are absent from user_input, so the flow must drop them.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "power_fix"}
    )
    # Start date cleared -> no signing-rate step; straight to DSO.
    assert result["step_id"] == "dso"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "ores"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "mono"}
    )
    assert result["step_id"] == "dso_tariff_mode"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso_tariff_mode": "simple"}
    )
    assert result["step_id"] == "solar"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_kva": "0.0", "solar_regime": "none"}
    )
    assert result["step_id"] == "meters"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    assert "contract_start_date" not in entry.data
    assert "contract_end_date" not in entry.data


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_box_removes_the_contract_dates_the_date_fields_cannot_empty(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Home Assistant's date field has no clear button, so a date once set
    could not be blanked. The step offers a box with a date held: left
    unticked the dates stay, ticked all three go, with the boxes that need
    them, and the box itself is never stored."""
    freezer.move_to("2026-10-24 12:00:00+02:00")
    held = {
        "contract_start_date": "2026-03-01",
        "tariff_card_date": "2026-02-15",
        "contract_end_date": "2027-02-28",
    }
    entry = make_entry(
        contract_start_date="2026-03-01",
        tariff_card_date="2026-02-15",
        contract_end_date="2027-02-28",
        ytd_from_contract_start=True,
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    assert result["step_id"] == "contract"
    shown = as_the_frontend_fills(result)
    assert shown["remove_dates"] is False
    result = await hass.config_entries.options.async_configure(result["flow_id"], shown)
    result = await _walk_rest(hass, result, _WALLONIA_ANSWERS)
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert {key: entry.data.get(key) for key in held} == held
    assert entry.data["ytd_from_contract_start"] is True
    assert "remove_dates" not in entry.data

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**as_the_frontend_fills(result), "remove_dates": True}
    )
    # No start date left: no signing-rate step.
    assert result["step_id"] == "dso"
    result = await _walk_rest(hass, result, _WALLONIA_ANSWERS)
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    for key in (*held, "ytd_from_contract_start", "remove_dates"):
        assert key not in entry.data, key

    # Nothing held, nothing to remove.
    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    assert "remove_dates" not in _shown_values(result)

    # A date refused comes back typed into a field that cannot be emptied,
    # so the box shows there too.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**as_the_frontend_fills(result), "contract_start_date": "2099-01-01"},
    )
    assert result["step_id"] == "contract"
    assert result["errors"]
    shown = as_the_frontend_fills(result)
    assert shown["contract_start_date"] == "2099-01-01"
    assert shown["remove_dates"] is False
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**shown, "remove_dates": True}
    )
    assert result["step_id"] == "dso"
    result = await _walk_rest(hass, result, _WALLONIA_ANSWERS)
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    for key in (*held, "ytd_from_contract_start", "remove_dates"):
        assert key not in entry.data, key


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_box_removes_a_signing_day_and_a_month_set_aside(
    hass: HomeAssistant, freezer: Any
) -> None:
    """On Bolt the signing day box is refused without its date, so left
    ticked it would have kept the dates from going; and a card month set
    aside by another contract is not put back once the box removed it."""
    freezer.move_to("2026-10-24 12:00:00+02:00")
    opts = hass.config_entries.options
    bolt = make_entry(
        supplier="bolt",
        contract="bolt_fix",
        region="flanders",
        dso="fluvius_antwerpen",
        tariff_card_date="2026-03-20",
        signed_on_card_date=True,
    )
    bolt.add_to_hass(hass)
    answers: dict[str, dict[str, Any]] = {
        "dso": {"dso": "fluvius_antwerpen"},
        "meter": {"meter": "mono"},
        "solar": {"solar_kva": "0.0", "solar_regime": "none"},
    }
    result = await _enter_edit_branch(hass, bolt)
    result = await opts.async_configure(
        result["flow_id"], {"supplier": "bolt", "region": "flanders"}
    )
    shown = as_the_frontend_fills(result)
    assert shown["signed_on_card_date"] is True
    result = await opts.async_configure(
        result["flow_id"], {**shown, "remove_dates": True}
    )
    assert result["step_id"] != "contract", result.get("errors")
    for _ in range(12):
        if result["type"] != data_entry_flow.FlowResultType.FORM:
            break
        assert not result.get("errors"), result
        result = await opts.async_configure(
            result["flow_id"], answers.get(result["step_id"], {})
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    for key in ("tariff_card_date", "signed_on_card_date", "remove_dates"):
        assert key not in bolt.data, key

    entry = make_entry(contract_start_date="2026-08-01", tariff_card_date="2026-07-15")
    entry.add_to_hass(hass)
    result = await _enter_edit_branch(hass, entry)
    result = await opts.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await opts.async_configure(
        result["flow_id"],
        {
            "contract": "power_fix_one",
            "contract_start_date": "2026-08-01",
            "tariff_card_date": "2026-07-15",
        },
    )
    assert result["errors"] == {"tariff_card_date": "card_date_of_other_contract"}
    assert as_the_frontend_fills(result)["remove_dates"] is False
    result = await opts.async_configure(
        result["flow_id"],
        {
            "contract": "power_fix",
            "contract_start_date": "2026-08-01",
            "remove_dates": True,
        },
    )
    assert result["step_id"] == "dso"
    result = await _walk_rest(hass, result, _WALLONIA_ANSWERS)
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    for key in ("contract_start_date", "tariff_card_date", "remove_dates"):
        assert key not in entry.data, key


async def _walk_rest(
    hass: HomeAssistant, result: ConfigFlowResult, answers: dict[str, dict[str, Any]]
) -> ConfigFlowResult:
    """Submit each remaining step with its answer from ``answers``, else
    empty, until the flow ends. Bounded: a step re-showing itself fails the
    test instead of hanging it."""
    for _ in range(12):
        if result["type"] != data_entry_flow.FlowResultType.FORM:
            break
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], answers.get(result["step_id"], {})
        )
    return result


_WALLONIA_ANSWERS: dict[str, dict[str, Any]] = {
    "dso": {"dso": "ores"},
    "meter": {"meter": "mono"},
    "dso_tariff_mode": {"dso_tariff_mode": "simple"},
    "api_key": {"keyless_spots": True},
    "solar": {"solar_kva": "0.0", "solar_regime": "none"},
}


@pytest.mark.parametrize(
    ("supplier", "region"), [("engie", "wallonia"), ("eneco", "flanders")]
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_an_edit_to_another_supplier_or_region_offers_the_dates_empty(
    hass: HomeAssistant, supplier: str, region: str
) -> None:
    """The dates and the box describe the contract being left. Pre-filled,
    they were submitted as the new contract's own: the card month put it on
    the card of the month the old contract was signed, which on Luminus Comfy
    billed 0,1747 against 0,2443 EUR/kWh, and a newly typed start date did not
    help, since the card month wins over it. A supply that starts on 1
    January cannot be recorded as a switch, so this edit is how that one is
    made."""
    entry = make_entry(
        contract_start_date="2026-03-01",
        tariff_card_date="2026-02-15",
        contract_end_date="2027-02-28",
        ytd_from_contract_start=True,
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": supplier, "region": region}
    )
    assert result["step_id"] == "contract"
    shown = _shown_values(result)
    for key in ("contract_start_date", "tariff_card_date", "contract_end_date"):
        assert shown[key] is None, key
    assert shown["ytd_from_contract_start"] is False


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_an_edit_to_another_supplier_stores_none_of_the_old_dates(
    hass: HomeAssistant,
) -> None:
    """Submitted as the form shows it, the new contract holds no date of the
    old one."""
    entry = make_entry(
        contract_start_date="2026-03-01",
        tariff_card_date="2026-02-15",
        contract_end_date="2027-02-28",
        ytd_from_contract_start=True,
    )
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "engie", "region": "wallonia"}
    )
    as_shown = {k: v for k, v in _shown_values(result).items() if v is not None}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**as_shown, "contract": "engie_easy_fixed"}
    )
    result = await _walk_rest(hass, result, _WALLONIA_ANSWERS)
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["supplier"] == "engie"
    for key in (
        "contract_start_date",
        "tariff_card_date",
        "contract_end_date",
        "ytd_from_contract_start",
    ):
        assert key not in entry.data, key


@pytest.mark.parametrize("retyped", [True, False])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_another_contract_of_the_same_supplier_asks_the_card_month_again(
    hass: HomeAssistant, retyped: bool
) -> None:
    """The contract step's schema is built before the contract is picked, so
    an edit that keeps the supplier offers the card month the contract being
    left was signed, and that month wins over the start date. Submitted as
    shown on another contract, the box comes back empty with the reason, and
    what is typed then, the same month included, is the new contract's own."""
    entry = make_entry(contract_start_date="2026-07-01", tariff_card_date="2026-06-18")
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    assert _shown_values(result)["tariff_card_date"] == "2026-06-18"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "contract": "power_flex",
            "contract_start_date": "2026-07-01",
            "tariff_card_date": "2026-06-18",
        },
    )
    assert result["step_id"] == "contract"
    assert result["errors"] == {"tariff_card_date": "card_date_of_other_contract"}
    shown = _shown_values(result)
    assert shown["tariff_card_date"] is None
    assert shown["contract"] == "power_flex"
    assert shown["contract_start_date"] == "2026-07-01"

    answer = {"contract": "power_flex", "contract_start_date": "2026-07-01"}
    if retyped:
        answer["tariff_card_date"] = "2026-06-18"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], answer
    )
    assert result["step_id"] != "contract"
    result = await _walk_rest(hass, result, _WALLONIA_ANSWERS)
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["contract"] == "power_flex"
    assert entry.data["contract_start_date"] == "2026-07-01"
    assert entry.data.get("tariff_card_date") == ("2026-06-18" if retyped else None)


@pytest.mark.parametrize("kept", [True, False])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_stored_contract_picked_back_gets_its_card_month_back(
    hass: HomeAssistant, kept: bool
) -> None:
    """Asked again for another contract, the box comes back empty. Picking the
    stored contract back and submitting the form as shown lost the month, and
    billed a July 2026 signer of Zon & Wind Vast on August's card. The month is
    shown again, without the error, to keep as shown or to clear."""
    entry = make_entry(contract_start_date="2026-08-01", tariff_card_date="2026-07-15")
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "contract": "power_fix_one",
            "contract_start_date": "2026-08-01",
            "tariff_card_date": "2026-07-15",
        },
    )
    assert result["errors"] == {"tariff_card_date": "card_date_of_other_contract"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"contract": "power_fix", "contract_start_date": "2026-08-01"},
    )
    assert result["step_id"] == "contract"
    assert not result["errors"]
    as_shown = {k: v for k, v in _shown_values(result).items() if v is not None}
    assert as_shown["tariff_card_date"] == "2026-07-15"
    if not kept:
        del as_shown["tariff_card_date"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], as_shown
    )
    result = await _walk_rest(hass, result, _WALLONIA_ANSWERS)
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["contract"] == "power_fix"
    assert entry.data.get("tariff_card_date") == ("2026-07-15" if kept else None)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_card_month_is_kept_on_the_contract_it_was_set_for(
    hass: HomeAssistant,
) -> None:
    """Keeping the contract asks nothing again: the month shown is its own."""
    entry = make_entry(contract_start_date="2026-07-01", tariff_card_date="2026-06-18")
    entry.add_to_hass(hass)

    result = await _enter_edit_branch(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "wallonia"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "contract": "power_fix",
            "contract_start_date": "2026-07-01",
            "tariff_card_date": "2026-06-18",
        },
    )
    assert result["step_id"] == "signed_rate"
    result = await _walk_rest(hass, result, _WALLONIA_ANSWERS)
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["tariff_card_date"] == "2026-06-18"


async def test_compare_prosumer_term_matches_the_live_ytd_sensor(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The compare quote pro-rates every EUR/year fee by a fraction of a year,
    then corrects the prosumer term onto the per-month shape the live sensor
    uses. ``prosumer_proration`` counts MONTHS, so it has to be scaled to a
    year fraction first; without that the already-annual prosumer fee was
    multiplied by a month count and the quote came out 12x over.

    Pinned against ``_ytd_prosumer`` itself rather than a hardcoded number, so
    the two stay tied together. The stub DSO must publish a prosumer rate:
    the pre-existing options-flow stubs leave it None, which zeroes the whole
    term and is exactly why this went unnoticed.
    """
    from custom_components.be_electricity_prices.compare_quote import _annual_bill
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import (
        DsoOverlay,
        TaxOverlay,
    )
    from custom_components.be_electricity_prices.ytd_legs import _ytd_prosumer
    from tests import make_snapshot

    freezer.move_to("2026-07-31 12:00:00+02:00")
    today = date(2026, 7, 31)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "test",
            "contract": "test",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_kva": 5.0,
            "solar_regime": "compensation",
        },
        title="prosumer compare",
    )
    entry.add_to_hass(hass)

    snapshot = make_snapshot(
        energy=FixedRates(single=0.18, yearly_fixed_fee=0.0),
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.10,
                transport=0.0145,
                prosumer_eur_per_kva_year=82.0,
            )
        },
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
    )

    jan1 = date(2026, 1, 1)
    days_in_year = (date(2027, 1, 1) - jan1).days
    fee_proration = ((today - jan1).days + 1) / days_in_year
    prosumer_proration = (today.month - 1) + today.day / 31

    # No consumption and no other fee, so the quote is the prosumer term alone.
    quoted = _annual_bill(
        snapshot,
        entry,
        per_kwh=0.0,
        consumption_kwh=0.0,
        injection_kwh=0.0,
        peak_kw=0.0,
        meter="mono",
        fee_proration=fee_proration,
        prosumer_proration=prosumer_proration,
    )

    live = await _ytd_prosumer(
        hass,
        MagicMock(),
        MagicMock(),
        snapshot,
        entry,
        today,
        window_start=date(2026, 1, 1),
    )
    assert live > 0.0
    assert quoted == pytest.approx(live, rel=1e-9)


async def test_editing_out_of_wallonia_drops_the_impact_tariff_mode(
    hass: HomeAssistant,
) -> None:
    """Tarif Impact is Wallonia-only and the step is skipped elsewhere, but
    nothing popped the key and the options flow writes its data verbatim, so a
    Walloon entry edited to Flanders kept dso_tariff_mode='impact'. The network
    side falls through harmlessly (no Impact triplet outside Wallonia), but
    _routed_rate still routes the ENERGY leg through dso_impact_band, which
    bills 11:00-17:00 off-peak where Flanders says peak and 22:00-01:00 peak
    where it says off-peak."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "bi",
            "dso_tariff_mode": "impact",
            "solar_kva": 0.0,
            "solar_regime": "none",
        },
        title="was walloon",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "eneco", "region": "flanders"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": "power_fix"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dso": "fluvius_antwerpen"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": "bi"}
    )
    # Flanders skips the dso_tariff_mode step entirely.
    assert result["step_id"] != "dso_tariff_mode"
    # Walk whatever remains (Flanders adds a capacity step) to the end.
    answers: dict[str, dict[str, Any]] = {
        "capacity": {"capacity_mode": "fixed", "capacity_fixed_kw": "0.0"},
        "solar": {"solar_kva": "0.0", "solar_regime": "none"},
        "meters": {},
    }
    while result["type"] == data_entry_flow.FlowResultType.FORM:
        step = result["step_id"]
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], answers.get(step, {})
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    assert entry.data["region"] == "flanders"
    assert "dso_tariff_mode" not in entry.data


async def test_blanking_a_meter_picker_actually_clears_it(hass: HomeAssistant) -> None:
    """ha-form omits a blanked selector from user_input entirely, and
    voluptuous then re-injects a `default`, so a wired kWh or capacity-peak
    sensor came straight back and could never be unwired. The stored id is a
    suggestion now, and the step handler pops whatever the user cleared."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "dso_tariff_mode": "simple",
            "solar_kva": 0.0,
            "solar_regime": "none",
            "consumption_kwh": "sensor.old_total",
            "injection_kwh": "sensor.old_inj",
        },
        title="wired meters",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit"}
    )
    answers: dict[str, dict[str, Any]] = {
        "edit": {"supplier": "eneco", "region": "wallonia"},
        "contract": {"contract": "power_fix"},
        "dso": {"dso": "ores"},
        "meter": {"meter": "mono"},
        "dso_tariff_mode": {"dso_tariff_mode": "simple"},
        "solar": {"solar_kva": "0.0", "solar_regime": "none"},
        "meters": {},  # every picker blanked
    }
    while result["type"] == data_entry_flow.FlowResultType.FORM:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], answers.get(result["step_id"], {})
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    assert "consumption_kwh" not in entry.data
    assert "injection_kwh" not in entry.data


async def test_compare_contract_step_fills_its_supplier_placeholder(
    hass: HomeAssistant,
) -> None:
    """The compare_contract description reads 'Pick a contract from {supplier}.'
    but the step passed no description_placeholders, so HA handed the frontend
    None and the user saw the literal token."""
    import json
    from pathlib import Path

    strings = json.loads(
        (Path("custom_components/be_electricity_prices/strings.json")).read_text(
            encoding="utf-8"
        )
    )
    desc = strings["options"]["step"]["compare_contract"]["description"]
    assert "{supplier}" in desc

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "solar_kva": 0.0,
            "solar_regime": "none",
        },
        title="compare placeholders",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "bolt"}
    )
    assert result["step_id"] == "compare_contract"
    placeholders = result.get("description_placeholders") or {}
    assert placeholders.get("supplier"), "step must fill {supplier}"
    assert "{" not in placeholders["supplier"]


async def test_professional_step_only_shows_for_a_pro_contract(
    hass: HomeAssistant,
) -> None:
    """The VAT treatment and the yearly volume are questions only a
    professional card raises; a residential entry must never be asked."""
    from custom_components.be_electricity_prices.flow_contracts import (
        _contract_is_professional,
    )
    from custom_components.be_electricity_prices.flow_schemas import (
        _professional_schema,
    )

    assert _contract_is_professional("engie", "engie_pro_easy_variable") is True
    assert _contract_is_professional("engie", "engie_easy_variable") is False
    assert _contract_is_professional("engie", "no_such_contract") is False
    assert _contract_is_professional(None, None) is False

    keys = {str(k.schema) for k in _professional_schema({}).schema}
    assert keys == {CONF_INCLUDE_VAT, CONF_ANNUAL_CONSUMPTION_KWH}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_resolves_the_quote_through_the_shared_resolver(
    hass: HomeAssistant,
) -> None:
    """The quoted card must be resolved against this entry's own site facts,
    not just its VAT preference.

    The compare flow called `apply_vat` alone, so a banded professional card
    was priced at its FIRST excise tier however much the household actually
    uses: 1,421 c€/kWh instead of 1,139 at 60 000 kWh/yr, about 169 EUR/yr
    against the alternative. The user's own side comes off the coordinator and
    IS fully resolved, so the comparison was biased. Both transforms live in
    `snapshot_resolve._resolve_snapshot`; compare must go through it.
    """
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    other_snap = _stub_snapshot("cociter", "cociter_variable", 0.16)
    fake = replace(
        EXTRACTORS["cociter"], fetch=AsyncMock(return_value=other_snap), probe=None
    )

    seen: list[Any] = []
    real = snapshot_resolve._resolve_snapshot

    def _spy(cfg_entry: Any, snap: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append((cfg_entry, snap))
        return real(cfg_entry, snap, *args, **kwargs)

    with (
        patch.dict(EXTRACTORS, {"cociter": fake}),
        patch.object(snapshot_resolve, "_resolve_snapshot", _spy),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        assert result["step_id"] == "compare_meter"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        assert result["step_id"] == "compare_result"

    # The household's own year resolves its card too, for a month no archive
    # holds (_proxy_for_month), so the quote's is looked for among the calls.
    assert any(
        used_entry is entry and used_snap is other_snap
        for used_entry, used_snap in seen
    ), "compare did not resolve the quote through _resolve_snapshot"


def test_region_mismatch_is_a_form_error_not_an_abort() -> None:
    """Supplier and region are picked on the same step, so the mismatch can
    only be judged once both are in.

    Detecting it a step later and aborting ended the flow, and in the options
    flow that discarded every other change made in the same run. The abort
    text even said "go back and pick a different combination", which HA gives
    no way to do from an abort.
    """
    from custom_components.be_electricity_prices.const import CONF_REGION, CONF_SUPPLIER
    from custom_components.be_electricity_prices.flow_contracts import (
        _region_mismatch_error,
    )

    # Eneco publishes no Brussels contract.
    assert _region_mismatch_error(
        {CONF_SUPPLIER: "eneco", CONF_REGION: "brussels"}
    ) == {CONF_SUPPLIER: "supplier_region_unavailable"}
    # A combination that exists is fine.
    assert (
        _region_mismatch_error({CONF_SUPPLIER: "eneco", CONF_REGION: "wallonia"})
        is None
    )
    # Half-filled data cannot be judged yet.
    assert _region_mismatch_error({CONF_SUPPLIER: "eneco"}) is None
    assert _region_mismatch_error({}) is None
    # An unknown supplier is not this check's business.
    assert (
        _region_mismatch_error({CONF_SUPPLIER: "nope", CONF_REGION: "wallonia"}) is None
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_prices_a_spot_monthly_side_on_the_delivery_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A monthly-indexed contract bills one flat rate per delivery month.

    Quoting it at the mean of the fetched day-ahead window instead is not an
    approximation of what it bills, it is a different number - and one that
    moves day to day while the contract's does not, so the page contradicts
    the user's own current_price sensor and the annual delta swings with
    whichever day the dialog happened to be opened on.

    The month is seeded at 0.10 EUR/kWh and today's curve at 0.02 so the two
    candidate answers are far apart and the wrong one is unmistakable.
    """
    from dataclasses import replace
    from datetime import timedelta

    from custom_components.be_electricity_prices.pricing import compute_breakdown
    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from tests import make_entry, make_snapshot

    # The user is on the expert custom monthly-average contract; the target is
    # an ordinary static one. Only the current side is spot-monthly here, which
    # is exactly the case a shared day-ahead mean gets wrong: the other side
    # does not move with spot, so the delta is not self-cancelling.
    entry = make_entry(supplier="custom", contract="custom_monthly")
    entry.add_to_hass(hass)
    own = make_snapshot(
        supplier="custom",
        contract="custom_monthly",
        energy=SpotMonthlyRates(factor=1.10, base=0.01, yearly_fixed_fee=50.0),
    )
    # Pinned mid-month: the month-to-date window below runs from the 1st up to
    # today, so on the 1st it is empty and the "month-to-date dominates" check
    # reads today's day-ahead window alone. Pinned before the coordinator
    # resolves its card, which bills the levies of the month it runs in.
    freezer.move_to("2026-08-14 12:00:00+02:00")
    entry.runtime_data = _real_coordinator(hass, entry, own)
    now_local = dt_util.now()
    month_start = now_local.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    ).astimezone(UTC)
    today_start = dt_util.start_of_local_day().astimezone(UTC)
    coord = entry.runtime_data
    hist: dict[datetime, float] = {}
    t = month_start
    while t < today_start:
        hist[t] = 0.10
        t += timedelta(hours=1)
    coord._historical_spots = hist
    coord._spot_cache = {today_start + timedelta(hours=h): 0.02 for h in range(24)}
    month_mean = coord._monthly_spot_mean(
        now_local.year, now_local.month, coord._spot_cache
    )
    assert month_mean is not None and month_mean > 0.05

    other = _stub_snapshot("eneco", "power_fix_one", 0.18)
    fake = replace(EXTRACTORS["eneco"], fetch=AsyncMock(return_value=other), probe=None)
    with patch.dict(EXTRACTORS, {"eneco": fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "eneco"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "power_fix_one"}
        )
        if result["step_id"] == "compare_meter":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"meter": "mono"}
            )
        result = await _pass_compare_solar(hass, entry, result)
        if result["step_id"] == "compare_api_key":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"api_key": "valid-token"}
            )
        assert result["step_id"] == "compare_result"
        ph = result["description_placeholders"]
        assert ph is not None
        # Off the card as the page prices it, resolved rather than as parsed.
        priced = snapshot_resolve._resolve_snapshot(entry, own)
        at_month_mean = compute_breakdown(
            priced, "ores", "wallonia", now_local, month_mean, "mono"
        ).all_in
        at_day_mean = compute_breakdown(
            priced, "ores", "wallonia", now_local, 0.02, "mono"
        ).all_in
        assert ph["current_per_kwh"] != "-"
        assert float(ph["current_per_kwh"]) == pytest.approx(at_month_mean, abs=2e-3)
        assert float(ph["current_per_kwh"]) != pytest.approx(at_day_mean, abs=2e-3)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_branch_static_to_spot_monthly_prompts_for_api_key(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A spot-monthly target needs a spot just as much as a dynamic one.

    Its energy leg is `factor x monthly_mean(spot) + base` with no resolved
    rate on the card, so without a spot the quote has nothing to price and
    the result page would render a bare "-" for the contract the user asked
    about. The gate keyed on the dynamic kind alone until energie.be
    Variabel became the first scraped spot-monthly contract.
    """
    from dataclasses import replace

    from custom_components.be_electricity_prices.pricing import compute_breakdown
    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_entry, make_snapshot

    # energie.be sells in Flanders only, so the current side has to be a
    # Flemish entry for it to appear in the compare supplier picker at all.
    flemish_dsos = {
        "fluvius_antwerpen": DsoOverlay(distribution_single=0.10, transport=0.0145)
    }
    entry = make_entry(region="flanders", dso="fluvius_antwerpen")
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass,
        entry,
        make_snapshot(
            supplier="eneco",
            contract="power_fix",
            energy=FixedRates(single=0.18, yearly_fixed_fee=60.0),
            dsos=flemish_dsos,
            source_url="test://stub",
            publication_label="april 2026",
        ),
    )
    other_snap = make_snapshot(
        supplier="energiebe",
        contract="energiebe_variable",
        energy=SpotMonthlyRates(factor=1.1872, base=0.00848, yearly_fixed_fee=35.0),
        dsos=flemish_dsos,
        injection=InjectionRates(current=0.0343),
        source_url="test://stub",
        publication_label="augustus 2026",
    )
    # Month-to-date spots at 0.10 EUR/kWh, today's day-ahead window at 0.02:
    # the delivery-month mean and the day-ahead mean must not be confusable.
    from datetime import timedelta

    # Pinned mid-month: the month-to-date window below runs from the 1st up to
    # today, so on the 1st it is empty and the "month-to-date dominates" check
    # reads today's day-ahead window alone.
    freezer.move_to("2026-08-14 12:00:00+02:00")
    now_local = dt_util.now()
    month_start = now_local.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    ).astimezone(UTC)
    today_start = dt_util.start_of_local_day().astimezone(UTC)
    coord = entry.runtime_data
    hist: dict[datetime, float] = {}
    t = month_start
    while t < today_start:
        hist[t] = 0.10
        t += timedelta(hours=1)
    coord._historical_spots = hist
    coord._spot_cache = {today_start + timedelta(hours=h): 0.02 for h in range(24)}
    # What the coordinator itself would bill this month at, and what quoting
    # off the day-ahead window alone would produce instead.
    month_mean = coord._monthly_spot_mean(
        now_local.year, now_local.month, coord._spot_cache
    )
    assert month_mean is not None and month_mean > 0.05  # month-to-date dominates

    fake = replace(
        EXTRACTORS["energiebe"], fetch=AsyncMock(return_value=other_snap), probe=None
    )
    with patch.dict(EXTRACTORS, {"energiebe": fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "energiebe"}
        )
        assert result["step_id"] == "compare_contract"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "energiebe_variable"}
        )
        # Unlike a dynamic target this one does NOT lock the meter: a
        # monthly-indexed rate is flat across the day, so mono / bi-hourly
        # billing stays a real choice.
        assert result["step_id"] == "compare_meter"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"meter": "mono"}
        )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_api_key"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"api_key": "valid-token"}
        )
        assert result["step_id"] == "compare_result"
        # Reaching the page is not the point: the key is collected so the
        # spot-monthly side can actually be PRICED. Without the widened
        # need_spot gate the quote arrives with no spot at all and the target
        # renders a bare "-", which is the failure this whole branch exists to
        # avoid.
        ph = result["description_placeholders"]
        assert ph is not None
        assert ph["compare_per_kwh"] != "-"
        assert ph["compare_annual"] != "-"
        assert ph["delta_annual"] != "-"
        # And priced on the DELIVERY MONTH's mean, not on the day-ahead window.
        # The month is seeded at 0.10 EUR/kWh and today's curve at 0.02, so the
        # two answers are far apart and the wrong one is unmistakable. A
        # spot-monthly contract bills one flat rate per month; quoting it off a
        # single day makes the page swing with the day it was opened and
        # contradict the user's own current_price sensor.
        # Off the card as the page prices it: the quote resolves the snapshot,
        # and this one carries a federal energy contribution the delivery month
        # no longer owes.
        priced = snapshot_resolve._resolve_snapshot(entry, other_snap)
        at_month_mean = compute_breakdown(
            priced, "fluvius_antwerpen", "flanders", now_local, month_mean, "mono"
        ).all_in
        at_day_mean = compute_breakdown(
            priced, "fluvius_antwerpen", "flanders", now_local, 0.02, "mono"
        ).all_in
        assert float(ph["compare_per_kwh"]) == pytest.approx(at_month_mean, abs=2e-3)
        assert float(ph["compare_per_kwh"]) != pytest.approx(at_day_mean, abs=2e-3)


def test_compensation_prices_each_side_of_the_netting_on_its_own_shape() -> None:
    """A reversing meter nets against the rate in force at the time, which is
    what the live sensor bills: it nets each hour and clamps the year once.

    Netting the two annual totals first and pricing the residue at the
    CONSUMPTION-weighted rate prices exported kWh at hours they were never
    produced in, and the two shapes are opposites: evening-heavy consumption
    against a midday export bell."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_quote import _annual_bill
    from tests import make_snapshot

    snap = make_snapshot()
    entry = SimpleNamespace(
        data={"solar_regime": "compensation", "dso": "ores", "region": "wallonia"}
    )
    # Evening-heavy draw is dearer than the midday export it nets against.
    per_kwh, export_per_kwh = 0.36, 0.30
    cons, inj = 3500.0, 2500.0

    split = _annual_bill(
        snap,
        entry,  # type: ignore[arg-type]
        0.0,
        per_kwh,
        cons,
        inj,
        export_per_kwh=export_per_kwh,
    )
    lumped = _annual_bill(snap, entry, 0.0, per_kwh, cons, inj)  # type: ignore[arg-type]
    fees = _annual_bill(snap, entry, 0.0, per_kwh, 0.0, 0.0)  # type: ignore[arg-type]

    # Each side on its own rate: 3500 x 0,36 - 2500 x 0,30.
    assert split - fees == pytest.approx(3500 * 0.36 - 2500 * 0.30)
    # Netting first and pricing the residue at the consumption rate is a
    # different, lower number: 1000 x 0,36.
    assert lumped - fees == pytest.approx(1000 * 0.36)
    assert split > lumped

    # Surplus export is still forfeited, never paid out.
    surplus = _annual_bill(
        snap,
        entry,  # type: ignore[arg-type]
        0.0,
        per_kwh,
        1000.0,
        9000.0,
        export_per_kwh=export_per_kwh,
    )
    assert surplus == pytest.approx(fees)

    # Without a measured export shape the quote is exactly what it was.
    assert _annual_bill(
        snap,
        entry,  # type: ignore[arg-type]
        0.0,
        per_kwh,
        cons,
        inj,
    ) == pytest.approx(lumped)


def test_compare_asks_the_raw_snapshot_whether_the_credit_is_monthly() -> None:
    """The compare page splices a cohort's SpotMonthlyRates ENERGY leg onto
    the current side, so a Cociter Variable entry arrives looking month-mean
    priced while its injection is still the hourly BELPEX formula - note (9)
    "le prix de l'injection varie chaque heure" against note (7)'s monthly
    consumption.

    Judged on the spliced snapshot the credit falls onto the flat window mean,
    which weighs every hour of the clock alike and ignores that panels export
    into the midday trough. That understates the user's OWN bill and so biases
    the comparison toward staying put.

    Judged on the raw card it is a per-hour formula on a card whose energy is
    not dynamic, credited on the year held, here one day standing for it.
    """
    from datetime import UTC
    from datetime import datetime as dt
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_inputs import CreditYear
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
        VariableRates,
    )
    from custom_components.be_electricity_prices.providers.base import (
        DsoOverlay,
        SupplierSnapshot,
        TaxOverlay,
    )

    def _snap(energy: Any) -> SupplierSnapshot:
        return SupplierSnapshot(
            supplier="cociter",
            contract="cociter_variable",
            energy=energy,
            injection=InjectionRates(current=None, factor=0.97, base=-0.021),
            dsos={
                "ores": DsoOverlay(
                    distribution_single=0.1,
                    transport=0.02,
                    data_management_per_year=0.0,
                )
            },
            taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.002),
            source_url="t://x",
        )

    raw = _snap(VariableRates(current=0.12))
    spliced = _snap(SpotMonthlyRates(factor=0.795, base=0.053))
    entry = SimpleNamespace(data={"solar_regime": "injection"})
    # A midday trough with an export shape that lives in it.
    curve = {
        dt(2026, 4, 15, h, tzinfo=UTC): (0.02 if 10 <= h <= 15 else 0.14)
        for h in range(24)
    }
    weights = {h: (3.0 if 10 <= h <= 15 else 0.1) for h in range(24)}
    avg = sum(curve.values()) / len(curve)
    year = CreditYear(curve, {when: weights[when.hour] for when in curve})

    on_window_mean = _compare_injection_credit(
        spliced,
        entry,  # type: ignore[arg-type]
        curve,
        avg,
        None,
        weights,
    )
    export_weighted = _compare_injection_credit(
        spliced,
        entry,  # type: ignore[arg-type]
        curve,
        avg,
        None,
        weights,
        raw_snapshot=raw,
        credit_year=year,
    )
    assert on_window_mean is not None and export_weighted is not None
    # Weighting by when the panels actually export lands well below the flat
    # window mean, because the export sits in the midday trough. The exact
    # figure depends on the local-hour mapping; the direction and the size of
    # the gap are the point.
    assert export_weighted < on_window_mean
    assert on_window_mean - export_weighted > 0.02
    # And it equals what the shared year-weighting helper computes, so the
    # raw snapshot really did route through that branch.
    from custom_components.be_electricity_prices.compare_weighting import (
        _year_weighted_credit,
    )

    assert spliced.injection is not None
    assert export_weighted == pytest.approx(
        _year_weighted_credit(spliced.injection, year)
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_offers_your_own_contract(hass: HomeAssistant) -> None:
    """The picker used to exclude the user's own contract, on the grounds
    that quoting it against itself is a no-op. It is not: the meter and solar
    steps default to the entry's own settings and can be changed, so picking
    your own contract answers "what would this same contract cost me on a
    bi-hourly meter", or "on the injection tariff instead of compensation".

    Those are the two switches a household can make WITHOUT changing
    supplier, and they were the only comparison the page could not do.
    """
    from custom_components.be_electricity_prices.compare_flow import (
        _compare_contract_schema,
    )

    schema = _compare_contract_schema("eneco", "wallonia", "fixed", "", False)
    options = schema.schema[  # the SelectSelector's option list
        next(k for k in schema.schema if str(k) == "contract")
    ].config["options"]
    ids = [o["value"] for o in options]
    assert "power_fix_one" in ids, ids
    # And an explicit exclusion still works for callers that want one.
    excluded = _compare_contract_schema(
        "eneco", "wallonia", "fixed", "power_fix_one", False
    )
    excluded_ids = [
        o["value"]
        for o in excluded.schema[
            next(k for k in excluded.schema if str(k) == "contract")
        ].config["options"]
    ]
    assert "power_fix_one" not in excluded_ids


def test_the_comparison_chart_keeps_both_rows_for_one_supplier() -> None:
    """The chart took a dict keyed by label, so two sides carrying the same
    label collapsed into ONE row - and into the wrong one, because the second
    value overwrote the first while the first label survived. Comparing two
    contracts from a single supplier did exactly that.
    """
    from custom_components.be_electricity_prices.compare_table import _populate_charts

    base = {
        "current_annual": "1200",
        "compare_annual": "1050",
        "current_ytd": "800",
        "compare_ytd": "700",
        "annual_chart": "",
        "ytd_chart": "",
    }
    same = dict(base)
    _populate_charts(same, current_label="Eneco", compare_label="Eneco")
    rows = same["annual_chart"].splitlines()
    assert len(rows) == 2, same["annual_chart"]
    # Each row carries its OWN value, in order.
    assert "1200" in rows[0]
    assert "1050" in rows[1]

    different = dict(base)
    _populate_charts(different, current_label="Eneco", compare_label="Bolt")
    assert len(different["annual_chart"].splitlines()) == 2


def test_chart_labels_fall_back_to_what_actually_differs() -> None:
    """Supplier name, then contract name, then which side is which. The last
    case is the same contract quoted against itself under a different meter
    or regime, where nothing about the product distinguishes the two."""
    from custom_components.be_electricity_prices.compare_placeholders import (
        _chart_labels,
    )

    own = {"supplier": "eneco", "contract": "power_fix"}
    assert _chart_labels(own, {"supplier": "bolt", "contract": "bolt_fix"}) == (
        "Eneco",
        "Bolt",
    )
    same_supplier = _chart_labels(own, {"supplier": "eneco", "contract": "power_flex"})
    assert same_supplier[0] != same_supplier[1]
    assert "Vast" in same_supplier[0] and "Flex" in same_supplier[1]
    assert _chart_labels(own, dict(own)) == ("Your entry", "Quoted")


def test_a_detached_spot_view_leaves_the_coordinator_untouched() -> None:
    """The compare page fetches into a copy of the coordinator, never into
    the coordinator itself: the next tick persists those caches, so a key
    typed into this dialog could otherwise seed a cache the entry can never
    refresh, and the tick reads them while the page is still fetching."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_inputs import (
        _detached_spot_view,
    )

    hour = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    later = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
    retry = {date(2026, 3, 3): datetime(2026, 3, 4, 10, 0, tzinfo=UTC)}
    coord = SimpleNamespace(
        _historical_spots={hour: 0.10},
        _historical_spot_quarters={hour: [0.1, 0.2, 0.3, 0.4]},
        _complete_spot_days={date(2026, 3, 1)},
        _quarter_grid_days={date(2026, 3, 1)},
        _spot_day_retry_at=dict(retry),
    )
    names = (
        "_historical_spots",
        "_historical_spot_quarters",
        "_complete_spot_days",
        "_quarter_grid_days",
        "_spot_day_retry_at",
    )
    held = {name: getattr(coord, name) for name in names}

    # Merging: the fetch sees what is already cached, and adds to its own copy.
    view = _detached_spot_view(coord, isolate=False)
    assert view._historical_spots == {hour: 0.10}
    assert view._complete_spot_days == {date(2026, 3, 1)}
    view._historical_spots[later] = 0.20
    view._complete_spot_days.add(date(2026, 3, 2))

    # Isolating: the fetch starts empty. Nor a day the coordinator found
    # complete, which the walk would skip without looking at the dicts, nor a
    # day another fetch backed off, nor the grid the entry's own days came on.
    view = _detached_spot_view(coord, isolate=True)
    for name in names:
        assert not getattr(view, name), name
    view._historical_spots[later] = 0.20
    view._quarter_grid_days.add(date(2026, 3, 2))
    view._spot_day_retry_at[date(2026, 3, 2)] = later

    # The coordinator still holds the same objects with the same contents.
    for name in names:
        assert getattr(coord, name) is held[name], name
    assert coord._historical_spots == {hour: 0.10}
    assert coord._historical_spot_quarters == {hour: [0.1, 0.2, 0.3, 0.4]}
    assert coord._complete_spot_days == {date(2026, 3, 1)}
    assert coord._quarter_grid_days == {date(2026, 3, 1)}
    assert coord._spot_day_retry_at == retry


async def test_a_tick_during_the_compare_fetch_reads_the_coordinators_spots() -> None:
    """The page's fetch is a year of ENTSO-E requests, and the coordinator
    tick runs on the same loop meanwhile. Walked on the coordinator, an
    isolated fetch emptied its caches for that whole time, so a tick billed
    current_year_cost without its per-slot feed-in credit, and putting the
    saved copies back afterwards threw away a day the coordinator's own walk
    had added in between."""
    import asyncio

    from custom_components.be_electricity_prices.compare_inputs import (
        _detached_spot_view,
    )

    hour = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    own_hour = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
    fetched_hour = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)

    class _Coord:
        def __init__(self) -> None:
            self._historical_spots: dict[datetime, float] = {hour: 0.10}
            self._historical_spot_quarters: dict[datetime, list[float]] = {}
            self._complete_spot_days: set[date] = set()
            self._quarter_grid_days: set[date] = set()
            self._spot_day_retry_at: dict[date, datetime] = {}
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def _ensure_historical_spots(
            self, start: date, end: date, api_key: str | None = None
        ) -> None:
            self.started.set()
            await self.release.wait()
            self._historical_spots[fetched_hour] = 0.30

    coord = _Coord()
    view = _detached_spot_view(coord, isolate=True)
    fetch = asyncio.ensure_future(
        view._ensure_historical_spots(date(2026, 1, 1), date(2026, 3, 2), "KEY")
    )
    await coord.started.wait()
    # A tick reading the cache mid-fetch, and the coordinator's own walk
    # adding a day.
    assert coord._historical_spots == {hour: 0.10}
    coord._historical_spots[own_hour] = 0.15
    coord.release.set()
    await fetch
    assert view._historical_spots == {fetched_hour: 0.30}
    assert coord._historical_spots == {hour: 0.10, own_hour: 0.15}


def test_compare_pickers_do_not_cross_the_professional_line() -> None:
    """A professional card is published excluding VAT and bands the excise by
    annual volume, so _resolve_snapshot grosses it at the entry's own rate --
    21% against a residential 6% -- while its excise is a fifth of the
    residential one. The row is neither the price the household would pay nor
    a contract it could sign, and only the supplier's own "(pro)" label said
    so."""
    from custom_components.be_electricity_prices.compare_flow import (
        _compare_contract_schema,
        _compare_supplier_options,
    )

    def _offered(professional: bool) -> list[str]:
        out: list[str] = []
        for sup in _compare_supplier_options("flanders", "variable", professional):
            schema = _compare_contract_schema(
                sup["value"], "flanders", "variable", "", professional
            )
            selector = next(iter(schema.schema.values()))
            out += [o["value"] for o in selector.config["options"]]
        return out

    residential = _offered(False)
    professional = _offered(True)

    assert residential and professional
    # The two sides partition the catalogue: nothing is lost, nothing doubled.
    assert not set(residential) & set(professional)
    assert "engie_pro_dynamic" in professional
    assert "engie_pro_dynamic" not in residential
    assert all(not c.startswith("engie_pro_") for c in residential)


@pytest.mark.parametrize("business", [False, True])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_custom_business_entry_is_compared_with_professional_cards(
    hass: HomeAssistant, business: bool
) -> None:
    """The expert custom supplier has no card for the registry to call
    professional, so the tax step's Business contract box says it. Ignored,
    a business was quoted against residential cards only, in the picker and
    in the ranking alike."""
    from custom_components.be_electricity_prices.flow_contracts import (
        _ranking_candidates,
    )
    from custom_components.be_electricity_prices.providers import is_professional

    entry = make_entry(
        supplier="custom",
        contract="custom_dynamic",
        region="flanders",
        dso="fluvius_antwerpen",
        custom_professional=business,
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": "engie"}
    )
    assert result["step_id"] == "compare_contract"
    schema = result["data_schema"]
    assert schema is not None
    selector = next(iter(schema.schema.values()))
    offered = [o["value"] for o in selector.config["options"]]
    assert offered
    assert all(is_professional("engie", c) is business for c in offered)

    ranked = _ranking_candidates(entry.data)
    assert not isinstance(ranked, str)
    _group, candidates = ranked
    assert candidates
    assert all(contract.professional is business for _, contract, _ in candidates)


@pytest.mark.parametrize(("vat", "fee"), [(0.0, 100.0), (0.21, 121.0)])
def test_a_custom_business_entry_sees_a_professional_card_on_its_vat_basis(
    vat: float, fee: float
) -> None:
    """A custom entry is never asked whether it bills VAT: the rate it typed
    says so, 0 for a business that deducts it. A professional card quoted for
    it was grossed by the default answer whatever it typed, so a deducting
    business compared its net bill with the alternatives' gross ones. Its own
    card bills on the rate it typed, as before."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.custom import (
        build_snapshot,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import make_snapshot

    entry = make_entry(
        supplier="custom",
        contract="custom_fixed",
        custom_professional=True,
        custom_vat_rate=vat,
        custom_energy_single=0.12,
    )
    card = make_snapshot(
        supplier="engie",
        contract="engie_pro_easy_variable",
        energy=FixedRates(single=0.10, yearly_fixed_fee=100.0),
    )
    card = replace(card, taxes=replace(card.taxes, vat_rate=0.21))
    resolved = _resolve_snapshot(entry, card)
    assert resolved.energy.yearly_fixed_fee == pytest.approx(fee)
    own = _resolve_snapshot(entry, build_snapshot(entry.data, "wallonia", "ores"))
    assert own.taxes.vat_rate == vat


@pytest.mark.parametrize("vat", [0.0, 0.06])
def test_a_custom_household_sees_ecopower_with_the_vat_it_pays(vat: float) -> None:
    """Ecopower prints a household's prices excluding the VAT it pays. A
    custom household that typed VAT-inclusive figures enters 0 on the tax
    step, as the step tells it to, and had Ecopower's card quoted without VAT
    on both compare pages: only a business that deducts VAT, Business contract
    ticked, is quoted net. The household's own card bills as it did, since a 0
    rate is VAT-inclusive whatever the answer."""
    from custom_components.be_electricity_prices.pricing import compute_breakdown
    from custom_components.be_electricity_prices.providers import ecopower
    from custom_components.be_electricity_prices.providers.custom import (
        build_snapshot,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import fixture_text

    card = ecopower.parse_snapshot(
        fixture_text("ecopower_burgerstroom_nov.pdf", layout=True),
        "test://ecopower-nov",
        "2026-11",
    )
    assert card.taxes.vat_rate == pytest.approx(0.06)
    november = date(2026, 11, 1)
    when = datetime(2026, 11, 18, 12, tzinfo=dt_util.get_time_zone("Europe/Brussels"))
    dso = "fluvius_antwerpen"
    site: dict[str, Any] = {"region": "flanders", "dso": dso, "solar_regime": "none"}

    def quoted(entry: MockConfigEntry) -> tuple[float, float, float]:
        resolved = _resolve_snapshot(
            entry, card, annual_kwh=3500.0, delivery_month=november
        )
        price = compute_breakdown(resolved, dso, "flanders", when, None, "mono")
        fee = resolved.dsos[dso].data_management_per_year
        return price.all_in, fee, resolved.taxes.vat_rate

    ecopower_entry = make_entry(
        supplier="ecopower", contract="ecopower_burgerstroom", **site
    )
    billed = quoted(ecopower_entry)
    assert billed[1] == pytest.approx(card.dsos[dso].data_management_per_year * 1.06)
    household = make_entry(
        supplier="custom",
        contract="custom_fixed",
        custom_vat_rate=vat,
        custom_energy_single=0.30,
        **site,
    )
    assert quoted(household) == pytest.approx(billed)
    business = make_entry(
        supplier="custom",
        contract="custom_fixed",
        custom_vat_rate=0.0,
        custom_professional=True,
        custom_energy_single=0.30,
        **site,
    )
    assert quoted(business) == pytest.approx(
        (billed[0] / 1.06, card.dsos[dso].data_management_per_year, 0.0)
    )

    # The household's own card, resolved as it was when a rate above 0 alone
    # answered the question.
    own = build_snapshot(household.data, "flanders", dso)
    with patch.object(snapshot_resolve, "_include_vat", return_value=vat > 0.0):
        before = _resolve_snapshot(household, own, delivery_month=november)
    assert _resolve_snapshot(household, own, delivery_month=november) == before


def test_compare_supplier_list_drops_a_segment_only_supplier() -> None:
    """A supplier whose only in-region cards are professional must not reach
    the contract picker either, or it renders an empty list."""
    from custom_components.be_electricity_prices.compare_flow import (
        _compare_contract_schema,
        _compare_supplier_options,
    )

    for professional in (False, True):
        for sup in _compare_supplier_options("flanders", "variable", professional):
            schema = _compare_contract_schema(
                sup["value"], "flanders", "variable", "", professional
            )
            selector = next(iter(schema.schema.values()))
            assert selector.config["options"], (sup["value"], professional)


def test_card_caveat_names_the_supplier_whose_card_omits_the_walloon_fee() -> None:
    """A Walloon card that prints no connection-fee row still leaves the
    household paying the fee, so a target carrying that flag bills short and
    ranks cheaper for a reason that is not its offer. The coordinator raises a
    repair issue about it for the user's OWN entry, which says nothing about a
    contract they are being quoted."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_table import _card_caveats

    missing = SimpleNamespace(
        taxes=SimpleNamespace(region_connection_fee_unavailable=True)
    )
    printed = SimpleNamespace(
        taxes=SimpleNamespace(region_connection_fee_unavailable=False)
    )

    notes = _card_caveats(missing, "EnergyVision")
    assert len(notes) == 1
    assert "EnergyVision" in notes[0]
    assert "connection-fee" in notes[0]

    assert _card_caveats(printed, "Eneco") == []
    # A side that failed to fetch carries no snapshot and must not raise.
    assert _card_caveats(None, "Bolt") == []
    assert _card_caveats(SimpleNamespace(), "Bolt") == []


def test_vintage_note_names_the_older_card_only_when_they_differ() -> None:
    """Suppliers agree on the regulated overlays to four decimals while both
    cards were published under the same rules, and diverge by about four times
    that the moment a levy change lands between them. That gap belongs to the
    calendar rather than the offer, so it is disclosed, not corrected."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_table import _vintage_note

    april = SimpleNamespace(
        valid_until=date(2026, 4, 30), publication_label="Avril 2026"
    )
    august = SimpleNamespace(valid_until=date(2026, 8, 31), publication_label="08/2026")
    undated = SimpleNamespace(valid_until=None, publication_label="")

    note = _vintage_note(april, "Engie", august, "energie.be")
    assert "Engie" in note and "energie.be" in note
    assert "Avril 2026" in note
    # Whichever side is older gets named, not whichever side is ours.
    assert _vintage_note(august, "energie.be", april, "Engie").startswith("Engie")

    # Same vintage, or a card that publishes no validity date: nothing to say.
    assert _vintage_note(april, "Engie", april, "Eneco") == ""
    assert _vintage_note(april, "Engie", undated, "Bolt") == ""
    assert _vintage_note(undated, "Bolt", april, "Engie") == ""
    assert _vintage_note(None, "Bolt", april, "Engie") == ""


def test_a_side_priced_off_the_day_ahead_says_what_its_year_holds() -> None:
    """A dynamic card's year is quoted on the past year of day-ahead held, or
    short of one on the day or two the page holds, and a month-indexed one on
    the month so far, so the note says which; a card with a price of its own
    says nothing."""
    from custom_components.be_electricity_prices.compare_table import (
        _day_ahead_note,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        FixedRates,
        SpotMonthlyRates,
    )
    from tests import make_snapshot

    def card(energy: Any) -> Any:
        return make_snapshot(energy=energy)

    dynamic = _day_ahead_note(card(DynamicRates(factor=1.1, base=0.01)), "Engie")
    assert dynamic.startswith("Engie's yearly figure prices the whole year")
    assert "today and, once published, tomorrow" in dynamic
    assert "full year" in dynamic
    held = _day_ahead_note(
        card(DynamicRates(factor=1.1, base=0.01)), "Engie", year=True
    )
    assert "past year's day-ahead prices" in held and "moves" not in held
    monthly = _day_ahead_note(card(SpotMonthlyRates(factor=1.0, base=0.01)), "Frank")
    assert "this month's day-ahead index so far" in monthly
    quarter = SpotMonthlyRates(factor=1.0, base=0.01, quarter_indexed=True)
    assert "this quarter's" in _day_ahead_note(card(quarter), "Bolt")
    assert _day_ahead_note(card(FixedRates(single=0.2)), "Eneco") == ""
    assert _day_ahead_note(None, "Bolt") == ""


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_dynamic_quote_says_its_year_holds_the_day_ahead_in_front_of_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Engie Dynamic quoted against a fixed card: its yearly bill holds the
    day-ahead the page has for twelve months, 72 EUR over the fixed card on a
    day at November 2026's level and 521 under it on one at April's, and the
    page printed it as the year's bill with nothing beside it. The fixed side
    says nothing."""
    from custom_components.be_electricity_prices.providers import engie
    from tests import fixture_text

    freezer.move_to("2026-12-01 13:00:00+01:00")
    target = engie.parse_snapshot(
        "engie_dynamic", {"wallonia": fixture_text("engie_dynamic_w.pdf")}
    )
    entry = make_entry(solar_regime="none", api_key="k")
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    start = dt_util.start_of_local_day().astimezone(UTC)
    coord._spot_cache = {start + timedelta(hours=h): 0.2329 for h in range(48)}
    entry.runtime_data = coord
    p = await _compare_placeholders(
        hass,
        entry,
        supplier="engie",
        contract="engie_dynamic",
        target_snapshot=target,
        meter="dynamic",
    )
    assert p["compare_annual"] != "-"
    note = p["card_note"]
    assert note.startswith("Note: ")
    assert "Engie's yearly figure prices the whole year at the day-ahead" in note
    assert "Eneco's yearly figure" not in note


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_dynamic_quote_prices_its_year_on_the_past_year_held(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With a full year of day-ahead and of hourly consumption held, the
    one-off quote prices a dynamic card on that year, so its yearly figure is
    the same on a day at November 2026's level as on one at April's, where it
    was 593 EUR apart; the note says so. The ranking keeps the window, the
    period its month-indexed rows are priced on."""
    import json

    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from custom_components.be_electricity_prices.providers import engie
    from tests import FIXTURES, fixture_text

    freezer.move_to("2026-12-01 13:00:00+01:00")
    blob = json.loads(
        (FIXTURES / "elegant_index_rates_epexdamrek_2026-12-02.json").read_text()
    )
    means = {
        (int(r["startDate"][:4]), int(r["startDate"][5:7])): r["price"] / 1000.0
        for r in blob[0]["result"]["data"]["rates"]
    }
    target = engie.parse_snapshot(
        "engie_dynamic", {"wallonia": fixture_text("engie_dynamic_w.pdf")}
    )
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    history = {}
    for h in range(1, 367 * 24):
        local = dt_util.as_local(now - timedelta(hours=h))
        # This morning's hours at November's level, as the window's first.
        history[now - timedelta(hours=h)] = means.get(
            (local.year, local.month), means[(2026, 11)]
        )

    async def drawn(_hass: Any, _entry: Any, start: Any, end: Any, **kw: Any) -> Any:
        if kw.get("side", "consumption") != "consumption":
            return None
        return {when: 0.4 for when in history}

    figures = []
    for level in (means[(2026, 11)], means[(2026, 4)]):
        entry = make_entry(solar_regime="none", api_key="k")
        entry.add_to_hass(hass)
        coord = _real_coordinator(
            hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
        )
        coord._historical_spots = dict(history)
        start = dt_util.start_of_local_day().astimezone(UTC)
        coord._spot_cache = {start + timedelta(hours=h): level for h in range(48)}
        entry.runtime_data = coord
        with patch.object(compare_household, "_measured_hourly", drawn):
            p = await _compare_placeholders(
                hass,
                entry,
                supplier="engie",
                contract="engie_dynamic",
                target_snapshot=target,
                meter="dynamic",
            )
            ranking = await _SweepEngine(hass, entry, {})._resolve_household(
                coord, candidates=[("engie", "engie_dynamic", False)]
            )
        assert ranking.year_spot is None
        figures.append((p["compare_annual"], p["card_note"]))
        await hass.config_entries.async_remove(entry.entry_id)
    assert figures[0][0] == figures[1][0] != "-"
    assert all("past year's day-ahead prices" in note for _, note in figures)


def test_vintage_note_prints_no_stamp_when_the_older_card_has_no_label() -> None:
    """publication_label is free text off the card ('Avril 2026', 'augustus
    2026', '04/2026') and does not sort, so it is only ever printed. Four of
    the twelve Flemish cards leave valid_until unset and some leave the label
    empty too, and neither may render as an empty bracket."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_table import _vintage_note

    older = SimpleNamespace(valid_until=date(2026, 4, 30), publication_label="")
    newer = SimpleNamespace(valid_until=date(2026, 8, 31), publication_label="08/2026")
    note = _vintage_note(older, "Bolt", newer, "Engie")
    assert note.startswith("Bolt's card is older")
    assert "()" not in note


def test_month_indexed_side_is_labelled_as_last_months_index() -> None:
    """A card whose rate IS the delivery month's index prints one computed
    from the PREVIOUS month's and says so: 8,1% under in May and 15,4% over in
    February on the 2026 cards' energy leg. Only the entry's own side is ever
    re-resolved against the current month, and _cohort_energy_leg returns None
    for any other contract by design, so a candidate is quoted a month stale
    against a baseline that is not."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_table import _card_caveats
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    taxes = SimpleNamespace(region_connection_fee_unavailable=False)
    stale = SimpleNamespace(energy=SimpleNamespace(month_indexed=True), taxes=taxes)
    notes = _card_caveats(stale, "OCTA+")
    assert len(notes) == 1
    assert "OCTA+" in notes[0] and "an earlier month's index" in notes[0]

    # A leg the cohort splice refreshed comes back as SpotMonthlyRates, which
    # carries no month_indexed field at all; that is what keeps the label
    # off the side that did get the current month's mean.
    assert "month_indexed" not in SpotMonthlyRates.__dataclass_fields__
    refreshed = SimpleNamespace(
        energy=SpotMonthlyRates(factor=1.0, base=0.0), taxes=taxes
    )
    assert _card_caveats(refreshed, "Cociter") == []

    # A fixed card is not indexed on anything.
    flat = SimpleNamespace(energy=SimpleNamespace(), taxes=taxes)
    assert _card_caveats(flat, "Ecofix") == []


def test_spp_opt_in_does_not_reach_a_foreign_card() -> None:
    """_spp_weighting_enabled has two ways in: the CARD indexes injection on
    Belpex_SPP, or the expert custom monthly contract opted in by hand. The
    second reads the ENTRY and never looks at the snapshot, so asking it about
    a TARGET answered for the household instead of for the card.

    A custom monthly entry with the opt-in then re-priced every candidate's
    formula against Belpex_SPP, including cards naming a different index. On a
    real Eneco Power Fix shape the credit went from the card's printed 0,0476
    to -0,02296 EUR/kWh -- a sign flip, about 212 EUR a year at 3000 kWh
    exported."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices import const
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _injection_is_spp_indexed,
        _spp_weighting_enabled,
    )

    entry = SimpleNamespace(
        data={
            const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
            const.CONF_SUPPLIER: const.SUPPLIER_CUSTOM,
            const.CONF_CONTRACT: const.CUSTOM_CONTRACT_MONTHLY,
            const.CONF_CUSTOM_INJECTION_SPP_WEIGHTED: True,
            const.CONF_CUSTOM_INJECTION_MODE: const.CUSTOM_INJECTION_MODE_FORMULA,
        }
    )
    foreign = SimpleNamespace(
        energy=FixedRates(single=0.16),
        injection=InjectionRates(
            factor=0.84,
            base=-0.028,
            current=0.0476,
            month_indexed=True,
            spp_indexed=False,
        ),
    )

    # The entry-side predicate still says yes about a card that is not ours,
    # which is exactly why the target side must not consult it.
    assert _spp_weighting_enabled(entry, foreign) is True  # type: ignore[arg-type]
    # The card-side predicate, which the target side uses instead, says no.
    assert _injection_is_spp_indexed(foreign) is False  # type: ignore[arg-type]

    # And it still says yes for a card that really is SPP-indexed, so the
    # narrowing does not cost a legitimate target its resolution.
    spp_card = SimpleNamespace(
        energy=FixedRates(single=0.16),
        injection=InjectionRates(
            factor=0.84, base=-0.028, current=0.0476, spp_indexed=True
        ),
    )
    assert _injection_is_spp_indexed(spp_card) is True  # type: ignore[arg-type]


def test_spp_month_mean_would_invert_a_foreign_credit() -> None:
    """Why the gate matters: _compare_injection_credit is not itself gated on
    inj.spp_indexed, deliberately, because the custom supplier's answer lives
    on the entry rather than on any card. So whatever month mean the caller
    hands it is what the formula resolves against, and handing a card the
    SOLAR-weighted mean when it names the plain one turns its credit
    negative. The gate that keeps them apart is in the caller."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices import const
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    foreign = make_snapshot(
        energy=FixedRates(single=0.16),
        injection=InjectionRates(
            factor=0.84,
            base=-0.028,
            current=0.0476,
            month_indexed=True,
            spp_indexed=False,
        ),
    )
    # The household this actually bites: a custom monthly entry on the
    # injection regime that ticked the SPP box for its OWN formula.
    entry = SimpleNamespace(
        data={
            const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
            const.CONF_SUPPLIER: const.SUPPLIER_CUSTOM,
            const.CONF_CONTRACT: const.CUSTOM_CONTRACT_MONTHLY,
            const.CONF_CUSTOM_INJECTION_SPP_WEIGHTED: True,
            const.CONF_CUSTOM_INJECTION_MODE: const.CUSTOM_INJECTION_MODE_FORMULA,
        }
    )

    printed = _compare_injection_credit(foreign, entry, {}, 0.0950, None)
    assert printed == pytest.approx(0.0476)

    leaked = _compare_injection_credit(foreign, entry, {}, 0.0950, 0.0060)
    assert leaked == pytest.approx(0.84 * 0.0060 - 0.028)
    assert printed is not None and leaked is not None
    assert leaked < 0 < printed


def test_kind_group_is_total_over_tariff_kind() -> None:
    """KIND_GROUP must answer for every kind the registry can produce. A kind
    missing from it is not a wrong group, it is a household whose own contract
    belongs to no group and whose ranking page cannot be built at all, so this
    fails at the moment a new kind is added rather than in a user's dialog."""
    from typing import get_args

    from custom_components.be_electricity_prices.const import KIND_GROUP
    from custom_components.be_electricity_prices.providers._rates import TariffKind

    assert set(KIND_GROUP) == set(get_args(TariffKind))
    # Every registered contract resolves, which is the same claim from the
    # other end: a kind reachable from the catalogue but absent here.
    from custom_components.be_electricity_prices.providers import all_extractors

    for ext in all_extractors():
        for contract in ext.contracts:
            assert contract.kind in KIND_GROUP, (ext.id, contract.id, contract.kind)


def test_sweep_candidate_counts_per_cell() -> None:
    """The 18 (region, group, segment) cells, pinned as data.

    Not a tautology against the registry: these are the numbers the ranking's
    cost model and its empty-page handling were designed around, so a new
    supplier or a withdrawn product that moves a cell should surface here and
    be re-costed deliberately rather than silently changing what a sweep does.
    """
    from custom_components.be_electricity_prices.flow_contracts import _sweep_candidates

    expected = {
        # Trevion adds one fixed card and five dynamic/monthly-indexed cards,
        # all residential and Flanders-only. Aspiravi Eco Plus Flex adds one
        # more, a month-indexed variable card that reads in about 1,3 s, and
        # Elegant three, two month-indexed variable cards and a fixed one
        # that read in about 1,6 s each.
        # Eneco Zon & Wind Fix One adds one fixed card in each of Flanders
        # and Wallonia, read in the same listing fetch as Vast, and OCTA+'s
        # October 2026 range adds five in each region, at the 2,2 s an OCTA+
        # card already costs, and takes out the four it replaced. Mega's
        # Off-peak Fixed and Flex, withdrawn on 30 October 2026, come out of
        # each region's static cell, and Eneco Zon & Wind Vast, withdrawn the
        # same day, out of Flanders' and Wallonia's. The professional
        # Off-peak Fixed, withdrawn on 1 November 2026, comes out of each
        # region's professional static cell. EnergyVision's November 2026
        # range adds its 5-year fixed card in Flanders and Wallonia and its
        # 3-year one in Wallonia, and takes out the Walloon 1-year card it
        # withdrew. The three read in the time its older 3-year card took,
        # well inside the supplier's 9,1 s reservation. Belvus adds Flex
        # Online and Smart Plus, two month-indexed variable cards that read
        # in about 0,3 s each. TotalEnergies' five professional products add
        # five to each region's professional static cell. Wase Wind adds
        # Vast-variabel, a month-indexed card that reads in about 0,7 s, and
        # Vast, a fixed card sold from 2027 that reads in about 0,8 s.
        # Engie's pro Direct Online adds one to each region's professional
        # static cell, at the 0,3 s an Engie card costs. TotalEnergies'
        # myDrive, withdrawn on 1 December 2026, comes out of each region's
        # static cell, and Impact, withdrawn the same day, out of Wallonia's.
        # Engie Empty House, sold where nobody is domiciled, comes out of each
        # region's residential static cell for a household that is.
        ("flanders", "static", False): 60,
        ("flanders", "static", True): 26,
        # 26 before EnergyVision's tiered range: GS1800V, GSVI3 and GSLP all
        # settle on a monthly index once their tranche is spent, so they land
        # in the spot cell rather than the static one. Re-costed with them:
        # they parse in 6,4 to 8,2 s against the older pair's 4,3 to 5,2, so
        # the supplier's reservation moved from 5,7 s to 9,1.
        # Every spot cell gained three residential and three professional rows
        # when Bolt's Plenty, Online and Plenty Online cards each got their
        # dynamic settlement, in all three regions. Cheap to re-cost: a
        # sibling reads the same document as the variable contract beside it,
        # so the pair is one download and one parse. Trevion's FlexiO Max
        # adds one more, a monthly card like Groene Stroom Flex, and takes
        # out the LifePowr it replaced. Frank's Dynamisch Plus adds one more
        # residential tier at the 28,4 s the other five already cost, so it
        # sorts with them at the tail of the sweep. Its Dynamisch VT tier,
        # withdrawn on 1 November 2026, comes out. Its five Variabel tiers
        # sold add five monthly cards at the same 28,4 s, VT's twin withdrawn
        # with it. Dots Energy adds its two dynamic cards, which read in
        # about 1,5 s each, and Belvus Dynamisch one more at about 0,5 s.
        # Wase Wind adds Vol dynamisch and Vast-dynamisch at about 0,7 s.
        # EnergyVision's Goedkope groene stroom adds one more tiered card,
        # inside the supplier's 9,1 s reservation. Wase Wind's Vol dynamisch
        # energiedelen adds one more, two cards read in about 3,6 s, so the
        # supplier's reservation moved from 0,9 s to 4,0. EnergyVision's
        # Goedkope groene stroom comes out again, supplied to its existing
        # customers alone.
        ("flanders", "spot", False): 48,
        ("flanders", "spot", True): 6,
        # TotalEnergies' myComfort Smart and Smart Fixe add two to each
        # region's residential slot cell, at the 12,8 s its cards already cost.
        ("flanders", "slot", False): 4,
        ("flanders", "slot", True): 1,
        ("wallonia", "static", False): 48,
        ("wallonia", "static", True): 26,
        # 13 before EnergyVision's 1.800 kWh contract gained Wallonia, on
        # the French publication of the same card. Monthly-indexed, so the
        # spot cell. 14 before Eneco Zon & Wind Dynamisch was sold in
        # Wallonia from its October 2026 card, read in the same listing fetch
        # as Eneco's other Walloon cards.
        ("wallonia", "spot", False): 15,
        ("wallonia", "spot", True): 6,
        # Two more for the Impact twins of OCTA+'s Boost Fix and Eco Boost Fix,
        # one fewer for the Fixed Impact they replaced.
        ("wallonia", "slot", False): 8,
        ("wallonia", "slot", True): 1,
        ("brussels", "static", False): 25,
        ("brussels", "static", True): 26,
        # 7 before EnergyVision's 1.800 kWh contract gained Brussels, where
        # it is published as Brusol on another site, and 8 before Brusol's
        # own Groene stroom joined it. Both settle on a monthly index, so
        # they land in the spot cell. No re-costing: the supplier's 9,1 s
        # reservation already covers its slowest card and neither of these
        # is it. The 1.800 kWh contract comes out again: its Brussels card is
        # sold to homes already carrying EnergyVision or Brusol panels alone.
        ("brussels", "spot", False): 8,
        ("brussels", "spot", True): 6,
        ("brussels", "slot", False): 3,
        ("brussels", "slot", True): 1,
    }
    actual = {
        (region, group, professional): len(
            _sweep_candidates(region, group, professional, "")
        )
        for region in ("flanders", "wallonia", "brussels")
        for group in ("static", "spot", "slot")
        for professional in (False, True)
    }
    assert actual == expected


def test_the_ranking_leaves_out_what_the_household_cannot_sign() -> None:
    """The EnergyVision 1.800 kWh card of Brussels is for homes that already
    carry its panels, and it was the cheapest row of both Brussels households
    tried, so the saving published was one most could not have. Engie Empty
    House is for a connection nobody lives at."""
    from custom_components.be_electricity_prices.flow_contracts import (
        _ranking_candidates,
        _sweep_candidates,
    )

    def ids(region: str, group: str, **answers: bool) -> set[str]:
        return {
            c.id for _s, c, _q in _sweep_candidates(region, group, False, "", **answers)
        }

    assert "energyvision_tiered_1800" not in ids("brussels", "spot")
    assert "energyvision_tiered_1800" in ids("wallonia", "spot") & ids(
        "flanders", "spot"
    )
    assert "energyvision_goedkope_groene_stroom" not in ids("flanders", "spot")
    assert "engie_empty_house" not in ids("flanders", "static")
    assert "engie_empty_house" in ids("flanders", "static", domiciled=False)

    for domiciled in (True, False):
        ranked = _ranking_candidates(
            {
                "supplier": "eneco",
                "contract": "power_flex",
                "region": "flanders",
                "domiciled": domiciled,
            }
        )
        assert not isinstance(ranked, str)
        listed = {c.id for _s, c, _q in ranked[1]}
        assert ("engie_empty_house" in listed) is not domiciled


def test_sweep_candidates_apply_every_condition() -> None:
    """Region per contract, segment, group, no custom supplier, no supplier on
    its way out, and the household's own contract dropped."""
    from custom_components.be_electricity_prices.const import (
        KIND_GROUP,
        SUPPLIER_CUSTOM,
    )
    from custom_components.be_electricity_prices.flow_contracts import _sweep_candidates
    from custom_components.be_electricity_prices.providers import effective_kind

    rows = _sweep_candidates("flanders", "static", False, "power_fix")
    ids = {contract.id for _supplier, contract, _q in rows}

    assert "power_fix" not in ids, "own contract must not be a candidate"
    assert all(sup != SUPPLIER_CUSTOM for sup, _c, _q in rows)
    # DATS 24's one product is withdrawn, so nobody can be quoted into it.
    assert all(sup != "dats24" for sup, _c, _q in rows)
    for sup, contract, quarter_hourly in rows:
        assert "flanders" in contract.regions
        assert contract.professional is False
        # The GROUP follows the settlement, not the registered kind: a Bolt
        # variable card is static unticked and spot ticked, and listing it in
        # the wrong cell would rank a quarter-hourly bill against monthly ones.
        assert (
            KIND_GROUP[effective_kind(sup, contract.id, quarter_hourly=quarter_hourly)]
            == "static"
        )


def test_contract_group_is_empty_for_a_contract_that_left_the_catalogue() -> None:
    """_contract_kind returns '' for a stored contract no longer published, so
    the meter step can still render. That empty string has no group, and the
    ranking page must be told so rather than raising out of a lookup or
    inventing a group the household is not on."""
    from custom_components.be_electricity_prices.flow_contracts import _contract_group

    assert _contract_group("eneco", "power_fix") == "static"
    assert _contract_group("engie", "engie_dynamic") == "spot"
    assert _contract_group("engie", "engie_empower_flextime") == "slot"
    assert _contract_group("eneco", "a_product_eneco_withdrew") == ""
    assert _contract_group("no_such_supplier", "whatever") == ""
    # A stale contract stays groupless whatever the stored settlement says.
    assert (
        _contract_group("eneco", "a_product_eneco_withdrew", quarter_hourly=True) == ""
    )


def test_a_row_is_named_for_the_settlement_it_was_priced_on() -> None:
    """Two rows off one document have to be tellable apart.

    The household's own row shares the helper, so a ticked Bolt entry is not
    listed under a bare name while the alternatives beside it carry the
    marker. Marked on exactly the condition the sweep expands on, so a marker
    always separates two rows that can appear together: Frank's settlement
    leaves its kind alone, is never expanded, and its annual figure is the
    hourly one either way, so marking it would advertise a difference this
    column does not carry.
    """
    from custom_components.be_electricity_prices.compare_inputs import _candidate_label

    assert _candidate_label("bolt", "bolt_plenty", False) == "Bolt Plenty Variable"
    assert (
        _candidate_label("bolt", "bolt_plenty", True)
        == "Bolt Plenty Variable (quarter-hourly)"
    )
    assert _candidate_label("frank", "frank_dynamic", True) == "Frank Energie Dynamisch"
    # A contract with no settlement box cannot be marked by a stray answer.
    assert _candidate_label("bolt", "bolt_fix", True) == "Bolt Fixe (1 year)"

    # And every label in a cell stays distinct, which the label -> candidate
    # map the year-to-date pass reads back through depends on.
    from custom_components.be_electricity_prices.flow_contracts import _sweep_candidates

    for group in ("static", "spot", "slot"):
        labels = [
            _candidate_label(sup, c.id, q)
            for sup, c, q in _sweep_candidates("flanders", group, False, "")
        ]
        assert len(labels) == len(set(labels)), group


def test_the_settlement_decides_which_cell_the_household_is_ranked_in() -> None:
    """The ranking only ranks within one KIND_GROUP, and on Bolt the
    settlement is what puts the household in a group.

    Read off the registered kind alone, a quarter-hourly Bolt household landed
    in the static cell: their own row is priced from the coordinator and so is
    a real quarter-hourly bill, measured against a table of monthly contracts
    and none of the dynamic ones they could actually move to.
    """
    from custom_components.be_electricity_prices.flow_contracts import (
        _contract_group,
        _sweep_candidates,
    )
    from custom_components.be_electricity_prices.providers import effective_kind

    assert _contract_group("bolt", "bolt_plenty") == "static"
    assert _contract_group("bolt", "bolt_plenty", quarter_hourly=True) == "spot"
    # Frank settles on both sides as a dynamic contract, so its answer moves
    # the grid and not the cell.
    assert _contract_group("frank", "frank_dynamic") == "spot"
    assert _contract_group("frank", "frank_dynamic", quarter_hourly=True) == "spot"

    # And the cell it now lands in is one it can actually be ranked against.
    cell = _sweep_candidates("flanders", "spot", False, "bolt_plenty")
    assert cell, "the spot cell must not be empty for a quarter-hourly household"
    assert all(
        effective_kind(sup, c.id, quarter_hourly=q) in ("dynamic", "spot_monthly")
        for sup, c, q in cell
    )


def test_typed_volumes_follow_the_solar_note_as_a_sentence() -> None:
    from custom_components.be_electricity_prices.compare_table import _whatif_note

    def note(base: str) -> str:
        return _whatif_note(
            base,
            stored_regime="injection",
            regime="injection",
            baseline_eur=None,
            whatif_eur=None,
            volumes_typed=True,
        )

    assert note("2500 kWh credited").startswith("2500 kWh credited. Yearly volumes")
    assert note("").startswith("Yearly volumes entered by hand")


async def _answer_direct_debit(
    hass: HomeAssistant, result: Any, direct_debit: bool = False
) -> Any:
    """Answer the compare direct-debit question when the flow asks it.

    A target card that rewards a direct-debit payer asks when the entry
    holds no answer; every other walk passes straight through.
    """
    if result["step_id"] == "compare_direct_debit":
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"direct_debit": direct_debit}
        )
    return result


async def _compare_placeholders(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    supplier: str,
    contract: str,
    target_snapshot: Any,
    meter: str | None = "mono",
    api_key: str | None = None,
    solar_regime: str | None = None,
    direct_debit: bool = False,
    quarter_hourly: bool | None = None,
    fetch_error: Exception | None = None,
) -> dict[str, str]:
    """Drive the 1:1 compare branch to its result step and return every
    placeholder it produced.

    The whole dict, not a chosen field: this is the net under the split of
    _build_compare_placeholders, and a refactor that silently drops or
    reshapes a token is exactly what a per-field assertion misses.

    ``fetch_error`` is raised by the target's fetch in place of returning
    ``target_snapshot``. ``quarter_hourly`` is the settlement asked for, the
    entry's own where None.
    """
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    fetch = (
        AsyncMock(side_effect=fetch_error)
        if fetch_error is not None
        else AsyncMock(return_value=target_snapshot)
    )
    fake = replace(EXTRACTORS[supplier], fetch=fetch, probe=None)
    with patch.dict(EXTRACTORS, {supplier: fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": supplier}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": contract}
        )
        if result["step_id"] == "compare_settlement":
            if quarter_hourly is None:
                quarter_hourly = bool(entry.data.get("quarter_hourly", False))
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"quarter_hourly": quarter_hourly}
            )
        result = await _answer_direct_debit(hass, result, direct_debit)
        if result["step_id"] == "compare_meter":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"meter": meter}
            )
        if result["step_id"] == "compare_solar":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"],
                {
                    "solar_regime": solar_regime
                    or entry.data.get("solar_regime", "none")
                },
            )
        if result["step_id"] == "compare_api_key":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"api_key": api_key or "test-token"}
            )
        assert result["step_id"] == "compare_result", result["step_id"]
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        return dict(placeholders)


# Golden characterization of _build_compare_placeholders, captured on the tree
# BEFORE the household/target split. Every token is asserted, not a chosen few:
# the fifty-odd sibling compare tests each check one or two, which is exactly
# what lets a refactor move money without any of them noticing. Written first
# so it is a net rather than a rationalization; if a value here has to change,
# the change belongs in its own commit with its own reason.
_GOLDEN_BASE = {
    "annual_chart": "  Eneco   ████████████████████ 1273 EUR\n  Cociter ███████████████████░ 1203 EUR",
    "annual_kwh": "3500",
    "card_note": "",
    "compare_annual": "1202.75",
    "compare_contract": "Cociter Tarif Variable",
    "compare_per_kwh": "0.3265",
    "compare_supplier": "Cociter",
    "compare_ytd": "19.56",
    "consumption_source": "default 3500 kWh - wire a kWh sensor for a measured estimate",
    "current_annual": "1272.75",
    "current_contract": "Eneco Zon & Wind Vast",
    "current_per_kwh": "0.3465",
    "current_supplier": "Eneco",
    "current_ytd": "19.56",
    "delta_annual": "-70.00",
    "delta_ytd": "+0.00",
    "error": "",
    "solar_note": "",
    "ytd_chart": "  Eneco   ████████████████████ 20 EUR\n  Cociter ████████████████████ 20 EUR",
    "ytd_from": "01/01/2026",
    "ytd_injection_kwh": "-",
    "ytd_kwh": "-",
}

_GOLDEN_DYNAMIC_TARGET = {
    "annual_chart": "",
    "annual_kwh": "3500",
    "card_note": "",
    "compare_annual": "-",
    "compare_contract": "Cociter Tarif Dynamique",
    "compare_per_kwh": "-",
    "compare_supplier": "Cociter",
    "compare_ytd": "-",
    "consumption_source": "default 3500 kWh - wire a kWh sensor for a measured estimate",
    "current_annual": "1272.75",
    "current_contract": "Eneco Zon & Wind Vast",
    "current_per_kwh": "0.3465",
    "current_supplier": "Eneco",
    "current_ytd": "-",
    "delta_annual": "-",
    "delta_ytd": "-",
    "error": "no day-ahead price was available for the alternative, which is "
    "billed at it: enter an ENTSO-E token, tick the box to go without one, or try "
    "again later",
    "solar_note": "",
    "ytd_chart": "",
    "ytd_from": "01/01/2026",
    "ytd_injection_kwh": "-",
    "ytd_kwh": "-",
}

_GOLDEN_METER_OVERRIDE = {
    "annual_chart": "  Eneco   ████████████████████ 1273 EUR\n  Cociter ███████████████████░ 1203 EUR",
    "annual_kwh": "3500",
    "card_note": "",
    "compare_annual": "1202.75",
    "compare_contract": "Cociter Tarif Variable",
    "compare_per_kwh": "0.3265",
    "compare_supplier": "Cociter",
    "compare_ytd": "19.56",
    "consumption_source": "default 3500 kWh - wire a kWh sensor for a measured estimate",
    "current_annual": "1272.75",
    "current_contract": "Eneco Zon & Wind Vast",
    "current_per_kwh": "0.3465",
    "current_supplier": "Eneco",
    "current_ytd": "19.56",
    "delta_annual": "-70.00",
    "delta_ytd": "+0.00",
    "error": "",
    "solar_note": "",
    "ytd_chart": "  Eneco   ████████████████████ 20 EUR\n  Cociter ████████████████████ 20 EUR",
    "ytd_from": "01/01/2026",
    "ytd_injection_kwh": "-",
    "ytd_kwh": "-",
}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_golden_placeholders_static_target(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The ordinary quote: static contract against static contract."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    assert (
        await _compare_placeholders(
            hass,
            entry,
            supplier="cociter",
            contract="cociter_variable",
            target_snapshot=_stub_snapshot("cociter", "cociter_variable", 0.16),
        )
        == _GOLDEN_BASE
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_golden_placeholders_meter_override(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The target quoted on a meter the household is not on. Same money here,
    because the stub card prints one rate and a bi meter splits nothing, but a
    distinct path: the override reaches the target and must not leak onto the
    household side."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    assert (
        await _compare_placeholders(
            hass,
            entry,
            supplier="cociter",
            contract="cociter_variable",
            target_snapshot=_stub_snapshot("cociter", "cociter_variable", 0.16),
            meter="bi",
        )
        == _GOLDEN_METER_OVERRIDE
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_golden_placeholders_dynamic_target_degrades(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A spot-priced target with no spot data reachable. The page keeps the
    household's own figures and says so in `error` rather than printing a
    number it cannot stand behind; the charts go empty rather than one-sided."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from custom_components.be_electricity_prices.providers._rates import DynamicRates
    from tests import make_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    target = make_snapshot(
        supplier="cociter",
        contract="cociter_dynamic",
        energy=DynamicRates(factor=1.0, base=0.02),
        source_url="test://stub",
        publication_label="april 2026",
    )
    assert (
        await _compare_placeholders(
            hass,
            entry,
            supplier="cociter",
            contract="cociter_dynamic",
            target_snapshot=target,
        )
        == _GOLDEN_DYNAMIC_TARGET
    )


def test_golden_dicts_cover_every_template_token() -> None:
    """The golden dicts are only a net if they span the template. A token
    added to strings.json without a default lands here first."""
    import json
    import string
    from pathlib import Path

    desc = json.loads(
        Path("custom_components/be_electricity_prices/strings.json").read_text(
            encoding="utf-8"
        )
    )["options"]["step"]["compare_result"]["description"]
    tokens = {f for _lit, f, _spec, _conv in string.Formatter().parse(desc) if f}
    for golden in (
        _GOLDEN_BASE,
        _GOLDEN_DYNAMIC_TARGET,
        _GOLDEN_METER_OVERRIDE,
    ):
        assert set(golden) == tokens


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_quote_always_asks_for_a_fresh_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The one-off quote goes through the shared policy but does not adopt
    from it.

    Three compare targets publish no probe (Engie, Luminus, energie.be), so a
    cached row would quote them off a card up to a day old where this page
    always downloaded. What going through the policy buys instead is the
    per-key lock and the write into the shared cache, so a coordinator can
    adopt what the dialog fetched."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_snapshots,
    )

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    target = _stub_snapshot("cociter", "cociter_variable", 0.16)
    fetch = AsyncMock(return_value=target)
    fake = replace(EXTRACTORS["cociter"], fetch=fetch, probe=None)

    async def _open() -> dict[str, str]:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        if result["step_id"] == "compare_meter":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"meter": "mono"}
            )
        assert result["step_id"] == "compare_result"
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        return dict(placeholders)

    with patch.dict(EXTRACTORS, {"cociter": fake}):
        first = await _open()
        assert fetch.await_count == 1
        second = await _open()

    # Fresh every open, as it was before the page went through the policy.
    assert fetch.await_count == 2
    assert second["compare_annual"] == first["compare_annual"]
    assert second["error"] == ""
    # But what it fetched IS left where a coordinator can adopt it.
    assert ("cociter", "cociter_variable", "wallonia") in _shared_snapshots(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_failed_compare_quote_does_not_poison_the_shared_caches(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A read-only dialog must not write the shared negative cache.

    That row exists so sibling coordinators back off instead of refiring a
    request the supplier just refused, and its third field is the consecutive-
    failure count the "could not reach the supplier" card is thresholded on.
    A dialog writing it cancels a real entry's due download for five minutes
    and raises that card a failure early - on a single-entry install too,
    because the picker offers the household its own supplier."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers.base import ExtractorError
    from custom_components.be_electricity_prices.snapshot_store import (
        _shared_failed_fetches,
    )

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    fake = replace(
        EXTRACTORS["cociter"],
        fetch=AsyncMock(side_effect=ExtractorError("supplier said no")),
        probe=None,
    )
    with patch.dict(EXTRACTORS, {"cociter": fake}):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "cociter"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "cociter_variable"}
        )
        if result["step_id"] == "compare_meter":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"meter": "mono"}
            )

    placeholders = result["description_placeholders"]
    assert placeholders is not None
    # The page says so...
    assert "supplier said no" in placeholders["error"]
    # ...and leaves nothing behind for the coordinators to trip over.
    assert _shared_failed_fetches(hass) == {}


def test_row_label_dedupes_the_supplier() -> None:
    """Some suppliers put their own name in the product and some do not, so
    joining unconditionally reads as "Eneco Eneco Zon & Wind Vast" for half
    the table.

    No truncation any more: the name used to be elided to a fixed width so
    columns lined up inside a code fence, which cost exactly the tails these
    names disambiguate on - Agilior Online GREEN against Agilior Online."""
    from custom_components.be_electricity_prices.compare_table import _row_label

    assert _row_label("Eneco", "Eneco Zon & Wind Vast") == "Eneco Zon & Wind Vast"
    assert _row_label("Bolt", "Fix") == "Bolt Fix"
    long = _row_label("Energy Knights", "Energy Knights Essentia Online Green")
    assert long == "Energy Knights Essentia Online Green"
    assert "…" not in long


def _ranked(table: str) -> list[tuple[str, float]]:
    """(label, annual) for each numbered row of a rendered ranking."""
    import re as _re

    out: list[tuple[str, float]] = []
    for line in table.splitlines():
        m = _re.match(r"\d+\. ([\d  ,]+) EUR - (.+?)(?: ·|$| `)", line)
        if m:
            out.append(
                (m.group(2), float(m.group(1).replace(" ", "").replace(",", ".")))
            )
    return out


def test_ranking_table_keeps_every_row_visible_and_wraps() -> None:
    """A dropped row reads as "not competitive", which is the one thing it
    does not mean, so a row that failed to price leaves the numbered list for
    a named block rather than disappearing.

    Emitted as wrapping markdown, not an aligned block: a Home Assistant
    dialog renders a code fence monospace and never wraps, so 68 columns
    meant scrolling sideways to read a row."""
    from custom_components.be_electricity_prices.compare_table import (
        RankedRow,
        _ranking_table,
    )

    table = _ranking_table(
        [
            RankedRow("Eneco Zon & Wind Vast", 1141.50, is_own=True),
            RankedRow("Ecofix Flexy", 900.01),
            RankedRow("Ecofix Motion", None, None, "card unreadable"),
        ],
        deferred=6,
    )
    rows = _ranked(table)
    assert [r[0] for r in rows] == ["Ecofix Flexy", "Eneco Zon & Wind Vast"]
    assert "`YOUR CONTRACT`" in table
    # No emphasis markers on a row: they were rendering as literal stars
    # around the amounts.
    assert "*" not in table
    assert any("card unreadable" in ln for ln in table.splitlines())
    assert "6 more not priced yet" in table
    # No code fence anywhere: that is what forced the horizontal scroll.
    assert "```" not in table


def test_ranking_row_carries_ytd_only_when_it_has_one() -> None:
    """A row that cannot honestly carry a year-to-date figure says nothing
    rather than printing a proxied number beside a real one."""
    from custom_components.be_electricity_prices.compare_table import (
        RankedRow,
        _ranking_table,
    )

    table = _ranking_table([RankedRow("A", 900.0, 12.0), RankedRow("B", 950.0)])
    lines = [ln for ln in table.splitlines() if ln.startswith(("1.", "2."))]
    assert "YTD" in lines[0]
    assert "YTD" not in lines[1]
    assert "YTD" not in _ranking_table([RankedRow("A", 900.0)])


def test_ranking_table_is_empty_for_no_rows() -> None:
    """An empty cell renders nothing here and is explained by the step above,
    which knows the region and the group; this helper does not."""
    from custom_components.be_electricity_prices.compare_table import _ranking_table

    assert _ranking_table([]) == ""


def test_every_supplier_declares_what_a_card_costs_to_sweep() -> None:
    """The ranking orders by sweep_cost_s so a wall-clock budget buys many
    cheap rows before a few expensive ones. A provider added without one
    inherits a middling default and is scheduled somewhere sane rather than
    first, but it should be measured rather than guessed, so this fails when a
    new supplier lands without a figure.

    The custom supplier keeps the default deliberately: it has no card to
    fetch and is never a sweep candidate."""
    from custom_components.be_electricity_prices.const import SUPPLIER_CUSTOM
    from custom_components.be_electricity_prices.providers import all_extractors
    from custom_components.be_electricity_prices.providers.base import (
        SupplierExtractor,
    )

    default = SupplierExtractor.__dataclass_fields__["sweep_cost_s"].default
    undeclared = [
        e.id
        for e in all_extractors()
        if e.id != SUPPLIER_CUSTOM and e.sweep_cost_s == default
    ]
    assert not undeclared, f"no measured sweep cost: {undeclared}"
    assert all(e.sweep_cost_s > 0 for e in all_extractors())


def test_sweep_cost_ordering_front_loads_the_cheap_cards() -> None:
    """The property the budget relies on: ordering by declared cost fills far
    more of the table early than the registry's own order does."""
    from custom_components.be_electricity_prices.flow_contracts import _sweep_candidates
    from custom_components.be_electricity_prices.providers import get as get_extractor

    rows = _sweep_candidates("flanders", "static", False, "")
    costs = [get_extractor(supplier).sweep_cost_s for supplier, _c, _q in rows]

    def priced_within(budget: float, order: list[float]) -> int:
        spent = 0.0
        for n, cost in enumerate(order):
            if spent + cost > budget and n:
                return n
            spent += cost
        return len(order)

    cheapest_first = priced_within(60.0, sorted(costs))
    registry_order = priced_within(60.0, costs)
    assert cheapest_first > registry_order
    # And the whole cell is reachable, so the budget is a pace, not a cap.
    assert priced_within(10**6, sorted(costs)) == len(rows)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sweep_ranks_every_alternative_in_the_cell(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The ranking page end to end: menu -> sweep -> table."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    entry = _make_entry()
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
    with patch.dict(EXTRACTORS, patched):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert "compare_all" in result["menu_options"]
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        # The sweep runs as a chain of progress steps, one task per candidate.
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
    assert ranking, "the table must not be empty"
    # The volume it is priced on, then the table: numbered, cheapest first,
    # and the household's own contract is not a row.
    basis, _blank, table = ranking.lstrip().partition("\n\n")
    assert basis.startswith("Priced on a year of 3500 kWh")
    assert table.startswith("1.")
    assert "power_fix" not in ranking
    # The table is the only token: region and group are internal slugs and
    # read as prose in every language.
    assert set(ph) == {"ranking"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sweep_never_starts_a_second_task_for_one_candidate(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The duplicate-task trap. The flow manager re-enters a progress step on
    every frontend poll, so a step that creates a task without first checking
    for a live one fires the same fetch repeatedly."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    started = 0

    async def _slow_fetch(*_a: object, **_k: object) -> Any:
        nonlocal started
        started += 1
        return _stub_snapshot("engie", "x", 0.16)

    patched = {
        sid: replace(ext, fetch=_slow_fetch, probe=None)
        for sid, ext in EXTRACTORS.items()
    }
    with patch.dict(EXTRACTORS, patched):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        assert result["type"] == data_entry_flow.FlowResultType.SHOW_PROGRESS
        # Poll the SAME step repeatedly without letting the task finish.
        for _ in range(5):
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
        assert started <= 1, f"{started} fetches started for one candidate"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sweep_aborts_when_the_region_holds_no_alternative(
    hass: HomeAssistant,
) -> None:
    """A Brussels business on time-of-use has exactly one professional slot
    contract in the region and it is theirs. Saying so is more use than an empty table, and it
    is a different message from the one-to-one page's."""
    from tests import make_entry

    entry = make_entry(
        supplier="engie",
        contract="engie_pro_empower_flextime",
        region="brussels",
        dso="sibelga",
        meter="dynamic",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("engie", "engie_pro_empower_flextime", 0.18)
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare_all"}
    )
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "compare_all_no_alternatives"


def test_every_sweep_string_exists_in_all_five_files() -> None:
    """A step description naming a token Home Assistant cannot resolve renders
    the literal, and a missing translation renders the key. Both are silent."""
    import json
    import string
    from pathlib import Path

    base = Path("custom_components/be_electricity_prices")
    files = ["strings.json"] + [
        f"translations/{c}.json" for c in ("en", "fr", "nl", "de")
    ]
    wanted_steps = {"compare_all_progress", "compare_all_result"}
    wanted_aborts = {
        "compare_all_no_alternatives",
        "compare_all_unknown_contract",
        "compare_all_entry_reloading",
    }
    for name in files:
        options = json.loads((base / name).read_text(encoding="utf-8"))["options"]
        assert "compare_all" in options["step"]["init"]["menu_options"], name
        assert wanted_steps <= set(options["step"]), name
        assert wanted_aborts <= set(options["abort"]), name
        assert "sweeping" in options["progress"], name
        tokens = {
            f
            for _l, f, _s, _c in string.Formatter().parse(
                options["step"]["compare_all_result"]["description"]
            )
            if f
        }
        assert tokens == {"ranking"}, (name, tokens)
        prog = {
            f
            for _l, f, _s, _c in string.Formatter().parse(
                options["progress"]["sweeping"]
            )
            if f
        }
        assert prog == {"priced", "total", "ranking"}, (name, prog)


def test_archived_months_present_ignores_a_proxied_month() -> None:
    """`fetch_for_month is not None` is a property of the SUPPLIER. Seventeen
    candidate contracts pass it and then have no month-addressable card - the
    whole Bolt variable folder returns None before any I/O - and the
    year-to-date walk substitutes the current card for every past month. That
    prints 8,5-23,3% high next to a real figure, in a sortable column, with
    nothing to tell the two apart.

    A cached None IS that case, so it must not count as coverage."""
    from datetime import date as _date

    from custom_components.be_electricity_prices.snapshot_months import (
        archived_months_present,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )

    hass_stub = SimpleNamespace(data={})
    months = [_date(2026, 1, 1), _date(2026, 2, 1), _date(2026, 3, 1)]
    cache = _monthly_snapshots(hass_stub)  # type: ignore[arg-type]
    snap = _stub_snapshot("bolt", "bolt_fix", 0.2)
    cache[("bolt", "bolt_fix", "flanders", "2026-01")] = snap
    cache[("bolt", "bolt_fix", "flanders", "2026-02")] = snap
    # March had no month-addressable card: the walk cached the proxy marker.
    cache[("bolt", "bolt_fix", "flanders", "2026-03")] = None

    present = archived_months_present(
        hass_stub,  # type: ignore[arg-type]
        "bolt",
        "bolt_fix",
        "flanders",
        months,
    )
    assert present == {(2026, 1), (2026, 2)}
    # A contract the walk never touched has no coverage at all, rather than
    # inheriting its supplier's.
    assert (
        archived_months_present(
            hass_stub,  # type: ignore[arg-type]
            "bolt",
            "bolt_variable",
            "flanders",
            months,
        )
        == set()
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sweep_and_one_to_one_agree_on_the_same_contract(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The two pricing paths must not disagree.

    The sweep reuses the one-to-one page's household context but does its own
    target-side work, which is exactly where a second path drifts. It dropped
    three adjustments and disagreed by 116,81 EUR/yr on a compensation
    household (no export weighting), 26,87 on a dynamic target (no forced
    smart meter) and 12,19 on a Tarif Impact target (no forced CWaPE mode)."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    for extra in (
        {},
        {"solar_regime": "compensation", "solar_kva": 5.0},
    ):
        from tests import make_entry

        entry = make_entry(**extra)  # type: ignore[arg-type]
        entry.add_to_hass(hass)
        entry.runtime_data = _real_coordinator(
            hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
        )
        target = _stub_snapshot("cociter", "cociter_variable", 0.16)
        fake = replace(
            EXTRACTORS["cociter"], fetch=AsyncMock(return_value=target), probe=None
        )
        with patch.dict(EXTRACTORS, {"cociter": fake}):
            one = await _compare_placeholders(
                hass,
                entry,
                supplier="cociter",
                contract="cociter_variable",
                target_snapshot=target,
                meter=entry.data.get("meter", "mono"),
            )
            patched = {
                sid: replace(
                    ext,
                    fetch=AsyncMock(return_value=_stub_snapshot(sid, "x", 0.16)),
                    probe=None,
                )
                for sid, ext in EXTRACTORS.items()
            }
            patched["cociter"] = fake
            with patch.dict(EXTRACTORS, patched):
                result = await hass.config_entries.options.async_init(entry.entry_id)
                result = await hass.config_entries.options.async_configure(
                    result["flow_id"], {"next_step_id": "compare_all"}
                )
                for _ in range(400):
                    if result["type"] != data_entry_flow.FlowResultType.SHOW_PROGRESS:
                        break
                    await hass.async_block_till_done()
                    result = await hass.config_entries.options.async_configure(
                        result["flow_id"]
                    )
                sweep_ph = result["description_placeholders"]
                assert sweep_ph is not None
                ranking = sweep_ph["ranking"]

        swept = next(
            v for label, v in _ranked(ranking) if "Cociter Tarif Variable" in label
        )
        assert abs(swept - float(one["compare_annual"])) < 0.01, (
            f"regime={extra.get('solar_regime', 'none')}: "
            f"sweep {swept} vs one-to-one {one['compare_annual']}\n{ranking}"
        )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sweep_marks_a_row_whose_feed_in_was_left_out(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Short of a full year of day-ahead and export, a per-slot spot-indexed
    feed-in is left out of the annual figure (the projection leaves it out
    too). The page says so in its solar note; the ranking said nothing, so
    every Bolt card sat a year of feed-in above the cards credited beside it
    with no word on the row. The row carries a tag and the table says what it
    means. A card that prints a feed-in price is credited and untagged."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_entry, make_snapshot

    def _card(sid: str, injection: Any) -> Any:
        return make_snapshot(
            supplier=sid,
            contract="x",
            energy=FixedRates(single=0.16, yearly_fixed_fee=60.0),
            injection=injection,
            source_url="test://stub",
            publication_label="april 2026",
        )

    printed = InjectionRates(current=0.05)
    per_slot = InjectionRates(current=0.05, factor=0.9, base=-0.01, slot_indexed=True)
    entry = make_entry(
        solar_regime="injection",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(hass, entry, _card("eneco", printed))

    async def _daily(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        if entity_id == "sensor.cons":
            return _spread(4000.0, start, end)
        if entity_id == "sensor.inj":
            return _spread(3000.0, start, end)
        return {}

    patched = {
        sid: replace(
            ext,
            fetch=AsyncMock(
                return_value=_card(sid, per_slot if sid == "bolt" else printed)
            ),
            probe=None,
        )
        for sid, ext in EXTRACTORS.items()
    }
    with (
        patch.dict(EXTRACTORS, patched),
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
            new=_daily,
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        # Skipped, as a household without a token would: the credit is left
        # out for want of a year, not for want of a key.
        assert result["step_id"] == "compare_api_key"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        for _ in range(400):
            if result["type"] != data_entry_flow.FlowResultType.SHOW_PROGRESS:
                break
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
    ph = result["description_placeholders"]
    assert ph is not None
    lines = ph["ranking"].splitlines()
    bolt = [line for line in lines if " - Bolt " in line]
    others = [line for line in lines if line[:1].isdigit() and " - Bolt " not in line]
    assert bolt and others, ph["ranking"]
    assert all("`NO FEED-IN`" in line for line in bolt), bolt
    assert not any("`NO FEED-IN`" in line for line in others), others
    assert any(
        line.startswith("`NO FEED-IN`") and "a year" in line for line in lines
    ), ph["ranking"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_ytd_pass_walks_before_it_judges_coverage(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The ordering that made the pass a no-op.

    archived_months_present reads a cache written only by the walk it gates,
    so asking first answers "nothing is covered" for every candidate: the
    engine is never called, no column appears, and the checkbox then hides
    itself as though the work had been done. The walk has to come first.

    Asserted as an order of operations rather than as fetches, because in a
    test the year-to-date engine has no recorder history to price and so never
    reaches a month fetch - which is exactly how the vacuous version passed
    for its whole life."""
    from custom_components.be_electricity_prices import compare_sweep_flow

    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    trace: list[str] = []
    real_cov = compare_flow_module_coverage()

    def _cov(hass_, supplier, contract, region, months):
        trace.append(f"coverage:{supplier}")
        return real_cov(hass_, supplier, contract, region, months)

    async def _walk(hass_, session, extractor, contract, region, ym, current, ent=None):
        trace.append(f"walk:{extractor.id}")
        return current

    async def _engine(hass_, session, extractor, snap, ent, **kw):
        # A real walk fills the month cache on its way through; the stub must
        # too, or the household's own coverage comes back empty and every
        # candidate is correctly skipped for want of a baseline to match.
        from custom_components.be_electricity_prices.snapshot_store import (
            _monthly_snapshots,
        )

        trace.append(f"engine:{extractor.id}")
        contract = kw.get("contract_override") or ent.data["contract"]
        for month in range(1, 5):
            _monthly_snapshots(hass_)[
                (extractor.id, contract, "wallonia", f"2026-{month:02d}")
            ] = snap
        return 42.0

    patched = {
        sid: replace(
            ext,
            fetch=AsyncMock(return_value=_stub_snapshot(sid, "x", 0.16)),
            probe=None,
        )
        for sid, ext in EXTRACTORS.items()
    }
    with (
        patch.dict(EXTRACTORS, patched),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            ".archived_months_present",
            _cov,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            "._snapshot_for_month",
            _walk,
        ),
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _engine,
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        for _ in range(400):
            if result["type"] != data_entry_flow.FlowResultType.SHOW_PROGRESS:
                break
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
        assert result["step_id"] == "compare_all_result"
        schema = result["data_schema"]
        assert schema is not None
        assert compare_sweep_flow._YTD_FIELD in {str(k) for k in schema.schema}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {compare_sweep_flow._YTD_FIELD: True}
        )
        # The pass runs behind a progress step of its own.
        for _ in range(400):
            if result["type"] != data_entry_flow.FlowResultType.SHOW_PROGRESS:
                break
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
        assert result["step_id"] == "compare_all_result"

    assert trace, "the year-to-date pass did nothing at all"
    # The household's own side is walked before its coverage is read: that
    # baseline gates every candidate, so reading it first zeroed the column.
    first_engine = next((i for i, e in enumerate(trace) if e.startswith("engine:")), -1)
    first_cov = next((i for i, e in enumerate(trace) if e.startswith("coverage:")), -1)
    assert first_engine != -1, f"the engine was never called: {trace[:8]}"
    assert first_engine < first_cov, (
        f"coverage was read before anything filled the cache it reads: {trace[:8]}"
    )
    # And candidates are reached, not skipped wholesale by an empty baseline.
    assert any(e.startswith("walk:") for e in trace), trace[:8]


def compare_flow_module_coverage() -> Any:
    """The real archived_months_present, captured before patching."""
    from custom_components.be_electricity_prices.snapshot_months import (
        archived_months_present,
    )

    return archived_months_present


async def test_sweep_scratch_is_region_keyed_and_evicted(hass: HomeAssistant) -> None:
    """The ranking's scratch holds fetched cards for the life of the process.

    Keyed by region as well as contract, because a household that edits its
    region is asking about a different market with different DSOs and a card
    fetched for the old one would be re-priced against the new one without
    being re-fetched. Dropped when the entry unloads, or the cards outlive the
    entry that asked for them."""
    from custom_components.be_electricity_prices.compare_engine import (
        _sweep_rows,
        evict_sweep_rows,
    )

    wallonia = _sweep_rows(hass, "entry-1", "wallonia")
    wallonia[("wallonia", "cociter", "cociter_variable")] = "card-w"
    flanders = _sweep_rows(hass, "entry-1", "flanders")
    # Same dict, but the region is part of the key, so nothing collides.
    assert flanders.get(("flanders", "cociter", "cociter_variable")) is None
    assert flanders[("wallonia", "cociter", "cociter_variable")] == "card-w"

    # Another entry has its own scratch.
    other = _sweep_rows(hass, "entry-2", "wallonia")
    assert other == {}

    evict_sweep_rows(hass, "entry-1")
    assert _sweep_rows(hass, "entry-1", "wallonia") == {}
    # And evicting an entry that never swept is not an error.
    evict_sweep_rows(hass, "entry-never-swept")


async def test_text_memo_collapses_repeat_listing_fetches() -> None:
    """Nine providers resolve a per-supplier listing inside fetch() and pick
    one product out of it, so pricing a whole supplier re-downloads the same
    page once per contract. A Flanders static sweep would pull Mega's listing
    nine times, Engie's eight and Luminus's eight.

    Opt-in and scoped: outside the block every caller still gets a live read,
    because the coordinator and the one-off quote both want one."""
    from custom_components.be_electricity_prices.providers import _pdf

    calls: list[str] = []

    class _Resp:
        status = 200
        content_length = None
        headers: ClassVar[dict[str, str]] = {}
        history = ()

        def __init__(self, url: str) -> None:
            self.content = FakeBody(f"body of {url}".encode())

        async def __aenter__(self) -> _Resp:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    class _Session:
        def get(self, url: str, **_kw: object) -> _Resp:
            calls.append(url)
            return _Resp(url)

    session = _Session()

    # Unmemoised: every call is a round trip, which is today's behaviour and
    # must stay that way for the coordinator.
    for _ in range(3):
        await _pdf.fetch_text(session, "https://x/listing")  # type: ignore[arg-type]
    assert len(calls) == 3

    calls.clear()
    store: dict[str, str] = {}
    with _pdf.memoise_text_fetches(store):
        bodies = [
            await _pdf.fetch_text(session, "https://x/listing")  # type: ignore[arg-type]
            for _ in range(9)
        ]
    assert len(calls) == 1, f"listing fetched {len(calls)} times inside the memo"
    assert len(set(bodies)) == 1

    # A second URL is still its own fetch, and the memo does not leak out.
    calls.clear()
    with _pdf.memoise_text_fetches(store):
        await _pdf.fetch_text(session, "https://x/other")  # type: ignore[arg-type]
    assert calls == ["https://x/other"]
    calls.clear()
    await _pdf.fetch_text(session, "https://x/listing")  # type: ignore[arg-type]
    assert calls == ["https://x/listing"], "the memo leaked past its block"


async def test_text_memo_spares_the_second_parse_of_a_shared_card() -> None:
    """Two products off one document parsed it twice, and on a tariff card the
    parse is the expensive half: a Bolt variable card is 2,4 MB and takes about
    38 s through pdfplumber on a Pi against well under a second to fetch. Bolt
    sells each of its four variable cards on both settlements, so a sweep was
    spending four of those on text it already held.

    Asserts on the EXTRACTION, not just the download: memoising the bytes and
    re-parsing them would leave the cost exactly where it was."""
    from custom_components.be_electricity_prices.providers import _pdf

    fetches: list[str] = []
    renders: list[str] = []

    async def _bytes(_session: object, url: str, **_kw: object) -> bytes:
        fetches.append(url)
        return b"%PDF-1.4 payload"

    def _layout(payload: bytes, _min_chars: int) -> str:
        renders.append("layout")
        return "LAYOUT"

    def _aligned(payload: bytes, _pages: int, threshold: float, _min_chars: int) -> str:
        renders.append(f"aligned:{threshold}")
        return f"ALIGNED{threshold}"

    with (
        patch.object(_pdf, "_fetch_validated_pdf_bytes", _bytes),
        patch.object(_pdf, "extract_pdf_text_layout", _layout),
        patch.object(_pdf, "extract_pdf_text_aligned", _aligned),
    ):
        url = "https://x/pricelists/var/plenty_res_el_fr_13.pdf"
        # Unmemoised: both halves run every time, which is what the
        # coordinator and the one-off quote still want.
        for _ in range(2):
            await _pdf.fetch_pdf_text_layout(None, url)  # type: ignore[arg-type]
        assert len(fetches) == 2
        assert renders == ["layout", "layout"]

        fetches.clear()
        renders.clear()
        store: dict[str, str] = {}
        with _pdf.memoise_text_fetches(store):
            # The variable contract and its dynamic sibling, same document.
            first = await _pdf.fetch_pdf_text_layout(None, url)  # type: ignore[arg-type]
            second = await _pdf.fetch_pdf_text_layout(None, url)  # type: ignore[arg-type]
        assert first == second == "LAYOUT"
        assert fetches == [url]
        assert renders == ["layout"], "the card was parsed twice inside the memo"

        # A different extraction of the same URL is a different string, so it
        # must not be served from the layout entry.
        fetches.clear()
        renders.clear()
        with _pdf.memoise_text_fetches(store):
            aligned = await _pdf.fetch_pdf_text_aligned(None, url, 1.0)  # type: ignore[arg-type]
            again = await _pdf.fetch_pdf_text_aligned(None, url, 1.0)  # type: ignore[arg-type]
            other = await _pdf.fetch_pdf_text_aligned(None, url, 0.0)  # type: ignore[arg-type]
        assert aligned == again == "ALIGNED1.0"
        assert other == "ALIGNED0.0"
        assert renders == ["aligned:1.0", "aligned:0.0"]


async def test_text_memo_is_shared_across_the_sweep_s_tasks() -> None:
    """A sweep prices one candidate per asyncio.Task. A Task copies the
    context at creation, which copies the reference and not the dict, so every
    candidate must see what the first one fetched - which is the whole reason
    the store is passed in rather than created inside the helper."""
    import asyncio

    from custom_components.be_electricity_prices.providers import _pdf

    calls: list[str] = []

    class _Resp:
        status = 200
        content_length = None
        headers: ClassVar[dict[str, str]] = {}
        history = ()
        content = FakeBody(b"listing")

        async def __aenter__(self) -> _Resp:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    class _Session:
        def get(self, url: str, **_kw: object) -> _Resp:
            calls.append(url)
            return _Resp()

    session = _Session()
    store: dict[str, str] = {}

    async def _one() -> str:
        with _pdf.memoise_text_fetches(store):
            return await _pdf.fetch_text(session, "https://x/listing")  # type: ignore[arg-type]

    results = await asyncio.gather(*(asyncio.create_task(_one()) for _ in range(6)))
    assert set(results) == {"listing"}
    # Concurrent tasks may race the first fetch, but nothing like six.
    assert len(calls) < 6, f"the memo was not shared across tasks: {len(calls)}"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sweep_shows_the_table_while_it_is_still_filling(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A counter alone reads as hung. Cheapest-first puts the expensive cards
    last, so the sweep reaches the high thirties quickly and then spends up to
    45 s on one row; the rows already priced are shown so a pause looks like
    one slow supplier rather than a broken dialog."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.compare_sweep_flow import (
        _SweepStepsMixin,
    )
    from custom_components.be_electricity_prices.providers import EXTRACTORS

    entry = _make_entry()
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
    # Every render the sweep produces, not only the ones the outer
    # async_configure hands back: with instant stubs the flow manager runs the
    # whole sweep inside one call, so polling the returned result observes a
    # single frame of something the user sees dozens of.
    seen_mid_sweep: list[str] = []
    real_progress = _SweepStepsMixin._sweep_progress

    def _spy(self: Any) -> Any:
        out = real_progress(self)
        ranking = (out.get("description_placeholders") or {}).get("ranking") or ""
        if ranking:
            seen_mid_sweep.append(ranking)
        return out

    with (
        patch.dict(EXTRACTORS, patched),
        patch.object(_SweepStepsMixin, "_sweep_progress", _spy),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        for _ in range(400):
            if result["type"] != data_entry_flow.FlowResultType.SHOW_PROGRESS:
                break
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )

    assert seen_mid_sweep, "the progress step never carried a table"
    # It grows as the sweep runs, rather than appearing only at the end.
    assert len(seen_mid_sweep[-1].splitlines()) > len(seen_mid_sweep[0].splitlines()), (
        "the table did not fill while the sweep ran"
    )
    # And it is ranked at every step, not appended in arrival order.
    for table in seen_mid_sweep[1:]:
        values = [v for _label, v in _ranked(table)]
        assert values == sorted(values), f"rows out of order mid-sweep:\n{table}"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_sweep_does_not_start_a_card_that_cannot_fit(hass: HomeAssistant) -> None:
    """Asking only whether the budget is already spent let the sweep reach
    110 s of a 120 s budget and then start a 45 s Bolt card, overrunning by
    most of a minute with the counter frozen on one row - which from outside
    is indistinguishable from stuck.

    A candidate that cannot fit is skipped, and cheaper ones behind it are
    still taken."""
    from custom_components.be_electricity_prices.compare_sweep_flow import (
        _SweepStepsMixin,
    )

    flow = _SweepStepsMixin()
    flow._sweep = {
        "candidates": [
            ("bolt", "bolt_fix", False),  # 45.3s
            ("engie", "engie_easy_fixed", False),  # 0.3s
        ],
        "index": 0,
        "rows": [RankedRow("already priced", 900.0)],
        "started_at": dt_util.utcnow() - timedelta(seconds=110),
    }
    # 10s left: Bolt cannot fit, Engie can, so the cheap one is still taken.
    assert flow._sweep_next_index() == 1

    # With nothing priced yet the first candidate runs whatever it costs: a
    # household whose whole cell is expensive gets a row, not an empty page.
    flow._sweep["rows"] = []
    assert flow._sweep_next_index() == 0

    # And when nothing left fits, the sweep stops rather than overrunning.
    flow._sweep["rows"] = [RankedRow("already priced", 900.0)]
    flow._sweep["candidates"] = [("bolt", "bolt_fix", False)]
    flow._sweep["index"] = 0
    assert flow._sweep_next_index() is None


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_ranking_shows_your_own_contract_and_measures_against_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Your own contract is not a candidate - a ranking is a list of
    alternatives - but it belongs in the table, because it is what every gap
    is measured against and a ranking that never shows where you sit cannot
    answer "should I switch".

    It is priced from the card the entry already holds, not re-fetched: the
    signing-rate and cohort splice the household is actually billed on would
    be discarded by fetching it as though it were a stranger's card."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    # Every candidate is cheaper than the household's own 0.18 card.
    patched = {
        sid: replace(
            ext,
            fetch=AsyncMock(return_value=_stub_snapshot(sid, "x", 0.16)),
            probe=None,
        )
        for sid, ext in EXTRACTORS.items()
    }
    own_fetch = AsyncMock(return_value=_stub_snapshot("eneco", "power_fix", 0.18))
    patched["eneco"] = replace(EXTRACTORS["eneco"], fetch=own_fetch, probe=None)

    with patch.dict(EXTRACTORS, patched):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        for _ in range(400):
            if result["type"] != data_entry_flow.FlowResultType.SHOW_PROGRESS:
                break
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        ranking = placeholders["ranking"]

    assert "`YOUR CONTRACT`" in ranking, ranking[:400]
    assert "*" not in ranking, ranking[:400]
    own_line = next(ln for ln in ranking.splitlines() if "YOUR CONTRACT" in ln)
    assert "power_fix" not in ranking, "the own contract must not also be a candidate"

    rows = _ranked(ranking)
    own_value = next(v for label, v in rows if label in own_line)
    others = [(label, v) for label, v in rows if label not in own_line]
    assert others, "no alternatives were priced"

    # Every other row states its gap against the household's own figure, and a
    # cheaper alternative reads as money saved rather than as a bare number.
    for label, value in others:
        line = next(ln for ln in ranking.splitlines() if label in ln)
        gap = line.split("·")[1]
        expected = value - own_value
        if expected > 0:
            assert gap.strip().startswith("+"), (label, line)
        elif expected < 0:
            assert gap.strip().startswith("-"), (label, line)
        # A contract priced level with the household's own reads 0,00 and
        # carries no sign, which is the honest rendering of no difference.
        assert f"{abs(expected):,.2f}".replace(",", " ").replace(".", ",") in gap, (
            label,
            line,
            expected,
        )
    assert any(v < own_value for _label, v in others), "no cheaper alternative"


def test_the_compare_page_reads_the_solar_profile_for_the_side_that_names_it() -> None:
    """The SPP profile is a per-side answer, not a per-household one.

    The household's own opt-in belongs to the side it was made on; a target
    card is judged only by what it prints. Handing a target's formula a
    weighting its card never names is what inverted a compared feed-in credit
    once already, and this helper is the gate that keeps the two apart.
    """
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.compare_inputs import (
        _coordinator_spp_weights,
    )
    from custom_components.be_electricity_prices.providers._rates import InjectionRates
    from tests import make_snapshot

    weights = {(7, 1, 12): 1.0}
    entry = SimpleNamespace(
        data={
            "solar_regime": "injection",
            "supplier": "eneco",
            "contract": "power_fix",
        },
        runtime_data=SimpleNamespace(quoted_spp_weights=lambda: weights),
    )
    spp_card = make_snapshot(
        injection=InjectionRates(current=0.05, factor=0.9, base=-0.01, spp_indexed=True)
    )
    plain_card = make_snapshot(injection=InjectionRates(current=0.05))

    # A card that names Belpex_SPP gets the profile on either side.
    assert (
        _coordinator_spp_weights(entry, spp_card, own_entry=entry) == weights  # type: ignore[arg-type]
    )
    assert (
        _coordinator_spp_weights(entry, spp_card, own_entry=None) == weights  # type: ignore[arg-type]
    )
    # One that does not gets nothing, and the walk keeps its printed figure.
    assert _coordinator_spp_weights(entry, plain_card, own_entry=None) is None  # type: ignore[arg-type]
    # No coordinator loaded yet: nothing to read, and nothing downloaded here.
    bare = SimpleNamespace(data=dict(entry.data))
    assert _coordinator_spp_weights(bare, spp_card, own_entry=bare) is None  # type: ignore[arg-type]


def test_every_compare_annual_bill_carries_a_welcome_credit() -> None:
    """The simple model the page falls back to when the archive engine throws
    priced its two year-to-date rows without one, while the engine path and
    every annual row beside them carried one. On a 200 EUR card eight months
    into the first year that is about 141 EUR missing from a figure printed
    next to figures that have it.

    Read from the source of every compare module, like its sibling above, so
    a tenth call added later is held to the same rule rather than to whoever
    remembers, wherever a split puts it.
    """
    from tests import compare_page_calls

    calls = compare_page_calls("_annual_bill")
    assert calls, "the compare page must still price a bill somewhere"
    for name, call in calls:
        assert "welcome_credit_eur" in {kw.arg for kw in call.keywords}, (
            f"_annual_bill call at {name}:{call.lineno} omits welcome_credit_eur"
        )


def test_every_compare_register_clamp_prices_each_register_on_its_own() -> None:
    """A compare bill clamped per register prices each register at its own
    rates, as the year-to-date bills it.

    Handed the registers' shares and not their rates, the clamp priced every
    register at the all-hours mean, and under Tarif Impact a compensation
    household's candidates were quoted 57 to 99 EUR a year below the bill.
    Read from the source of every compare module so a call added later is
    held to the same rule."""
    from tests import compare_page_calls

    calls = compare_page_calls("_annual_bill")
    assert calls, "the compare page must still price a bill somewhere"
    for name, call in calls:
        keywords = {kw.arg for kw in call.keywords}
        if "register_weights" in keywords:
            assert "register_rates" in keywords, (
                f"_annual_bill call at {name}:{call.lineno} omits register_rates"
            )


def test_the_year_to_date_welcome_credit_is_scoped_to_the_window() -> None:
    """Not the year-ahead figure the annual rows carry: what these days have
    actually accrued, and nothing for a card that grants none.

    The per-kWh term is the one part that is NOT window-scoped: the card
    measures it over the first contract year, so it rides ``annual_kwh``
    while the accrual below places the result in the window. The case below
    has none, and ``test_a_per_kwh_welcome_credit_rides_the_first_year``
    covers one that does.
    """
    from datetime import date, datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.compare_quote import (
        _ytd_welcome_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.10, yearly_fixed_fee=60.0),
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
    )
    now = datetime(2026, 9, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    args = (
        "ores",
        "wallonia",
        None,
        "mono",
        "bi_horaire",
        None,
        2500.0,
    )
    granted = _ytd_welcome_credit(
        snap,
        SimpleNamespace(
            welcome_credit_eur=200.0,
            welcome_credit_kind="pro_rata",
            welcome_credit_eur_per_kwh=None,
            welcome_credit_cap_eur=None,
            welcome_credit_pct_of_energy=None,
            welcome_credit_kwh=None,
        ),
        date(2026, 1, 1),
        now,
        *args,
        annual_kwh=3500.0,
        regime="none",
        window_start=date(2026, 1, 1),
        fee_proration=0.71,
    )
    # 258 of the first year's 365 days, under the eligible cap.
    assert granted == pytest.approx(200.0 * 258 / 365, abs=0.01)
    none = _ytd_welcome_credit(
        snap,
        SimpleNamespace(
            welcome_credit_eur=None,
            welcome_credit_eur_per_kwh=None,
            welcome_credit_cap_eur=None,
            welcome_credit_pct_of_energy=None,
            welcome_credit_kwh=None,
        ),
        date(2026, 1, 1),
        now,
        *args,
        annual_kwh=3500.0,
        regime="none",
        window_start=date(2026, 1, 1),
        fee_proration=0.71,
    )
    assert none == 0.0


def test_the_simple_compare_column_credits_a_first_year_feed_in_bonus() -> None:
    """The fallback the compare page prices a year-to-date row with when the
    archive engine cannot run (a supplier with no archive of its own on
    either side, no spots) never passed the export, so Mega's first-year
    feed-in bonus was in the annual row and missing from the year-to-date
    one beside it. It rides the year's export, like the per-kWh term rides
    the year's draw, and only where the export is sold.
    """
    from datetime import date, datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.compare_quote import (
        _ytd_welcome_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.10, yearly_fixed_fee=60.0),
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
    )
    card = SimpleNamespace(
        welcome_credit_eur=None,
        welcome_credit_kind="pro_rata",
        welcome_credit_eur_per_kwh=None,
        welcome_credit_cap_eur=None,
        welcome_credit_pct_of_energy=None,
        welcome_credit_kwh=None,
        welcome_credit_after_months=None,
        welcome_credit_injection_eur_per_kwh=0.0106,
    )
    now = datetime(2026, 9, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)

    def credited(regime: str) -> float:
        return _ytd_welcome_credit(
            snap,
            card,
            date(2026, 1, 1),
            now,
            "ores",
            "wallonia",
            None,
            "mono",
            "bi_horaire",
            None,
            2500.0,
            800.0,
            annual_kwh=3500.0,
            regime=regime,
            window_start=date(2026, 1, 1),
            fee_proration=0.71,
            annual_injection_kwh=2500.0,
        )

    # 0,0106 EUR/kWh on the year's 2500 kWh export, 258 of 365 days accrued.
    assert credited("injection") == pytest.approx(0.0106 * 2500.0 * 258 / 365)
    assert credited("compensation") == 0.0


def test_the_compare_column_credits_a_campaign_stated_as_a_share_or_a_volume() -> None:
    """0.27.2 added a percentage campaign and a kWh cashback, and the gate above
    this helper still tested the two EUR halves, so every Luminus campaign card
    read as no credit here and on the live sensor while the backfill paid it.

    The leaf could price both all along. What was missing was the question.
    """
    from datetime import date, datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.compare_quote import (
        _ytd_welcome_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.10, yearly_fixed_fee=60.0),
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
    )
    now = datetime(2026, 9, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    args = ("ores", "wallonia", None, "mono", "bi_horaire", None, 2500.0)

    def credited(start: date = date(2026, 1, 1), **fields: object) -> float:
        card: dict[str, object] = {
            "welcome_credit_eur": None,
            "welcome_credit_eur_per_kwh": None,
            "welcome_credit_cap_eur": None,
            "welcome_credit_pct_of_energy": None,
            "welcome_credit_kwh": None,
            "welcome_credit_kind": "pro_rata",
            "welcome_credit_after_months": None,
        }
        card.update(fields)
        return _ytd_welcome_credit(
            snap,
            SimpleNamespace(**card),  # type: ignore[arg-type]
            start,
            now,
            *args,
            annual_kwh=3500.0,
            regime="none",
            window_start=date(2026, 1, 1),
            fee_proration=0.71,
        )

    # 33% of the energy cost of each kWh drawn, "pour chaque kWh consomme", so
    # of the window's 2500 kWh and not of the days' share of the year's 3500:
    # 0,33 x 2500 kWh x 0,10. Of those of the first year alone, which ran out
    # on 31 May for a contract signed on 1 June 2025, 151 of the 258 days.
    share = credited(welcome_credit_pct_of_energy=0.33)
    assert share == pytest.approx(0.33 * 2500.0 * 0.10)
    ended = credited(date(2025, 6, 1), welcome_credit_pct_of_energy=0.33)
    assert ended == pytest.approx(0.33 * 2500.0 * 0.10 * 151 / 258)
    assert credited(date(2024, 6, 1), welcome_credit_pct_of_energy=0.33) == 0.0

    # A volume of free energy is a lump at the wait it states, so nothing has
    # accrued 258 days in and the credit lands whole in the window that
    # completes the wait.
    assert (
        credited(
            welcome_credit_kwh=750.0,
            welcome_credit_kind="anniversary",
            welcome_credit_after_months=12,
        )
        == 0.0
    )
    assert credited() == 0.0


def test_the_compare_credit_refuses_a_plain_mean_for_a_month_index() -> None:
    """``_compare_injection_credit`` restates ``_injection_is_spot_formula``
    and dropped the guard it opens with, so a month or SPP indexed leg with no
    printed indicative was quoted at the plain window mean: the substitution
    `strict` refuses everywhere else, and the shape the 0.6.7 mis-credit was
    silent in.

    Unreachable today, because all 772 month or SPP indexed rows in the archive
    print a current. That is what makes it worth a test rather than a
    differential: nothing priced can see it.

    The per-hour formula on a fixed card is credited on a year held, so the
    year here is one flat hour at the same spot as the mean.
    """
    from custom_components.be_electricity_prices.compare_inputs import CreditYear
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
        },
    )

    hour = datetime(2026, 4, 15, 10, tzinfo=UTC)
    year = CreditYear({hour: 0.05}, {hour: 1.0})

    def credited(inj: InjectionRates) -> float | None:
        return _compare_injection_credit(
            make_snapshot(energy=FixedRates(single=0.20), injection=inj),
            entry,
            {},
            0.05,
            credit_year=year,
        )

    formula = 0.9 * 0.05 + 0.001
    # A per-hour formula with no printed indicative is priced off the spot.
    assert credited(InjectionRates(factor=0.9, base=0.001)) == pytest.approx(formula)
    # The same coefficients on a MONTH index are not: a mean of the window says
    # nothing about the months it spans.
    assert credited(
        InjectionRates(factor=0.9, base=0.001, month_indexed=True)
    ) != pytest.approx(formula)
    # Nor on the solar-weighted one, which is a month too.
    assert credited(
        InjectionRates(factor=0.9, base=0.001, spp_indexed=True)
    ) != pytest.approx(formula)


def test_the_quote_proxy_carries_the_targets_meter() -> None:
    """``_target_side`` forces METER_DYNAMIC where the candidate's kind is only
    sold on a digital meter, and prices the rate and the volume on it. Two
    resolvers read the meter straight off ``entry.data`` instead
    (``resolve_welcome_credit_meter`` and ``resolve_volume_tier``), so the
    credit a card denies an exclusive-night connection and the tranche an
    energie.be card bands were settled on the HOUSEHOLD's meter while the rest
    of the row used the target's.

    Fifth instance of this class, which is why the override rides the proxy
    beside the regime, the DSO mode and the settlement rather than being
    passed to the two resolvers by hand.
    """
    from custom_components.be_electricity_prices.compare_inputs import _quote_entry
    from custom_components.be_electricity_prices.const import (
        CONF_METER,
        METER_DYNAMIC,
        METER_EXCLUSIVE_NIGHT,
        SOLAR_REGIME_NONE,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "luminus",
            "contract": "luminus_comfy",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            CONF_METER: METER_EXCLUSIVE_NIGHT,
        },
    )

    # A candidate whose kind forces the digital meter: the proxy says so.
    target = _quote_entry(entry, SOLAR_REGIME_NONE, meter=METER_DYNAMIC)
    assert target is not entry
    assert target.data[CONF_METER] == METER_DYNAMIC

    # The household's own side is untouched: its meter is a fact, not a
    # hypothesis, and quoting it against itself must stay on the real entry.
    # It says meter=None out loud, because the argument is required: a site
    # that simply stopped passing it would have reverted the TARGET to the
    # household's meter in silence, which is the defect this fixed.
    assert _quote_entry(entry, SOLAR_REGIME_NONE, meter=None) is entry
    assert _quote_entry(entry, SOLAR_REGIME_NONE, meter=METER_EXCLUSIVE_NIGHT) is entry


def test_the_annual_credit_nets_the_export_only_where_the_meter_nets() -> None:
    """The rule reached the three windowed callers through first_year_net_kwh
    and never arrived here, because this one open-coded the subtraction and
    takes no regime. Only the compensation meter turns back; on the injection
    regime the household is billed its gross draw and credited separately, and
    with no solar there is nothing to net.

    The projection sensor and every comparison row read this, while the accrued
    year-to-date sensor beside them was already right.
    """
    from datetime import date, datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.compare_quote import (
        _annual_welcome_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.10, yearly_fixed_fee=60.0),
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
    )
    card = SimpleNamespace(
        welcome_credit_eur=None,
        welcome_credit_eur_per_kwh=0.05,
        welcome_credit_cap_eur=None,
        welcome_credit_pct_of_energy=None,
        welcome_credit_kwh=None,
        welcome_credit_kind="pro_rata",
        welcome_credit_after_months=None,
    )
    now = datetime(2026, 9, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)

    def credited(regime: str) -> float:
        return _annual_welcome_credit(
            snap,
            card,
            date(2026, 9, 15),
            now,
            "ores",
            "wallonia",
            None,
            "mono",
            "bi_horaire",
            None,
            3500.0,
            2500.0,
            regime=regime,
        )

    # 3500 kWh drawn, 2500 exported. Gross on the two regimes that bill gross.
    assert credited("none") == pytest.approx(0.05 * 3500.0, abs=0.01)
    assert credited("injection") == pytest.approx(0.05 * 3500.0, abs=0.01)
    # And netted on the one whose meter turns back.
    assert credited("compensation") == pytest.approx(0.05 * 1000.0, abs=0.01)
    # The gap this closes, on the card's own figures.
    assert credited("injection") - credited("compensation") == pytest.approx(
        0.05 * 2500.0, abs=0.01
    )


def test_the_annual_credit_carries_the_feed_in_bonus_for_a_seller_only() -> None:
    """Mega's first-year bonus on the feed-in ("bonus de 1,06 c EUR/kWh ...
    pour votre injection") multiplies the year's export where it is sold. The
    projection and every comparison row read this, so a Mega card was ranked
    one bonus short for a prosumer on the injection regime."""
    from datetime import date, datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.compare_quote import (
        _annual_welcome_credit,
    )
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        energy=FixedRates(single=0.10, yearly_fixed_fee=60.0),
        taxes=TaxOverlay(federal_excise=0.0, energy_contribution=0.0),
        welcome_credit_injection_eur_per_kwh=0.0106,
        welcome_credit_kind=WELCOME_CREDIT_ANNIVERSARY,
    )
    now = datetime(2026, 9, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)

    def credited(regime: str) -> float:
        return _annual_welcome_credit(
            snap,
            snap,
            date(2026, 9, 15),
            now,
            "ores",
            "wallonia",
            None,
            "mono",
            "bi_horaire",
            None,
            3500.0,
            3000.0,
            regime=regime,
        )

    assert credited("injection") == pytest.approx(0.0106 * 3000.0)
    assert credited("compensation") == 0.0
    assert credited("none") == 0.0


def test_every_compare_year_to_date_call_passes_the_profiles() -> None:
    """The year-to-date engine takes its pricing inputs as keyword arguments,
    and a call site that omits one degrades silently rather than failing.

    That is how the compare page came to resolve a month-indexed feed-in
    credit against nothing while the sensor beside it resolved it properly:
    the spot cache, the quarter slots and the load profile were threaded
    through and the solar profile was not, at all four call sites. Read the
    source rather than any one flow, so a fifth call site added later is held
    to the same list.

    ``rlp_index_weights`` is on the list for the same reason even though it
    defaults to ``rlp_weights``, which is right for the household's own row:
    the default is wrong for every other row, and reading the entry's own blend
    for a card that names a different one is the mispricing this argument was
    added to fix.
    """
    from tests import compare_page_calls

    required = {
        "historical_spots",
        "spot_quarters",
        "billed_peak_kw",
        "rlp_weights",
        "rlp_index_weights",
        "spp_weights",
    }
    calls = compare_page_calls("_compute_current_year_cost")
    assert calls, "the compare page must still price a year-to-date somewhere"
    for name, call in calls:
        passed = {kw.arg for kw in call.keywords}
        missing = required - passed
        assert not missing, (
            f"_compute_current_year_cost call at {name}:{call.lineno} omits {missing}"
        )


def test_a_month_indexed_credit_is_quoted_at_the_month_it_settles_on() -> None:
    """The compare page and the injection_price sensor must credit one rate.

    A card that indexes its feed-in on the delivery month prints the formula
    resolved on the PREVIOUS month, and only the coordinator baked the current
    one in. The page resolved the Belpex_SPP cards and let every other
    month-indexed card fall through to the live helper, which answers the
    printed figure on an unbaked snapshot. The gap is the coefficient times one
    month of index drift.
    """
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
        _compute_injection_price,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN, data={"solar_regime": "injection", "region": "flanders"}
    )
    month_mean = 0.09
    # Eneco Zon & Wind Flex, August 2026 card.
    snap = make_snapshot(
        energy=VariableRates(current=0.19),
        injection=InjectionRates(
            current=0.0638, factor=0.84, base=-0.028, month_indexed=True
        ),
    )
    live = _compute_injection_price(
        _bake_monthly_injection(snap, month_mean), entry, {}
    )
    quoted = _compare_injection_credit(snap, entry, {}, month_mean, month_mean, None)
    assert quoted == pytest.approx(live)
    assert quoted == pytest.approx(0.84 * month_mean - 0.028)
    # With no mean resolved there is nothing honest to put here, and the
    # card's printed figure stands, exactly as it did before.
    assert _compare_injection_credit(
        snap, entry, {}, None, None, None
    ) == pytest.approx(0.0638)


def test_a_per_slot_credit_is_quoted_on_the_month_it_settles_on() -> None:
    """Engie Empower Flextime prints one EPEXDAM formula per time-of-use band
    and a triplet resolved on last month's index. Each band re-prices on the
    delivery month, so the quote weights this month's three rates rather than
    last month's."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        TimeOfUseRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN, data={"solar_regime": "injection", "region": "wallonia"}
    )
    month_mean = 0.09
    snap = make_snapshot(
        energy=TimeOfUseRates(
            peak=0.16738,
            transition=0.13072,
            offpeak=0.09796,
            weekend_rule="weekend_no_peak",
        ),
        injection=InjectionRates(
            current=0.04918,
            peak=0.08417,
            transition=0.04834,
            offpeak=0.01465,
            month_indexed=True,
            factor_peak=0.906,
            base_peak=0.0,
            factor_transition=0.52,
            base_transition=0.0,
            factor_offpeak=0.155,
            base_offpeak=0.0,
        ),
    )
    quoted = _compare_injection_credit(snap, entry, {}, month_mean, month_mean, None)
    assert quoted is not None
    # Between this month's cheapest and dearest band, and clear of the
    # printed triplet's own range.
    assert 0.155 * month_mean <= quoted <= 0.906 * month_mean
    printed = _compare_injection_credit(snap, entry, {}, None, None, None)
    assert printed is not None
    assert quoted != pytest.approx(printed)


def test_a_cohort_respliced_hourly_credit_is_not_baked_to_a_month() -> None:
    """Cociter Tarif Variable indexes its two legs on different periods and
    says so: consumption monthly on BELIX, injection per hour. A signing
    cohort re-prices the ENERGY leg to a monthly one, and the feed-in must not
    follow it onto that index."""
    from custom_components.be_electricity_prices.compare_inputs import CreditYear
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN, data={"solar_regime": "injection", "region": "wallonia"}
    )
    inj = InjectionRates(factor=0.97, base=-0.021)
    raw = make_snapshot(energy=VariableRates(current=0.19), injection=inj)
    spliced = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.02), injection=inj
    )
    spots = {
        dt_util.utcnow().replace(minute=0, second=0, microsecond=0): 0.05,
    }
    quoted = _compare_injection_credit(
        spliced,
        entry,
        dict(spots),
        0.05,
        0.09,
        None,
        raw_snapshot=raw,
        credit_year=CreditYear(dict(spots), dict.fromkeys(spots, 1.0)),
    )
    # Priced off the day-ahead slots, not off the 0.09 month mean the energy
    # leg was handed.
    assert quoted == pytest.approx(0.97 * 0.05 - 0.021)


def test_a_cohort_signed_on_a_quarter_hour_card_is_credited_per_slot() -> None:
    """Trevion LifePowr was a quarter-hour contract from March to May 2026 and
    has been monthly since June. A cohort signed then is priced on its signing
    card's formula, which the live tick credits per slot; the page asked
    today's monthly card instead and flattened it to the month mean, about 200
    EUR a year of credit too much at 3000 kWh exported."""
    from custom_components.be_electricity_prices.compare_inputs import (
        _credit_index_for,
    )
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
        InjectionRates,
        SpotMonthlyRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"solar_regime": "injection", "region": "flanders", "api_key": "k"},
    )
    signed = InjectionRates(factor=1.0, base=-0.013)
    priced = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.02, quarter_hourly=True),
        injection=signed,
    )
    today = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.02), injection=signed
    )
    spots = {
        dt_util.utcnow().replace(minute=0, second=0, microsecond=0): 0.05,
    }
    quoted = _compare_injection_credit(
        priced, entry, dict(spots), 0.05, 0.15, None, raw_snapshot=today
    )
    # Off the day-ahead slots, as the tick prices it, not the 0.15 month mean.
    assert quoted == pytest.approx(1.0 * 0.05 - 0.013)
    assert _credit_index_for(entry, priced, own=True, raw=today) is None


def test_the_projection_credits_the_month_baked_leg_when_given_one() -> None:
    """The coordinator resolves a month-indexed credit once per tick; the
    projection reads that result rather than re-deriving it off the card,
    which would credit the previous month's index for a whole year."""
    import inspect

    from custom_components.be_electricity_prices import coordinator, projected_cost

    assert (
        "credited"
        in inspect.signature(projected_cost._compute_projected_year_cost).parameters
    )
    src = inspect.getsource(coordinator.BePricesCoordinator._tick_costs)
    assert "credited=injection_snapshot" in src


def test_the_quoted_rate_tracks_the_year_it_stands_in_for() -> None:
    """The compare page's per-kWh figure is a sampling of the year, and a
    sampling that misses by percent mis-ranks contracts.

    The Impact branch took one representative hour per CWaPE band, which is
    exact only when BOTH legs are banded on that schedule. They need not be:
    the CWaPE bands run every day of the week and the bi-horaire network bands
    do not, so an Impact card on a standard connection had its whole MEDIUM
    band priced at the distribution rate of the one hour sampled, and a
    time-of-use card on an Impact connection had the mirror done to its
    energy. Checked against the exact hour-weighted year, which is what the
    current_year_cost sensor beside this figure actually bills.
    """
    from datetime import timedelta

    from custom_components.be_electricity_prices.compare_weighting import (
        _tou_weighted_per_kwh,
    )
    from custom_components.be_electricity_prices.pricing import (
        DsoTariffMode,
        MeterType,
        compute_breakdown,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        ImpactRates,
        TimeOfUseRates,
    )
    from custom_components.be_electricity_prices.providers.base import (
        DsoOverlay,
        TaxOverlay,
    )
    from tests import make_snapshot

    dsos = {
        "ores": DsoOverlay(
            distribution_single=0.10,
            distribution_peak=0.12,
            distribution_offpeak=0.07,
            distribution_pic=0.15,
            distribution_medium=0.11,
            distribution_eco=0.06,
            transport=0.0145,
        )
    }
    taxes = TaxOverlay(
        federal_excise=0.05, energy_contribution=0.002, wallonia_renewables=0.031
    )
    # An evening-heavy residential shape, which is where a band mis-weighting
    # shows up worst.
    raw = [
        0.6,
        0.5,
        0.45,
        0.4,
        0.4,
        0.5,
        0.8,
        1.2,
        1.3,
        1.1,
        1.0,
        1.0,
        1.1,
        1.0,
        0.95,
        1.0,
        1.3,
        1.8,
        2.0,
        1.9,
        1.6,
        1.3,
        1.0,
        0.8,
    ]
    weights = {h: raw[h] / sum(raw) for h in range(24)}
    now = dt_util.now()

    def _exact(snap: Any, meter: MeterType, mode: DsoTariffMode) -> float:
        total = w = 0.0
        when = dt_util.start_of_local_day(date(now.year, 1, 1))
        end = dt_util.start_of_local_day(date(now.year + 1, 1, 1))
        while when < end:
            total += (
                compute_breakdown(
                    snap, "ores", "wallonia", when, None, meter, mode
                ).all_in
                * weights[when.hour]
            )
            w += weights[when.hour]
            when += timedelta(hours=1)
        return total / w

    cases: tuple[tuple[Any, MeterType, DsoTariffMode], ...] = (
        # An Impact card on a standard bi-horaire connection.
        (
            make_snapshot(
                energy=ImpactRates(pic=0.22, medium=0.18, eco=0.14),
                dsos=dsos,
                taxes=taxes,
            ),
            "bi",
            "bi_horaire",
        ),
        # Engie Empower Flextime on an Impact connection.
        (
            make_snapshot(
                energy=TimeOfUseRates(
                    peak=0.22,
                    transition=0.18,
                    offpeak=0.14,
                    weekend_rule="weekend_no_peak",
                ),
                dsos=dsos,
                taxes=taxes,
            ),
            "bi",
            "impact",
        ),
        # Luminus SmartFlex on an Impact connection: seasonal bands, so one
        # week is not enough whatever the network does.
        (
            make_snapshot(
                energy=TimeOfUseRates(
                    peak=0.22,
                    transition=0.18,
                    offpeak=0.14,
                    weekend_rule="smartflex_seasonal",
                ),
                dsos=dsos,
                taxes=taxes,
            ),
            "mono",
            "impact",
        ),
    )
    for snap, meter, mode in cases:
        quoted = _tou_weighted_per_kwh(
            snap, "ores", "wallonia", now, None, meter, mode, weights
        )
        exact = _exact(snap, meter, mode)
        assert quoted is not None
        # 0,5% is the residual a holiday-free representative week carries
        # against a year that has holidays in it, which every branch here has
        # always accepted. The sampling error this pins was seven times that.
        assert abs(quoted - exact) / exact < 0.005, (
            f"{type(snap.energy).__name__} on {mode}: "
            f"quoted {quoted:.6f} against {exact:.6f}"
        )


def test_which_month_index_a_feed_in_credit_settles_on() -> None:
    """Which delivery-month index each side's credit settles on.

    The compare page resolved a month mean only for a leg that carries a flag
    naming one. A feed-in formula on the expert custom monthly contract names
    no index at all, because its ENERGY leg does, so it fell through to the
    two-day day-ahead WINDOW mean -- not what such a contract bills, and it
    moves with the day the dialog was opened. Measured on a realistic
    September curve, 63 EUR a year at 3000 kWh exported.
    """
    from custom_components.be_electricity_prices import const
    from custom_components.be_electricity_prices.compare_inputs import _credit_index_for
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
        SpotMonthlyRates,
        VariableRates,
    )
    from tests import make_snapshot

    custom_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
            const.CONF_SUPPLIER: const.SUPPLIER_CUSTOM,
            const.CONF_CONTRACT: const.CUSTOM_CONTRACT_MONTHLY,
            const.CONF_CUSTOM_INJECTION_MODE: const.CUSTOM_INJECTION_MODE_FORMULA,
        },
    )
    plain_entry = MockConfigEntry(
        domain=DOMAIN, data={const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION}
    )
    formula = InjectionRates(factor=0.9, base=-0.01)

    # The energy leg names the index and the credit rides it.
    monthly = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.02), injection=formula
    )
    assert _credit_index_for(custom_entry, monthly, own=True) == "plain"

    # A card that names the month on the credit itself.
    named = make_snapshot(
        energy=VariableRates(current=0.19),
        injection=InjectionRates(
            current=0.05, factor=0.9, base=-0.01, month_indexed=True
        ),
    )
    assert _credit_index_for(plain_entry, named, own=True) == "plain"
    assert _credit_index_for(plain_entry, named, own=False) == "plain"

    # A card that names Belpex_SPP takes the solar-weighted mean on either
    # side; the entry-side opt-in is the own side only.
    spp_card = make_snapshot(
        energy=VariableRates(current=0.19),
        injection=InjectionRates(
            current=0.05, factor=0.9, base=-0.01, spp_indexed=True
        ),
    )
    assert _credit_index_for(plain_entry, spp_card, own=False) == "spp"
    # The entry-side opt-in does NOT reach a target: judged on that card
    # alone this is a plain month, not the solar-weighted one. Applying the
    # household's choice to a foreign formula inverted a credit once already.
    assert _credit_index_for(custom_entry, monthly, own=False) == "plain"
    assert _credit_index_for(custom_entry, monthly, own=True) == "plain"
    spp_opted_in = MockConfigEntry(
        domain=DOMAIN,
        data={
            **custom_entry.data,
            const.CONF_CUSTOM_INJECTION_SPP_WEIGHTED: True,
        },
    )
    assert _credit_index_for(spp_opted_in, monthly, own=True) == "spp"
    assert _credit_index_for(spp_opted_in, monthly, own=False) == "plain"

    # A per-slot credit is not a month at all.
    slot = make_snapshot(
        energy=FixedRates(single=0.20),
        injection=InjectionRates(
            current=0.053, factor=0.9, base=-0.01, slot_indexed=True
        ),
    )
    assert _credit_index_for(plain_entry, slot, own=True) is None

    # Cociter Tarif Variable indexes its two legs on different periods, and a
    # signing cohort splices a month-priced energy leg onto it. Judged on the
    # spliced snapshot it looks exactly like the first case above, so the RAW
    # card is what decides and the credit keeps its per-hour rate.
    cociter_raw = make_snapshot(
        energy=VariableRates(current=0.19),
        injection=InjectionRates(factor=0.97, base=-0.021),
    )
    spliced = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.02),
        injection=InjectionRates(factor=0.97, base=-0.021),
    )
    assert _credit_index_for(plain_entry, spliced, own=True) == "plain"
    assert _credit_index_for(plain_entry, spliced, own=True, raw=cociter_raw) is None


async def test_a_month_priced_energy_leg_carries_its_credit_to_the_month(
    hass: HomeAssistant,
) -> None:
    """A feed-in formula that names no index of its own settles on the one its
    ENERGY leg names, which is the delivery month.

    The expert custom monthly contract is the shape: coefficients and no flag,
    because the index is the energy leg's. The page resolved a month mean only
    for a leg carrying month_indexed or spp_indexed, so this one fell through
    to the two-day day-ahead WINDOW mean -- not what such a contract bills,
    and it moves with the day the dialog was opened. Measured on a realistic
    September curve: 63 EUR a year at 3000 kWh exported.
    """
    from statistics import fmean

    from custom_components.be_electricity_prices import const
    from custom_components.be_electricity_prices.compare_inputs import CreditYear
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
        _compute_injection_price,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
        VariableRates,
    )
    from tests import make_snapshot

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
            const.CONF_SUPPLIER: const.SUPPLIER_CUSTOM,
            const.CONF_CONTRACT: const.CUSTOM_CONTRACT_MONTHLY,
            const.CONF_CUSTOM_INJECTION_MODE: const.CUSTOM_INJECTION_MODE_FORMULA,
        },
    )
    leg = InjectionRates(factor=0.9, base=-0.01)
    snap = make_snapshot(
        supplier=const.SUPPLIER_CUSTOM,
        contract=const.CUSTOM_CONTRACT_MONTHLY,
        energy=SpotMonthlyRates(factor=1.0, base=0.02),
        injection=leg,
    )
    # A month, and the two-day window the dialog would have in front of it.
    spots = {
        dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        + timedelta(hours=h): 0.04 + 0.05 * (h / 96.0)
        for h in range(96)
    }
    month_mean = 0.0659
    window_mean = fmean(spots.values())
    assert window_mean != pytest.approx(month_mean, abs=1e-3)

    live = _compute_injection_price(
        _bake_monthly_injection(snap, month_mean), entry, {}
    )
    quoted = _compare_injection_credit(
        snap, entry, dict(spots), window_mean, month_mean, None, raw_snapshot=snap
    )
    assert quoted == pytest.approx(live)
    assert quoted == pytest.approx(0.9 * month_mean - 0.01)

    # And the shape this must NOT sweep in: a signing cohort splices a
    # month-priced energy leg onto Cociter Tarif Variable, whose card indexes
    # the two legs on different periods: consumption monthly, injection per
    # hour. Judged on the spliced snapshot it would lose its per-hour credit,
    # so the raw card is what decides.
    cociter_raw = make_snapshot(
        energy=VariableRates(current=0.19),
        injection=InjectionRates(factor=0.97, base=-0.021),
    )
    spliced = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.02),
        injection=InjectionRates(factor=0.97, base=-0.021),
    )
    per_slot = _compare_injection_credit(
        spliced,
        entry,
        dict(spots),
        window_mean,
        None,
        None,
        raw_snapshot=cociter_raw,
        credit_year=CreditYear(dict(spots), dict.fromkeys(spots, 1.0)),
    )
    assert per_slot is not None
    assert per_slot != pytest.approx(0.97 * month_mean - 0.021)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_credits_the_welcome_credit_on_both_sides(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card being quoted is credited what a customer signing it today is
    granted over the coming year, and the household's own row whatever is left
    of its first year. Crediting the own side alone put the real bill beside
    alternatives priced as though nobody had ever been granted one: Frank's
    Korting tier, which exists for its cashback, ranked as JN's loser."""
    from dataclasses import replace

    from custom_components.be_electricity_prices import cohort

    freezer.move_to("2026-09-11 12:00:00+02:00")
    own_plain = _stub_snapshot("eneco", "power_fix", 0.18)
    own_credited = replace(own_plain, welcome_credit_eur=200.0)
    other_plain = _stub_snapshot("cociter", "cociter_variable", 0.16)
    other_credited = replace(other_plain, welcome_credit_eur=200.0)

    async def _no_rows(
        _hass: HomeAssistant, _entity_id: str, _start: Any, _end: Any
    ) -> dict[Any, float]:
        return {}

    async def _quote(
        own_snap: Any, other_snap: Any, start: str | None
    ) -> tuple[float, float]:
        data: dict[str, Any] = {
            "supplier": "eneco",
            "contract": "power_fix",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "consumption_kwh": "sensor.house_total",
        }
        if start is not None:
            data["contract_start_date"] = start
        entry = MockConfigEntry(domain=DOMAIN, data=data, title="Eneco - Wallonia")
        entry.add_to_hass(hass)
        entry.runtime_data = _real_coordinator(hass, entry, own_snap)
        with (
            patch(
                "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
                new=_no_rows,
            ),
            # The signing month's card is the current one here, and the
            # archive is not to be fetched from a test.
            patch.object(
                compare_household,
                "signing_month_snapshot",
                AsyncMock(return_value=own_snap),
            ),
            patch.object(
                cohort,
                "_cohort_legs",
                AsyncMock(return_value=cohort._CohortLegs(None, None)),
            ),
        ):
            ph = await _drive_compare(hass, entry, other_snap=other_snap)
        assert ph["error"] == "", ph["error"]
        return float(ph["current_annual"]), float(ph["compare_annual"])

    # Signed 100 days ago: 265 of the own first year are still ahead.
    own0, other0 = await _quote(own_plain, other_plain, "2026-06-03")
    own1, other1 = await _quote(own_credited, other_credited, "2026-06-03")
    assert own0 - own1 == pytest.approx(200.0 * 265 / 365, abs=0.01)
    assert other0 - other1 == pytest.approx(200.0, abs=0.01)

    # With no start date the own side has no first year to place a credit in,
    # while a card being quoted is still a signing today.
    own2, other2 = await _quote(own_credited, other_credited, None)
    assert own2 == pytest.approx(own0, abs=0.01)
    assert other0 - other2 == pytest.approx(200.0, abs=0.01)

    # A card naming the month a contract must be signed in grants nothing to
    # one signed in September: Bolt serves last month's card on the 1st while
    # the new one is unpublished, and a quote was credited its offer.
    august = replace(other_credited, welcome_credit_signing_month=date(2026, 8, 1))
    _own3, other3 = await _quote(own_plain, august, None)
    assert other3 == pytest.approx(other0, abs=0.01)
    september = replace(august, welcome_credit_signing_month=date(2026, 9, 1))
    _own4, other4 = await _quote(own_plain, september, None)
    assert other0 - other4 == pytest.approx(200.0, abs=0.01)


def test_an_impact_candidate_splits_the_households_year_into_its_own_bands() -> None:
    """A bi-hourly household quoting a Tarif Impact candidate handed it the
    day/night pair. The candidate has three registers, so its article 81
    rebate fell back to the clock and spread the midday export over the
    evening peak: on Bolt, OCTA+ and Eneco's Walloon cards, 23 to 178 EUR a
    year short. The candidate's pair is the household's shapes cut its way."""
    import dataclasses
    import math

    from custom_components.be_electricity_prices.compare_inputs import (
        _HouseholdQuote,
    )
    from custom_components.be_electricity_prices.compare_quote import (
        _annual_network_rebate,
    )
    from custom_components.be_electricity_prices.compare_weighting import (
        _register_weights,
    )
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot

    draw = {h: 2.0 if 17 <= h < 22 else 1.0 if 7 <= h < 17 else 0.6 for h in range(24)}
    sun = {
        h: math.exp(-((h + 0.5 - 13.0) ** 2) / 8.0) if 6 <= h < 21 else 0.0
        for h in range(24)
    }
    own = tuple(
        _register_weights("wallonia", shape, meter="bi", dso_mode="bi_horaire")
        for shape in (draw, sun)
    )
    fields: dict[str, Any] = {
        f.name: None for f in dataclasses.fields(_HouseholdQuote)
    } | {
        "region": "wallonia",
        "current_meter": "bi",
        "dso_mode": "bi_horaire",
        "hour_weights": draw,
        "inj_hour_weights": sun,
        "register_weights": own,
    }
    hh = _HouseholdQuote(**fields)
    assert hh.register_weights_for("bi", "bi_horaire") is own
    bands = hh.register_weights_for("bi", "impact")
    assert len(bands[0]) == len(bands[1]) == 3

    snap = make_snapshot(
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.1198,
                distribution_peak=0.1327,
                distribution_offpeak=0.0739,
                distribution_pic=0.1657,
                distribution_medium=0.1083,
                distribution_eco=0.0509,
                transport=0.0274,
                prosumer_eur_per_kva_year=85.84,
            )
        }
    )
    entry = make_entry(
        region="wallonia",
        dso="ores",
        meter="bi",
        dso_tariff_mode="impact",
        solar_regime="compensation",
        solar_kva=5.0,
        double_flow_meter=True,
    )

    def rebate(weights: Any) -> float:
        return _annual_network_rebate(snap, entry, "bi", 3500.0, 3000.0, weights, 1.0)

    # The day/night pair falls back to the clock; the bands, cut from the
    # household's own shapes, put the export where the sun is.
    assert rebate(bands) - rebate(own) > 100.0

    # And every candidate's annual bill on the page takes its own cut.
    from tests import compare_page_calls

    for name, call in compare_page_calls("_annual_bill"):
        if len(call.args) < 2 or ast.unparse(call.args[1]) != "target_entry":
            continue
        weights = {kw.arg: kw.value for kw in call.keywords}["register_weights"]
        assert "register_weights_for" in ast.unparse(weights), (
            f"{name}:{call.lineno} quotes a candidate on the household's registers"
        )


def test_every_candidate_welcome_credit_reads_the_signing_month() -> None:
    """A candidate is credited the card it is quoted on, as though signed
    today. Both ranking and quote did that through _annual_welcome_credit
    with the card as both arguments, which skipped the card's signing month,
    so a candidate call must go through _candidate_welcome_credit instead."""
    from tests import compare_page_calls

    for name, call in compare_page_calls("_annual_welcome_credit"):
        first, second = (ast.dump(arg) for arg in call.args[:2])
        assert first != second, (
            f"{name}:{call.lineno} credits a candidate past its signing month"
        )
    assert compare_page_calls("_candidate_welcome_credit")


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_fallback_prices_the_own_row_across_a_recorded_switch(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A target with no month archive sends the page's year-to-date to the
    one-rate model, which priced the whole window on the current contract
    and dropped what the household paid before a recorded switch. The own
    row has to read what current_year_cost reads: the entry's contract from
    the switch on, plus the earlier contract's priced days."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.be_electricity_prices.contract_periods import (
        PricedPeriod,
        PricedPeriods,
        periods_key,
        previous_periods,
    )
    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.ytd_cost import (
        _compute_current_year_cost,
    )

    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = {
        "supplier": "engie",
        "contract": "engie_easy_fixed",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "consumption_kwh": "sensor.cons",
        "solar_regime": "none",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **held,
            "supplier": "eneco",
            "contract": "power_fix",
            "contract_start_date": "2026-06-15",
            "previous_contracts": [{"until": "2026-06-15", "data": held}],
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.20))
    entry.runtime_data = coord
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    coord._previous_priced = PricedPeriods(
        key=periods_key(periods),
        day=date(2026, 9, 24),
        month=date(2026, 9, 1),
        rows=(
            PricedPeriod(
                start=date(2026, 1, 1),
                end=date(2026, 6, 14),
                supplier="engie",
                contract="engie_easy_fixed",
                cost=250.0,
                month_cost=None,
                stand_in=False,
            ),
        ),
    )

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        return _spread(2400.0, start, end) if entity_id == "sensor.cons" else {}

    with patch(
        "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        page = await _drive_compare(
            hass,
            entry,
            other_snap=_stub_snapshot(
                "totalenergies", "totalenergies_electricite_fixe", 0.22
            ),
            other_supplier="totalenergies",
            other_contract="totalenergies_electricite_fixe",
        )
        own = await _compute_current_year_cost(
            hass,
            async_get_clientsession(hass),
            get("eneco"),
            coord._snapshot,
            entry,
            historical_spots={},
            spot_quarters={},
            billed_peak_kw=coord._peak_kw,
            window_start_override=date(2026, 6, 15),
            snapshot_raw=coord._snapshot_raw,
        )
    assert own is not None
    assert page["compare_ytd"] != "-"
    assert page["current_ytd"] == f"{own + 250.0:.2f}"


def test_an_empty_spot_cache_covers_no_window() -> None:
    """On 1 January, or on the first day of a contract billed from its start,
    the window has no closed day yet, and an empty cache answered that it
    covered it. A spot-priced side then took the archive engine with no
    spots and dropped that day's energy. Today's own hours are what cover
    such a window; a longer one needs every closed day."""
    from custom_components.be_electricity_prices.compare_inputs import _spots_cover

    def _day(d: date) -> dict[datetime, float]:
        start = dt_util.start_of_local_day(d).astimezone(UTC)
        return {start + timedelta(hours=h): 0.10 for h in range(24)}

    new_year = date(2026, 1, 1)
    assert not _spots_cover({}, new_year, new_year)
    assert _spots_cover(_day(new_year), new_year, new_year)
    signed = date(2026, 9, 15)
    assert not _spots_cover({}, signed, signed)
    assert not _spots_cover(_day(signed - timedelta(days=1)), signed, signed)
    assert _spots_cover(_day(signed), signed, signed)
    # A longer window: every closed day, today still filling in.
    week = {}
    for back in range(1, 8):
        week.update(_day(signed - timedelta(days=back)))
    assert _spots_cover(week, signed - timedelta(days=7), signed)
    del week[next(iter(week))]
    assert _spots_cover(week, signed - timedelta(days=7), signed)
    gap = {
        k: v
        for k, v in week.items()
        if dt_util.as_local(k).date() != signed - timedelta(days=3)
    }
    assert not _spots_cover(gap, signed - timedelta(days=7), signed)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_measures_both_sides_from_where_the_year_was_billed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A first contract that billed its year from its own start date keeps
    doing so after a switch, but recording the switch unticks the box on the
    entry, whose window then opens on 1 January. The own row began on the old
    contract's start date while the quoted side, the kWh read and the "since"
    date began in January: a Wallonia household with a March start read 671
    EUR of phantom saving. Both sides cover the days the year was billed."""
    from custom_components.be_electricity_prices.contract_periods import (
        PricedPeriod,
        PricedPeriods,
        periods_key,
        previous_periods,
    )

    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = {
        "supplier": "engie",
        "contract": "engie_easy_fixed",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "consumption_kwh": "sensor.cons",
        "solar_regime": "none",
        "contract_start_date": "2026-03-15",
        "ytd_from_contract_start": True,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **held,
            "supplier": "eneco",
            "contract": "power_fix",
            "contract_start_date": "2026-06-15",
            "ytd_from_contract_start": False,
            "previous_contracts": [{"until": "2026-06-15", "data": held}],
        },
        title="Eneco - Wallonia",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.20))
    entry.runtime_data = coord
    periods = previous_periods(entry.data, date(2026, 1, 1), date(2026, 9, 24))
    assert periods[0].start == date(2026, 3, 15)
    coord._previous_priced = PricedPeriods(
        key=periods_key(periods),
        day=date(2026, 9, 24),
        month=date(2026, 9, 1),
        rows=(
            PricedPeriod(
                start=date(2026, 3, 15),
                end=date(2026, 6, 14),
                supplier="engie",
                contract="engie_easy_fixed",
                cost=250.0,
                month_cost=None,
                stand_in=False,
            ),
        ),
    )

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        # Ten kWh every day of the year, so the window's kWh says which days
        # were read.
        if entity_id != "sensor.cons":
            return {}
        return {start + timedelta(days=i): 10.0 for i in range((end - start).days + 1)}

    from custom_components.be_electricity_prices import ytd_cost

    real_walk = ytd_cost._compute_current_year_cost
    quoted_from: list[date | None] = []

    async def _walk(*args: Any, **kw: Any) -> Any:
        if kw.get("contract_override"):
            quoted_from.append(kw.get("window_start_override"))
        return await real_walk(*args, **kw)

    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
            new=_fake_recorder_daily_kwh,
        ),
        patch.object(ytd_cost, "_compute_current_year_cost", _walk),
    ):
        page = await _drive_compare(
            hass,
            entry,
            other_snap=_stub_snapshot("engie", "engie_easy_fixed", 0.22),
            other_supplier="engie",
            other_contract="engie_easy_fixed",
        )
    assert page["ytd_from"] == "15/03/2026"
    # 15 March to 24 September inclusive: 194 days.
    assert page["ytd_kwh"] == "1940"
    # The quoted card is walked over the same days.
    assert quoted_from == [date(2026, 3, 15)]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_prices_a_dynamic_own_year_on_the_spots_it_holds(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A dynamic entry's coordinator holds the year's day-ahead, since its
    own bill needs every hour of it. The page still sent any spot-priced
    side to the one-rate model, which priced the whole year at a recent mean
    spot, so the own row sat 5 to 11% off the current_year_cost sensor
    beside it. With the spots in hand the own row is the sensor's figure."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
    )
    from custom_components.be_electricity_prices.ytd_cost import (
        _compute_current_year_cost,
    )
    from tests import make_snapshot

    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        supplier="engie",
        contract="engie_dynamic",
        consumption_kwh="sensor.cons",
        solar_regime="none",
        api_key="valid-token",
    )
    entry.add_to_hass(hass)
    own_card = make_snapshot(
        supplier="engie",
        contract="engie_dynamic",
        energy=DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=60.0),
    )
    coord = _real_coordinator(hass, entry, own_card)
    entry.runtime_data = coord
    # Dear in the first half of the year, cheap since: a recent mean says
    # nothing about what the year's kWh cost.
    hour = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    now = dt_util.utcnow()
    while hour < now:
        coord._historical_spots[hour] = 0.20 if hour.month < 7 else 0.05
        hour += timedelta(hours=1)

    coord._spot_cache = {
        dt_util.start_of_local_day().astimezone(UTC) + timedelta(hours=h): 0.05
        for h in range(24)
    }

    async def _fake_deltas(
        _hass: HomeAssistant, entity_id: str, start: date, end: date, period: str
    ) -> list[tuple[datetime, float]]:
        # A flat 0,3 kWh an hour: the hourly engine and the daily one-rate
        # model read the same household.
        if entity_id != "sensor.cons":
            return []
        step = timedelta(hours=1 if period == "hour" else 24)
        kwh = 0.3 if period == "hour" else 7.2
        slot = dt_util.start_of_local_day(start).astimezone(UTC)
        stop = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
        out = []
        while slot < min(stop, now):
            out.append((slot, kwh))
            slot += step
        return out

    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_deltas",
            new=_fake_deltas,
        ),
        patch(
            "custom_components.be_electricity_prices.energy_meters._live_today_kwh",
            new=AsyncMock(return_value=None),
        ),
    ):
        page = await _drive_compare(
            hass,
            entry,
            other_snap=_stub_snapshot("eneco", "power_fix_one", 0.18),
            other_supplier="eneco",
            other_contract="power_fix_one",
        )
        sensor = await _compute_current_year_cost(
            hass,
            async_get_clientsession(hass),
            get("engie"),
            coord._snapshot,
            entry,
            historical_spots=coord._historical_spots,
            spot_quarters=coord._historical_spot_quarters,
            billed_peak_kw=coord._peak_kw,
            snapshot_raw=coord._snapshot_raw,
        )
    assert sensor is not None
    assert page["current_ytd"] == f"{sensor:.2f}"
    assert page["compare_ytd"] != "-"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_prices_the_own_row_as_the_sensor_on_the_fallback_too(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The own row is the household's actual year, so it reads what the
    current_year_cost sensor reads whichever model prices the quoted side. A
    spot cache one day short sent a dynamic household's page to the one-rate
    model, which priced the own year too at a recent mean spot, far off the
    sensor beside it. Only the quoted side stays on that model."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.be_electricity_prices.providers import get
    from custom_components.be_electricity_prices.providers._rates import (
        DynamicRates,
    )
    from custom_components.be_electricity_prices.ytd_cost import (
        _compute_current_year_cost,
    )
    from tests import make_snapshot

    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        supplier="engie",
        contract="engie_dynamic",
        consumption_kwh="sensor.cons",
        solar_regime="none",
        api_key="valid-token",
    )
    entry.add_to_hass(hass)
    own_card = make_snapshot(
        supplier="engie",
        contract="engie_dynamic",
        energy=DynamicRates(factor=1.0, base=0.02, yearly_fixed_fee=60.0),
    )
    coord = _real_coordinator(hass, entry, own_card)
    entry.runtime_data = coord
    # Dear in the first half of the year, cheap since, and one day of March
    # never fetched, so the cache does not cover the window.
    hour = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    now = dt_util.utcnow()
    while hour < now:
        if dt_util.as_local(hour).date() != date(2026, 3, 10):
            coord._historical_spots[hour] = 0.20 if hour.month < 7 else 0.05
        hour += timedelta(hours=1)
    coord._spot_cache = {
        dt_util.start_of_local_day().astimezone(UTC) + timedelta(hours=h): 0.05
        for h in range(24)
    }

    async def _fake_deltas(
        _hass: HomeAssistant, entity_id: str, start: date, end: date, period: str
    ) -> list[tuple[datetime, float]]:
        if entity_id != "sensor.cons":
            return []
        step = timedelta(hours=1 if period == "hour" else 24)
        kwh = 0.3 if period == "hour" else 7.2
        slot = dt_util.start_of_local_day(start).astimezone(UTC)
        stop = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
        out = []
        while slot < min(stop, now):
            out.append((slot, kwh))
            slot += step
        return out

    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_deltas",
            new=_fake_deltas,
        ),
        patch(
            "custom_components.be_electricity_prices.energy_meters._live_today_kwh",
            new=AsyncMock(return_value=None),
        ),
    ):
        page = await _drive_compare(
            hass,
            entry,
            other_snap=_stub_snapshot("eneco", "power_fix_one", 0.18),
            other_supplier="eneco",
            other_contract="power_fix_one",
        )
        sensor = await _compute_current_year_cost(
            hass,
            async_get_clientsession(hass),
            get("engie"),
            coord._snapshot,
            entry,
            historical_spots=coord._historical_spots,
            spot_quarters=coord._historical_spot_quarters,
            billed_peak_kw=coord._peak_kw,
            snapshot_raw=coord._snapshot_raw,
        )
    assert sensor is not None
    assert page["current_ytd"] == f"{sensor:.2f}"
    assert page["compare_ytd"] != "-"


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("contract", "default"), [("frank_dynamic_plus", True), ("bolt_plenty", False)]
)
async def test_compare_settlement_defaults_only_from_the_own_supplier(
    hass: HomeAssistant, contract: str, default: bool
) -> None:
    """A Frank household on the quarter-hour grid quoting Bolt's variable card
    had the target's box pre-ticked from its own answer, which quotes the Bolt
    card dynamic. The grid is an arrangement with the supplier, so another
    Frank tier starts from the household's answer and Bolt's card unticked."""
    entry = make_entry(
        supplier="frank",
        contract="frank_dynamic",
        region="flanders",
        dso="fluvius_zenne_dijle",
        meter="dynamic",
        quarter_hourly=True,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("frank", "frank_dynamic", 0.18)
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supplier": contract.split("_")[0]}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"contract": contract}
    )
    assert result["step_id"] == "compare_settlement"
    schema = result["data_schema"]
    assert schema is not None
    box = next(k for k in schema.schema if str(k) == "quarter_hourly")
    assert box.default() is default


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("own_quarter_hourly", "quoted_quarter_hourly"), [(True, False), (False, True)]
)
async def test_compare_ytd_quotes_the_target_on_the_settlement_asked(
    hass: HomeAssistant,
    freezer: Any,
    own_quarter_hourly: bool,
    quoted_quarter_hourly: bool,
) -> None:
    """The settlement step answers for the quoted side, and the year-to-date
    engine has to bill that side on it. The entry it was handed kept the
    household's own answer, so a quarter-hourly household quoting a Bolt card
    on monthly settlement had every archived month resolved as dynamic: the
    static walk dropped them all and the quoted year came out at its fees."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    freezer.move_to("2026-03-10 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_plenty",
        region="flanders",
        dso="fluvius_zenne_dijle",
        meter="dynamic",
        quarter_hourly=own_quarter_hourly,
        solar_regime="none",
        api_key="key",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("bolt", "bolt_plenty", 0.18))
    start = datetime(2025, 12, 31, 23, tzinfo=UTC)
    coord._historical_spots = {start + timedelta(hours=h): 0.1 for h in range(24 * 70)}
    entry.runtime_data = coord
    fake = replace(
        EXTRACTORS["bolt"],
        fetch=AsyncMock(return_value=_stub_snapshot("bolt", "bolt_plenty", 0.16)),
        probe=None,
    )
    seen: list[Any] = []

    async def _engine(*args: Any, **kwargs: Any) -> float:
        if "contract_override" in kwargs:
            seen.append(args[4])
        return 100.0

    with (
        patch.dict(EXTRACTORS, {"bolt": fake}),
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _engine,
        ),
        patch(
            "custom_components.be_electricity_prices.contract_periods"
            ".with_previous_contracts",
            AsyncMock(side_effect=lambda *a, **k: a[5]),
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": "bolt"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"contract": "bolt_plenty"}
        )
        assert result["step_id"] == "compare_settlement"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"quarter_hourly": quoted_quarter_hourly}
        )
        if result["step_id"] == "compare_meter":
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"meter": "dynamic"}
            )
        result = await _pass_compare_solar(hass, entry, result)
        assert result["step_id"] == "compare_result", result

    assert seen, "the quoted side never reached the year-to-date engine"
    assert [target.data.get("quarter_hourly") for target in seen] == [
        quoted_quarter_hourly
    ] * len(seen)


async def test_compare_weights_the_month_it_fetched_on_the_load_profile(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An RLP-indexed card is quoted on the load-weighted mean of the month
    the page fetched. The plain mean was taken on the copy the fetch filled
    and the weighted one on the coordinator, which never sees that fetch, so
    an entry holding no spots of its own priced the card on today alone."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _rlp_weighted_month_mean,
    )

    freezer.move_to("2026-09-20 12:00:00+02:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    weights = {
        (9, day, hour): 2.0 if hour == 19 else 1.0
        for day in range(1, 31)
        for hour in range(24)
    }
    coord._rlp_weights = weights
    coord._rlp_blend = "distinct"
    coord._rlp_blend_weights = {"distinct": weights}
    first = dt_util.start_of_local_day(date(2026, 9, 1)).astimezone(UTC)
    today = dt_util.start_of_local_day(date(2026, 9, 20)).astimezone(UTC)
    month = {
        first + timedelta(hours=h): (
            0.30 if dt_util.as_local(first + timedelta(hours=h)).hour == 19 else 0.05
        )
        for h in range(int((today - first).total_seconds() // 3600))
    }
    coord._spot_cache = {today + timedelta(hours=h): 0.01 for h in range(24)}
    assert not coord._historical_spots

    async def _fetch(
        self: Any, start: Any, end: Any, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        self._historical_spots.update(month)

    card = replace(
        _stub_snapshot("energyvision", "x", 0.2),
        energy=SpotMonthlyRates(factor=1.0, base=0.0, rlp_indexed=True),
    )
    engine = _SweepEngine(hass, entry, {"api_key": "key"})  # type: ignore[arg-type]
    with patch.object(BePricesCoordinator, "_ensure_historical_spots", _fetch):
        household = await engine._resolve_household(
            coord, candidates=[("energyvision", "x", False)]
        )
        quoted = await household.spot_for(card)

    # The month to date with today's curve, which is what the plain mean
    # beside it averages.
    expected = _rlp_weighted_month_mean(
        {**month, **coord._spot_cache}, weights, 2026, 9
    )
    assert expected is not None
    assert quoted == pytest.approx(expected)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_compare_ytd_fallback_credits_the_welcome_credit_the_engine_does(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A candidate's year-to-date welcome credit runs from the household's
    own start date on both paths. The simple model, taken when a side keeps
    no month archive, started it today, so a 200 EUR pro-rata credit came
    out at one day of it beside an own row credited in full."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_fetched_at,
        _monthly_snapshots,
    )

    freezer.move_to("2026-10-05 12:00:00+02:00")
    entry = make_entry(
        supplier="eneco",
        contract="power_fix",
        consumption_kwh="sensor.cons",
        solar_regime="none",
        contract_start_date="2026-03-15",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    now = dt_util.utcnow()

    async def _fake_deltas(
        _h: Any, entity_id: str, start: date, end: date, period: str
    ) -> list[tuple[datetime, float]]:
        if entity_id != "sensor.cons":
            return []
        step = timedelta(hours=1 if period == "hour" else 24)
        kwh = 0.4 if period == "hour" else 9.6
        slot = dt_util.start_of_local_day(start).astimezone(UTC)
        stop = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
        out = []
        while slot < min(stop, now):
            out.append((slot, kwh))
            slot += step
        return out

    async def _page(other_snap: Any, archive: bool) -> float:
        fake_own = replace(
            EXTRACTORS["eneco"],
            fetch=AsyncMock(return_value=coord._snapshot),
            probe=None,
            fetch_for_month=AsyncMock(return_value=None),
        )
        fake_other = replace(
            EXTRACTORS["engie"],
            fetch=AsyncMock(return_value=other_snap),
            probe=None,
            fetch_for_month=AsyncMock(return_value=None) if archive else None,
        )
        with patch.dict(EXTRACTORS, {"eneco": fake_own, "engie": fake_other}):
            placeholders = await _drive_compare(
                hass,
                entry,
                other_snap=other_snap,
                other_supplier="engie",
                other_contract="engie_easy_fixed",
            )
        return float(placeholders["compare_ytd"])

    plain = _stub_snapshot("engie", "engie_easy_fixed", 0.15)
    credited = replace(plain, welcome_credit_eur=200.0)
    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_deltas",
            new=_fake_deltas,
        ),
        patch(
            "custom_components.be_electricity_prices.energy_meters._live_today_kwh",
            new=AsyncMock(return_value=None),
        ),
    ):
        engine = await _page(plain, True) - await _page(credited, True)
        fallback = await _page(plain, False) - await _page(credited, False)
    # 205 of 365 days of 200 EUR, on both paths.
    assert engine == pytest.approx(200.0 * 205 / 365, abs=0.02)
    assert fallback == pytest.approx(engine, abs=0.02)

    # The own contract, quoted on its own facts, off the card it was signed on
    # and not today's, which grants the 200 EUR.
    march = ("eneco", "power_fix", "wallonia", "2026-03")

    async def _own_page(granted: float, archive: bool) -> float:
        _monthly_snapshots(hass)[march] = replace(
            coord._snapshot, welcome_credit_eur=granted
        )
        _monthly_fetched_at(hass)[march] = dt_util.utcnow()
        fake = replace(
            EXTRACTORS["eneco"],
            fetch_for_month=AsyncMock(return_value=None),
            # Or one that begins after the window does.
            archive_covers=lambda _c, _r, month: archive or month.month > 1,
        )
        with patch.dict(EXTRACTORS, {"eneco": fake}):
            placeholders = await _drive_compare(
                hass,
                entry,
                other_snap=replace(coord._snapshot, welcome_credit_eur=200.0),
                other_supplier="eneco",
                other_contract="power_fix",
            )
        return float(placeholders["compare_ytd"])

    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_deltas",
            new=_fake_deltas,
        ),
        patch(
            "custom_components.be_electricity_prices.energy_meters._live_today_kwh",
            new=AsyncMock(return_value=None),
        ),
    ):
        for archive in (True, False):
            credit = await _own_page(0.0, archive) - await _own_page(35.0, archive)
            assert credit == pytest.approx(35.0 * 205 / 365, abs=0.02)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("archive", [True, False], ids=["engine", "fallback"])
async def test_the_own_contract_is_credited_on_the_pages_direct_debit_answer(
    hass: HomeAssistant, freezer: Any, archive: bool
) -> None:
    """A Mega card pays part of its credit to those paying by direct debit, and
    the page asks a household that never said whether it does. Quoted on its own
    contract, it read the entry's missing answer off the card it signed, whichever
    was given: over the coming year on every contract, over the year to date
    where the months cannot be walked."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_fetched_at,
        _monthly_snapshots,
    )

    freezer.move_to("2026-10-05 12:00:00+02:00")
    own = ("mega", "mega_smart_fixed")
    entry = make_entry(
        supplier=own[0],
        contract=own[1],
        consumption_kwh="sensor.cons",
        solar_regime="none",
        contract_start_date="2026-03-15",
    )
    entry.add_to_hass(hass)
    today = _stub_snapshot(*own, 0.18)
    entry.runtime_data = _real_coordinator(hass, entry, today)
    march = (*own, "wallonia", "2026-03")
    _monthly_snapshots(hass)[march] = replace(
        today, welcome_credit_eur=100.0, welcome_credit_direct_debit_eur=40.0
    )
    _monthly_fetched_at(hass)[march] = dt_util.utcnow()

    async def _flat(
        _h: Any, _id: str, start: date, end: date, period: str
    ) -> list[tuple[datetime, float]]:
        step = timedelta(hours=1 if period == "hour" else 24)
        slot = dt_util.start_of_local_day(start).astimezone(UTC)
        stop = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
        out = []
        while slot < min(stop, dt_util.utcnow()):
            out.append((slot, 0.4 if period == "hour" else 9.6))
            slot += step
        return out

    fake = replace(
        EXTRACTORS["mega"],
        fetch_for_month=AsyncMock(return_value=None),
        archive_covers=lambda _c, _r, month: archive or month.month > 1,
    )
    meters = "custom_components.be_electricity_prices.energy_meters"
    with (
        patch.dict(EXTRACTORS, {"mega": fake}),
        patch(f"{meters}._recorder_deltas", new=_flat),
        patch(f"{meters}._live_today_kwh", new=AsyncMock(return_value=None)),
    ):
        paid, not_paid = [
            await _compare_placeholders(
                hass,
                entry,
                supplier=own[0],
                contract=own[1],
                target_snapshot=today,
                direct_debit=answer,
            )
            for answer in (True, False)
        ]

    def moved(token: str) -> float:
        return float(not_paid[token]) - float(paid[token])

    # 205 of the first year's 365 days have gone by.
    assert moved("compare_ytd") == pytest.approx(40.0 * 205 / 365, abs=0.02)
    assert moved("compare_annual") == pytest.approx(40.0 * 160 / 365, abs=0.3)
    assert moved("current_ytd") == moved("current_annual") == 0.0


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("measured", [None, 3000.0])
async def test_compare_ytd_fallback_credits_the_feed_in_bonus_on_the_engine_volume(
    hass: HomeAssistant, freezer: Any, measured: float | None
) -> None:
    """A first-year feed-in bonus rides a full measured year of export, else
    nothing, on the engine's year to date. The simple model multiplied it by
    the page's raw window of export instead, so a household with ten months
    of it was credited a bonus there that the engine beside it refused, and
    one with a year measured was credited on a different volume."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    freezer.move_to("2026-10-05 12:00:00+02:00")
    entry = make_entry(
        supplier="eneco",
        contract="power_fix",
        consumption_kwh="sensor.cons",
        injection_kwh="sensor.inj",
        solar_regime="injection",
        contract_start_date="2026-03-15",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    coord._annual_injection_kwh = measured
    entry.runtime_data = coord
    now = dt_util.utcnow()

    async def _fake_deltas(
        _h: Any, entity_id: str, start: date, end: date, period: str
    ) -> list[tuple[datetime, float]]:
        step = timedelta(hours=1 if period == "hour" else 24)
        per_hour = {"sensor.cons": 0.4, "sensor.inj": 0.3}.get(entity_id)
        if per_hour is None:
            return []
        kwh = per_hour if period == "hour" else per_hour * 24
        # Ten months of export: short of the year the bonus needs.
        first = max(start, date(2025, 12, 1)) if entity_id == "sensor.inj" else start
        slot = dt_util.start_of_local_day(first).astimezone(UTC)
        stop = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
        out = []
        while slot < min(stop, now):
            out.append((slot, kwh))
            slot += step
        return out

    async def _page(other_snap: Any, archive: bool) -> float:
        fake_own = replace(
            EXTRACTORS["eneco"],
            fetch=AsyncMock(return_value=coord._snapshot),
            probe=None,
            fetch_for_month=AsyncMock(return_value=None),
        )
        fake_other = replace(
            EXTRACTORS["mega"],
            fetch=AsyncMock(return_value=other_snap),
            probe=None,
            fetch_for_month=AsyncMock(return_value=None) if archive else None,
        )
        with patch.dict(EXTRACTORS, {"eneco": fake_own, "mega": fake_other}):
            placeholders = await _drive_compare(
                hass,
                entry,
                other_snap=other_snap,
                other_supplier="mega",
                other_contract="mega_online_fixed",
            )
        return float(placeholders["compare_ytd"])

    plain = replace(
        _stub_snapshot("mega", "mega_online_fixed", 0.15),
        welcome_credit_kind="pro_rata",
    )
    bonus = replace(plain, welcome_credit_injection_eur_per_kwh=0.0106)
    with (
        patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_deltas",
            new=_fake_deltas,
        ),
        patch(
            "custom_components.be_electricity_prices.energy_meters._live_today_kwh",
            new=AsyncMock(return_value=None),
        ),
    ):
        engine = await _page(plain, True) - await _page(bonus, True)
        fallback = await _page(plain, False) - await _page(bonus, False)
    # 205 of the first year's 365 days of the bonus on the measured year.
    expected = 0.0 if measured is None else 0.0106 * measured * 205 / 365
    assert engine == pytest.approx(expected, abs=0.02)
    assert fallback == pytest.approx(engine, abs=0.02)


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("old_sensor", "quoted"), [("sensor.cons", "123.00"), ("sensor.old_cons", "-")]
)
async def test_compare_leaves_the_year_to_date_out_after_rewired_meters(
    hass: HomeAssistant, freezer: Any, old_sensor: str, quoted: str
) -> None:
    """The own row prices an earlier contract on the sensors kept with it; the
    quoted side can only replay the entry's own. Rewired at the switch, those
    hold none of the earlier contract's days, which the quote then billed at
    its fees alone: hundreds of euros of saving that do not exist. The page
    leaves the year to date out and says why."""
    from custom_components.be_electricity_prices import contract_periods

    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = {
        "supplier": "engie",
        "contract": "engie_easy_fixed",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        "solar_regime": "none",
        "consumption_kwh": old_sensor,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **held,
            "supplier": "eneco",
            "contract": "power_fix",
            "consumption_kwh": "sensor.cons",
            "contract_start_date": "2026-06-15",
            "previous_contracts": [{"until": "2026-06-15", "data": held}],
        },
        title="Eneco after a switch",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    with (
        patch.object(
            contract_periods, "price_previous_periods", AsyncMock(return_value=[])
        ),
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            AsyncMock(return_value=123.0),
        ),
    ):
        page = await _drive_compare(
            hass,
            entry,
            other_snap=_stub_snapshot("mega", "mega_online_fixed", 0.16),
            other_supplier="mega",
            other_contract="mega_online_fixed",
        )

    assert page["compare_ytd"] == quoted
    assert ("other meter sensors" in page["card_note"]) is (quoted == "-")


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(("keyless", "step"), [(True, "sweep"), (False, "key")])
async def test_the_sweep_asks_for_a_key_only_without_a_day_ahead_source(
    hass: HomeAssistant, freezer: Any, keyless: bool, step: str
) -> None:
    """On the injection regime most of the cell credits its feed-in on the
    day-ahead, so an entry without a key is asked for a token before the
    ranking. One on the keyless setting fetches the day-ahead itself and goes
    straight to the sweep."""
    from custom_components.be_electricity_prices.compare_sweep_flow import (
        _SweepStepsMixin,
    )

    freezer.move_to("2026-04-29 13:00:00+02:00")
    entry = make_entry(solar_regime="injection", solar_kva=5.0, keyless_spots=keyless)
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )

    async def _sweep(self: Any, user_input: Any = None) -> Any:
        return self.async_abort(reason="sweep")

    with patch.object(_SweepStepsMixin, "async_step_compare_all_progress", _sweep):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
    if step == "sweep":
        assert result["reason"] == "sweep", result
    else:
        assert result.get("step_id") == "compare_api_key", result


def test_the_signing_day_box_is_offered_for_a_supplier_reading_cards_by_day() -> None:
    """Only a supplier that answers for the card of a day (Bolt, Mega) shows
    the box; on any other the date's day still means nothing."""
    from custom_components.be_electricity_prices.const import CONF_SIGNED_ON_CARD_DATE
    from custom_components.be_electricity_prices.flow_schemas import _contract_schema

    def keys(supplier: str, region: str) -> set[str]:
        return {str(key) for key in _contract_schema(supplier, region, {}).schema}

    assert CONF_SIGNED_ON_CARD_DATE in keys("bolt", "flanders")
    assert CONF_SIGNED_ON_CARD_DATE in keys("mega", "wallonia")
    assert CONF_SIGNED_ON_CARD_DATE not in keys("eneco", "wallonia")


def test_the_signing_day_needs_a_tariff_card_date() -> None:
    from custom_components.be_electricity_prices.const import CONF_SIGNED_ON_CARD_DATE

    assert _validate_contract_dates({CONF_SIGNED_ON_CARD_DATE: True}) == {
        CONF_SIGNED_ON_CARD_DATE: "signing_day_needs_card_date"
    }
    assert (
        _validate_contract_dates(
            {CONF_SIGNED_ON_CARD_DATE: True, "tariff_card_date": "2026-03-20"}
        )
        == {}
    )


def test_only_the_day_signed_is_held_to_today(freezer: Any) -> None:
    """A card date is any day of its card's month, so one is refused only in
    a month still to come; the day signed is refused on any day to come."""
    from custom_components.be_electricity_prices.const import CONF_SIGNED_ON_CARD_DATE

    freezer.move_to("2026-12-08 12:00:00+01:00")

    def errors(card: str, signed: bool | None = None) -> dict[str, str]:
        answers: dict[str, Any] = {CONF_TARIFF_CARD_DATE: card}
        if signed is not None:
            answers[CONF_SIGNED_ON_CARD_DATE] = signed
        return _validate_contract_dates(answers)

    assert errors("2026-12-31") == {}
    assert errors("2026-12-31", signed=False) == {}
    assert errors("2027-01-01") == {CONF_TARIFF_CARD_DATE: "card_date_in_future"}
    assert errors("2026-12-08", signed=True) == {}
    for card in ("2026-12-09", "2027-01-01"):
        assert errors(card, signed=True) == {
            CONF_TARIFF_CARD_DATE: "signing_day_in_future"
        }


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_signing_day_goes_with_its_date_and_its_supplier(
    hass: HomeAssistant,
) -> None:
    """Kept beside a tariff card date on Bolt; refused without one and not
    kept when the date is blanked, and dropped when an edit moves to a
    supplier that reads no card by the day, where the box is not shown."""
    entry = make_entry(
        supplier="bolt", contract="bolt_fix", region="flanders", dso="fluvius_antwerpen"
    )
    entry.add_to_hass(hass)
    answers: dict[str, dict[str, Any]] = {
        "signed_rate": {},
        "dso": {"dso": "fluvius_antwerpen"},
        "meter": {"meter": "mono"},
        "dso_tariff_mode": {"dso_tariff_mode": "simple"},
        "solar": {"solar_kva": "0.0", "solar_regime": "none"},
    }

    async def edit(supplier: str, region: str, *contract: dict[str, Any]) -> None:
        result = await _enter_edit_branch(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"supplier": supplier, "region": region}
        )
        assert result["step_id"] == "contract"
        *refused, kept = contract
        for answer in refused:
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], answer
            )
            assert result["errors"] == {
                "signed_on_card_date": "signing_day_needs_card_date"
            }
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], kept
        )
        while result["type"] == data_entry_flow.FlowResultType.FORM:
            assert not result.get("errors"), result
            step = result["step_id"]
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], answers.get(step, {})
            )
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    await edit(
        "bolt",
        "flanders",
        {
            "contract": "bolt_fix",
            "tariff_card_date": "2026-03-20",
            "signed_on_card_date": True,
        },
    )
    assert entry.data["tariff_card_date"] == "2026-03-20"
    assert entry.data["signed_on_card_date"] is True

    # Blanked with the box still ticked, the date is asked for; unticked,
    # neither is kept.
    await edit(
        "bolt",
        "flanders",
        {"contract": "bolt_fix", "signed_on_card_date": True},
        {"contract": "bolt_fix", "signed_on_card_date": False},
    )
    assert "tariff_card_date" not in entry.data
    assert "signed_on_card_date" not in entry.data

    await edit(
        "bolt",
        "flanders",
        {
            "contract": "bolt_fix",
            "tariff_card_date": "2026-03-20",
            "signed_on_card_date": True,
        },
    )
    answers["dso"] = {"dso": "ores"}
    await edit(
        "eneco",
        "wallonia",
        {"contract": "power_fix_one", "tariff_card_date": "2026-03-20"},
    )
    assert entry.data["tariff_card_date"] == "2026-03-20"
    assert "signed_on_card_date" not in entry.data


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_typed_volumes_split_a_tranche_on_both_sides_of_the_quote(
    hass: HomeAssistant,
) -> None:
    """A compensation household whose one register nets types its gross
    volumes for the injection what-if. EnergyVision's first 1.800 kWh were
    split over the netted register instead: the block covered every typed kWh,
    on the quoted card (353 EUR too low) and on the household's own (284)."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    entry, card, _ = _prosumer_entry_and_snapshots(hass)
    data = {k: v for k, v in entry.data.items() if k != "injection_kwh"}
    hass.config_entries.async_update_entry(
        entry,
        data={
            **data,
            "supplier": "energyvision",
            "contract": "energyvision_tiered_1800",
        },
    )
    # A factor of zero, so no month mean is needed: 12 c in the block, 30 c on.
    tiered = replace(
        card,
        supplier="energyvision",
        contract="energyvision_tiered_1800",
        energy=SpotMonthlyRates(
            factor=0.0, base=0.30, tier_kwh=1800.0, tier_rate=0.12, index_realised=0.1
        ),
    )
    coord = _real_coordinator(hass, entry, tiered)
    coord._annual_kwh = 1100.0
    coord._annual_kwh_full_year = True
    entry.runtime_data = coord
    coord._reresolve_snapshot()
    # The entry itself is billed its 1.100 netted kWh, all in the block.
    assert coord._snapshot is not None
    assert coord._snapshot.energy.single == pytest.approx(0.12)  # type: ignore[union-attr]

    async def _register(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        return _spread(1100.0, start, end) if entity_id == "sensor.cons" else {}

    async def quote(regime: str) -> dict[str, str]:
        with patch(
            "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh",
            new=_register,
        ):
            return await _drive_compare(
                hass,
                entry,
                other_snap=replace(tiered, source_url="test://other"),
                other_supplier="energyvision",
                other_contract="energyvision_tiered_1800",
                regime=regime,
                whatif_kwh=(3500.0, 2400.0),
            )

    typed = await quote("injection")
    # 1.800 kWh at 12 c and 1.700 at 30, beside the network and the excise.
    beside = 0.1145 + coord._snapshot.taxes.federal_excise
    blended = (1800 * 0.12 + 1700 * 0.30) / 3500 + beside
    assert float(typed["current_per_kwh"]) == pytest.approx(blended, abs=1e-4)
    assert float(typed["compare_per_kwh"]) == pytest.approx(blended, abs=1e-4)
    assert float(typed["delta_annual"]) == pytest.approx(0.0, abs=0.01)
    # The note's contract as configured: 1.100 netted kWh, all in the block,
    # and 5 kVA of prosumer tariff.
    configured = 1100 * (0.12 + beside) + 5 * 82
    assert f"{configured:.2f} EUR/year as configured" in typed["solar_note"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_note_prices_the_contract_as_configured_on_the_typed_kwh(
    hass: HomeAssistant,
) -> None:
    """With a year's kWh typed, the two figures the note sets side by side are
    both for them. The contract as configured kept the ceiling on Flemish
    network charges of the 5.000 kWh metered on a bill for 1.500."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        InjectionRates,
    )
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot

    entry = make_entry(
        supplier="eneco",
        contract="power_fix",
        region="flanders",
        dso="fluvius_antwerpen",
        consumption_kwh="sensor.cons",
        solar_regime="injection",
        solar_kva=5.0,
    )
    entry.add_to_hass(hass)
    card = make_snapshot(
        supplier="eneco",
        contract="power_fix",
        energy=FixedRates(single=0.12),
        dsos={
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.04,
                transport=0.01,
                capacity_eur_per_kw_year=52.0,
                network_ceiling_eur_per_kwh=0.2,
            )
        },
        injection=InjectionRates(current=0.05),
    )
    coord = _real_coordinator(hass, entry, card, peak_kw=9.0)
    coord._annual_kwh = 5000.0
    coord._annual_kwh_full_year = True
    entry.runtime_data = coord

    async def _register(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        return _spread(5000.0, start, end) if entity_id == "sensor.cons" else {}

    async def quote(regime: str) -> dict[str, str]:
        with (
            patch(
                "custom_components.be_electricity_prices.energy_meters"
                "._recorder_daily_kwh",
                new=_register,
            ),
            patch.object(type(coord), "_billed_peak_kw", return_value=9.0),
        ):
            return await _drive_compare(
                hass,
                entry,
                other_snap=card,
                other_supplier="eneco",
                other_contract="power_fix",
                regime=regime,
                whatif_kwh=(1500.0, 1000.0),
            )

    configured = (await quote("injection"))["current_annual"]
    asked = await quote("none")
    # 1.000 kWh of export credited at 5 c is all that sets the two apart.
    assert float(asked["current_annual"]) == pytest.approx(float(configured) + 50.0)
    assert f"{configured} EUR/year as configured" in asked["solar_note"]


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("asked", ["injection", "compensation"])
async def test_the_own_year_of_a_what_if_starts_from_the_card_it_quotes(
    hass: HomeAssistant, freezer: Any, asked: str
) -> None:
    """The household's contract quoted against itself under another regime is
    one bill twice, year to date included. Its own row started from the card
    resolved on the regime configured, where EnergyVision's block covers every
    netted kWh, and dropped each month then billed on the formula: 237 EUR for
    1.183 on a home drawing 3.500 and feeding in 2.000 kWh."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    freezer.move_to("2026-02-15 12:00:00+01:00")
    entry, card, _ = _prosumer_entry_and_snapshots(hass)
    stored = {"injection": "compensation", "compensation": "injection"}[asked]
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "supplier": "energyvision",
            "contract": "energyvision_tiered_1800",
            "solar_regime": stored,
            "api_key": "k",
        },
    )
    # A factor of zero, so no month mean is needed: 12 c in the block, 30 c on.
    tiered = replace(
        card,
        supplier="energyvision",
        contract="energyvision_tiered_1800",
        energy=SpotMonthlyRates(
            factor=0.0, base=0.30, tier_kwh=1800.0, tier_rate=0.12, index_realised=0.1
        ),
    )
    coord = _real_coordinator(hass, entry, tiered)
    coord._annual_kwh = 3500.0
    coord._annual_injection_kwh = 2000.0
    coord._annual_kwh_full_year = True
    entry.runtime_data = coord
    coord._reresolve_snapshot()
    first = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    hours = [first + timedelta(hours=h) for h in range(47 * 24)]
    coord._historical_spots = dict.fromkeys(hours, 0.1)
    a_day = {"sensor.cons": 9.6, "sensor.inj": 5.4}

    async def _daily(
        _hass: HomeAssistant, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        days = (end - start).days + 1
        return _spread(a_day[entity_id] * days, start, end)

    async def _hourly(
        _hass: HomeAssistant, entity_id: str, _start: Any, _end: Any
    ) -> dict[Any, float]:
        now = dt_util.utcnow()
        return {hour: a_day[entity_id] / 24 for hour in hours if hour < now}

    meters = "custom_components.be_electricity_prices.energy_meters."
    with (
        patch(f"{meters}_recorder_daily_kwh", new=_daily),
        patch(f"{meters}_recorder_hourly_kwh", new=_hourly),
    ):
        page = await _drive_compare(
            hass,
            entry,
            other_snap=replace(tiered, source_url="test://other"),
            other_supplier="energyvision",
            other_contract="energyvision_tiered_1800",
            regime=asked,
        )
    assert page["delta_annual"] == page["delta_ytd"] == "+0.00"
    # 1.700 of the 3.500 kWh a year on the formula where the export is sold,
    # walked by the hour up to noon of the 46th day, and none of the 1.500 a
    # meter on compensation bills, walked by the day beside the solar charge.
    blended = (1800 * 0.12 + 1700 * 0.30) / 3500
    expected = {
        "injection": 45.5 * (9.6 * (blended + 0.1145) - 5.4 * 0.05),
        "compensation": 46 * (9.6 - 5.4) * (0.12 + 0.1145)
        + 5 * 82 / 12 * (1 + 15 / 28),
    }[asked]
    assert float(page["current_ytd"]) == pytest.approx(expected, abs=0.02)
