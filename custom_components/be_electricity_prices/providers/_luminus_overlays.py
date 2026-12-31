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

"""Luminus: the regulated legs its card reprints.

The distribution and transport tariffs, the per-kWh taxes and the regional
levies. Luminus prints the tax block as a table whose rows move between
editions, so the block reader sits here with the rows it feeds.
"""

from __future__ import annotations

import re

from ..const import (
    DSO_AIEG,
    DSO_AIESH,
    DSO_ORES,
    DSO_RESA,
    DSO_REW,
    FLUVIUS_CARD_LABELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from ._parse import (
    excise_tier_bands,
    numeric_row,
    parse_vreg_network_ceiling,
    to_float,
)
from ._rates import TariffKind
from .base import DsoOverlay, ExtractorError


def _tax_block_values(text: str, region: str) -> list[str]:
    """Return ``region``'s contiguous ['-', '5,0329', ...] run after the tax
    labels.

    The 'Taxes et redevances' section prints every label first then the
    matching values on their own lines, in the same order:

      [labels]
        Cotisation Fonds énergie (€/mois)
            Basse tension non résidentiel
            Basse tension résidentiel
        Droit d'accise spécial (c€/kWh)
        Cotisation sur l'énergie (c€/kWh)
        Redevance de raccordement (c€/kWh)        # Wallonia only
      [values]
        BTNR
        BTR
        Excise
        Cotisation
        Redevance                                  # Wallonia only

    Each value sits alone on its line - that's what tells us where the
    value list ends and the footnotes begin (the footnotes start with
    '(*) ...' and intermix numbers with text on the same line).

    Until December 2025 one card served both regions: its block is headed
    "3 Taxes et redevances : FL WAL" and prints the Flemish column's values,
    then the Walloon one's, five each, so the Walloon connection fee is the
    tenth value where the fifth is the Flemish "-". ``region`` takes its own
    share of the run; a block naming one region is that region's whole, and so
    is one naming none, as from January 2027 (``_TAX_SHEET_RE``).
    """
    # 'Taxes et redevances' is mentioned twice in every PDF: once in the
    # 'Composition du prix' legend (no colon, no region) and once for the
    # actual tax table (`3 Taxes et redevances : WAL/FL`). Anchor on the
    # colon to only match the second one.
    #
    # The region names are taken whole and the block stops short of the next
    # table heading, which reaches the same end: given back a blank or a name
    # at a time, or scanned on to the end from every heading, a block with no
    # end was read again from each. A value sits alone on its own line: let
    # free to run over blank lines, a run of them was walked again from each.
    block = re.search(
        r"3 Taxes et redevances\s*:\s*((?:(?:WAL|FL|BRU)\b[ \t]*)++)"
        r"(?:(?!3 Taxes et redevances\s*:\s*(?:WAL|FL|BRU)\b).)+?"
        r"(?=INFORMATION SUR VOTRE TARIF|Conditions\b)",
        text,
        re.S,
    ) or _TAX_SHEET_RE.search(text)
    if not block:
        return []
    values = re.findall(rf"^[^\S\n]*(-|{_NUM})[^\S\n]*$", block.group(0), re.MULTILINE)
    columns = block.group(1).split()
    if len(columns) < 2:
        return values
    column = _TAX_COLUMNS.get(region, "")
    if column not in columns or len(values) % len(columns):
        raise ExtractorError(
            f"Luminus: no {region} column reads in the tax block for {columns}"
        )
    width = len(values) // len(columns)
    start = columns.index(column) * width
    return values[start : start + width]


# The block on the consumption sheet of a January 2027 card, headed by neither
# a number nor a region, which the terms name instead: the empty group stands
# for it. The cards put online ahead of the month closed the heading with a
# colon and the published ones do not, so the first row under it, "Cotisation
# Fonds énergie (*) (€/mois)", is what tells it from the price legend's line of
# the same words.
_TAX_SHEET_RE = re.compile(
    r"Taxes et redevances\s*+(?::\s*+)?(?=Cotisation Fonds énergie)()"
    r"(?:(?!Taxes et redevances).)+?"
    r"(?=INFORMATION SUR VOTRE TARIF|Information sur votre tarif)",
    re.S,
)
# The heading a region's column of the tax block goes by.
_TAX_COLUMNS = {REGION_FLANDERS: "FL", REGION_WALLONIA: "WAL"}


def _extract_per_kwh_taxes(text: str, region: str) -> tuple[float, float, float]:
    """Return (federal_excise, energy_contribution, connection_fee) in EUR/kWh.

    Federal excise + energy contribution are mandatory across regions;
    Walloon connection fee is mandatory in Wallonia (the
    'Redevance de raccordement' label is present on a Wallonia card, and on
    one printed for both regions, whose Flemish column prints "-" for it).
    Raise on a layout drift that would otherwise zero out the regulated tax
    silently and underbill ~50 EUR/year per missed tier, and on a "-" where
    one is due, which is a card not filled in. The contribution alone is
    printed so, since the excise took it in, in August 2026.
    """
    values = _tax_block_values(text, region)

    def _decimal(s: str | None) -> float:
        if s is None or s == "-":
            return 0.0
        return to_float(s) / 100.0

    if len(values) < 4:
        raise ExtractorError(
            f"Luminus: 'Taxes et redevances' block too short ({len(values)} values; "
            "expected ≥4 BTNR / BTR / excise / contribution)"
        )
    if values[2] == "-":
        raise ExtractorError("Luminus: the tax block prints no excise")
    excise = _decimal(values[2])
    contribution = _decimal(values[3])
    has_connection = "Redevance de raccordement" in text
    if has_connection and len(values) < 5:
        raise ExtractorError(
            "Luminus: Walloon connection-fee row missing from tax block"
        )
    if region == REGION_WALLONIA and has_connection and values[4] == "-":
        raise ExtractorError("Luminus: the tax block prints no connection fee")
    connection = _decimal(values[4]) if has_connection else 0.0
    return excise, contribution, connection


def _extract_excise_bands(
    text: str, excise: float
) -> tuple[tuple[float, float], ...] | None:
    """The degressive excise the footnote prints, or None for one rate.

    Until July 2026 the residential excise was a schedule by annual volume,
    and the tax block prints only its first tier: a household above 20.000
    kWh was billed 5,0329 on every kWh where the footnote says 4,8188 above
    it, the way Engie's and Mega's cards print it in full. Read as bands, the
    resolver blends them over the entry's volume. The footnote reads "(**)
    Tarif different dependant de la consommation sur base annuelle : 0-3.000
    kWh : 5,0329 c€/kWh, 3.001-20.000 kWh : 5,0329 c€/kWh, 20.001-50.000 kWh :
    4,8188 c€/kWh" until July 2026, and ">= 0 kWh : 4,8760 c€/kWh" once the
    scheme went flat.

    The first tier has to be the rate the block prints, or the footnote is
    not this card's excise and the card has drifted. A footnote whose tiers
    all carry one rate, as from August 2026, is one rate rather than a
    schedule, and is left None so the law's excise still applies to it.
    """
    start = text.find("Tarif différent dépendant de la consommation")
    if start < 0:
        return None
    bands = excise_tier_bands(text, None, start=start)
    if bands is not None and abs(bands[0][1] - excise) > 1e-9:
        raise ExtractorError(
            f"Luminus: excise footnote starts at {bands[0][1]}, the block prints {excise}"
        )
    return bands


def _extract_energy_fund(text: str) -> float:
    """Pick the BTR (Basse tension résidentiel) value from the tax block.

    Flanders prints BTNR (non-residential) first then BTR (residential);
    the integration's residential users want BTR. A '-' means no fee.
    """
    values = _tax_block_values(text, REGION_FLANDERS)
    if len(values) < 2 or values[1] == "-":
        return 0.0
    return to_float(values[1])


def _extract_flanders_renewables(text: str) -> float:
    """Flanders splits renewables across green energy + cogeneration.

    Layout:
        Coûts énergie verte (c€/kWh)
        Coûts cogénération (c€/kWh)
        FL
        <green>
        <cogen>

    Caller gates on REGION_FLANDERS so a miss is a layout drift, not a
    'no levy on this card' case. Raise rather than silently zero.

    Each gap stops at the next row of its kind, which leads to the same
    figures, and the blanks between figures are one run: scanned on to the
    end from every row, or split between runs of blanks either side of an
    optional line break, a long card was read again from each place.
    """
    match = re.search(
        r"Coûts énergie verte(?:(?!Coûts énergie verte).)*?"
        r"Coûts cogénération(?:(?!Coûts cogénération).)*?"
        rf"FL\s*({_NUM})\s*({_NUM})",
        text,
        re.S,
    )
    if match:
        return (to_float(match.group(1)) + to_float(match.group(2))) / 100.0
    # Some fixed cards may print only the green-energy line.
    fallback = re.search(
        rf"Coûts énergie verte\s*\(c€/kWh\)[^A-Z]*?FL\s*({_NUM})",
        text,
        re.S,
    )
    if fallback is None:
        raise ExtractorError(
            "Luminus: Flanders renewables (Coûts énergie verte) row not found"
        )
    return to_float(fallback.group(1)) / 100.0


def _extract_wallonia_renewables(text: str) -> float:
    """Mandatory in Wallonia (caller gates on REGION_WALLONIA); raise on
    miss rather than silently zero out.

    A card printed for both regions, as every one was until December 2025,
    prints the Walloon figure after the Flemish pair: "Coûts énergie verte
    (c€/kWh)3 / Coûts cogénération (c€/kWh)3 / FL / 1,18 / 0,42 / WAL / 3,03
    / -". A Flemish card has no WAL row, which is what the Dynamic card was
    until April 2025, when the product was sold in Flanders alone.
    """
    # The blanks before the figure are one run: as two either side of an
    # optional line break, a run of blank lines was split between them in
    # every way before the figure failed.
    match = re.search(
        rf"Coûts énergie verte\s*\(c€/kWh\)[^A-Z]*?"
        rf"(?:Coûts cogénération\s*\(c€/kWh\)[^A-Z]*?FL\s+{_NUM}\s+{_NUM}\s+)?"
        rf"WAL\s*({_NUM})",
        text,
        re.S,
    )
    if match is None:
        raise ExtractorError(
            "Luminus: Wallonia renewables (Coûts énergie verte) row not found"
        )
    return to_float(match.group(1)) / 100.0


def _extract_renewables(text: str, region: str) -> float:
    """The green energy cost the card prints for ``region``."""
    if region == REGION_FLANDERS:
        return _extract_flanders_renewables(text)
    return _extract_wallonia_renewables(text)


# The cards reissued on 29 October 2026 print no green energy rows. They
# say instead "Le prix mentionné pour l'énergie fournie comprend le coût de
# l'énergie, les coûts énergie verte (CEV) et les coûts de la cogénération
# (COG)", or "et les coûts énergie verte (CEV)" in Wallonia, over the very
# figures the cards of the 1st printed beside a separate 1,17 + 0,39 and
# 3,03. Luminus's own page on these costs still bills them on top of the
# energy price, so the figure is taken from a card that prints it.
_GREEN_COST_FOLDED_RE = re.compile(
    r"comprend\s+le\s+coût\s+de\s+l['\u2019]énergie(?:,|\s+et)\s+"
    r"les\s+coûts\s+énergie\s+verte"
)


def _green_cost_folded(text: str) -> bool:
    """Whether the card says its energy row carries the green energy cost."""
    return _GREEN_COST_FOLDED_RE.search(text) is not None


# The first year Fluvius billed every low-voltage metering regime one
# data-management fee: 17,51 EUR a year excluding VAT, then 17,85 in 2026,
# where 2024 charged the quarter-hourly regime 14,28 and the monthly or yearly
# one 13,16.
_ONE_DATA_FEE_FROM = 2025
# The dynamic card's footnote on the quarter-hourly regime's fee: "(**) Pour
# des regimes de mesure par quart d'heure, le tarif de gestion des donnees
# s'eleve a 15,14 EUR par an".
_QUARTER_HOUR_DATA_FEE_RE = re.compile(
    r"quart d['’]heure[\s\S]{0,80}?gestion des donn[\s\S]{0,40}?([\d,]+)\s*€"
)


def _extract_flanders_dsos(
    text: str, kind: TariffKind, year: int | None
) -> dict[str, DsoOverlay]:
    """Read the Compteur digital columns from the Flanders DSO table.

    Static cards print 8 numbers per row (digital + classic + prosumer):
      data_mgmt €/an | capacity_digital €/kW/yr | dist_normal c€/kWh |
      dist_excl_night | capacity_classic €/yr | dist_classic_normal |
      dist_classic_excl | prosumer €/kW/yr

    Dynamic (SMR3) cards omit the analog-meter and prosumer columns and
    print only 4 numbers:
      data_mgmt €/an | capacity_digital €/kW/yr | dist_normal | dist_excl_night

    Distribution already includes transport (same convention as Engie's
    Flanders rows).

    The data-management fee is the table's, which every low-voltage metering
    regime has paid alike since 2025: 17,85 EUR a year excluding VAT in 2026.
    The dynamic card's "(**) Pour des regimes de mesure par quart d'heure"
    footnote kept 2025's 18,56 through 2026, and billed, it put a
    quarter-hourly household 0,36 EUR a year under. Before 2025 the
    quarter-hourly regime the dynamic contract needs had a fee of its own,
    which the footnote carried: 15,14 against the table's monthly-regime
    13,95 on the June 2024 card. So a dynamic card of a ``year`` before 2025
    bills the footnote.
    """
    quarter_hour_fee: float | None = None
    if kind == "dynamic" and year is not None and year < _ONE_DATA_FEE_FROM:
        footnote = _QUARTER_HOUR_DATA_FEE_RE.search(text)
        if footnote is not None:
            quarter_hour_fee = to_float(footnote.group(1))
    out: dict[str, DsoOverlay] = {}
    # One VREG figure for the whole region, stated once in a footnote rather
    # than per area, so it goes on every Fluvius overlay this card produces.
    ceiling = parse_vreg_network_ceiling(text)
    for label, key in _FLANDERS_LABELS.items():
        # Eight figures on a static card, four on a dynamic one, which
        # prints neither the analog-meter columns nor the prosumer rate.
        row = numeric_row(text, label, 8) or numeric_row(text, label, 4)
        if not row:
            continue
        nums = [to_float(n) for n in row]
        prosumer: float | None = nums[7] if len(nums) == 8 else None
        out[key] = DsoOverlay(
            distribution_single=nums[2] / 100.0,
            distribution_exclusive_night=nums[3] / 100.0,
            transport=0.0,
            data_management_per_year=(
                nums[0] if quarter_hour_fee is None else quarter_hour_fee
            ),
            capacity_eur_per_kw_year=nums[1],
            prosumer_eur_per_kva_year=prosumer,
            network_ceiling_eur_per_kwh=ceiling,
        )
    return out


def _extract_wallonia_dsos(text: str) -> dict[str, DsoOverlay]:
    """Read Wallonia DSO rows.

    Static rows have 7 numbers:
      mono | pleines | creuses | excl_nuit | transport | data_mgmt | prosumer
    Dynamic rows have 9:
      mono | pleines | creuses | <Impact triplet> | excl_nuit |
      transport | data_mgmt
    The IMPACT triplet takes the prosumer column's place on the SMR3
    cards. Where such a card still bills the prosumer tariff (SmartFlex's
    footnote does), ``luminus._with_sibling_prosumer`` fills it from a
    sibling card. The bands are told apart by their rates, the CWaPE pricing
    PIC over MEDIUM over ECO: cards up to September 2026 print them
    ECO | MEDIUM | PIC, October 2026 turned them round to PIC | MEDIUM | ECO
    with the same figures, and the January 2027 cards kept those headings
    over figures whose order changes from one row to the next.

    The Dynamic card Luminus printed for both regions from May to December
    2025 gives each Walloon row four figures, the distribution alone, with
    no transport and no fixed term. No row is read off it here, since those
    would be figures the card never printed: ``luminus._with_sibling_network``
    takes the rows from a sibling card of the month that prints the same
    distribution (:func:`_wallonia_distribution`).
    """
    out: dict[str, DsoOverlay] = {}
    impact_named = False
    for label, key in _WALLONIA_LABELS.items():
        # Nine figures on an SMR3 card, which carries the IMPACT triplet,
        # seven on a static one, which carries the prosumer rate instead.
        row = numeric_row(text, label, 9) or numeric_row(text, label, 7)
        if not row:
            continue
        nums = [to_float(n) for n in row]
        eco = medium = pic = None
        if len(nums) == 9:
            mono, pleines, creuses = nums[0], nums[1], nums[2]
            if not impact_named:
                _require_impact_headings(text)
                impact_named = True
            eco, medium, pic = sorted(nums[3:6])
            excl_night = nums[6]
            transport = nums[7]
            data_mgmt = nums[8]
            prosumer: float | None = None
        elif len(nums) == 7:
            mono, pleines, creuses = nums[0], nums[1], nums[2]
            excl_night = nums[3]
            transport = nums[4]
            data_mgmt = nums[5]
            prosumer = nums[6]
        else:
            continue
        out[key] = DsoOverlay(
            distribution_single=mono / 100.0,
            distribution_peak=pleines / 100.0,
            distribution_offpeak=creuses / 100.0,
            distribution_exclusive_night=excl_night / 100.0,
            distribution_pic=pic / 100.0 if pic is not None else None,
            distribution_medium=medium / 100.0 if medium is not None else None,
            distribution_eco=eco / 100.0 if eco is not None else None,
            transport=transport / 100.0,
            data_management_per_year=data_mgmt,
            prosumer_eur_per_kva_year=prosumer,
        )
    return out


def _wallonia_distribution(text: str) -> dict[str, tuple[float, ...]]:
    """The Walloon rows a card prints with the distribution alone, by area:
    mono | pleines | creuses | excl_nuit, in EUR/kWh, or ``{}``.

    The Dynamic card of May to December 2025 prints its Walloon table so,
    four figures a row where every other card prints seven or nine.
    """
    out: dict[str, tuple[float, ...]] = {}
    for label, key in _WALLONIA_LABELS.items():
        row = numeric_row(text, label, 4)
        if row:
            out[key] = tuple(to_float(n) / 100.0 for n in row)
    return out


# No word boundary after "Impact" or a band name: pypdf 6.20 joins the
# headings and their hours with no space between them ("Tarif ImpactHeures
# PIC17h-22h Heures MEDIUM07h-11h22h-01h").
_IMPACT_HEADINGS_RE = re.compile(r"Tarif\s+Impact([\s\S]{0,200}?)Exclusif\s+nuit")
_IMPACT_BAND_RE = re.compile(r"Heures\s+(ECO|MEDIUM|PIC)(?![A-Za-z])")


def _require_impact_headings(text: str) -> None:
    """Refuse a table of nine figures whose Impact bands are not headed.

    Each heading may be followed by its hours, on lines of their own or
    run into it ("Heures PIC / 17h-22h / Heures MEDIUM / ..."), so only the
    band names between "Tarif Impact" and the next column heading count.
    """
    head = _IMPACT_HEADINGS_RE.search(text)
    bands = [] if head is None else _IMPACT_BAND_RE.findall(head.group(1))
    if sorted(bands) != ["ECO", "MEDIUM", "PIC"]:
        raise ExtractorError("Luminus: Impact column headings not found")


_FLANDERS_LABELS = FLUVIUS_CARD_LABELS
_WALLONIA_LABELS: dict[str, str] = {
    "AIEG": DSO_AIEG,
    "AIESH": DSO_AIESH,
    "ORES (Brabant Wallon)": DSO_ORES,
    "TECTEO RESA": DSO_RESA,
    "WAVRE": DSO_REW,
}


# Numeric token: digits optionally followed by a single decimal separator
# + digits. Anchors on starting + ending digit so a trailing sentence
# punctuation can't be captured (e.g. '0,1019 x Belpex H + 2,4591.\n'
# from luminus_dynamic_w would otherwise grab the final '.' if the
# regex were the lazier '[\d,.]+').
_NUM = r"\d+(?:[,.]\d+)?"
