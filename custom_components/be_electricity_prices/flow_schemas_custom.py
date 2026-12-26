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

"""The forms behind the custom supplier.

The escape hatch for a contract this integration has no extractor for: the
household types the card in itself, leg by leg, and these are the four forms
it does that through. Every field is optional, and the schemas carry the
defaults rather than the steps. At setup a blank box means "not on my
card". On an edit only a fallback box left blank is dropped (the steps'
``_drop_blanked``); any other comes back with its stored value, its
default, so a charge the household does not pay is typed as 0, as the
network step says.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CONTRACT,
    CONF_CUSTOM_DSO_BRUSSELS_OSP,
    CONF_CUSTOM_DSO_CAPACITY_EUR_PER_KW_YEAR,
    CONF_CUSTOM_DSO_DATA_MANAGEMENT_PER_YEAR,
    CONF_CUSTOM_DSO_DISTRIBUTION_ECO,
    CONF_CUSTOM_DSO_DISTRIBUTION_EXCLUSIVE_NIGHT,
    CONF_CUSTOM_DSO_DISTRIBUTION_MEDIUM,
    CONF_CUSTOM_DSO_DISTRIBUTION_OFFPEAK,
    CONF_CUSTOM_DSO_DISTRIBUTION_PEAK,
    CONF_CUSTOM_DSO_DISTRIBUTION_PIC,
    CONF_CUSTOM_DSO_DISTRIBUTION_SINGLE,
    CONF_CUSTOM_DSO_FROM_BRUGEL,
    CONF_CUSTOM_DSO_FROM_CWAPE,
    CONF_CUSTOM_DSO_FROM_FLUVIUS,
    CONF_CUSTOM_DSO_PROSUMER_EUR_PER_KVA_YEAR,
    CONF_CUSTOM_DSO_TRANSPORT,
    CONF_CUSTOM_ENERGY_BASE,
    CONF_CUSTOM_ENERGY_BASE_EXCLUSIVE_NIGHT,
    CONF_CUSTOM_ENERGY_BASE_OFFPEAK,
    CONF_CUSTOM_ENERGY_BASE_PEAK,
    CONF_CUSTOM_ENERGY_EXCLUSIVE_NIGHT,
    CONF_CUSTOM_ENERGY_FACTOR,
    CONF_CUSTOM_ENERGY_FACTOR_EXCLUSIVE_NIGHT,
    CONF_CUSTOM_ENERGY_FACTOR_OFFPEAK,
    CONF_CUSTOM_ENERGY_FACTOR_PEAK,
    CONF_CUSTOM_ENERGY_OFFPEAK,
    CONF_CUSTOM_ENERGY_PEAK,
    CONF_CUSTOM_ENERGY_QUARTER_HOURLY,
    CONF_CUSTOM_ENERGY_RLP_WEIGHTED,
    CONF_CUSTOM_ENERGY_SINGLE,
    CONF_CUSTOM_INJECTION_BASE,
    CONF_CUSTOM_INJECTION_CURRENT,
    CONF_CUSTOM_INJECTION_FACTOR,
    CONF_CUSTOM_INJECTION_FLOOR,
    CONF_CUSTOM_INJECTION_MODE,
    CONF_CUSTOM_INJECTION_SPP_WEIGHTED,
    CONF_CUSTOM_PROFESSIONAL,
    CONF_CUSTOM_SUPPLIER,
    CONF_CUSTOM_TAX_ENERGY_CONTRIBUTION,
    CONF_CUSTOM_TAX_ENERGY_FUND_PER_MONTH,
    CONF_CUSTOM_TAX_FEDERAL_EXCISE,
    CONF_CUSTOM_TAX_REGION_CONNECTION_FEE,
    CONF_CUSTOM_TAX_REGIONAL_RENEWABLES,
    CONF_CUSTOM_VAT_RATE,
    CONF_CUSTOM_YEARLY_FIXED_FEE,
    CONF_DSO_TARIFF_MODE,
    CONF_METER,
    CONF_REGION,
    CUSTOM_CONTRACT_DYNAMIC,
    CUSTOM_CONTRACT_FIXED,
    CUSTOM_CONTRACT_MONTHLY,
    CUSTOM_INJECTION_MODES,
    DSO_MODE_IMPACT,
    METER_BI,
    METER_DYNAMIC,
    METER_EXCLUSIVE_NIGHT,
    METER_MONO,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
)
from .flow_contracts import _supplier_options
from .flow_decimal import DecimalSelector, decimal_text
from .flow_schemas import _add_manual_num, _custom_num
from .vat_rates import residential_vat

# The box that takes a region's network off its published sheet: every
# Flemish area is Fluvius's, Brussels is Sibelga's, whose rates Brugel
# publishes, and the CWaPE publishes each Walloon operator's.
_NETWORK_SOURCE: dict[str, str] = {
    REGION_FLANDERS: CONF_CUSTOM_DSO_FROM_FLUVIUS,
    REGION_BRUSSELS: CONF_CUSTOM_DSO_FROM_BRUGEL,
    REGION_WALLONIA: CONF_CUSTOM_DSO_FROM_CWAPE,
}


def _add_custom_num(
    fields: dict[Any, Any],
    defaults: dict[str, Any],
    key: str,
    default: float = 0.0,
    *,
    negative: bool = False,
    fallback: bool = False,
) -> None:
    """Append a hand-entered custom-supplier number.

    ``fallback=True`` marks a rate the pricing engine FALLS BACK for when it is
    absent (the bi-hourly peak / off-peak split and the exclusive-night
    distribution rate all fall back to the single rate). Those must never carry
    a ``default``: a default is submitted verbatim when the user leaves the box
    alone, so 0,00 lands in the entry and the engine bills zero instead of
    falling back. Use the stored value as a *suggestion* instead, exactly as
    ``_add_manual_num`` does, so a blank box omits the key.
    """
    if fallback:
        # Literally what _add_manual_num does, and for the same reason, so
        # call it rather than keep a second copy of the suggestion-not-default
        # idiom: violating that idiom is what shipped a billed 0,00 in
        # 0.11.40/0.11.41.
        _add_manual_num(fields, defaults, key, negative=negative)
        return
    fields[vol.Optional(key, default=decimal_text(defaults.get(key, default)))] = (
        _custom_num(negative=negative, key=key)
    )


def _add_monthly_bands(fields: dict[Any, Any], defaults: dict[str, Any]) -> None:
    """The monthly-average mode's formula per meter and its RLP box.

    The meter rule is the fixed mode's: a digital meter registers the
    day/night split as a bi-hourly one does. Every box falls back, blank
    taking the energy factor or base, so none may carry a default.
    """
    meter = defaults.get(CONF_METER, METER_MONO)
    if meter in (METER_BI, METER_DYNAMIC):
        keys: tuple[str, ...] = (
            CONF_CUSTOM_ENERGY_FACTOR_PEAK,
            CONF_CUSTOM_ENERGY_BASE_PEAK,
            CONF_CUSTOM_ENERGY_FACTOR_OFFPEAK,
            CONF_CUSTOM_ENERGY_BASE_OFFPEAK,
        )
    elif meter == METER_EXCLUSIVE_NIGHT:
        keys = (
            CONF_CUSTOM_ENERGY_FACTOR_EXCLUSIVE_NIGHT,
            CONF_CUSTOM_ENERGY_BASE_EXCLUSIVE_NIGHT,
        )
    else:
        keys = ()
    for key in keys:
        _add_custom_num(fields, defaults, key, negative=True, fallback=True)
    fields[
        vol.Optional(
            CONF_CUSTOM_ENERGY_RLP_WEIGHTED,
            default=bool(defaults.get(CONF_CUSTOM_ENERGY_RLP_WEIGHTED, False)),
        )
    ] = BooleanSelector()


def _custom_energy_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Energy formula fields for the chosen custom mode.

    Coefficients are entered excluding VAT (as printed on a tariff sheet);
    the ``custom_tax`` step's VAT rate grosses them up.
    """
    contract = defaults.get(CONF_CONTRACT)
    fields: dict[Any, Any] = {}
    if contract == CUSTOM_CONTRACT_FIXED:
        meter = defaults.get(CONF_METER, METER_MONO)
        _add_custom_num(fields, defaults, CONF_CUSTOM_ENERGY_SINGLE)
        # Same rule as the DSO step and as the ``bi_capable`` test in
        # ``pricing.energy_eur_per_kwh``: a dynamic (SMR3) meter registers the day/night
        # split exactly like a bi-hourly one and ``_routed_rate`` bills both
        # through ``peak`` / ``offpeak``. Gating on METER_BI alone left a
        # custom fixed contract on a smart meter unable to enter its own two
        # rates, so all 24 hours fell back to the single rate.
        if meter in (METER_BI, METER_DYNAMIC):
            _add_custom_num(fields, defaults, CONF_CUSTOM_ENERGY_PEAK, fallback=True)
            _add_custom_num(fields, defaults, CONF_CUSTOM_ENERGY_OFFPEAK, fallback=True)
        if meter == METER_EXCLUSIVE_NIGHT:
            # Same fallback class as the peak / off-peak pair above and as its
            # own DSO counterpart: ``_routed_rate`` bills the single rate when
            # ``exclusive_night`` is None, so a 0.0 injected into an untouched
            # box is a DIFFERENT answer, not an absent one. This box was the
            # one left behind when the other five were fixed, and it is the
            # worst of them: an exclusive-night meter routes the whole entry
            # through this single rate, so the energy leg went to zero for
            # every hour, not just some.
            _add_custom_num(
                fields, defaults, CONF_CUSTOM_ENERGY_EXCLUSIVE_NIGHT, fallback=True
            )
    else:
        _add_custom_num(fields, defaults, CONF_CUSTOM_ENERGY_FACTOR, 1.0, negative=True)
        _add_custom_num(fields, defaults, CONF_CUSTOM_ENERGY_BASE, negative=True)
        if contract == CUSTOM_CONTRACT_MONTHLY:
            _add_monthly_bands(fields, defaults)
        if contract == CUSTOM_CONTRACT_DYNAMIC:
            fields[
                vol.Optional(
                    CONF_CUSTOM_ENERGY_QUARTER_HOURLY,
                    default=bool(
                        defaults.get(CONF_CUSTOM_ENERGY_QUARTER_HOURLY, False)
                    ),
                )
            ] = BooleanSelector()
    _add_custom_num(fields, defaults, CONF_CUSTOM_YEARLY_FIXED_FEE)
    named = defaults.get(CONF_CUSTOM_SUPPLIER)
    # A suggestion, so it can be blanked: a default comes back when it is.
    fields[
        vol.Optional(CONF_CUSTOM_SUPPLIER, description={"suggested_value": named})
    ] = SelectSelector(
        SelectSelectorConfig(
            options=[
                option
                for option in _supplier_options(keep=named)
                if option["value"] not in (SUPPLIER_CUSTOM, SUPPLIER_SOCIAL)
            ],
            mode=SelectSelectorMode.DROPDOWN,
        )
    )
    return vol.Schema(fields)


