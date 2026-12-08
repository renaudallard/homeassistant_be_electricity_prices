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

"""Figures typed from a bill or a card, read with a decimal comma."""

from __future__ import annotations

from typing import Any

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import NumberSelector, NumberSelectorConfig

from custom_components.be_electricity_prices import const
from custom_components.be_electricity_prices.flow_decimal import (
    DecimalSelector,
    decimal_text,
    read_decimals,
)
from tests import make_entry


def _read(text: str, low: float | None = 0.0, high: float | None = 50.0) -> Any:
    typed: dict[str, Any] = {"figure": text}
    schema = vol.Schema({vol.Optional("figure"): DecimalSelector(low, high)})
    errors = read_decimals(schema, typed)
    return errors.get("figure", typed.get("figure"))


@pytest.mark.parametrize(
    ("text", "read"),
    [
        ("4,6", 4.6),
        ("4.6", 4.6),
        (" 0,25 ", 0.25),
        ("50", 50.0),
        ("0", 0.0),
        ("", None),
        ("  ", None),
    ],
)
def test_a_figure_reads_with_a_comma_or_a_point(text: str, read: Any) -> None:
    """A blank figure is gone, as ha-form leaves out a blanked number field."""
    assert _read(text) == read


@pytest.mark.parametrize(
    "text", ["4,6 kVA", "50,01", "-1", "1e1", "nan", "inf", "+4", "1_0", "4,6,0", ",5"]
)
def test_a_figure_that_is_not_one_is_refused(text: str) -> None:
    assert _read(text) == "invalid_number"


def test_a_minus_only_where_the_field_takes_one() -> None:
    assert _read("-0,02", -0.5, 0.5) == -0.02
    assert _read("-0,6", -0.5, 0.5) == "invalid_number"
    assert _read("-1234,5", None, None) == -1234.5


def test_other_fields_are_left_as_they_are() -> None:
    typed: dict[str, Any] = {"figure": "1,5", "regime": "none", "box": True}
    schema = vol.Schema(
        {
            vol.Optional("figure"): DecimalSelector(0.0, 2.0),
            vol.Optional("regime"): str,
            vol.Optional("box"): bool,
        }
    )
    assert read_decimals(schema, typed) == {}
    assert typed == {"figure": 1.5, "regime": "none", "box": True}


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (0.000075, "0.000075"),
        (2.5, "2.5"),
        (0, "0.0"),
        (0.06, "0.06"),
        (-0.02, "-0.02"),
    ],
)
def test_a_stored_figure_is_shown_as_its_field_reads_it(
    stored: float, shown: str
) -> None:
    """str() writes 0.000075 as 7.5e-05, which the field would refuse."""
    assert decimal_text(stored) == shown
    assert _read(shown, None, None) == float(stored)


@pytest.mark.parametrize("volume", ["nan", "NaN", float("nan")])
def test_a_number_field_holding_a_nan_is_refused(volume: str | float) -> None:
    """A number field holds a value to its bounds, which a NaN passes. The
    frontend sends none, a script calling the flow may."""
    field = NumberSelector(NumberSelectorConfig(min=0, max=1_000_000))
    schema = vol.Schema({vol.Required("kwh"): field})
    typed = schema({"kwh": volume})
    assert read_decimals(schema, typed) == {"kwh": "invalid_number"}
    typed = schema({"kwh": 5000})
    assert read_decimals(schema, typed) == {}
    assert typed == {"kwh": 5000.0}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_yearly_volume_that_is_no_number_comes_back(
    hass: HomeAssistant,
) -> None:
    """A professional card's yearly volume typed as NaN through the flow
    was stored, and every leg priced against it read NaN. The step comes
    back with the volume it showed."""
    result = await hass.config_entries.flow.async_init(
        const.DOMAIN, context={"source": "user"}
    )
    cfg = hass.config_entries.flow.async_configure
    flow = result["flow_id"]
    await cfg(flow, {const.CONF_SUPPLIER: "engie", const.CONF_REGION: "wallonia"})
    await cfg(flow, {const.CONF_CONTRACT: "engie_pro_easy_fixed"})
    await cfg(flow, {const.CONF_DSO: const.DSO_ORES})
    result = await cfg(flow, {const.CONF_METER: const.METER_MONO})
    assert result["step_id"] == "professional", result
    result = await cfg(
        flow, {const.CONF_INCLUDE_VAT: True, const.CONF_ANNUAL_CONSUMPTION_KWH: "nan"}
    )
    assert result["step_id"] == "professional"
    assert result["errors"] == {const.CONF_ANNUAL_CONSUMPTION_KWH: "invalid_number"}
    schema = result["data_schema"]
    assert schema is not None
    shown = next(k for k in schema.schema if k == const.CONF_ANNUAL_CONSUMPTION_KWH)
    assert shown.default() == float(const.DEFAULT_ANNUAL_CONSUMPTION_KWH)
    assert not shown.description
    result = await cfg(
        flow, {const.CONF_INCLUDE_VAT: True, const.CONF_ANNUAL_CONSUMPTION_KWH: 5000}
    )
    assert result["step_id"] != "professional"


def _prefill(result: Any) -> dict[str, Any]:
    """What the frontend fills a shown form with, and submits when nothing
    is changed: each field's suggested value, else its default, an empty
    one left out."""
    filled: dict[str, Any] = {}
    for marker in result["data_schema"].schema:
        value = (marker.description or {}).get("suggested_value")
        if value is None and marker.default is not vol.UNDEFINED:
            value = marker.default()
        if value not in (None, ""):
            filled[str(marker)] = value
    return filled


