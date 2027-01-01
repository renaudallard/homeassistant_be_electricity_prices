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

"""The legs of a closed month, at the figures the card after it states for it
(``_settled_energy``, ``_settled_injection``), and the formula each band of a
Mega card bills by (``_band_pairs``).

Split out of ``_mega_cards.py``, which reads the sentence stating them
(``_realized_rates``).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ._rates import EnergyRates, ImpactRates, InjectionRates, VariableRates

# The coefficient pair each settled band is the formula of, per leg kind.
_BAND_COEFFICIENTS: dict[type, dict[str, tuple[str, str]]] = {
    VariableRates: {
        "mono": ("formula_factor", "formula_base"),
        "peak": ("formula_factor_peak", "formula_base_peak"),
        "offpeak": ("formula_factor_offpeak", "formula_base_offpeak"),
        "exclusive_night": (
            "formula_factor_exclusive_night",
            "formula_base_exclusive_night",
        ),
    },
    ImpactRates: {
        "pic": ("pic_factor", "pic_base"),
        "medium": ("medium_factor", "medium_base"),
        "eco": ("eco_factor", "eco_base"),
    },
}


def _settled_energy(
    energy: EnergyRates, realized: dict[str, float], stating: EnergyRates
) -> EnergyRates:
    """M's energy leg at the figures the M+1 card states for it.

    Those figures are that card's own formulas at M's index, not M's: Online
    Flex Flanders states 0,1864 for August 2026, the September card's
    2,703 c base at 135,09 EUR/MWh, where August's own 2,438 c base gives
    0,18375 at the same index. So the leg is flagged ``settled_as_stated``
    and bills the stated figures with or without an ENTSO-E key, while its
    coefficients stay M's, which a contract signed in M keeps, and the index
    the stating card's coefficients solve the figures to is recorded as
    ``index_realised``, which such a contract bills M at. A band the sentence
    leaves out is priced through the stating card's pair, or M's own where
    that card's text layer lost it. A stating card printing no formula for
    the leg gives no index, and the caller asks another region's.
    """
    pairs = _BAND_COEFFICIENTS.get(type(energy), {})
    basis = energy
    carried = type(stating) is type(energy) and getattr(stating, "month_indexed", False)
    if carried:
        coefficients: dict[str, Any] = {}
        for band, values in _band_pairs(stating).items():
            coefficients.update(zip(pairs[band], values, strict=True))
        basis = replace(energy, **coefficients)
    rates: dict[str, Any] = {
        "current" if band == "mono" else band: rate
        for band, rate in _with_unstated_bands(realized, basis).items()
        if band in pairs
    }
    if not rates:
        return energy
    rates["settled_as_stated"] = True
    rates["index_realised"] = _stated_index(realized, basis) if carried else None
    return replace(energy, **rates)


def _settled_injection(
    injection: InjectionRates, stated: float, stating: InjectionRates | None
) -> InjectionRates:
    """M's feed-in leg at the figure the M+1 card states for it.

    The same shape as the energy leg: July 2026's stated 3,01 c is the August
    card's "Epex SPP x 0,80 - 2" at the 62,65 EUR/MWh EBEM and Trevion
    publish for July, where July's own 0,85 gives 3,33. The leg is credited
    the stated figure, keeps July's pair for a contract signed in July, and
    records the index the stating card's formula solves it to. A stating
    card printing no formula, or one on another index than M's, gives none.
    """
    index = None
    if (
        stating is not None
        and stating.spp_indexed
        and not injection.month_indexed
        and stating.factor
        and stating.base is not None
    ):
        index = (stated - stating.base) / stating.factor
    return replace(
        injection, current=stated, settled_as_stated=True, index_realised=index
    )


def _band_pairs(energy: EnergyRates) -> dict[str, tuple[float, float]]:
    """Each band's coefficient pair the leg prints, by band."""
    pairs = {
        band: (getattr(energy, factor), getattr(energy, base))
        for band, (factor, base) in _BAND_COEFFICIENTS.get(type(energy), {}).items()
    }
    return {
        band: pair
        for band, pair in pairs.items()
        if pair[0] is not None and pair[1] is not None
    }


def _stated_index(realized: dict[str, float], energy: EnergyRates) -> float | None:
    """The index the first band ``realized`` states solves to through the
    leg's coefficients, or ``None``."""
    return next(
        (
            (realized[band] - base) / factor
            for band, (factor, base) in _band_pairs(energy).items()
            if band in realized and factor
        ),
        None,
    )


def _with_unstated_bands(
    realized: dict[str, float], energy: EnergyRates
) -> dict[str, float]:
    """``realized`` with every band it leaves out re-priced at the month's
    index, solved from a band it states through the leg's coefficients,
    which on the archive path are the stating card's.

    The June 2026 Flanders Cosy Flex and Smart Flex cards print "Compteur
    mono- horaire : 16.76.38" for May, which is refused, beside a readable
    Jour and Nuit. Keeping the May card's own mono billed May at April's
    settled 13,81 c/kWh where the bands put it at 15,38. All bands solve to
    one index on every other month, so the missing one is the formula at it.
    A card printing no coefficients leaves ``realized`` as it is.
    """
    index = _stated_index(realized, energy)
    if index is None:
        return realized
    return {
        **{
            band: factor * index + base
            for band, (factor, base) in _band_pairs(energy).items()
        },
        **realized,
    }
