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

"""Elegant's contract registry: the products and how their cards are addressed.

Split out of ``elegant.py`` to keep it under the package's module size limit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ._rates import TariffKind


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    kind: TariffKind
    # The product as the card's second line names it, which is also the
    # label the config flow shows.
    name: str
    # The product's key, as the archive's offers start, "<key>_<YYYYMMDD>",
    # and as the listing's links spell it with the spaces and the "&" taken
    # out.
    key: str
    # The current card's file name as the listing links it,
    # "<file>_Residential.pdf".
    file: str
    # The first day the supplier no longer sold it (``Contract.withdrawn``).
    withdrawn: date | None = None


# The archive offers the three products of November 2025 up to 31 December 2026
# and the two Budget ones alone from 1 January 2027, the day the listing
# dropped the three as well. Their files still hold December's cards.
_RANGE_REPLACED = date(2027, 1, 1)

_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef(
        "elegant_budget_flex",
        "variable",
        "Budget Flex",
        "BudgetFlexElectricity",
        "Budget Flex Electricity",
    ),
    _ContractDef(
        "elegant_budget_fix",
        "fixed",
        "Budget Fix",
        "BudgetFixElectricity",
        "Budget Fix Electricity",
    ),
    _ContractDef(
        "elegant_flex",
        "variable",
        "Flex",
        "FlexElectricity",
        "Flex Electricity",
        withdrawn=_RANGE_REPLACED,
    ),
    _ContractDef(
        "elegant_comfortflex",
        "variable",
        "ComfortFlex",
        "ComfortFlexElectricity",
        "ComfortFlex Electricity",
        withdrawn=_RANGE_REPLACED,
    ),
    _ContractDef(
        "elegant_zeker_vast",
        "fixed",
        "Zeker & Vast",
        "ZekerVastElectricity",
        "Zeker & Vast Electricity",
        withdrawn=_RANGE_REPLACED,
    ),
)
