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

"""The green energy cost of Mega's cards, what the certificates Mega has to buy
add to a kWh: in a row of its own beside the price, or in the price.

Every card up to December 2026 prints the row, "Cotisation Verte (c€/kWh)", and
the professional ones of January 2027 still do: "Les coûts énergie verte" is a
part of the bill of its own there, "repris séparément sur la facture". The
residential cards of January 2027 print none. Their price is "Le prix de
l'énergie MEGA, incluant les coûts liés aux obligations de certificats vert",
and a note says how much of it they are: "Le prix unitaire de l'énergie indiqué
dans cette carte tarifaire comprend un coût lié aux obligations de certificats
verts de 1,118 c€/kWh HTVA. Ce montant est déjà inclus dans le prix de l'énergie
et n'est pas facturé en supplément." In Wallonia and Brussels that amount is
taken back out of the price (``green_cost_in_price``), so it sits in
``TaxOverlay`` as every other card's does and the two add up to the price
printed (``TaxOverlay.renewables_signed``). Flanders' note leaves out the
cogeneration its price holds too, so the price stays as printed there
(``TaxOverlay.renewables_in_energy``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from statistics import linear_regression
from typing import Any

from ..const import REGION_FLANDERS
from ._included import without_included
from ._mega_cards import _FOOTER, _cohort_vat_multiplier, _realized_rates
from ._mega_settle import _BAND_COEFFICIENTS, _band_pairs
from ._parse import GAP, to_float
from ._rates import EnergyRates, FixedRates
from .base import ExtractorError

# The note, read on the card with its blanks collapsed. The page footer, which
# falls in the middle of a sentence on some cards, is taken out first.
_INCLUDED_RE = re.compile(
    r"prix unitaire de l.[ée]nergie indiqu[ée] dans cette carte tarifaire comprend "
    r"un co[ûu]t li[ée] aux obligations de certificats verts de ([\d.,]+) ?c€/kWh "
    r"HTVA\b",
    re.IGNORECASE,
)
_FOOTER_RE = re.compile(_FOOTER, re.IGNORECASE)


def _green_levy_value(text: str, region_label: str) -> float | None:
    """The figure under the "Cotisation Verte (c€/kWh)" heading for a region.

    The region's name and its value sit on two lines of their own somewhere
    after the heading, or from pypdf 7.2 on one ("Wallonie 3.008"), and what
    lies between moves with the layout: a page footer (address, VAT number,
    IBAN) lands there whenever the card breaks its page under the heading.
    A character budget was the wrong bound. The October 2026 Cosy Flex
    Flanders card put 407 characters between them against 33 on its
    siblings, past the 400 that had been allowed, and the whole card failed.
    So the region is matched from the start of a line, or right after the
    "Certificat vert" label it runs into on some cards under pypdf 7.2
    ("Certificat vertBruxelles 2.482"), which nothing else after the heading
    prints. The number may end its line or, from pypdf 7.2, run into the
    footnote after it ("Flandre 1.554(1) Ces prix").

    The gap stops at the next heading, which reads the same lines: run on
    past it, a card of headings with no region after them was read to its
    end again from each.
    """
    head = r"Cotisation Verte\s*\(c€/kWh\)"
    match = re.search(
        rf"{head}(?:(?!{head}).)*?"
        rf"(?:^|(?<=Certificat vert))[ \t]*{region_label}{GAP}([\d.,]+)",
        text,
        re.S | re.M,
    )
    if match is None:
        return None
    return to_float(match.group(1)) / 100.0


def green_cost(
    text: str, region_label: str, *, professional: bool
) -> tuple[float, bool]:
    """The green energy cost of a card in EUR/kWh, on the VAT basis of its
    prices, and whether those prices hold it.

    The Flemish row combines certificates and cogeneration ("Certificat vert et
    Cogénération") in its one figure. The note states its amount before VAT on
    a card whose prices include it. The cost is mandatory in every region, so
    a card stating it neither way is refused rather than billed without it, and
    so is one stating it both ways.
    """
    beside = _green_levy_value(text, region_label)
    flat = _FOOTER_RE.sub("", re.sub(r"\s+", " ", text))
    included = _INCLUDED_RE.search(flat)
    if included is None:
        if beside is None:
            raise ExtractorError(f"Mega: {region_label} green-energy cost not found")
        return beside, False
    if beside is not None:
        raise ExtractorError(f"Mega: {region_label} green-energy cost stated twice")
    vat = _cohort_vat_multiplier(text, professional=professional)
    return to_float(included[1]) / 100.0 * vat, True


# How far apart, in EUR/kWh of index, the bands of one card may solve. The
# table of each of the 733 archived variable and Impact cards with a formula
# per band solves to one index within 0,00012, its figures being rounded to a
# hundredth of a cent. Flanders' table less the amount of its note alone misses
# by 0,0007.
_INDEX_FIT = 0.0003


def _on_one_index(
    rates: Mapping[str, float], pairs: Mapping[str, tuple[float, float]], cost: float
) -> bool:
    """Whether ``rates`` less ``cost`` are what the formulas ``pairs`` give at
    one index."""
    solved = [(rates[band] - cost - base) / f for band, (f, base) in pairs.items()]
    return max(solved) - min(solved) <= _INDEX_FIT


def green_cost_in_price(
    text: str, energy: EnergyRates, cost: float, *, whole: bool
) -> EnergyRates:
    """``energy`` of a card whose prices hold the green ``cost`` its note names.

    The price is read less the cost, which is billed beside it as on any other
    card. With ``whole`` it is left as printed. Flanders' note names the
    certificates and not the cogeneration the same price holds: 1,118 c€/kWh
    where the professional row of the month, and December's own, say 1,466.

    The table of a variable or Impact card holds the cost and its formulas do
    not, which the table shows: less the cost, it is the formulas at one index.
    So the cost comes out of the table alone, and with ``whole`` what the table
    holds over the formulas goes into them. A card showing neither is refused,
    as is one stating a price settled for a month, which may hold the cost or
    not, and Dynamic, whose table stands at a forecast it does not give.
    """
    if isinstance(energy, FixedRates):
        return energy if whole else without_included(energy, cost, 0.0)
    bands = _BAND_COEFFICIENTS.get(type(energy), {})
    pairs = _band_pairs(energy)
    fields = {band: "current" if band == "mono" else band for band in bands}
    table = {
        band: rate
        for band, name in fields.items()
        if (rate := getattr(energy, name)) is not None
    }
    if (
        pairs
        and pairs.keys() == bands.keys() == table.keys()
        and len({factor for factor, _base in pairs.values()}) > 1
        and not _realized_rates(text)
    ):
        named = cost
        if whole:
            cost = linear_regression(
                [factor for factor, _base in pairs.values()],
                [table[band] - base for band, (_factor, base) in pairs.items()],
            ).intercept
        if named <= cost <= 2 * named and _on_one_index(table, pairs, cost):
            return (
                without_included(energy, 0.0, -cost)
                if whole
                else without_included(energy, cost, 0.0)
            )
    raise ExtractorError(
        "Mega: the price holds the green-energy cost, and the card does not show "
        "what its formula leaves out"
    )


def with_green_cost(
    text: str, energy: EnergyRates, region: str, label: str, *, professional: bool
) -> tuple[EnergyRates, dict[str, Any]]:
    """``energy`` on the basis the card's green cost is billed beside it, and
    the ``TaxOverlay`` fields saying how. ``label`` is the region's name on the
    card."""
    cost, included = green_cost(text, label, professional=professional)
    whole = included and region == REGION_FLANDERS
    if included:
        energy = green_cost_in_price(text, energy, cost, whole=whole)
    return energy, {
        f"{region}_renewables": 0.0 if whole else cost,
        "renewables_in_energy": whole,
        "renewables_signed": included and not whole,
    }
