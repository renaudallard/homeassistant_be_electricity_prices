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

"""The green certificate and cogeneration costs of Frank Energie's cards.

Up to December 2026 the cards print them VAT included, and they are billed
beside the price of the formula:

    Formule Stroomprijs: (0,1068 x BELPEX per uur* + 1,500) x 1,06 in EURct/kWh
    GSC (EURct/kWh) 1,166
    WKK (EURct/kWh) 0,371

Since January 2027 the formula includes them, and the rows print them without
VAT:

    Formule Stroomprijs: (0,1068 x EPEX Spot Belgium* + 2,950**) x 1,06 in EURct/kWh
    Deze kosten zijn al meegerekend in de formule voor de stroomprijs.
    GSC (EURct/kWh, excl. btw) 1,100
    WKK (EURct/kWh, excl. btw) 0,350

1,166 and 0,371 are 1,100 and 0,350 with 6% VAT, and 2,950 is 1,500 with both.
"""

from __future__ import annotations

import re

from ._parse import to_float
from ._pdf import NUM_NO_THOUSANDS
from .base import ExtractorError

_NUM = NUM_NO_THOUSANDS

# "GSC (EURct/kWh)" up to December 2026, VAT included like the rest of the
# card, and "GSC (EURct/kWh, excl. btw)" since.
_GSC_RE = re.compile(r"GSC\s*\(EURct/kWh(,\s*excl\.\s*btw)?\)\s*" + _NUM)
_WKK_RE = re.compile(r"WKK\s*\(EURct/kWh(,\s*excl\.\s*btw)?\)\s*" + _NUM)
_GREEN_INCLUDED_RE = re.compile(
    r"kosten\s+zijn\s+al\s+meegerekend\s+in\s+de\s+formule\s+voor\s+de\s+stroomprijs",
    re.IGNORECASE,
)
# The price formula between its brackets and the VAT it multiplies by. Its last
# figure bears the mark of the footnote about those costs.
_PRICE_FORMULA_RE = re.compile(
    rf"Formule\s+Stroomprijs:\s*\(([^()]{{1,120}})\)\s*x\s*{_NUM}",
    re.IGNORECASE,
)


def green_cost(text: str) -> tuple[float, bool]:
    """The green certificate and cogeneration costs in EUR/kWh, VAT included,
    and whether the card's price formula already includes them.

    "Deze kosten zijn al meegerekend in de formule voor de stroomprijs", on
    the cards from January 2027, whose formula ends on 2,950 where December's
    ended on 1,500 beside the same 1,100 and 0,350. A formula whose last figure
    bears a footnote mark while that sentence was not read is refused: billing
    the costs beside it would charge them twice.

    The card says the costs follow the law and hold for the quarter. A contract
    signed on it keeps this figure all the same, since its price is stated with
    them (``TaxOverlay.renewables_signed``): Frank has printed the same two on
    every card from January 2025 to January 2027.
    """
    formula = _PRICE_FORMULA_RE.search(text)
    if formula is None:
        raise ExtractorError("could not parse Frank Energie energy formula")
    levy = 0.0
    for row in (_GSC_RE, _WKK_RE):
        printed = row.search(text)
        if printed is None:
            raise ExtractorError("Frank Energie: could not parse the GSC/WKK levies")
        vat = to_float(formula.group(2)) if printed.group(1) else 1.0
        levy += to_float(printed.group(2)) * vat / 100.0
    included = _GREEN_INCLUDED_RE.search(text) is not None
    if not included and formula.group(1).rstrip().endswith("*"):
        raise ExtractorError(
            "Frank Energie: the price formula bears a footnote not read"
        )
    return levy, included
