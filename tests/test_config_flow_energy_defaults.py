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

"""Energy Manager pre-fill on the meters config-flow step."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.be_electricity_prices import const
from custom_components.be_electricity_prices.flow_prefill import (
    _apply_energy_manager_capacity_default,
    _apply_energy_manager_defaults,
    _classify_tariff,
    _utility_meter_day_night_children,
)
from tests import make_entry
from tests.harness import MockConfigEntry


def _grid_prefs(
    consumption: str | None = None,
    injection: str | None = None,
) -> dict[str, Any]:
    flow_from = [{"stat_energy_from": consumption}] if consumption is not None else []
    flow_to = [{"stat_energy_to": injection}] if injection is not None else []
    return {
        "energy_sources": [{"type": "grid", "flow_from": flow_from, "flow_to": flow_to}]
    }


def _unified_grid_prefs(*connections: tuple[str | None, str | None]) -> dict[str, Any]:
    """Grid prefs in the shape Home Assistant 2026.3 to 2026.12 store.

    One grid source per connection with ``stat_energy_from`` and
    ``stat_energy_to`` at the top level, either None on an export-only or
    import-only connection, as ``_migrate_legacy_grid_to_unified`` in
    ``homeassistant/components/energy/data.py`` writes them.
    """
    return {
        "energy_sources": [
            {
                "type": "grid",
                "stat_energy_from": consumption,
                "stat_energy_to": injection,
                "stat_cost": None,
                "entity_energy_price": None,
                "number_energy_price": None,
                "stat_compensation": None,
                "entity_energy_price_export": None,
                "number_energy_price_export": None,
                "cost_adjustment_day": 0.0,
            }
            for consumption, injection in connections
        ]
    }


def _patch_manager(prefs: dict[str, Any] | None) -> Any:
    manager = AsyncMock()
    manager.data = prefs
    async_get_manager = AsyncMock(return_value=manager)
    return patch(
        "homeassistant.components.energy.data.async_get_manager",
        new=async_get_manager,
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_no_energy_manager_leaves_defaults_untouched(
    hass: HomeAssistant,
) -> None:
    """When the Energy dashboard isn't configured, the helper must
    leave the defaults dict alone -- nothing to pre-fill from."""
    defaults: dict[str, Any] = {}
    with _patch_manager(None):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults == {}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_grid_source_pre_fills_cumulative_sensors(
    hass: HomeAssistant,
) -> None:
    """A configured grid source pre-fills the 2-sensor cumulative
    consumption + injection fields, leaving the 4-sensor day/night
    pickers blank when no utility_meter helper is found."""
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(
        consumption="sensor.electricity_meter_total",
        injection="sensor.electricity_returned_total",
    )
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["consumption_kwh"] == "sensor.electricity_meter_total"
    assert defaults["injection_kwh"] == "sensor.electricity_returned_total"
    assert "day_consumption_kwh" not in defaults
    assert "night_consumption_kwh" not in defaults


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unified_grid_source_pre_fills_cumulative_sensors(
    hass: HomeAssistant,
) -> None:
    """Home Assistant 2026.3 migrated every grid source to the unified shape,
    which has no flow_from or flow_to list; reading only those left the
    meters step empty on every supported release."""
    defaults: dict[str, Any] = {}
    prefs = _unified_grid_prefs(
        ("sensor.electricity_meter_total", "sensor.electricity_returned_total")
    )
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["consumption_kwh"] == "sensor.electricity_meter_total"
    assert defaults["injection_kwh"] == "sensor.electricity_returned_total"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unified_import_and_export_may_sit_on_separate_connections(
    hass: HomeAssistant,
) -> None:
    """An export-only connection listed first carries no import id, so each
    side is taken from the first connection that has one."""
    defaults: dict[str, Any] = {}
    prefs = _unified_grid_prefs(
        (None, "sensor.electricity_returned_total"),
        ("sensor.electricity_meter_total", None),
    )
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["consumption_kwh"] == "sensor.electricity_meter_total"
    assert defaults["injection_kwh"] == "sensor.electricity_returned_total"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_electricity_meter_source_pre_fills_cumulative_sensors(
    hass: HomeAssistant,
) -> None:
    """Home Assistant 2027.1 keeps the sources under ``sources`` and stores a
    grid connection as an electricity meter; a gas meter is not a grid."""
    defaults: dict[str, Any] = {}
    prefs = {
        "sources": [
            {
                "resource": "gas",
                "type": "meter",
                "stat_energy_from": "sensor.gas_meter_total",
            },
            {
                "resource": "electricity",
                "type": "meter",
                "stat_energy_from": "sensor.electricity_meter_total",
                "stat_energy_to": "sensor.electricity_returned_total",
            },
        ]
    }
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["consumption_kwh"] == "sensor.electricity_meter_total"
    assert defaults["injection_kwh"] == "sensor.electricity_returned_total"


@pytest.mark.parametrize("unified", [False, True])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_stored_file_is_read_as_the_energy_component_hands_it_out(
    hass: HomeAssistant, hass_storage: dict[str, Any], unified: bool
) -> None:
    """The tests above write the preferences by hand and stay green when Home
    Assistant changes their shape. Here its own store loads the file and hands
    it out as the installed release does."""
    ids = ("sensor.electricity_meter_total", "sensor.electricity_returned_total")
    grid = _unified_grid_prefs(ids) if unified else _grid_prefs(*ids)
    others = [
        {"type": kind, "stat_energy_from": f"sensor.{kind}_total"}
        for kind in ("solar", "gas", "water")
    ]
    hass_storage["energy"] = {
        "version": 1,
        "minor_version": 3 if unified else 2,
        "key": "energy",
        "data": {
            "energy_sources": others + grid["energy_sources"],
            "device_consumption": [],
        },
    }
    defaults: dict[str, Any] = {}
    await _apply_energy_manager_defaults(hass, defaults)
    assert defaults == {
        "consumption_kwh": "sensor.electricity_meter_total",
        "injection_kwh": "sensor.electricity_returned_total",
    }


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_two_tariff_registers_are_not_offered_as_the_total(
    hass: HomeAssistant,
) -> None:
    """A P1 meter is wired to the dashboard as tariff 1 and tariff 2 registers,
    in both storage shapes. Taking the first as the total consumption billed
    one register as all of it, so a side with several is left blank."""
    legacy = {
        "energy_sources": [
            {
                "type": "grid",
                "flow_from": [
                    {"stat_energy_from": "sensor.consumption_tarif_1"},
                    {"stat_energy_from": "sensor.consumption_tarif_2"},
                ],
                "flow_to": [{"stat_energy_to": "sensor.production_total"}],
            }
        ]
    }
    unified = _unified_grid_prefs(
        ("sensor.consumption_tarif_1", "sensor.production_tarif_1"),
        ("sensor.consumption_tarif_2", "sensor.production_tarif_2"),
    )
    defaults: dict[str, Any] = {}
    with _patch_manager(legacy):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults == {"injection_kwh": "sensor.production_total"}
    defaults = {}
    with _patch_manager(unified):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults == {}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_existing_user_choice_is_never_overridden(
    hass: HomeAssistant,
) -> None:
    """OptionsFlow seeds defaults with whatever the user already
    saved. The Energy Manager pre-fill must not blow that away --
    re-running the helper would otherwise demote the user's manual
    pick on every options reopen."""
    defaults: dict[str, Any] = {"consumption_kwh": "sensor.user_pick"}
    prefs = _grid_prefs(consumption="sensor.energy_dashboard_pick")
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["consumption_kwh"] == "sensor.user_pick"
    assert "injection_kwh" not in defaults


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_recorder_only_statistic_id_is_skipped(
    hass: HomeAssistant,
) -> None:
    """The Energy dashboard accepts pure recorder statistic ids that
    aren't entity-backed (e.g. ``custom:water_total``). EntitySelector
    can't render those, so the pre-fill must skip them rather than
    seed a default that won't validate."""
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(consumption="custom:bare_statistic")
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert "consumption_kwh" not in defaults


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_classify_tariff_unambiguous_and_ambiguous_cases() -> None:
    assert _classify_tariff("peak") == "day"
    assert _classify_tariff("offpeak") == "night"
    assert _classify_tariff("Off-Peak") == "night"
    assert _classify_tariff("jour") == "day"
    assert _classify_tariff("nuit") == "night"
    assert _classify_tariff("dag") == "day"
    assert _classify_tariff("nacht") == "night"
    assert _classify_tariff("piek") == "day"
    assert _classify_tariff("dal") == "night"
    # Names that match neither slot (high/low) -> None.
    assert _classify_tariff("high") is None
    assert _classify_tariff("low") is None
    # Names that match both somehow -> None (defensive).
    assert _classify_tariff("peak_night_combined") is None


