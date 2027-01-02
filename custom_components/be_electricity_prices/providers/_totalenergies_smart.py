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
"""TotalEnergies myComfort Smart and Smart Fixe: three bands of hours.

One energy price per band, every day of the week: "Heures pleines" 17:00-22:00,
"Heures creuses" 07:00-11:00 and 22:00-01:00, "Heures super-creuses"
01:00-07:00 and 11:00-17:00. The cards name the bands and not their hours,
which the product page does since December 2026:
https://totalenergies.be/fr/particuliers/electricite-et-gaz/mycomfort-smart

They are the CWaPE bands (``daily_bands``, ``pricing.tou_slot``), but the page
says the price does not depend on the network tariff, so the contract is a
time-of-use one, sold in all three regions, and not a Tarif Impact one.
"""

from __future__ import annotations

import re
from statistics import median

from ._parse import to_float
from ._rates import TimeOfUseRates
from ._totalenergies_cards import (
    _INDEX_FIT,
    _MIN_INDEX,
    _MONTHLY_BLOCK_RE,
    INDEX_NAME,
    _extract_yearly_fee,
    _vat_multiplier,
    in_french,
    is_dutch_card,
    rlp_weighted,
)
from ._totalenergies_formulas import unit_refused
from ._totalenergies_overlays import check_energy_headings, consumption_row
from .base import ExtractorError

_BANDS = 3
# The columns' heading in either edition, dearest first. The row under it holds
# figures alone, so a card listing them otherwise is refused.
_HEADING_RE = re.compile(
    r"(?:Heures\s+pleines\s+Heures\s+creuses\s+Heures\s+super-creuses"
    r"|Piekuren\s+Daluren\s+Superdaluren)\s+Consommation",
    re.IGNORECASE,
)
_FORMULA_RE = re.compile(
    rf"(?<![\d.,])(\d+[.,]\d+)\s*\*\s*({INDEX_NAME})\s*\+\s*(\d+(?:[.,]\d+)?)(?![\d.,])"
)
# The monthly block's rows, "Heures pleines : 38,18 € cent/kWh". ``in_french``
# has put the Dutch card's first two in French.
_MONTHLY_RES = tuple(
    re.compile(rf"(?m)^{label}\s*:\s*(\d+,\d+)\s*€\s*cent/kWh", re.IGNORECASE)
    for label in (
        r"Heures\s+pleines",
        r"Heures\s+creuses",
        r"(?:Heures\s+super-creuses|Superdaluren)",
    )
)


def _formulas(text: str) -> list[tuple[float, float]] | None:
    """The three ``factor * index + base`` pairs, HTVA, or ``None``."""
    found = list(_FORMULA_RE.finditer(text))
    if len(found) != _BANDS or text.count("BELPEXM") != _BANDS:
        return None
    if len({"RLP" in m.group(2) for m in found}) != 1:
        return None
    at = found[0].start(), found[0].start()
    if (refused := unit_refused(text, at)) is not None:
        raise ExtractorError(f"TotalEnergies: Smart {refused}")
    return [(to_float(m.group(1)), to_float(m.group(3))) for m in found]


def _solved(rates: list[float], pairs: list[tuple[float, float]], vat: float) -> float:
    """The one index, in EUR/MWh, the rates (c€/kWh) are the formulas at.

    A card read the right way agrees across its bands; one that does not has
    a rate or a formula in the wrong band, or no index in its figures.
    """
    indices = [
        (rate / vat - base) / factor
        for rate, (factor, base) in zip(rates, pairs, strict=True)
    ]
    if min(indices) < _MIN_INDEX or max(indices) - min(indices) > _INDEX_FIT * 1000:
        raise ExtractorError(
            "TotalEnergies: the Smart bands are not the card's formulas at one index"
        )
    return median(indices)


def _monthly_rates(text: str) -> list[float] | None:
    """The bands' prices at the last known index, c€/kWh, or ``None`` where the
    card does not print them, or prints the formulas' bases in their place as
    the range did in October 2026."""
    block = _MONTHLY_BLOCK_RE.search(text)
    if block is None:
        return None
    rows = [row.search(block.group(0)) for row in _MONTHLY_RES]
    rates = [to_float(row.group(1)) for row in rows if row is not None]
    return rates if len(rates) == _BANDS else None


def monthly_index(text: str) -> float | None:
    """The index, in EUR/kWh, a Smart card's monthly block is printed at,
    or ``None`` for a card without one."""
    if is_dutch_card(text):
        text = in_french(text)
    pairs, rates = _formulas(text), _monthly_rates(text)
    if pairs is None or rates is None:
        return None
    try:
        return _solved(rates, pairs, _vat_multiplier(text)) / 1000.0
    except ExtractorError:
        return None


def extract_smart_energy(text: str, *, fixed: bool) -> TimeOfUseRates:
    """The energy leg of a Smart card, ``fixed`` for Smart Fixe, off its text
    in French (``in_french``)."""
    fee = _extract_yearly_fee(text, _BANDS)
    row = consumption_row(text, _BANDS)
    if row is None or _HEADING_RE.search(text) is None:
        raise ExtractorError("TotalEnergies: could not parse the Smart bands")
    check_energy_headings(text)
    pairs, vat = _formulas(text), _vat_multiplier(text)
    if fixed:
        if "BELPEXM" in text:
            raise ExtractorError("TotalEnergies: Smart Fixe prints a formula")
        rates = row[1]
        if not rates[0] >= rates[1] >= rates[2]:
            # No formula says which figure is which band's, or the fee.
            raise ExtractorError("TotalEnergies: Smart Fixe bands out of order")
    elif pairs is None:
        raise ExtractorError("TotalEnergies: Smart formula not found")
    else:
        monthly = _monthly_rates(text)
        if monthly is not None and monthly_index(text) is not None:
            rates = monthly
        else:
            # The regulator's estimate of the year, at an index of its own.
            _solved(row[1], pairs, vat)
            rates = row[1]
    peak, transition, offpeak = (rate / 100.0 for rate in rates)
    if fixed:
        return TimeOfUseRates(
            peak=peak,
            transition=transition,
            offpeak=offpeak,
            yearly_fixed_fee=fee,
            weekend_rule="daily_bands",
        )
    assert pairs is not None
    (fp, bp), (ft, bt), (fo, bo) = pairs
    # c€/kWh HTVA on an index in EUR/MWh, as the range's other cards print it
    # (``_with_month_formula``), on the index they name.
    weighted = rlp_weighted(text)
    return TimeOfUseRates(
        peak=peak,
        transition=transition,
        offpeak=offpeak,
        yearly_fixed_fee=fee,
        weekend_rule="daily_bands",
        month_indexed=True,
        rlp_indexed=weighted,
        rlp_blend="columns" if weighted else "distinct",
        formula_factor_peak=fp * vat * 10.0,
        formula_base_peak=bp * vat / 100.0,
        formula_factor_transition=ft * vat * 10.0,
        formula_base_transition=bt * vat / 100.0,
        formula_factor_offpeak=fo * vat * 10.0,
        formula_base_offpeak=bo * vat / 100.0,
    )
