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

"""Config flow for the Belgian Electricity Prices integration.

Both ConfigFlow and OptionsFlow walk the same chain of steps, which lives in
``flow_wizard.py`` (``_WizardStepsMixin``). Steps in brackets are asked only
where they apply:

  user               -> supplier (registry) + region (``edit`` in options)
  contract           -> contract (filtered by supplier and region), optional
                        start, tariff card and end dates
  [settlement]       -> monthly or quarter-hourly, where the supplier sells
                        both
  [signed_rate]      -> the rate actually signed at, on a dated fixed or
                        spot-priced contract
  dso                -> DSO (filtered by region)
  meter              -> mono / bi / exclusive night / dynamic, and the day
                        hours on a Flemish entry
  [analog_replaced]  -> the day Fluvius replaced an analog meter, on a
                        Flemish entry not ticked analog
  [professional]     -> VAT treatment and yearly volume, professional cards
  [direct_debit]     -> whether the household pays by direct debit, where
                        the card prices it
  [green_option]     -> whether the household took the card's green
                        electricity option, where the card prices one
  [dso_tariff_mode]  -> Walloon DSO billing mode
  [api_key]          -> ENTSO-E key (when the contract is priced off the
                        day-ahead market: dynamic per slot, spot-monthly on
                        the month mean); an unreachable ENTSO-E offers
                        api_key_recheck or api_key_unverified
  [custom_energy]    -> the expert custom supplier's energy formula
  [capacity]         -> Flemish capacity peak source, not on an exclusive-night
                        circuit (its peak is billed on the main entry)
  [connection_power] -> Brussels connection power
  solar              -> solar regime and inverter power
  [custom_injection] -> the custom supplier's feed-in
  [injection_api_key] -> optional ENTSO-E key for an index-linked leg the
                        contract kind does not collect one for
  [custom_dso] / [custom_tax]
                     -> the custom supplier's network and tax
  meters             -> kWh sensors

OptionsFlow opens on a menu: ``edit`` re-runs the chain, ``switch`` records
a change of supplier and then re-runs it, ``remove_switch`` undoes the last
one recorded this year, ``compare`` / ``compare_all`` quote other
contracts without saving anything (``compare_flow.py``,
``compare_sweep_flow.py``), ``reset_monthly_peak`` clears the Flemish
capacity peaks banked so far, ``load_monthly_peaks`` banks the months with
none off the meter's statistics, ``import_monthly_peaks`` banks those of a
Mijn Fluvius export, and ``bill`` picks the Eneco bill an Eneco
entry is checked against.

OptionsFlow pre-fills every field with the current value, so the user can
change anything (including supplier/contract/region) post-install. On
finalize, OptionsFlow writes back to ``entry.data`` and updates the entry
title, unless the user renamed the entry.

Energy, network and tax rates are fetched live by the coordinator from each
supplier's own publication, so the chain mostly asks structural questions.
Two branches do ask for EUR figures: ``signed_rate``, which wins over the
archived card of the signing month, and the ``custom_*`` steps, since the
expert custom supplier has no card.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .compare_sweep_flow import _SweepStepsMixin
from .const import (
    CAPACITY_MODE_SENSOR,
    CONF_ANALOG_METER,
    CONF_CAPACITY_MODE,
    CONF_CAPACITY_PEAK_SENSOR,
    CONF_CONTRACT,
    CONF_DSO,
    CONF_ENECO_BILL,
    CONF_METER,
    CONF_PEAK_EXPORT,
    CONF_REGION,
    CONF_SUPPLIER,
    CONF_SWITCH_DATE,
    DOMAIN,
    METER_EXCLUSIVE_NIGHT,
    METER_MONO,
    SUPPLIER_ENECO,
)
from .fees import (
    bills_capacity,
)
from .flow_schemas_meters import _bill_schema, _not_a_bill
from .flow_switch import (
    _another_contract,
    _asks_renewed,
    _record_switch,
    _removable_switch,
    _remove_last_switch,
    _switch_schema,
    _validate_switch_date,
)
from .flow_wizard import _WizardStepsMixin
from .peak_export import PeakExport, PeakExportError, read_uploaded_export
from .peak_statistics import reads_dsmr_monthly_peak
from .pricing import renewables_eur_per_kwh, yearly_fixed_fee_for_meter
from .providers import (
    get as get_extractor,
)
from .providers._rates import DynamicRates, SpotMonthlyRates
from .providers._resolve import card_formulas
from .providers.base import ExtractorError, SupplierSnapshot
from .signing_month import signing_month_of
from .snapshot_resolve import _resolve_snapshot, analog_answer, analog_meter
from .snapshot_store import _month_held

# ---- shared schema builders ---------------------------------------------------


def _entry_title(data: dict[str, Any]) -> str:
    extractor = get_extractor(data[CONF_SUPPLIER])
    contract_label = next(
        (c.label for c in extractor.contracts if c.id == data[CONF_CONTRACT]),
        data[CONF_CONTRACT],
    )
    return f"{extractor.label} - {contract_label} ({data[CONF_REGION].capitalize()})"


# The boxes of the signing-rate step, each against the field of the card's
# energy leg it overrides and the unit it is shown in.
_CARD_FIGURES = {
    "card_single": ("single", " EUR/kWh"),
    "card_peak": ("peak", " EUR/kWh"),
    "card_offpeak": ("offpeak", " EUR/kWh"),
    "card_exclusive_night": ("exclusive_night", " EUR/kWh"),
    "card_factor": ("factor", ""),
    "card_base": ("base", " EUR/kWh"),
}


def _card_figures(entry: ConfigEntry, data: Mapping[str, Any]) -> dict[str, str]:
    """The current card's figures, for the signing-rate step in Edit settings.

    Shown under each box so the household sees whether its contract states
    anything else, and in which scale and VAT basis to type it: a per-kWh
    figure as a typed one is read, which is as the entry holds it but for
    the green contribution a contract may state inside it, and the
    fee including VAT, as its box asks. A deducting business holds its fee
    without VAT, so it is grossed back for the comparison. "-" where the
    entry has no card yet or the card has no such figure, so no box shows a
    raw placeholder. The formula and the fee are the ones the entry's meter
    bills on, both of a day/night pair where the card prints one per register.

    Only while the step is about the contract that card is for: ``data`` is
    what this edit has chosen so far, and an edit that moves the entry to
    another supplier, contract or region, which recording a switch always
    does, would otherwise show the card being left as the current one.
    """
    from .coordinator import BePricesCoordinator

    figures = dict.fromkeys(
        (*_CARD_FIGURES, "card_fee", "card_welcome_offer", "card_month"), "-"
    )
    coord = getattr(entry, "runtime_data", None)
    if not isinstance(coord, BePricesCoordinator):
        return figures
    snapshot = coord._snapshot
    if snapshot is None or _another_contract(entry.data, data):
        return figures
    energy = snapshot.energy
    raw = coord._snapshot_raw
    if (
        raw is not None
        and isinstance(raw.energy, SpotMonthlyRates)
        and raw.energy.tier_kwh is not None
    ):
        # The card's formula alone, which is how a typed one is read, rather
        # than the blend its first 1.800 kWh at a flat rate are folded into,
        # or that rate where the household draws no more.
        rest = replace(raw.energy, tier_kwh=None, tier_rate=None)
        energy = _resolve_snapshot(entry, replace(raw, energy=rest)).energy
    meter = entry.data.get(CONF_METER)
    shown: dict[str, list[float]] = {
        field: [] if (value := getattr(energy, field, None)) is None else [value]
        for field, _ in _CARD_FIGURES.values()
    }
    if isinstance(energy, (DynamicRates, SpotMonthlyRates)):
        # Without the green option, which a typed base gets on top.
        pairs = card_formulas(energy, meter)
        shown["factor"] = [factor for factor, _ in pairs]
        shown["base"] = [base for _, base in pairs]
    taxes = snapshot.taxes
    signed_on: SupplierSnapshot | None = snapshot
    signing = signing_month_of(data)
    if signing is not None and signing < dt_util.now().date().replace(day=1):
        _held, signed_on = _month_held(
            coord.hass,
            entry.data[CONF_SUPPLIER],
            entry.data[CONF_CONTRACT],
            entry.data[CONF_REGION],
            signing,
        )
    if signed_on is not None and signed_on.taxes.renewables_signed:
        # The contract states its prices as the card it was signed on prints
        # them, with the green contribution in them, and one typed off it is
        # read that way (``_manual_energy_leg``).
        included = renewables_eur_per_kwh(taxes, entry.data[CONF_REGION])
        shown = {
            field: values if field == "factor" else [v + included for v in values]
            for field, values in shown.items()
        }
    for key, (field, unit) in _CARD_FIGURES.items():
        if values := dict.fromkeys(f"{round(v, 6):g}" for v in shown[field]):
            figures[key] = f"{' / '.join(values)}{unit}"
    fee = yearly_fixed_fee_for_meter(energy, meter or METER_MONO)
    if not taxes.vat_rate and taxes.published_vat_rate:
        fee *= 1.0 + taxes.published_vat_rate
    figures["card_fee"] = f"{round(fee, 2):g} EUR"
    # In whatever shape, since a typed discount takes its place.
    if offer := [
        f"{round(figure, 6):g} {unit}"
        for figure, unit in (
            ((snapshot.welcome_credit_pct_of_energy or 0.0) * 100.0, "%"),
            (snapshot.welcome_credit_eur, "EUR"),
            (snapshot.welcome_credit_eur_per_kwh, "EUR/kWh"),
            (snapshot.welcome_credit_kwh, "kWh"),
        )
        if figure
    ]:
        figures["card_welcome_offer"] = " + ".join(offer)
    figures["card_month"] = snapshot.publication_label or "-"
    return figures


# ---- shared wizard steps ------------------------------------------------------


def _unique_id_for(data: dict[str, Any]) -> str:
    """The uniqueness key an entry claims.

    ``supplier:contract:region:dso``, plus the meter for an exclusive-night
    circuit. That circuit is a whole-entry meter type (both the energy and
    the network side route the entire entry through the exclusive-night
    rate), so it has to be its own entry, which is what ``const.py`` and the
    docs tell the user to create. A household has one contract on one DSO,
    so that second entry carried the same tuple as the first and always
    aborted ``already_configured``: the documented setup could not be
    performed at all.

    Only that meter extends the key. The standard meters keep claiming the
    exact string entries were created with, so an existing entry still
    matches and a real duplicate is still caught, and two night circuits on
    one tuple still collide with each other. It does not reintroduce the
    double poll the check exists to prevent either: the snapshot, archive
    and spot caches are shared per (supplier, contract, region) across
    entries.

    Install and edit must build the key the same way, or editing a
    night-circuit entry computes the plain tuple, finds the household's main
    entry holding exactly that, and aborts.
    """
    unique = (
        f"{data[CONF_SUPPLIER]}:{data[CONF_CONTRACT]}"
        f":{data[CONF_REGION]}:{data[CONF_DSO]}"
    )
    if data.get(CONF_METER) == METER_EXCLUSIVE_NIGHT:
        return f"{unique}:{METER_EXCLUSIVE_NIGHT}"
    return unique


# ---- ConfigFlow ---------------------------------------------------------------


class BePricesConfigFlow(_WizardStepsMixin, ConfigFlow, domain=DOMAIN):
    """Multi-step config flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_entry_step(user_input)

    async def _after_meter(self) -> ConfigFlowResult:
        # Reject duplicate entries: the same (supplier, contract,
        # region, dso) tuple already running its own coordinator would
        # double-poll the supplier. Setting the id aborts
        # already_in_progress while another setup still open claims it.
        await self.async_set_unique_id(_unique_id_for(self._data))
        self._abort_if_unique_id_configured()
        return await super()._after_meter()

    def _finalize(self) -> ConfigFlowResult:
        return self.async_create_entry(title=_entry_title(self._data), data=self._data)

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> BePricesOptionsFlow:
        return BePricesOptionsFlow()


