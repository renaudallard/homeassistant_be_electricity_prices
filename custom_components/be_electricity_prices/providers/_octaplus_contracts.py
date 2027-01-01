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

"""The products OCTA+ sells, or sold, and the file each card is under."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..const import REGION_FLANDERS, REGION_WALLONIA
from ._rates import TariffKind

_OCTAPLUS_REGIONS = frozenset({REGION_FLANDERS, REGION_WALLONIA})


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    slug: str  # OCTA+'s product slug in the URL
    # None means "every region OCTA+ serves"; the Impact comptage variant
    # is Wallonia-only (CWaPE Impact bands), so it overrides this.
    regions: frozenset[str] | None = None
    # The first day OCTA+ no longer sold it; see ``Contract.withdrawn``.
    withdrawn: date | None = None
    # The month of its first card (``Contract.first_cards``), for a product
    # younger than the others whose last card grants a credit note.
    first_card: date | None = None


# Fixed, Eco Fixed, Flux and Eco Flux left the range with the October 2026
# cards: the tarifs page and the October archive listing name none of them,
# and their files still answer with the cards of 31 August, which would
# otherwise be served as current with nothing said.
_RANGE_REPLACED = date(2026, 10, 1)
# The green Eco products left it with the January 2027 cards, whose Plus ones
# are the green ones sold instead ("100% vert", at the same 150 EUR a year as
# the Eco cards). Neither the tarifs page nor the January archive listing names
# an Eco card, and their files answer with December's.
_ECO_REPLACED = date(2027, 1, 1)

# The products first sold in January 2027, whose cards have never printed a
# feed-in price.
_NO_FEED_IN_CONTRACTS = frozenset(
    {
        "octaplus_boostfixplus",
        "octaplus_boostfixplus_impact",
        "octaplus_boostflexplus",
    }
)

_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef(
        "octaplus_fixed", "OCTA+ Fixed", "fixed", "FIXED", withdrawn=_RANGE_REPLACED
    ),
    # Impact comptage (SMR3) reuses the Fixed card but prices the three
    # CWaPE bands; Wallonia-only, the Flanders Fixed card omits the block.
    _ContractDef(
        "octaplus_fixed_impact",
        "OCTA+ Fixed Impact",
        "tou_impact",
        "FIXED",
        regions=frozenset({REGION_WALLONIA}),
        withdrawn=_RANGE_REPLACED,
        first_card=date(2026, 1, 1),
    ),
    _ContractDef(
        "octaplus_ecofixed",
        "OCTA+ Eco Fixed",
        "fixed",
        "ECOFIXED",
        withdrawn=_RANGE_REPLACED,
    ),
    _ContractDef(
        "octaplus_smartvariable",
        "OCTA+ Smart Variable",
        "variable",
        "SMARTVARIABLE",
    ),
    _ContractDef(
        "octaplus_flux",
        "OCTA+ Flux",
        "variable",
        "FLUX",
        withdrawn=_RANGE_REPLACED,
        first_card=date(2025, 7, 1),
    ),
    _ContractDef(
        "octaplus_ecoflux",
        "OCTA+ Eco Flux",
        "variable",
        "ECOFLUX",
        withdrawn=_RANGE_REPLACED,
    ),
    _ContractDef("octaplus_dynamic", "OCTA+ Dynamic", "dynamic", "DYNAMIC"),
    _ContractDef(
        "octaplus_ecodynamic",
        "OCTA+ Eco Dynamic",
        "dynamic",
        "ECODYNAMIC",
        withdrawn=_ECO_REPLACED,
    ),
    # The range OCTA+ launched with the October 2026 cards. Same template as
    # the products they replaced, so the same parsers read them; both fixed
    # cards print the Impact block in Wallonia, Eco Boost Fix included.
    _ContractDef("octaplus_boostfix", "OCTA+ Boost Fix", "fixed", "BOOSTFIX"),
    _ContractDef(
        "octaplus_boostfix_impact",
        "OCTA+ Boost Fix Impact",
        "tou_impact",
        "BOOSTFIX",
        regions=frozenset({REGION_WALLONIA}),
    ),
    _ContractDef(
        "octaplus_ecoboostfix",
        "OCTA+ Eco Boost Fix",
        "fixed",
        "ECOBOOSTFIX",
        withdrawn=_ECO_REPLACED,
    ),
    _ContractDef(
        "octaplus_ecoboostfix_impact",
        "OCTA+ Eco Boost Fix Impact",
        "tou_impact",
        "ECOBOOSTFIX",
        regions=frozenset({REGION_WALLONIA}),
        withdrawn=_ECO_REPLACED,
    ),
    _ContractDef("octaplus_boostflex", "OCTA+ Boost Flex", "variable", "BOOSTFLEX"),
    _ContractDef(
        "octaplus_ecoboostflex",
        "OCTA+ Eco Boost Flex",
        "variable",
        "ECOBOOSTFLEX",
        withdrawn=_ECO_REPLACED,
    ),
    _ContractDef(
        "octaplus_basiconline", "OCTA+ Basic Online", "variable", "BASICONLINE"
    ),
    # Sold since the January 2027 cards. A Smart Variable Plus card is up as
    # well, in the archive too, and the tarifs page offers no such product.
    _ContractDef(
        "octaplus_boostfixplus", "OCTA+ Boost Fix Plus", "fixed", "BOOSTFIXPLUS"
    ),
    _ContractDef(
        "octaplus_boostfixplus_impact",
        "OCTA+ Boost Fix Plus Impact",
        "tou_impact",
        "BOOSTFIXPLUS",
        regions=frozenset({REGION_WALLONIA}),
    ),
    _ContractDef(
        "octaplus_boostflexplus", "OCTA+ Boost Flex Plus", "variable", "BOOSTFLEXPLUS"
    ),
    _ContractDef(
        "octaplus_dynamicplus", "OCTA+ Dynamic Plus", "dynamic", "DYNAMICPLUS"
    ),
)

_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}

# The variable cards print one formula per meter, on "Epex RLP M" or since 2027
# on "Epex M", and settle on the delivery month; the fixed cards and their Impact twins print the rate they
# bill.
_MONTHLY_ENERGY_CONTRACTS: frozenset[str] = frozenset(
    {
        "octaplus_smartvariable",
        "octaplus_flux",
        "octaplus_ecoflux",
        "octaplus_boostflex",
        "octaplus_ecoboostflex",
        "octaplus_basiconline",
        "octaplus_boostflexplus",
    }
)