async def _edit_until(hass: HomeAssistant, entry: Any, step_id: str) -> Any:
    """Open Edit settings and submit every form as shown up to ``step_id``."""
    cfg = hass.config_entries.options.async_configure
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await cfg(result["flow_id"], {"next_step_id": "edit"})
    while result.get("step_id") != step_id:
        assert result["type"] == FlowResultType.FORM, result
        assert not result.get("errors"), result
        result = await cfg(result["flow_id"], _prefill(result))
    return result


async def _refused_then_saved(
    hass: HomeAssistant, result: Any, typed: dict[str, Any], fixed: dict[str, Any]
) -> dict[str, Any]:
    """Submit ``typed``, which a refused figure brings back, then the form
    as it came back with ``fixed`` typed over it, and every form after it
    as shown. Returns what the refused form came back filled with."""
    cfg = hass.config_entries.options.async_configure
    step = result["step_id"]
    result = await cfg(result["flow_id"], typed)
    assert result["step_id"] == step, result
    assert set(result["errors"].values()) == {"invalid_number"}, result
    shown = _prefill(result)
    result = await cfg(result["flow_id"], {**shown, **fixed})
    while result["type"] == FlowResultType.FORM:
        assert not result.get("errors"), result
        result = await cfg(result["flow_id"], _prefill(result))
    assert result["type"] == FlowResultType.CREATE_ENTRY, result
    return shown


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_signing_rate_cleared_beside_a_refused_one_stays_cleared(
    hass: HomeAssistant,
) -> None:
    """A household clearing its signed single rate, to bill the card's, and
    mistyping the peak rate in the same submit got the form back with the
    single rate in it again, and kept on billing it once that came back
    submitted as shown."""
    entry = make_entry(
        contract="power_fix_one",
        contract_start_date="2026-03-01",
        manual_energy_single=0.25,
        solar_regime="none",
    )
    entry.add_to_hass(hass)
    result = await _edit_until(hass, entry, "signed_rate")
    assert _prefill(result) == {const.CONF_MANUAL_ENERGY_SINGLE: "0.25"}
    shown = await _refused_then_saved(
        hass,
        result,
        {const.CONF_MANUAL_ENERGY_PEAK: "0,3O"},
        {const.CONF_MANUAL_ENERGY_PEAK: "0,30"},
    )
    assert shown == {const.CONF_MANUAL_ENERGY_PEAK: "0,3O"}
    assert const.CONF_MANUAL_ENERGY_SINGLE not in entry.data
    assert entry.data[const.CONF_MANUAL_ENERGY_PEAK] == 0.3


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_peak_sensor_cleared_beside_a_refused_peak_stays_cleared(
    hass: HomeAssistant,
) -> None:
    """The same on the capacity step: the peak sensor, cleared for a fixed
    peak typed with its unit, came back picked."""
    entry = make_entry(
        contract="power_fix_one",
        region="flanders",
        dso="fluvius_antwerpen",
        day_hours="07_22",
        analog_meter=False,
        analog_meter_replaced=None,
        capacity_mode="sensor",
        capacity_peak_sensor="sensor.p1_peak",
        solar_regime="none",
    )
    entry.add_to_hass(hass)
    result = await _edit_until(hass, entry, "capacity")
    assert _prefill(result)[const.CONF_CAPACITY_PEAK_SENSOR] == "sensor.p1_peak"
    shown = await _refused_then_saved(
        hass,
        result,
        {const.CONF_CAPACITY_MODE: "fixed", const.CONF_CAPACITY_FIXED_KW: "4,2 kW"},
        {const.CONF_CAPACITY_FIXED_KW: "4,2"},
    )
    assert const.CONF_CAPACITY_PEAK_SENSOR not in shown
    assert const.CONF_CAPACITY_PEAK_SENSOR not in entry.data
    assert entry.data[const.CONF_CAPACITY_FIXED_KW] == 4.2


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_custom_split_cleared_beside_a_refused_rate_stays_cleared(
    hass: HomeAssistant,
) -> None:
    """And on the custom supplier's energy and network steps, whose peak
    rate falls back to the single one once cleared."""
    entry = make_entry(
        supplier=const.SUPPLIER_CUSTOM,
        contract=const.CUSTOM_CONTRACT_FIXED,
        meter=const.METER_BI,
        dso_tariff_mode=const.DSO_MODE_BI_HORAIRE,
        custom_energy_single=0.3,
        custom_energy_peak=0.34,
        custom_energy_offpeak=0.24,
        custom_dso_distribution_single=0.1,
        custom_dso_distribution_peak=0.12,
        custom_dso_distribution_offpeak=0.07,
        custom_vat_rate=0.06,
        solar_regime="none",
    )
    entry.add_to_hass(hass)
    for step, peak, offpeak in (
        (
            "custom_energy",
            const.CONF_CUSTOM_ENERGY_PEAK,
            const.CONF_CUSTOM_ENERGY_OFFPEAK,
        ),
        (
            "custom_dso",
            const.CONF_CUSTOM_DSO_DISTRIBUTION_PEAK,
            const.CONF_CUSTOM_DSO_DISTRIBUTION_OFFPEAK,
        ),
    ):
        result = await _edit_until(hass, entry, step)
        typed = _prefill(result)
        assert typed.pop(peak), step
        typed[offpeak] = "0,2O"
        shown = await _refused_then_saved(hass, result, typed, {offpeak: "0,20"})
        assert peak not in shown, step
        assert peak not in entry.data, step
        assert entry.data[offpeak] == 0.2, step
    assert entry.data[const.CONF_CUSTOM_ENERGY_SINGLE] == 0.3
    assert entry.data[const.CONF_CUSTOM_DSO_DISTRIBUTION_SINGLE] == 0.1