# ---- OptionsFlow --------------------------------------------------------------


def _confirmed(user_input: dict[str, Any] | None) -> bool:
    """Whether a form shown without a data_schema was submitted.

    Home Assistant checks no answer to such a form, so what the step before it
    was sent, sent twice, arrives here as one. Only an empty answer is the
    form's own.
    """
    return user_input == {}


class BePricesOptionsFlow(_WizardStepsMixin, _SweepStepsMixin, OptionsFlow):
    """Walk every config step pre-filled, save back to entry.data.

    Two top-level paths from the init menu: edit the existing entry
    (the original options flow) or run a one-off comparison quote
    against a different supplier (no save, no extra entry).
    """

    # The peaks the load_monthly_peaks form showed, banked on its submit.
    _recorded_peaks: dict[str, float]
    # The Mijn Fluvius file, and the months of it confirm_monthly_peaks showed,
    # which are the ones its submit banks.
    _peak_export: PeakExport
    _shown_peaks: dict[str, float]

    def _signed_rate_placeholders(self) -> dict[str, str]:
        return _card_figures(self.config_entry, self._data)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        # Removing a switch is offered only to an entry that holds one from
        # this year, and the peak reset only to one billed a capacity charge
        # of its own: elsewhere every tick holds the peak at 0 anyway.
        switched = (
            _removable_switch(self.config_entry.data, dt_util.now().date()) is not None
        )
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "edit",
                "switch",
                *(["remove_switch"] if switched else []),
                "compare",
                "compare_all",
                *(
                    ["reset_monthly_peak"]
                    if bills_capacity(self.config_entry.data)
                    else []
                ),
                *(["load_monthly_peaks"] if self._loads_monthly_peaks() else []),
                *(["import_monthly_peaks"] if self._measures_peak() else []),
                # An Eneco bill, only an Eneco contract's own.
                *(
                    ["bill"]
                    if self.config_entry.data.get(CONF_SUPPLIER) == SUPPLIER_ENECO
                    else []
                ),
            ],
        )

    async def async_step_bill(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the Last yearly bill sensor of the eneco_be integration whose
        unit prices are held against this entry's, or clear it to check
        none. A sensor that is not one, or a gas meter's, is refused."""
        errors: dict[str, str] = {}
        bill = self.config_entry.data.get(CONF_ENECO_BILL)
        if user_input is not None:
            self._data = self._seed_data()
            bill = user_input.get(CONF_ENECO_BILL)
            if bill:
                self._data[CONF_ENECO_BILL] = bill
                errors = _not_a_bill(self.hass, self._data)
            else:
                self._data.pop(CONF_ENECO_BILL, None)
            if not errors:
                return self._finalize()
        return self.async_show_form(
            step_id="bill", data_schema=_bill_schema(bill), errors=errors
        )

    async def async_step_switch(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Record a change of supplier, then set up the new contract.

        Asks for the new contract's first day, and what the contract being
        left still needs answered (``_switch_schema``). The entry's settings as
        they stand are kept as the contract held until the day before
        (``_record_switch``), and the edit chain that follows starts from them,
        so only what changed has to be picked again. The year-to-date then
        prices each contract on its own cards for its own days.
        """
        if not hasattr(self, "_data"):
            self._data = self._seed_data()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_switch_date(self._data, user_input)
            if not errors:
                answers = dict(user_input)
                until = date.fromisoformat(answers.pop(CONF_SWITCH_DATE))
                self._data = _record_switch({**self._data, **answers}, until)
                return await self._async_entry_step()
        today = dt_util.now().date()
        return self.async_show_form(
            step_id="switch",
            # A rejected date comes back as typed, not reset to today.
            data_schema=self.add_suggested_values_to_schema(
                _switch_schema(
                    today,
                    self._data,
                    ask_renewed=_asks_renewed(self.hass, self.config_entry, today),
                ),
                user_input,
            ),
            errors=errors,
        )

    async def async_step_remove_switch(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Undo the last recorded switch, after saying which one it is.

        The entry goes back to the settings it had when that switch was
        recorded (``_remove_last_switch``): the contract left becomes the
        current one again. That is the way to correct a mistyped switch date,
        by removing it and recording it again, and to take back a switch
        recorded by mistake.
        """
        from .compare_inputs import _label_for_contract, _label_for_supplier

        last = _removable_switch(self.config_entry.data, dt_util.now().date())
        if last is None:
            return self.async_abort(reason="no_switch_recorded")
        if _confirmed(user_input):
            self._data = _remove_last_switch(self._seed_data())
            return self._finalize()
        until, held = last
        supplier = str(held.get(CONF_SUPPLIER, ""))
        return self.async_show_form(
            step_id="remove_switch",
            description_placeholders={
                "until": until.isoformat(),
                "supplier": _label_for_supplier(supplier),
                "contract": _label_for_contract(
                    supplier, str(held.get(CONF_CONTRACT, ""))
                ),
            },
        )

    async def async_step_reset_monthly_peak(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Clear the monthly peak and the months banked before it, once
        confirmed.

        This was a button on the device page, which any user allowed to press
        a button could press: one press lost up to eleven banked months for
        good, and the capacity cost then ran on fewer months for up to a year.
        Only an administrator can open the options flow, and the step says
        what goes before anything does.
        """
        from .coordinator import BePricesCoordinator

        coord = getattr(self.config_entry, "runtime_data", None)
        if not isinstance(coord, BePricesCoordinator):
            return self.async_abort(reason="compare_all_entry_reloading")
        if _confirmed(user_input):
            await coord.reset_monthly_peak()
            return self.async_abort(reason="monthly_peak_reset")
        return self.async_show_form(
            step_id="reset_monthly_peak",
            description_placeholders={"months": str(len(coord._peak_history))},
        )

    def _measures_peak(self) -> bool:
        """Whether the entry bills the capacity charge on peaks it measures."""
        data = self.config_entry.data
        return (
            bills_capacity(data)
            and data.get(CONF_CAPACITY_MODE) == CAPACITY_MODE_SENSOR
            and not analog_meter(data)
        )

    def _loads_monthly_peaks(self) -> bool:
        """Whether the months before the banked ones can be read off the peak
        sensor's statistics: only the meter's own monthly peak entity gives
        the quarter-hour peak there, an instantaneous power sensor a spike."""
        return self._measures_peak() and reads_dsmr_monthly_peak(
            self.hass, self.config_entry.data.get(CONF_CAPACITY_PEAK_SENSOR)
        )

    async def async_step_load_monthly_peaks(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the monthly peaks the meter's statistics hold for the months
        the entry banked none, and bank them once confirmed (#222)."""
        from .coordinator import BePricesCoordinator

        coord = getattr(self.config_entry, "runtime_data", None)
        if not isinstance(coord, BePricesCoordinator):
            return self.async_abort(reason="compare_all_entry_reloading")
        if _confirmed(user_input):
            added = await coord.bank_recorded_peaks(self._recorded_peaks)
            if not added:
                # Each month shown banked or left the window since.
                return self.async_abort(reason="no_recorded_peaks")
            return self.async_abort(
                reason="monthly_peaks_loaded",
                description_placeholders={"months": str(added)},
            )
        found = await coord.recorded_peaks()
        if found is None:
            return self.async_abort(reason="monthly_peaks_unreadable")
        if not found:
            return self.async_abort(reason="no_recorded_peaks")
        self._recorded_peaks = found
        return self.async_show_form(
            step_id="load_monthly_peaks",
            description_placeholders={
                "peaks": "\n".join(
                    f"- {key[:7]}: {kw:.2f} kW" for key, kw in sorted(found.items())
                ),
            },
        )

    async def async_step_import_monthly_peaks(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Take the monthly peaks file Mijn Fluvius exports (#246)."""
        from .coordinator import BePricesCoordinator

        coord = getattr(self.config_entry, "runtime_data", None)
        if not isinstance(coord, BePricesCoordinator):
            return self.async_abort(reason="compare_all_entry_reloading")
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                export = await self.hass.async_add_executor_job(
                    read_uploaded_export, self.hass, user_input[CONF_PEAK_EXPORT]
                )
            except PeakExportError as err:
                errors["base"] = err.reason
            else:
                self._peak_export = export
                return await self.async_step_confirm_monthly_peaks()
        return self.async_show_form(
            step_id="import_monthly_peaks",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PEAK_EXPORT): selector.FileSelector(
                        selector.FileSelectorConfig(accept=".csv,text/csv")
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_confirm_monthly_peaks(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the months the file adds or changes, and bank them once
        confirmed. Fluvius bills on its own figure, so it replaces one the
        entry measured."""
        from .coordinator import BePricesCoordinator

        coord = getattr(self.config_entry, "runtime_data", None)
        if not isinstance(coord, BePricesCoordinator):
            return self.async_abort(reason="compare_all_entry_reloading")
        if _confirmed(user_input):
            added = await coord.bank_recorded_peaks(self._shown_peaks, replace=True)
            if not added:
                return self.async_abort(reason="no_exported_peaks")
            return self.async_abort(
                reason="monthly_peaks_imported",
                description_placeholders={"months": str(added)},
            )
        export = self._peak_export
        new = coord.bankable_peaks(export.peaks, replace=True)
        if not new:
            return self.async_abort(reason="no_exported_peaks")
        self._shown_peaks = new
        banked = coord._peak_history
        return self.async_show_form(
            step_id="confirm_monthly_peaks",
            description_placeholders={
                "peaks": "\n".join(
                    f"- {key[:7]}: "
                    + (f"{banked[key]:.3f} kW → " if key in banked else "")
                    + f"{kw:.3f} kW"
                    for key, kw in sorted(new.items())
                ),
                "missing": ", ".join(key[:7] for key in sorted(export.missing)) or "-",
            },
        )

    _entry_step_id = "edit"

    def _seed_data(self) -> dict[str, Any]:
        data = {**self.config_entry.data, **self.config_entry.options}
        # A social entry never asked the analog box takes the kept contract's
        # answer (analog_answer), which a move to another supplier no longer
        # reads: carried in as its own before the supplier can change, so a
        # switch neither shows the box unticked nor asks a replacement day.
        if CONF_ANALOG_METER not in data and analog_answer(data):
            data[CONF_ANALOG_METER] = True
        return data

    def _stored_data(self) -> Mapping[str, Any] | None:
        return self.config_entry.data

    async def async_step_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_entry_step(user_input)

    def _finalize(self) -> ConfigFlowResult:
        # Reject edits that collide with another existing entry. Two
        # coordinators on the same (supplier, contract, region, dso) tuple
        # would double-poll the supplier and break shared-snapshot dedup.
        # Built the same way as on install, or editing a night-circuit
        # entry would compute the plain tuple, find the household's main
        # entry holding exactly that, and abort.
        new_unique = _unique_id_for(self._data)
        if new_unique != self.config_entry.unique_id:
            for other in self.hass.config_entries.async_entries(DOMAIN):
                if (
                    other.entry_id != self.config_entry.entry_id
                    and other.unique_id == new_unique
                ):
                    return self.async_abort(reason="already_configured")
        # Persist back to entry.data so the new values are the baseline,
        # discard any stale options, and update a title the wizard made to
        # reflect the current supplier / contract / region; one the user
        # typed is theirs and stays. Skip the write entirely when nothing
        # changed: HA's update listener would otherwise fire a reload,
        # tearing down all entities and the warmed snapshot for no benefit.
        # ``self._data`` was seeded as ``{**entry.data, **entry.options}`` so
        # an entry that already carried options would otherwise miss this
        # shortcut on every re-edit (the merged dict can never equal
        # entry.data alone). Compare against the same merge so a no-op
        # re-edit really skips the reload.
        merged = {**self.config_entry.data, **self.config_entry.options}
        try:
            made = self.config_entry.title == _entry_title(merged)
        except ExtractorError:
            made = False
        new_title = _entry_title(self._data) if made else self.config_entry.title
        unchanged = (
            merged == self._data
            and self.config_entry.title == new_title
            and self.config_entry.unique_id == new_unique
        )
        if not unchanged:
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data=self._data,
                options={},
                title=new_title,
                unique_id=new_unique,
            )
        return self.async_create_entry(title="", data={})

    # ---- compare-another-supplier branch ---------------------------------
    #
    # Walks supplier -> contract -> result. Region, DSO, meter, peak,
    # solar etc. all stay the same as the current entry so the quote is
    # apples-to-apples. The result step shows a side-by-side breakdown
    # and exits via async_abort: no entry, no options, nothing saved.