def _add_utility_meter_entry(
    hass: HomeAssistant,
    *,
    source: str,
    tariffs: list[str],
    entry_id: str,
    child_entity_ids: dict[str, str],
) -> None:
    """Register a fake utility_meter config entry with per-tariff child
    sensors in the entity registry, mirroring the unique_id shape HA
    uses (``{entry_id}_{tariff}``)."""
    entry = MockConfigEntry(
        domain="utility_meter",
        entry_id=entry_id,
        data={},
        options={"source": source, "tariffs": tariffs},
    )
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    for tariff, entity_id in child_entity_ids.items():
        ent_reg.async_get_or_create(
            domain="sensor",
            platform="utility_meter",
            unique_id=f"{entry_id}_{tariff}",
            config_entry=entry,
            suggested_object_id=entity_id.removeprefix("sensor."),
        )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_utility_meter_helper_fills_day_night_registers(
    hass: HomeAssistant,
) -> None:
    """When a utility_meter helper splits the grid source into peak /
    offpeak tariffs, the helper must also pre-fill the 4-sensor
    day/night registers from the matching child entities."""
    _add_utility_meter_entry(
        hass,
        source="sensor.electricity_meter_total",
        tariffs=["peak", "offpeak"],
        entry_id="um_consumption",
        child_entity_ids={
            "peak": "sensor.consumption_peak",
            "offpeak": "sensor.consumption_offpeak",
        },
    )
    _add_utility_meter_entry(
        hass,
        source="sensor.electricity_returned_total",
        tariffs=["jour", "nuit"],
        entry_id="um_injection",
        child_entity_ids={
            "jour": "sensor.injection_jour",
            "nuit": "sensor.injection_nuit",
        },
    )
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(
        consumption="sensor.electricity_meter_total",
        injection="sensor.electricity_returned_total",
    )
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["consumption_kwh"] == "sensor.electricity_meter_total"
    assert defaults["day_consumption_kwh"] == "sensor.consumption_peak"
    assert defaults["night_consumption_kwh"] == "sensor.consumption_offpeak"
    assert defaults["injection_kwh"] == "sensor.electricity_returned_total"
    assert defaults["day_injection_kwh"] == "sensor.injection_jour"
    assert defaults["night_injection_kwh"] == "sensor.injection_nuit"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_underscored_off_peak_tariff_does_not_capture_the_day_register(
    hass: HomeAssistant,
) -> None:
    """``off_peak`` and ``peak`` are both valid utility_meter tariff names,
    and HA builds children as ``{entry_id}_{tariff}``, so ``<entry>_off_peak``
    also ends with ``_peak``. A suffix match therefore bound the day slot to
    the off-peak register, and the user's night kWh got billed at the day
    rate while day kWh vanished."""
    _add_utility_meter_entry(
        hass,
        source="sensor.grid_total",
        tariffs=["off_peak", "peak"],
        entry_id="um_underscored",
        child_entity_ids={
            "off_peak": "sensor.grid_off_peak",
            "peak": "sensor.grid_peak",
        },
    )
    defaults: dict[str, Any] = {}
    with _patch_manager(_grid_prefs(consumption="sensor.grid_total")):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["day_consumption_kwh"] == "sensor.grid_peak"
    assert defaults["night_consumption_kwh"] == "sensor.grid_off_peak"


