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

"""Mega's contract registry: the products, how their cards are addressed, and
which of them price the ristourne on how the household pays.

Split out of ``mega.py`` to keep it under the package's module size limit.
The registry is data that every other part of the extractor reads and no test
patches, so moving it leaves each reader where it was; the URL resolution, the
archive and ``parse_snapshot`` stay in ``mega.py`` as the convention for
supplier modules has it. The card readers live in ``_mega_cards.py`` and
``_mega_overlays.py``.

No behaviour change: every definition here is byte-identical to the one it
replaced.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..const import REGION_BRUSSELS, REGION_WALLONIA
from ._rates import ALL_REGIONS, TariffKind

# The CDN holds cards from April 2022 on, and the first ones do not read right:
# up to June 2023 the variable ones print a new customer's price where the
# feed-in price came since, and up to July 2023 the table holds the prices of
# the month before, and only the next card's table the month's own.
_FIRST_READ = date(2023, 8, 1)

# Since October 2026 a residential card grants its first-year discount "à tout
# client qui choisit le produit". Those before it asked for "un nouveau contrat",
# the later ones, as the professional ones do yet, excluding "un renouvellement
# de contrat".
_RENEWALS_CREDITED_FROM = date(2026, 10, 1)


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    product_name: str  # the data-product-element value Mega uses on its site
    # Regions the product is actually published in. Defaults to all
    # three; Off-peak Impact is Wallonia-only because it requires the
    # CWaPE IMPACT DSO tariff (Wallonia-specific).
    regions: frozenset[str] = ALL_REGIONS
    # B2C (residential) or B2B (professional), the segment in the card's
    # filename. The public listing links none of the professional cards but
    # the SME pair, so a B2B contract also carries the filename tokens
    # needed to build its URL directly; see _pro_pdf_url.
    segment: str = "B2C"
    file_family: str = ""  # "Smart", "Cosy", "Dynamic", ...
    file_variant: str = ""  # "-Fixed" or empty
    # True for a professional card Mega DOES link from the public listing,
    # which the SME pair is and no other B2B card is. The catalog baseline
    # counts advertised products, so an unlisted B2B edition cannot vouch for
    # a product name the listing shows (that is what hid Zen Fixed's return),
    # while a listed one has to, or it is reported as new every day. The pair
    # is also the one filed in two editions, which ``mega._pro_pdf_urls``
    # names and orders on this.
    b2b_listed: bool = False
    # The month of its first card (``Contract.first_cards``), or the first one
    # read (``Contract.first_read``). Nothing is asked for from before it: the
    # daily archive run looks again for every month it has no row for.
    first_card: date = _FIRST_READ
    # And that of the regions it came to later than the others.
    came_later: tuple[tuple[str, date], ...] = ()
    # The first day Mega no longer sold it (``Contract.withdrawn``).
    withdrawn: date | None = None
    # The name past the region code of the last card the listing linked,
    # which stands in for the listing's link once the listing drops the
    # product: a withdrawn one, or one Mega still sells and publishes.
    last_card: str = ""

    def first_card_in(self, region: str) -> date:
        return dict(self.came_later).get(region, self.first_card)

    @property
    def professional(self) -> bool:
        return self.segment == "B2B"

    @property
    def advertised(self) -> bool:
        """Whether Mega's public listing links this product's card."""
        return not self.professional or self.b2b_listed


# Dynamic was sold in Flanders alone up to July 2025.
_DYNAMIC_CAME_LATER = (
    (REGION_BRUSSELS, date(2025, 8, 1)),
    (REGION_WALLONIA, date(2026, 3, 1)),
)

_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef(
        "mega_smart_fixed", "Mega Smart Fixed (2 years)", "fixed", "Smart Fixed"
    ),
    _ContractDef(
        "mega_smart_flex", "Mega Smart Flex (2 years)", "variable", "Smart Flex"
    ),
    # Mega dropped "Zen Fixed" from the residential listing at the start of
    # August 2026 and had it back by the 16th, in all three regions, on the
    # ordinary fixed path with no parser change. Its B2B edition never went
    # away, which is why the catalog diff stayed quiet through the gap: the
    # professional contract carries the same product_name and covered the
    # listing entry for it. The listing left it out again on 1 November 2026,
    # in all three regions, and had it back the next day, while the
    # fixed-price page sold it and the CDN served its November card under
    # October's name moved a month: it is asked for by that name whenever
    # the listing leaves it out.
    _ContractDef(
        "mega_zen_fixed",
        "Mega Zen Fixed (3 years)",
        "fixed",
        "Zen Fixed",
        first_card=date(2026, 2, 1),
        last_card="102026-Zen0110-Fix",
    ),
    _ContractDef(
        "mega_online_fixed",
        "Mega Online Fixed",
        "fixed",
        "Online Fixed",
        first_card=date(2025, 1, 1),
    ),
    _ContractDef("mega_online_flex", "Mega Online Flex", "variable", "Online Flex"),
    _ContractDef("mega_cosy_fixed", "Mega Cosy Fixed", "fixed", "Cosy Fixed"),
    _ContractDef("mega_cosy_flex", "Mega Cosy Flex", "variable", "Cosy Flex"),
    # Mega pulled "Off-peak Fixed" in July 2026 and brought it back for the
    # August 2026 card, in all three regions, which is the catalog check
    # doing exactly what it exists for. The card parses on
    # the existing fixed path with no parser change. The listing dropped it
    # and Off-peak Flex again on 30 October 2026, in all three regions, with
    # no product page selling either, so both are withdrawn from that day,
    # their October cards the last. The B2B edition, built by name, followed
    # on 1 November (below).
    _ContractDef(
        "mega_offpeak_fixed",
        "Mega Off-peak Fixed",
        "fixed",
        "Off-peak Fixed",
        first_card=date(2026, 2, 1),
        withdrawn=date(2026, 10, 30),
        last_card="102026-Offpeak-Bi0110-Fix",
    ),
    _ContractDef(
        "mega_offpeak_flex",
        "Mega Off-peak Flex",
        "variable",
        "Off-peak Flex",
        first_card=date(2026, 2, 1),
        withdrawn=date(2026, 10, 30),
        last_card="102026-Offpeak-Bi-Var",
    ),
    # Off the listing since 1 January 2027, with no card for that month yet,
    # while two pages of Mega's site still sell it: asked for by name like Zen
    # Fixed.
    _ContractDef(
        "mega_offpeak_impact_var",
        "Mega Off-peak Impact",
        "tou_impact",
        "Off-peak Impact",
        regions=frozenset({REGION_WALLONIA}),
        first_card=date(2026, 5, 1),
        last_card="122026-Offpeak-Impact-Var",
    ),
    # Dynamic was off the listing on 1 November 2026 the same way, in the two
    # regions linking it, while the dynamic tariff page sold it and the CDN
    # served its November card in all three.
    _ContractDef(
        "mega_dynamic",
        "Mega Dynamic",
        "dynamic",
        "Dynamic",
        came_later=_DYNAMIC_CAME_LATER,
        last_card="102026-Dynamic0110",
    ),
    # Mega discontinued "Mega Cap" (the "prix variable plafonne" product)
    # with the September 2026 cards, residential and B2B together: the
    # listing dropped the product block in all three regions and the CDN
    # answers its September filename with the HTML stub it serves for a card
    # it never published, while August's is still there. Only the tariff-type
    # filter button is left on the listing, with no product behind it. Same
    # treatment as Zen Fixed above; discover() re-surfaces it if Mega revives
    # the product.
    # The professional editions. Mega publishes these to the same CDN but
    # links only the SME pair from the public listing, so they are addressed
    # by building the filename. Online Flex, Off-peak Flex and Off-peak Impact
    # have no B2B card; Off-peak Fixed has one on file from February 2026, and
    # Zen Fixed kept its own through the month its residential edition was
    # off the listing. Off-peak Fixed's went with its residential
    # edition: Mega published no November 2026 card for it in any region
    # while every other professional card came out, so it is withdrawn from
    # 1 November, its October card the last.
    _ContractDef(
        "mega_pro_offpeak_fixed",
        "Mega Off-peak Fixed (pro)",
        "fixed",
        "Off-peak Fixed",
        segment="B2B",
        file_family="Offpeak-Bi",
        file_variant="-Fix",
        first_card=date(2026, 2, 1),
        withdrawn=date(2026, 11, 1),
    ),
    _ContractDef(
        "mega_pro_smart_fixed",
        "Mega Smart Fixed (pro)",
        "fixed",
        "Smart Fixed",
        segment="B2B",
        file_family="Smart",
        file_variant="-Fixed",
    ),
    _ContractDef(
        "mega_pro_smart_flex",
        "Mega Smart Flex (pro)",
        "variable",
        "Smart Flex",
        segment="B2B",
        file_family="Smart",
    ),
    _ContractDef(
        "mega_pro_online_fixed",
        "Mega Online Fixed (pro)",
        "fixed",
        "Online Fixed",
        segment="B2B",
        file_family="Online",
        file_variant="-Fixed",
        first_card=date(2025, 1, 1),
    ),
    _ContractDef(
        "mega_pro_cosy_fixed",
        "Mega Cosy Fixed (pro)",
        "fixed",
        "Cosy Fixed",
        segment="B2B",
        file_family="Cosy",
        file_variant="-Fixed",
    ),
    _ContractDef(
        "mega_pro_cosy_flex",
        "Mega Cosy Flex (pro)",
        "variable",
        "Cosy Flex",
        segment="B2B",
        file_family="Cosy",
    ),
    _ContractDef(
        "mega_pro_dynamic",
        "Mega Dynamic (pro)",
        "dynamic",
        "Dynamic",
        segment="B2B",
        file_family="Dynamic",
        came_later=_DYNAMIC_CAME_LATER,
    ),
    _ContractDef(
        "mega_pro_zen_fixed",
        "Mega Zen Fixed (pro)",
        "fixed",
        "Zen Fixed",
        segment="B2B",
        file_family="Zen",
        file_variant="-Fixed",
        first_card=date(2026, 2, 1),
    ),
    # "Carte tarifaire PME", the small-business pair Mega added for the
    # September 2026 cards. They are the only professional cards it links
    # from the public listing, hence b2b_listed, and they have no
    # residential edition at all. The filenames follow the same grammar as
    # every other B2B card, and each is filed twice (``mega._pro_pdf_urls``).
    _ContractDef(
        "mega_pro_sme_fixed",
        "Mega SME Fixed (pro)",
        "fixed",
        "SME Fixed",
        segment="B2B",
        file_family="SME",
        file_variant="-Fixed",
        b2b_listed=True,
        first_card=date(2026, 9, 1),
    ),
    _ContractDef(
        "mega_pro_sme_flex",
        "Mega SME Flex (pro)",
        "variable",
        "SME Flex",
        segment="B2B",
        file_family="SME",
        b2b_listed=True,
        first_card=date(2026, 9, 1),
    ),
)

_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}

# Product names Mega lists on the public catalog page that this
# integration intentionally does not model. The daily live-check
# subtracts both _CONTRACTS and this set from the discovered list, so
# truly new residential electricity products surface as actionable
# signal while these stay quiet.
#
#   * Prepaid Fixed / Prepaid Flex: topup-card products with a
#     different billing model (no monthly invoice, no recorder-backed
#     consumption sensors), out of scope for the Energy-dashboard
#     integration.
_KNOWN_UNSUPPORTED_PRODUCTS: frozenset[str] = frozenset(
    {
        "Prepaid Fixed",
        "Prepaid Flex",
    }
)


# The products whose ristourne depends on how the household pays, on the card
# on sale or on one a contract still running was signed on: the residential
# ones state no difference since October 2026. Listed rather than derived
# because the flow has to know before any card is fetched, which is the same
# reason offers_quarter_hourly reads the registry. Measured across every
# archived month of each card.
#
# A card grants a direct-debit payer a larger credit, printing the supplement
# or what anyone else loses, or grants the whole of it to nobody else (Cosy
# Flex, Smart Fixed and their pro twins). Some have printed both wordings in
# different months, which is why which one applies is parsed off the card and
# only whether to ask is listed here.
_DIRECT_DEBIT_RISTOURNE: frozenset[str] = frozenset(
    {
        "mega_cosy_fixed",
        "mega_cosy_flex",
        "mega_dynamic",
        "mega_offpeak_fixed",
        "mega_offpeak_flex",
        "mega_offpeak_impact_var",
        "mega_online_fixed",
        "mega_online_flex",
        "mega_smart_fixed",
        "mega_smart_flex",
        "mega_zen_fixed",
        "mega_pro_cosy_fixed",
        "mega_pro_cosy_flex",
        "mega_pro_dynamic",
        "mega_pro_offpeak_fixed",
        "mega_pro_online_fixed",
        "mega_pro_smart_fixed",
        "mega_pro_smart_flex",
        "mega_pro_zen_fixed",
    }
)
