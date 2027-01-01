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

"""A cost a card's prices include, taken back out of them.

Since January 2027 a price holds the green energy cost, which the snapshot
keeps apart in ``TaxOverlay`` like every card before: left in both, it would be
billed twice.
"""

from __future__ import annotations

from dataclasses import fields, replace

from ._rates import EnergyRates

# The per-kWh fields of an energy leg that carry such a cost: every printed
# rate, and every formula's base, the dynamic one included. A factor scales the
# index and carries none of it.
_PRICES = (
    "single",
    "current",
    "peak",
    "offpeak",
    "exclusive_night",
    "transition",
    "sunday",
    "impact_pic",
    "impact_medium",
    "impact_eco",
    "pic",
    "medium",
    "eco",
)
_BASES = (
    "base",
    "formula_base",
    "formula_base_peak",
    "formula_base_offpeak",
    "formula_base_exclusive_night",
    "formula_base_transition",
    "formula_base_sunday",
    "formula_base_pic",
    "formula_base_medium",
    "formula_base_eco",
    "pic_base",
    "medium_base",
    "eco_base",
)


def without_included[Rates: EnergyRates](
    energy: Rates, in_prices: float, in_bases: float
) -> Rates:
    """``energy`` with ``in_prices`` off every printed rate and ``in_bases`` off
    every formula's base, in EUR/kWh."""
    included = dict.fromkeys(_PRICES, in_prices) | dict.fromkeys(_BASES, in_bases)
    return replace(
        energy,
        **{
            f.name: getattr(energy, f.name) - included[f.name]
            for f in fields(energy)
            if f.name in included and getattr(energy, f.name) is not None
        },
    )