async def _setup_yaml_utility_meter(
    hass: HomeAssistant, meters: dict[str, Any]
) -> None:
    """Set YAML utility_meter helpers up through Home Assistant itself, so
    the children carry what the real platform publishes and nothing more:
    a ``tariff`` attribute, but no ``source``."""
    from homeassistant.setup import async_setup_component

    hass.states.async_set(
        "sensor.electricity_meter_total",
        "100",
        {"unit_of_measurement": "kWh", "device_class": "energy"},
    )
    assert await async_setup_component(hass, "utility_meter", {"utility_meter": meters})
    await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("unique_id", [None, "grid_split_uid"])
async def test_utility_meter_yaml_helper_fills_day_night_registers(
    hass: HomeAssistant, unique_id: str | None
) -> None:
    """YAML-configured utility_meter helpers don't appear under
    config_entries.async_entries('utility_meter'), and their children do not
    publish the meter's source. utility_meter keeps each meter's settings in
    hass.data, the source among them, with the children it created, so the
    pre-fill reads them there, with or without a unique_id."""
    meter: dict[str, Any] = {
        "source": "sensor.electricity_meter_total",
        "tariffs": ["peak", "offpeak"],
    }
    if unique_id is not None:
        meter["unique_id"] = unique_id
    await _setup_yaml_utility_meter(hass, {"grid_split": meter})
    for entity_id in ("sensor.grid_split_peak", "sensor.grid_split_offpeak"):
        state = hass.states.get(entity_id)
        assert state is not None
        assert "source" not in state.attributes
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(consumption="sensor.electricity_meter_total")
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["consumption_kwh"] == "sensor.electricity_meter_total"
    assert defaults["day_consumption_kwh"] == "sensor.grid_split_peak"
    assert defaults["night_consumption_kwh"] == "sensor.grid_split_offpeak"


