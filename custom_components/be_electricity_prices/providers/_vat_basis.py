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

"""The VAT basis of an energy leg: the fields a parser grosses by the card's
VAT rate (``vat_grossed_fields``), moving them onto another rate
(``rescale_vat``), and the rate a card states or was assumed at
(``vat_basis``)."""

from __future__ import annotations

from dataclasses import fields, replace

from ..const import VAT_RATE_REDUCED
from ._rates import EnergyRates, VariableRates


def vat_grossed_fields(energy: EnergyRates) -> tuple[str, ...]:
    """The fields of ``energy`` a parser grosses by the card's VAT rate.

    A formula over an index is printed excluding VAT on every card that prints
    one, and its coefficients are grossed onto the VAT-inclusive basis the rest
    of the card is on: ``factor`` / ``base`` and their per-band forms, the
    ``formula_factor`` / ``formula_base`` pair and its forms, and the Impact
    pairs (``pic_factor`` ...). Bolt's variable Impact bands too, derived from
    a formula at the card's index; OCTA+ prints its bands, with a formula per
    band beside them, so there the formulas are grossed and the printed bands
    are not. Printed rates, ceilings, fees and tier rates are left out: a card
    prints them VAT-inclusive. Only the fields holding a value are named, so
    an empty tuple means nothing on the leg was grossed.
    """
    names = []
    for f in fields(energy):
        name = f.name
        if getattr(energy, name) is None or isinstance(getattr(energy, name), bool):
            continue
        if (
            name in ("factor", "base")
            or name.startswith(("factor_", "base_", "formula_factor", "formula_base"))
            or name.endswith(("_factor", "_base"))
            or (
                isinstance(energy, VariableRates)
                and name.startswith("impact_")
                and energy.formula_factor_pic is None
            )
        ):
            names.append(name)
    return tuple(names)


def rescale_vat(energy: EnergyRates, ratio: float) -> EnergyRates:
    """``energy`` with the fields a parser grosses (:func:`vat_grossed_fields`)
    moved from one VAT rate onto another, ``ratio`` being ``(1 + new) / (1 +
    old)``. Identity at a ratio of exactly one."""
    if ratio == 1.0:
        return energy
    return replace(
        energy,
        **{name: getattr(energy, name) * ratio for name in vat_grossed_fields(energy)},
    )


def vat_basis(
    printed: float | None,
    energy: EnergyRates,
    *,
    professional: bool = False,
    grossed: bool | None = None,
) -> tuple[float | None, float | None]:
    """``TaxOverlay``'s ``(card_vat_rate, assumed_vat_rate)`` for a card that
    states ``printed`` as its rate, or none.

    Where the card states none and its parser grossed a formula on ``energy``
    anyway, it grossed by the residential rate, and that is recorded as
    assumed so the delivery month's rate can replace it. A professional card
    is priced excluding VAT and grosses nothing.

    ``grossed`` says whether the parser grosses this leg's formula by the
    card's stated rate, and defaults to whether the leg has one to gross
    (:func:`vat_grossed_fields`). A parser passes False for a formula carrying
    its own multiplier ("x 1,06" on Eneco Dynamic and Frank), which no stated
    rate was ever assumed for.
    """
    if grossed is None:
        grossed = bool(vat_grossed_fields(energy))
    if professional or printed is not None or not grossed:
        return printed, None
    return printed, VAT_RATE_REDUCED