def _custom_injection_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Injection formula fields (shown only on the injection regime).

    Every mode quotes either a flat ``current`` credit or a ``factor``/``base``
    formula, applied to the live spot (dynamic) or the delivery month's mean
    (monthly-average and fixed): a fixed price for consumption often comes
    with a feed-in credit on the month's average spot, as Mega's Wikipower
    contract does (discussion #157).
    """
    contract = defaults.get(CONF_CONTRACT)
    modes = list(CUSTOM_INJECTION_MODES)
    mode_default = defaults.get(CONF_CUSTOM_INJECTION_MODE, modes[0])
    if mode_default not in modes:
        mode_default = modes[0]
    fields: dict[Any, Any] = {
        vol.Required(
            CONF_CUSTOM_INJECTION_MODE,
            default=mode_default,
        ): SelectSelector(
            SelectSelectorConfig(
                options=modes,
                mode=SelectSelectorMode.LIST,
                translation_key="custom_injection_mode",
            )
        ),
    }
    _add_custom_num(fields, defaults, CONF_CUSTOM_INJECTION_CURRENT)
    _add_custom_num(fields, defaults, CONF_CUSTOM_INJECTION_FACTOR, 1.0, negative=True)
    _add_custom_num(fields, defaults, CONF_CUSTOM_INJECTION_BASE, negative=True)
    fields[
        vol.Optional(
            CONF_CUSTOM_INJECTION_FLOOR,
            default=bool(
                defaults.get(
                    CONF_CUSTOM_INJECTION_FLOOR,
                    contract == CUSTOM_CONTRACT_MONTHLY,
                )
            ),
        )
    ] = BooleanSelector()
    # SPP-weighting only applies to a formula on the month's mean (weighting
    # it by the Synergrid solar profile), which the dynamic mode has not.
    if contract in (CUSTOM_CONTRACT_MONTHLY, CUSTOM_CONTRACT_FIXED):
        fields[
            vol.Optional(
                CONF_CUSTOM_INJECTION_SPP_WEIGHTED,
                default=bool(defaults.get(CONF_CUSTOM_INJECTION_SPP_WEIGHTED, False)),
            )
        ] = BooleanSelector()
    return vol.Schema(fields)


def _custom_dso_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Hand-entered DSO network overlay, only the region/meter-relevant
    fields. Everything but distribution_single defaults to 0."""
    region = defaults.get(CONF_REGION)
    meter = defaults.get(CONF_METER, METER_MONO)
    dso_mode = defaults.get(CONF_DSO_TARIFF_MODE)
    fields: dict[Any, Any] = {}
    source = _NETWORK_SOURCE.get(str(region))
    if source is not None:
        # The sheet gives the whole overlay for each year; the boxes below
        # then only stand in until it is read.
        fields[vol.Optional(source, default=bool(defaults.get(source, False)))] = bool
    _add_custom_num(fields, defaults, CONF_CUSTOM_DSO_DISTRIBUTION_SINGLE)
    # METER_DYNAMIC belongs here as much as METER_BI: an SMR3 meter registers
    # the bi-horaire split the same way, and pricing.network_eur_per_kwh routes
    # both through distribution_peak / distribution_offpeak whenever the DSO
    # mode is not "simple". A dynamic / TOU contract also FORCES this meter
    # (_meter_schema), so without these boxes a custom entry could never
    # supply the two rates its own network leg is billed on, and every hour
    # silently fell back to distribution_single.
    if meter in (METER_BI, METER_DYNAMIC):
        _add_custom_num(
            fields, defaults, CONF_CUSTOM_DSO_DISTRIBUTION_PEAK, fallback=True
        )
        _add_custom_num(
            fields, defaults, CONF_CUSTOM_DSO_DISTRIBUTION_OFFPEAK, fallback=True
        )
    if meter == METER_EXCLUSIVE_NIGHT:
        _add_custom_num(
            fields,
            defaults,
            CONF_CUSTOM_DSO_DISTRIBUTION_EXCLUSIVE_NIGHT,
            fallback=True,
        )
    _add_custom_num(fields, defaults, CONF_CUSTOM_DSO_TRANSPORT)
    _add_custom_num(fields, defaults, CONF_CUSTOM_DSO_DATA_MANAGEMENT_PER_YEAR)
    if region == REGION_FLANDERS:
        _add_custom_num(fields, defaults, CONF_CUSTOM_DSO_CAPACITY_EUR_PER_KW_YEAR)
    if region == REGION_WALLONIA:
        _add_custom_num(fields, defaults, CONF_CUSTOM_DSO_PROSUMER_EUR_PER_KVA_YEAR)
        if dso_mode == DSO_MODE_IMPACT:
            # fallback=True: leaving these blank must mean "I am not on the
            # incitative bands", which falls back to the single rate. A
            # default would submit 0,00 and bill no distribution at all.
            _add_custom_num(
                fields, defaults, CONF_CUSTOM_DSO_DISTRIBUTION_PIC, fallback=True
            )
            _add_custom_num(
                fields, defaults, CONF_CUSTOM_DSO_DISTRIBUTION_MEDIUM, fallback=True
            )
            _add_custom_num(
                fields, defaults, CONF_CUSTOM_DSO_DISTRIBUTION_ECO, fallback=True
            )
    if region == REGION_BRUSSELS:
        _add_custom_num(fields, defaults, CONF_CUSTOM_DSO_BRUSSELS_OSP)
    return vol.Schema(fields)


def _custom_tax_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Hand-entered taxes/levies overlay. One regional-renewables field is
    routed to the region's slot at build time; VAT grosses up every
    component (injection stays exempt).

    The connection-fee box is Walloon only. The only Belgian levy of that
    shape is the redevance de raccordement, and the pricing engine adds
    ``region_connection_fee`` for Wallonia alone, so on a Flemish or Brussels
    entry the box was stored and never priced: a Flanders customer put the
    WKK levy in it (which belongs in the renewables box, with GSC) and saw 0
    and 100 behave the same. Same region gate the DSO step already applies
    to the prosumer and capacity boxes.
    """
    fields: dict[Any, Any] = {}
    _add_custom_num(fields, defaults, CONF_CUSTOM_TAX_FEDERAL_EXCISE)
    _add_custom_num(fields, defaults, CONF_CUSTOM_TAX_ENERGY_CONTRIBUTION)
    _add_custom_num(fields, defaults, CONF_CUSTOM_TAX_REGIONAL_RENEWABLES)
    if defaults.get(CONF_REGION) == REGION_WALLONIA:
        _add_custom_num(fields, defaults, CONF_CUSTOM_TAX_REGION_CONNECTION_FEE)
    _add_custom_num(fields, defaults, CONF_CUSTOM_TAX_ENERGY_FUND_PER_MONTH)
    fields[
        vol.Optional(
            CONF_CUSTOM_VAT_RATE,
            default=decimal_text(
                defaults.get(
                    CONF_CUSTOM_VAT_RATE, residential_vat(dt_util.now().date())
                )
            ),
        )
    ] = DecimalSelector(0.0, 1.0)
    fields[
        vol.Optional(
            CONF_CUSTOM_PROFESSIONAL,
            default=bool(defaults.get(CONF_CUSTOM_PROFESSIONAL, False)),
        )
    ] = BooleanSelector()
    return vol.Schema(fields)