async def test_yaml_meters_are_not_looked_for_before_utility_meter_is_set_up(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before utility_meter is set up it holds no meter, and importing its
    keys loaded the whole package from disk inside the config flow, on the
    event loop. Its keys are not even asked for, whatever hass.data holds."""
    import sys
    import types

    asked: list[str] = []
    keys = {
        "CONF_SOURCE_SENSOR": "source",
        "DATA_TARIFF_SENSORS": "tariff_sensors",
        "DATA_UTILITY": "fake_utility",
    }

    def _key(name: str) -> str:
        asked.append(name)
        if name not in keys:
            raise AttributeError(name)
        return keys[name]

    const_module = types.ModuleType("homeassistant.components.utility_meter.const")
    # A module's own __getattr__ answers the names it lacks (PEP 562).
    const_module.__dict__["__getattr__"] = _key
    monkeypatch.setitem(sys.modules, const_module.__name__, const_module)
    for tariff in ("peak", "offpeak"):
        hass.states.async_set(f"sensor.split_{tariff}", "1", {"tariff": tariff})
    children = [
        types.SimpleNamespace(entity_id=f"sensor.split_{t}")
        for t in ("peak", "offpeak")
    ]
    hass.data["fake_utility"] = {
        "split": {"source": "sensor.grid", "tariff_sensors": children}
    }
    assert "utility_meter" not in hass.config.components
    assert _utility_meter_day_night_children(hass, "sensor.grid") == {}
    assert asked == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_two_yaml_meters_on_one_source_fill_nothing(
    hass: HomeAssistant,
) -> None:
    """Two YAML helpers each splitting the same source into day and night
    give two candidates per slot: guessing would bill the wrong register."""
    meter = {"source": "sensor.electricity_meter_total", "tariffs": ["peak", "offpeak"]}
    await _setup_yaml_utility_meter(hass, {"split_a": meter, "split_b": dict(meter)})
    defaults: dict[str, Any] = {}
    with _patch_manager(_grid_prefs(consumption="sensor.electricity_meter_total")):
        await _apply_energy_manager_defaults(hass, defaults)
    assert "day_consumption_kwh" not in defaults
    assert "night_consumption_kwh" not in defaults


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_utility_meter_with_unrecognised_tariffs_skips_day_night(
    hass: HomeAssistant,
) -> None:
    """A utility_meter helper that uses tariff names we can't map
    (e.g. high/low) must NOT pre-fill the day/night fields. Picking
    the wrong slot would mis-bill year-cost; we'd rather leave it to
    the user than guess."""
    _add_utility_meter_entry(
        hass,
        source="sensor.electricity_meter_total",
        tariffs=["high", "low"],
        entry_id="um_unknown",
        child_entity_ids={
            "high": "sensor.consumption_high",
            "low": "sensor.consumption_low",
        },
    )
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(consumption="sensor.electricity_meter_total")
    with _patch_manager(prefs):
        await _apply_energy_manager_defaults(hass, defaults)
    assert defaults["consumption_kwh"] == "sensor.electricity_meter_total"
    assert "day_consumption_kwh" not in defaults
    assert "night_consumption_kwh" not in defaults


def _add_integration_helper(
    hass: HomeAssistant,
    *,
    source_kw: str,
    output_kwh: str,
    entry_id: str,
) -> None:
    """Register a fake Riemann integration helper turning a kW power
    sensor into a kWh energy sensor, the typical bridge between a P1
    power reading and the Energy dashboard."""
    entry = MockConfigEntry(
        domain="integration",
        entry_id=entry_id,
        data={},
        options={"source": source_kw},
    )
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        domain="sensor",
        platform="integration",
        unique_id=entry_id,
        config_entry=entry,
        suggested_object_id=output_kwh.removeprefix("sensor."),
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_capacity_pre_fill_walks_integration_helper_to_kw_source(
    hass: HomeAssistant,
) -> None:
    """The Energy dashboard tracks kWh; the capacity tariff needs kW.
    When the dashboard sensor was produced by a Riemann integration
    helper, the helper's source is the kW reading we want."""
    _add_integration_helper(
        hass,
        source_kw="sensor.electricity_meter_power",
        output_kwh="sensor.electricity_meter_total",
        entry_id="riemann_kwh",
    )
    hass.states.async_set(
        "sensor.electricity_meter_power",
        "1234",
        {"device_class": "power", "unit_of_measurement": "W"},
    )
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(consumption="sensor.electricity_meter_total")
    with _patch_manager(prefs):
        await _apply_energy_manager_capacity_default(hass, defaults)
    assert defaults["capacity_peak_sensor"] == "sensor.electricity_meter_power"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_capacity_pre_fill_reads_a_unified_grid_source(
    hass: HomeAssistant,
) -> None:
    """The Riemann walk starts from the unified grid source as well."""
    _add_integration_helper(
        hass,
        source_kw="sensor.electricity_meter_power",
        output_kwh="sensor.electricity_meter_total",
        entry_id="riemann_unified",
    )
    hass.states.async_set(
        "sensor.electricity_meter_power",
        "1234",
        {"device_class": "power", "unit_of_measurement": "W"},
    )
    defaults: dict[str, Any] = {}
    prefs = _unified_grid_prefs(("sensor.electricity_meter_total", None))
    with _patch_manager(prefs):
        await _apply_energy_manager_capacity_default(hass, defaults)
    assert defaults["capacity_peak_sensor"] == "sensor.electricity_meter_power"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_capacity_pre_fill_skips_when_no_integration_helper(
    hass: HomeAssistant,
) -> None:
    """Users with a native kWh sensor (no Riemann helper) keep the
    capacity peak sensor blank -- there's no automatic way to derive
    a kW source from a native kWh reading."""
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(consumption="sensor.native_kwh")
    with _patch_manager(prefs):
        await _apply_energy_manager_capacity_default(hass, defaults)
    assert "capacity_peak_sensor" not in defaults


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_capacity_pre_fill_does_not_override_existing_choice(
    hass: HomeAssistant,
) -> None:
    """OptionsFlow seeds defaults with whatever the user saved. The
    capacity helper must not blow that away."""
    _add_integration_helper(
        hass,
        source_kw="sensor.dashboard_power",
        output_kwh="sensor.electricity_meter_total",
        entry_id="riemann_kwh2",
    )
    defaults: dict[str, Any] = {"capacity_peak_sensor": "sensor.user_pick"}
    prefs = _grid_prefs(consumption="sensor.electricity_meter_total")
    with _patch_manager(prefs):
        await _apply_energy_manager_capacity_default(hass, defaults)
    assert defaults["capacity_peak_sensor"] == "sensor.user_pick"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_capacity_pre_fill_rejects_non_power_riemann_source(
    hass: HomeAssistant,
) -> None:
    """A Riemann integration helper can in principle be fed any numeric
    sensor (flow rate, m3 of gas, etc.). Refuse to pre-fill the
    capacity peak from a source that isn't a power sensor: a wrong
    pre-fill is one click away from issue #19 again."""
    _add_integration_helper(
        hass,
        source_kw="sensor.gas_flow",
        output_kwh="sensor.electricity_meter_total",
        entry_id="riemann_kwh3",
    )
    hass.states.async_set(
        "sensor.gas_flow",
        "0.5",
        {"device_class": "gas", "unit_of_measurement": "m³/h"},
    )
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(consumption="sensor.electricity_meter_total")
    with _patch_manager(prefs):
        await _apply_energy_manager_capacity_default(hass, defaults)
    assert "capacity_peak_sensor" not in defaults


def _add_dsmr_monthly_peak(
    hass: HomeAssistant, *, entity_id: str = "sensor.p1_maximum_demand_current_month"
) -> str:
    """Register the entity HA's dsmr integration creates for a DSMR 5B meter."""
    registry = er.async_get(hass)
    return registry.async_get_or_create(
        "sensor",
        "dsmr",
        "1234_belgium_maximum_demand_current_month",
        translation_key="maximum_demand_current_month",
        suggested_object_id=entity_id.removeprefix("sensor."),
    ).entity_id


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_capacity_pre_fill_prefers_the_meters_own_monthly_peak(
    hass: HomeAssistant,
) -> None:
    """A DSMR 5B meter publishes the quarter-hour peak Fluvius actually bills.
    That beats the Riemann source, which is instantaneous power the coordinator
    can only sample hourly, so it must win even when both are available."""
    peak_id = _add_dsmr_monthly_peak(hass)
    _add_integration_helper(
        hass,
        source_kw="sensor.electricity_meter_power",
        output_kwh="sensor.electricity_meter_total",
        entry_id="riemann_kwh",
    )
    hass.states.async_set(
        "sensor.electricity_meter_power",
        "1234",
        {"device_class": "power", "unit_of_measurement": "W"},
    )
    defaults: dict[str, Any] = {}
    prefs = _grid_prefs(consumption="sensor.electricity_meter_total")
    with _patch_manager(prefs):
        await _apply_energy_manager_capacity_default(hass, defaults)
    assert defaults["capacity_peak_sensor"] == peak_id


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_capacity_pre_fill_keeps_a_manual_pick_over_the_meter_peak(
    hass: HomeAssistant,
) -> None:
    """The meter preference must not override a choice the user already made."""
    _add_dsmr_monthly_peak(hass)
    defaults: dict[str, Any] = {"capacity_peak_sensor": "sensor.user_pick"}
    with _patch_manager(_grid_prefs(consumption="sensor.whatever")):
        await _apply_energy_manager_capacity_default(hass, defaults)
    assert defaults["capacity_peak_sensor"] == "sensor.user_pick"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_capacity_pre_fill_ignores_a_disabled_meter_peak(
    hass: HomeAssistant,
) -> None:
    """A disabled entity has no state, so falling back to the Riemann walk
    beats pre-filling something that will never report."""
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        "sensor",
        "dsmr",
        "1234_belgium_maximum_demand_current_month",
        translation_key="maximum_demand_current_month",
        suggested_object_id="p1_maximum_demand_current_month",
    )
    registry.async_update_entity(
        entry.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    _add_integration_helper(
        hass,
        source_kw="sensor.electricity_meter_power",
        output_kwh="sensor.electricity_meter_total",
        entry_id="riemann_kwh",
    )
    hass.states.async_set(
        "sensor.electricity_meter_power",
        "1234",
        {"device_class": "power", "unit_of_measurement": "W"},
    )
    defaults: dict[str, Any] = {}
    with _patch_manager(_grid_prefs(consumption="sensor.electricity_meter_total")):
        await _apply_energy_manager_capacity_default(hass, defaults)
    assert defaults["capacity_peak_sensor"] == "sensor.electricity_meter_power"


def test_half_wired_register_pair_is_rejected() -> None:
    """A day/night pair only works as a pair: the coordinator gives up on a
    half-wired one and current_year_cost collapses to the fees-only floor
    with no error, no repair and nothing in the log a user would see."""
    from custom_components.be_electricity_prices.flow_schemas_meters import (
        _incomplete_register_pairs,
    )

    assert _incomplete_register_pairs({}) == {}
    both = {
        const.CONF_DAY_CONSUMPTION_KWH: "sensor.d",
        const.CONF_NIGHT_CONSUMPTION_KWH: "sensor.n",
    }
    assert _incomplete_register_pairs(both) == {}
    assert _incomplete_register_pairs({const.CONF_DAY_CONSUMPTION_KWH: "sensor.d"}) == {
        const.CONF_NIGHT_CONSUMPTION_KWH: "register_pair_incomplete"
    }
    assert _incomplete_register_pairs(
        {
            const.CONF_SOLAR_REGIME: "injection",
            const.CONF_NIGHT_INJECTION_KWH: "sensor.n",
        }
    ) == {const.CONF_NIGHT_INJECTION_KWH: "register_pair_incomplete"}
    # Both sides half-wired reports both.
    assert (
        len(
            _incomplete_register_pairs(
                {
                    const.CONF_SOLAR_REGIME: "compensation",
                    const.CONF_DAY_CONSUMPTION_KWH: "sensor.d",
                    const.CONF_DAY_INJECTION_KWH: "sensor.di",
                }
            )
        )
        == 2
    )


def test_a_half_wired_injection_pair_passes_without_a_solar_regime() -> None:
    """Nothing reads the injection meters without a solar regime, so a pair
    wired there for the Energy dashboard cannot break the bill. Refusing it
    kept a household with no panels out of its own meters form over a field
    the coordinator ignores."""
    from custom_components.be_electricity_prices.flow_schemas_meters import (
        _incomplete_register_pairs,
    )

    data = {
        const.CONF_CONSUMPTION_KWH: "sensor.total",
        const.CONF_DAY_INJECTION_KWH: "sensor.di",
    }
    assert _incomplete_register_pairs(data) == {}
    assert _incomplete_register_pairs({**data, const.CONF_SOLAR_REGIME: "none"}) == {}
    assert _incomplete_register_pairs(
        {**data, const.CONF_SOLAR_REGIME: "injection"}
    ) == {const.CONF_NIGHT_INJECTION_KWH: "register_pair_incomplete"}


def test_the_meters_form_and_the_coordinator_share_one_wiring_rule() -> None:
    """The form must refuse exactly what the coordinator cannot bill.

    A totals sensor rescues a half-wired register pair: the odd half is
    ignored and the side bills off the total. The form used to refuse that
    anyway, which locked an entry that had always billed correctly out of its
    own options flow over a field that never affected its bill.
    """
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.energy_meters import (
        _hourly_consumption_sensors,
        _hourly_injection_sensors,
    )
    from custom_components.be_electricity_prices.flow_schemas_meters import (
        _incomplete_register_pairs,
    )

    cases = [
        {const.CONF_CONSUMPTION_KWH: "sensor.total"},
        {
            const.CONF_DAY_CONSUMPTION_KWH: "sensor.d",
            const.CONF_NIGHT_CONSUMPTION_KWH: "sensor.n",
        },
        {
            const.CONF_CONSUMPTION_KWH: "sensor.total",
            const.CONF_DAY_CONSUMPTION_KWH: "sensor.d",
        },
        {
            const.CONF_CONSUMPTION_KWH: "sensor.total",
            const.CONF_NIGHT_CONSUMPTION_KWH: "sensor.n",
        },
        {
            const.CONF_SOLAR_REGIME: "injection",
            const.CONF_INJECTION_KWH: "sensor.it",
            const.CONF_DAY_INJECTION_KWH: "sensor.di",
        },
        {const.CONF_DAY_CONSUMPTION_KWH: "sensor.d"},
        {
            const.CONF_SOLAR_REGIME: "injection",
            const.CONF_NIGHT_INJECTION_KWH: "sensor.ni",
        },
    ]
    for data in cases:
        entry = SimpleNamespace(data=data)
        billable = bool(
            _hourly_consumption_sensors(entry)  # type: ignore[arg-type]
            or _hourly_injection_sensors(entry)  # type: ignore[arg-type]
        )
        refused = bool(_incomplete_register_pairs(data))
        assert refused is not billable, data


def _shown(result: Any) -> dict[str, Any]:
    """What a form submits when the user changes nothing on it."""
    import voluptuous as vol

    shown: dict[str, Any] = {}
    for marker in result["data_schema"].schema:
        suggested = (marker.description or {}).get("suggested_value")
        if suggested not in (None, ""):
            shown[str(marker)] = suggested
        elif marker.default is not vol.UNDEFINED:
            shown[str(marker)] = marker.default()
    return shown


async def _edit(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    answers: dict[str, dict[str, Any]],
    until: str | None = None,
) -> Any:
    """Walk Edit settings submitting every form as shown, but for the fields
    ``answers`` gives per step, and stop on step ``until`` when given."""
    from homeassistant.data_entry_flow import FlowResultType

    opts = hass.config_entries.options
    with patch(
        "custom_components.be_electricity_prices.async_setup_entry",
        return_value=True,
    ):
        result = await opts.async_init(entry.entry_id)
        result = await opts.async_configure(result["flow_id"], {"next_step_id": "edit"})
        while result["type"] == FlowResultType.FORM and result["step_id"] != until:
            step = result["step_id"]
            result = await opts.async_configure(
                result["flow_id"], {**_shown(result), **answers.get(step, {})}
            )
    return result


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_an_edit_does_not_wire_back_cleared_meters(
    hass: HomeAssistant,
) -> None:
    """The dashboard's sensors are offered at install. A household that
    cleared them had them wired back by any later edit submitted as shown."""
    entry = make_entry(solar_regime="none", dso_tariff_mode="bi_horaire")
    entry.add_to_hass(hass)
    prefs = _grid_prefs(
        consumption="sensor.electricity_meter_total",
        injection="sensor.electricity_returned_total",
    )
    with _patch_manager(prefs):
        result = await _edit(hass, entry, {}, until="meters")
        assert not {"consumption_kwh", "injection_kwh"} & set(_shown(result))
        await _edit(hass, entry, {})
    assert "consumption_kwh" not in entry.data
    assert "injection_kwh" not in entry.data


@pytest.mark.parametrize(
    ("stored_region", "offered"), [("flanders", False), ("wallonia", True)]
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_an_edit_offers_the_capacity_sensor_only_where_the_step_is_new(
    hass: HomeAssistant, stored_region: str, offered: bool
) -> None:
    """A Flemish entry that cleared its peak sensor keeps it cleared; one that
    moves into Flanders meets the step for the first time and is offered the
    meter's own peak, as at install."""
    peak_id = _add_dsmr_monthly_peak(hass)
    dso = "fluvius_antwerpen" if stored_region == "flanders" else "ores"
    entry = make_entry(region=stored_region, dso=dso, solar_regime="none")
    entry.add_to_hass(hass)
    result = await _edit(
        hass,
        entry,
        {
            "edit": {"region": "flanders"},
            "dso": {"dso": "fluvius_antwerpen"},
        },
        until="capacity",
    )
    assert result["step_id"] == "capacity"
    assert (_shown(result).get("capacity_peak_sensor") == peak_id) is offered
