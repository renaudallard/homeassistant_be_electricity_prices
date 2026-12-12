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

"""The green electricity option a household took on its card
(``resolve_green_option``)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ._rates import DynamicRates, VariableRates
from .base import SupplierSnapshot

# The per-kWh figures of a variable leg the option is added to: every rate
# the card prints and every formula base behind one.
_VARIABLE_FIELDS = (
    "current",
    "peak",
    "offpeak",
    "exclusive_night",
    "impact_pic",
    "impact_medium",
    "impact_eco",
    "formula_base",
    "formula_base_peak",
    "formula_base_offpeak",
    "formula_base_exclusive_night",
    "formula_base_pic",
    "formula_base_medium",
    "formula_base_eco",
)


def resolve_green_option(
    snapshot: SupplierSnapshot, *, green: bool
) -> SupplierSnapshot:
    """Add the card's green option to the energy price, or not.

    Identity on a card that offers none, which is every card but Engie's
    Dynamic and pro Direct Online ones and Dots' dynamic ones. Baked into the
    snapshot once, for the reason ``resolve_direct_debit`` is: every cost path
    then reads one energy price. The figure is cleared either way, so a
    snapshot resolved again cannot add it twice.

    On a dynamic card the option goes onto the formula's base. On a variable
    one it goes onto every rate the card prints and every formula base, so a
    month-indexed leg built from the card carries it too. Either way on the
    card's own VAT basis. The amount is kept on the leg
    (``green_option_base``) for a signing base typed over the card's, which
    replaces the formula's base and not the option.
    """
    option = snapshot.green_option_eur_per_kwh
    if option is None:
        return snapshot
    energy = snapshot.energy
    if green and isinstance(energy, DynamicRates):
        energy = replace(energy, base=energy.base + option, green_option_base=option)
    elif green and isinstance(energy, VariableRates):
        lifted: dict[str, Any] = {
            name: value + option
            for name in _VARIABLE_FIELDS
            if (value := getattr(energy, name)) is not None
        }
        energy = replace(energy, **lifted, green_option_base=option)
    return replace(snapshot, energy=energy, green_option_eur_per_kwh=None)
