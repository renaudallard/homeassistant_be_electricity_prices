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

"""TotalEnergies: the products registered, and the region codes in their
card addresses."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..const import REGION_BRUSSELS, REGION_FLANDERS, REGION_WALLONIA
from ._rates import ALL_REGIONS, TariffKind

# myDrive and Impact were last published for November 2026: no December card
# came, and the listing stopped linking both between 13 and 15 December 2026,
# when myComfort Smart and Smart Fixe were uploaded on the 14th. Their November
# copies stay up, at the live address as well.
_DRIVE_AND_IMPACT_WITHDRAWN = date(2026, 12, 1)

# The first cards of both, uploaded on 14 December 2026 for that month.
_SMART_SOLD_FROM = date(2026, 12, 1)

_REGION_TO_CODE: dict[str, str] = {
    REGION_FLANDERS: "VL",
    REGION_WALLONIA: "WAL",
    REGION_BRUSSELS: "BXL",
}


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    slug: str  # the file prefix in TotalEnergies's URL
    # The product name each edition of the card prints in its title. The
    # labels above are not it: "myComfort" is also how "myComfort Fixe" begins.
    french_title: str
    dutch_title: str
    # Regions the product is actually published in. TotalEnergies's
    # listing page advertises every product in V/W/B but a few only
    # have a Wallonia PDF; the others return a 200 OK HTML 404 page.
    regions: frozenset[str] = ALL_REGIONS
    # A product of the professional range, its cards under b2b/.
    professional: bool = False
    # The first month whose card TotalEnergies keeps beside the live one, in
    # every region the product is sold in (checked on 7 December 2026; only
    # myDynamic in Wallonia starts later, in December 2025, and no Walloon
    # card before ``_WALLONIA_READ_FROM`` is read, nor one ``_READ_FROM``
    # leaves out).
    kept_from: date = date(2025, 10, 1)
    # The first day TotalEnergies no longer sold it; see ``Contract.withdrawn``.
    withdrawn: date | None = None


_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef(
        "totalenergies_electricite_fixe",
        "TotalEnergies Electricité Fixe",
        "fixed",
        "ELECTRICITE-FIXE",
        "Electricité Fixe",
        "Elektriciteit Vast",
        kept_from=date(2026, 3, 1),
    ),
    _ContractDef(
        "totalenergies_electricite_variable",
        "TotalEnergies Electricité Variable",
        "variable",
        "ELECTRICITE-VARIABLE",
        "Electricité Variable",
        "Elektriciteit Variabel",
        kept_from=date(2026, 3, 1),
    ),
    _ContractDef(
        "totalenergies_impact",
        "TotalEnergies Impact",
        "variable",
        "IMPACT",
        "Impact Variable",
        "Impact Variabel",
        regions=frozenset({REGION_WALLONIA}),
        kept_from=date(2026, 4, 1),
        withdrawn=_DRIVE_AND_IMPACT_WITHDRAWN,
    ),
    _ContractDef(
        "totalenergies_mycomfort",
        "TotalEnergies myComfort",
        "variable",
        "MYCOMFORT",
        "myComfort Variable",
        "myComfort Variabel",
    ),
    _ContractDef(
        "totalenergies_mycomfort_fixed",
        "TotalEnergies myComfort Fixe",
        "fixed",
        "MYCOMFORT-FIXED",
        "myComfort Fixe",
        "myComfort Vast",
    ),
    _ContractDef(
        "totalenergies_mycomfort_smart",
        "TotalEnergies myComfort Smart",
        "tou",
        "MYCOMFORT-SMART",
        "myComfort Smart",
        "myComfort Smart",
        kept_from=_SMART_SOLD_FROM,
    ),
    _ContractDef(
        "totalenergies_mycomfort_smart_fixed",
        "TotalEnergies myComfort Smart Fixe",
        "tou",
        "MYCOMFORT-SMART-FIXED",
        "myComfort Smart Fixe",
        "myComfort Smart Vast",
        kept_from=_SMART_SOLD_FROM,
    ),
    _ContractDef(
        "totalenergies_mydrive",
        "TotalEnergies myDrive",
        "variable",
        "MYDRIVE",
        "myDrive",
        "myDrive",
        withdrawn=_DRIVE_AND_IMPACT_WITHDRAWN,
    ),
    _ContractDef(
        "totalenergies_mydynamic",
        "TotalEnergies myDynamic",
        "dynamic",
        "MYDYNAMIC",
        "myDynamic",
        "myDynamic",
    ),
    _ContractDef(
        "totalenergies_myessential",
        "TotalEnergies myEssential",
        "variable",
        "MYESSENTIAL",
        "myEssential Variable",
        "myEssential Variabel",
    ),
    _ContractDef(
        "totalenergies_myessential_fixed",
        "TotalEnergies myEssential Fixe",
        "fixed",
        "MYESSENTIAL-FIXED",
        "myEssential Fixe",
        "myEssential Vast",
    ),
    _ContractDef(
        "totalenergies_pro_procomfort",
        "TotalEnergies proComfort",
        "variable",
        "PROCOMFORT",
        "proComfort Variable",
        "proComfort Variabel",
        professional=True,
    ),
    _ContractDef(
        "totalenergies_pro_procomfort_fixed",
        "TotalEnergies proComfort Fixe",
        "fixed",
        "PROCOMFORT-FIXED",
        "proComfort Fixe",
        "proComfort Vast",
        professional=True,
    ),
    _ContractDef(
        "totalenergies_pro_prodrive",
        "TotalEnergies proDrive",
        "variable",
        "PRODRIVE",
        "proDrive",
        "proDrive",
        professional=True,
    ),
    _ContractDef(
        "totalenergies_pro_proessential",
        "TotalEnergies proEssential",
        "variable",
        "PROESSENTIAL",
        "proEssential Variable",
        "proEssential Variabel",
        professional=True,
    ),
    _ContractDef(
        "totalenergies_pro_proessential_fixed",
        "TotalEnergies proEssential Fixe",
        "fixed",
        "PROESSENTIAL-FIXED",
        "proEssential Fixe",
        "proEssential Vast",
        professional=True,
    ),
)

_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}
