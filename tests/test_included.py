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

"""Taking a cost the prices include back out of them (``_included.py``)."""

from __future__ import annotations

from dataclasses import fields
from typing import Any

import pytest

from custom_components.be_electricity_prices.providers._included import (
    without_included,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    EnergyRates,
    FixedRates,
    ImpactRates,
    TimeOfUseRates,
    VariableRates,
)

# What a leg carries in numbers that holds no such cost: a factor scales the
# index, and these are fees, ceilings, the index itself and the green option.
_OTHERS = ("factor", "fee", "ceiling", "index_realised", "green_option_base")


@pytest.mark.parametrize(
    "leg", [DynamicRates, FixedRates, ImpactRates, TimeOfUseRates, VariableRates]
)
def test_every_price_and_base_is_taken_down(leg: type[EnergyRates]) -> None:
    """A rate added to a leg and left out here would keep a cost billed beside
    it as well."""
    numbers = [f.name for f in fields(leg) if "float" in str(f.type)]
    values: dict[str, Any] = dict.fromkeys(numbers, 1.0)
    taken = without_included(leg(**values), 0.25, 0.125)
    for name in numbers:
        if any(other in name for other in _OTHERS):
            expected = 1.0
        else:
            expected = 0.875 if "base" in name else 0.75
        assert getattr(taken, name) == expected, name


def test_a_rate_the_card_does_not_print_stays_unset() -> None:
    assert without_included(VariableRates(current=0.5), 0.25, 0.25) == VariableRates(
        current=0.25
    )
