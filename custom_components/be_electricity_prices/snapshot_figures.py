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

"""The figures of a row read off the card archive, held to their unit.

Split out of ``snapshot_codec``, which refuses a row these checks fail.
"""

from __future__ import annotations

from typing import get_args, get_type_hints

from .providers.base import SupplierSnapshot

# How far a figure of a row read off the card archive may run, by its unit.
# The archive is billed as it reads, so a row holding a figure that is not a
# finite number of its unit's size is refused whole, as a row that does not
# decode is. Measured on 6 November 2026 over the 4.894 rows on file: the
# rates per kWh run -0,04 to 0,44 EUR, the yearly, monthly and one-off sums 0
# to 1.089 EUR, the factors 0 to 9,22, the fractions 0 to 0,33 and the
# quantities, in kWh or months, 12 to 1.000.000.
_MAX_PER_KWH = 2.0
_MAX_SUM = 10_000.0
_MAX_FACTOR = 100.0
_MAX_FRACTION = 1.0
_MAX_QUANTITY = 1e8
# The regional green levies, EUR/kWh, held closer than a rate: from December
# 2023 to December 2026 the archive's cards print at most 2,25 c€/kWh in
# Flanders, 2,95 in Brussels and 3,39 in Wallonia. A levy above these is
# another figure read in its place, as energie.be's December 2026 dynamic
# card's feed-in figure was, which billed 8,17 c€/kWh of Flemish levies. The
# live check holds every card to the same.
REGIONAL_LEVY_CEILINGS = {
    "flanders_renewables": 0.05,
    "brussels_renewables": 0.05,
    "wallonia_renewables": 0.06,
}
# The figures in another unit than EUR per kWh, by name. Every other figure a
# row holds is a rate per kWh, save a factor, which is named as one.
_FIGURE_BOUNDS = {
    **REGIONAL_LEVY_CEILINGS,
    **dict.fromkeys(
        (
            "yearly_fixed_fee",
            "yearly_fixed_fee_exclusive_night",
            "data_management_per_year",
            "capacity_eur_per_kw_year",
            "prosumer_eur_per_kva_year",
            "brussels_osp_by_tier",
            "brussels_power_term_above_13kva",
            "energy_fund_eur_per_month",
            "supplier_prosumer_eur_per_kva_year",
            "welcome_credit_eur",
            "welcome_credit_cap_eur",
            "welcome_credit_direct_debit_eur",
            "direct_debit_discount_eur",
        ),
        _MAX_SUM,
    ),
    **dict.fromkeys(
        (
            "vat_rate",
            "published_vat_rate",
            "card_vat_rate",
            "assumed_vat_rate",
            "welcome_credit_pct_of_energy",
            "pct_of_energy",
            "tier_formula_share",
        ),
        _MAX_FRACTION,
    ),
    **dict.fromkeys(
        (
            "tier_kwh",
            "welcome_credit_kwh",
            "welcome_credit_injection_years",
            "network_year",
        ),
        _MAX_QUANTITY,
    ),
    # The waits and the terms, in months: a date is counted on from each.
    **dict.fromkeys(("welcome_credit_after_months", "after_months", "months"), 600.0),
}


def _figure_bound(name: str) -> float:
    """How far figure ``name`` may run either side of zero."""
    if "factor" in name:
        return _MAX_FACTOR
    return _FIGURE_BOUNDS.get(name, _MAX_PER_KWH)


# Each class's figure fields, read off its annotations once: reading them
# for every part of every row took 40 ms a row.
_FIGURE_FIELDS: dict[type, tuple[tuple[str, bool], ...]] = {}


def _figure_fields(cls: type) -> tuple[tuple[str, bool], ...]:
    """The fields of ``cls`` holding one figure, each with whether it may be
    None. Read off the annotations, so a field added later is held too."""
    held = _FIGURE_FIELDS.get(cls)
    if held is None:
        found = []
        for name, hint in get_type_hints(cls).items():
            kinds = get_args(hint) or (hint,)
            if float in kinds or int in kinds:
                found.append((name, type(None) in kinds))
        held = _FIGURE_FIELDS[cls] = tuple(found)
    return held


def _check_figure(name: str, value: object, bound: float) -> None:
    # A NaN fails both comparisons, and a bool is an int that is no figure.
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not -bound <= value <= bound
    ):
        # The row is the archive's: what it holds is quoted short.
        raise ValueError(f"{name} = {value!r:.40} is not a figure of its unit")


def _check_figures(snap: SupplierSnapshot) -> None:
    """Refuse a card from the archive one of whose figures is not a finite
    number of its unit's size. Raises ValueError, as a row that does not
    decode does."""
    parts: list[object] = [snap, snap.energy, snap.taxes, *snap.dsos.values()]
    if snap.injection is not None:
        parts.append(snap.injection)
    parts.extend(snap.loyalty_discounts)
    if snap.minimum_fee is not None:
        parts.append(snap.minimum_fee)
    for part in parts:
        for name, optional in _figure_fields(type(part)):
            value = getattr(part, name)
            if not (optional and value is None):
                _check_figure(name, value, _figure_bound(name))
    for overlay in snap.dsos.values():
        tiers = overlay.brussels_osp_by_tier
        if tiers is not None and not isinstance(tiers, dict):
            raise ValueError(f"brussels_osp_by_tier = {tiers!r:.40} is not a table")
        for value in (tiers or {}).values():
            _check_figure("brussels_osp_by_tier", value, _MAX_SUM)
    for threshold, rate in snap.taxes.federal_excise_bands or ():
        _check_figure("federal_excise_bands", threshold, _MAX_QUANTITY)
        _check_figure("federal_excise_bands", rate, _MAX_PER_KWH)
