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

"""Mega grid and levy overlays: the DSO tables and the tax block.

Split out of ``mega.py`` alongside ``_mega_cards.py``. The cut is the call
graph: these are the leaf parsers ``parse_snapshot`` calls to build the
``DsoOverlay`` map and the ``TaxOverlay``, where ``_mega_cards`` holds the ones
that build the energy and injection legs.

``_extract_supplier_prosumer`` sits here despite being Mega's own PV forfait
rather than a regulated rate: it is read from the same DSO table as its
neighbours, and moving it alone would buy a third cross-module import for
nothing.

When split out, every function here was byte-identical to the one it
replaced.
"""

from __future__ import annotations

import re
from typing import Final

from ..const import (
    CONNECTION_KVA_TIER_LE6,
    DSO_AIEG,
    DSO_AIESH,
    DSO_ORES,
    DSO_RESA,
    DSO_REW,
    DSO_SIBELGA,
    FLUVIUS_CARD_LABELS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    WELCOME_CREDIT_ANNIVERSARY,
    WELCOME_CREDIT_PRO_RATA,
)
from ._parse import (
    GAP,
    parse_brussels_osp,
    tier_bound_kwh,
    to_float,
)
from .base import (
    DsoOverlay,
    ExtractorError,
    brussels_sibelga_overlay,
    walloon_dso_overlay,
)


def _extract_energy_fund(text: str, region: str, *, professional: bool) -> float:
    """Flemish energy fund in EUR/month, from the row this contract bills.

    Only the Flemish cards carry the block, so Wallonia and Brussels read 0
    without looking. Inside it the card prints a "Montant de base" that a
    business connection pays, and, on residential cards only, a "Montant
    réduit (résidentiel avec domicile)" that a domiciled household pays
    instead. A professional card simply omits the reduced row.

    A residential contract never falls back to the base amount: if the
    reduced row is missing the levy reads 0, which is what it was before
    this was parsed at all, rather than billing a household the business
    rate. Scoped to a window after the label so "Montant de base" cannot
    match an unrelated table.
    """
    if region != REGION_FLANDERS:
        return 0.0
    block = re.search(r"Fonds Energie.{0,160}", text, re.S)
    if block is None:
        return 0.0
    window = block.group(0)
    if not professional:
        reduced = re.search(
            rf"Montant réduit \(résidentiel avec domicile\){GAP}([\d.,]+)", window
        )
        return to_float(reduced.group(1)) if reduced else 0.0
    base = re.search(rf"Montant de base{GAP}([\d.,]+)", window)
    return to_float(base.group(1)) if base else 0.0


# The forfait's own row: its label and unit, wrapped anywhere, then the
# figure. A whole euro prints without decimals ("(€/kVA par mois) 7 0" on the
# May to August 2025 cards), and the next row is the energy-sharing forfait
# "(€/an) 90,75 0", so the figure is the number right after the unit.
_PV_FORFAIT_RE = re.compile(
    rf"Forfait{GAP}panneaux{GAP}solaires{GAP}\(€/kVA{GAP}par{GAP}mois\)"
    rf"{GAP}(\d+(?:[.,]\d+)?)(?![\d.,])"
)


def _extract_supplier_prosumer(text: str, region: str, kind: str) -> float | None:
    """Mega's supplier-side compensation-regime PV forfait.

    Cards for prosumers on the compensation regime print a
    "Forfait panneaux solaires (EUR/kVA par mois)" line; 7,63 EUR/kVA
    per month annualises to 91,56 EUR/kVA/an. The figure is TVA 6%
    incl, so it must NOT be VAT-scaled (it is summed raw on top of the
    DSO "Tarif prosumer" column by _compute_prosumer, exactly like the
    Cociter Variable forfait).

    pypdf wraps the label and its unit differently across the card family,
    so the label, the unit and the figure are matched across any blanks.

    Brussels cards carry no compensation regime and omit the line, and so
    did the Flanders Dynamic card up to June 2026, so a miss there is
    legitimate; it prints the line from July 2026. The Walloon Dynamic cards
    of May and June 2026 print neither it nor the "Tarif Prosumer" table.
    Everywhere else (the other Wallonia and Flanders cards) the forfait is
    mandatory, so a miss is a layout drift; raise rather than silently
    drop it, the same way the injection and tax parsers do.
    """
    value = _PV_FORFAIT_RE.search(text)
    if value is not None:
        return to_float(value.group(1)) * 12.0
    if region == REGION_BRUSSELS or (
        kind == "dynamic"
        and (region == REGION_FLANDERS or "Tarif Prosumer" not in text)
    ):
        return None
    raise ExtractorError("could not parse Mega PV compensation-regime forfait")


# A row of the professional excise table. Until October 2026 it carries both
# levies, the tranche's excise and the energy contribution beside it, which
# the professional cards kept after the residential ones folded it into the
# excise in August 2026:
#
#   Consommation entre 0 et 20.000
#   kWh
#   1.42100
#   0.19261
#
# From 1 November 2026 the contribution is 0 and folded into the excise there
# too, and the row prints the excise alone:
#
#   Consommation entre 0 et 20.000 kWh
#   1.11000
_PRO_TIER_RE = re.compile(
    r"Consommation entre\s+([\d.]+)\s+et\s+([\d.]+)\s+kWh\s+([\d.,]+)(?:\s+([\d.,]+))?"
)


def _extract_pro_excise_tiers(text: str) -> list[tuple[str, str, str, str]]:
    """The professional card's degressive excise table.

    Each row is the tranche's bounds, its excise and its energy contribution,
    "0" where the card prints the excise alone. The rows must all have the
    same shape: a contribution missing from some of them is a layout drift,
    not the end of the levy.
    """
    tiers = _PRO_TIER_RE.findall(text)
    if not tiers:
        raise ExtractorError("Mega: professional excise tiers not found")
    if len({contribution == "" for *_row, contribution in tiers}) > 1:
        raise ExtractorError("Mega: professional excise rows mix two layouts")
    return [
        (lower, upper, rate, contribution or "0")
        for lower, upper, rate, contribution in tiers
    ]


# The residential tier table, which wraps its label across a line:
#
#   Consommation entre 3000 et
#   20.000 kWh
#   5.03288
#   0.20417
#
# Four rows on every Mega residential card from January to July 2026, the
# same schedule and the same rates Engie's cards print.
_RESIDENTIAL_TIER_RE = re.compile(
    rf"Consommation\s+entre\s+([\d.]+)\s+et\s*([\d.]+)\s*kWh{GAP}([\d.,]+)",
    re.IGNORECASE,
)


def _extract_federal_excise(
    text: str,
) -> tuple[float, tuple[tuple[float, float], ...] | None]:
    """Federal excise, uniform across regions.

    Returns ``(rate, bands)``; ``bands`` is None when the card prices one
    rate, and the coordinator resolves a banded card against the entry's
    annual volume.

    Three card shapes. Until July 2026 the excise was degressive and printed
    as four consumption tiers, and the whole table is read: the first two
    carry the same rate so a household under 20.000 kWh is billed exactly as
    before, while above it the card says 4,81876 and then 4,74668 where the
    0-3.000 rate was being charged on every kWh. About 11 EUR a year at
    25.000 kWh and 64 at 50.000.

    Reading only the first row was fixed for Engie and left here on the
    stated ground that Mega's residential card prints the 0-3.000 row by
    itself. It does not: 151 archived residential cards print the same four
    rows Engie's do. That claim was made from a check whose pattern could
    not match a bound with a thousands dot, so it only ever saw the first
    row. From
    1 August 2026 the federal scheme folded the separate energy
    contribution into the excise and flattened it, so the card prints a
    single value under an "Accise speciale (c€/kWh)" heading. Mega renders
    that one with a DOT decimal ("4.876") where the tiered rows used
    commas, which to_float handles either way.

    Federal excise is mandatory on every Belgian residential card; a miss
    on both shapes is a layout drift that would silently undercount the
    bill by ~5 c€/kWh (50 EUR/year at 1000 kWh). Raise rather than
    default to 0.
    """
    flat = re.search(
        r"Accise\s+sp[ée]ciale\s*\(c€/kWh\)\s*([\d.,]+)",
        text,
    )
    if flat is not None:
        return to_float(flat.group(1)) / 100.0, None
    tiers = _RESIDENTIAL_TIER_RE.findall(text)
    if len(tiers) > 1:
        bands = tuple(
            (tier_bound_kwh(upper), to_float(rate) / 100.0)
            for _lower, upper, rate in tiers
        )
        return bands[0][1], bands
    match = re.search(
        rf"Consommation entre\s*0\s*et\s*3000\s*kWh{GAP}([\d.,]+)",
        text,
    )
    if match is None:
        raise ExtractorError("Mega: federal excise (0-3000 kWh tier) not found")
    return to_float(match.group(1)) / 100.0, None


# The ristourne, which Mega grants on a new subscription and no other
# supplier in the registry states this way. From the Online Flex card:
#
#   "vous beneficiez d'une ristourne (*) composee d'une reduction de 4.929
#    c EUR/kWh (TVA de 6% incluse) sur le prix de l'energie ... pour votre
#    premiere annee de consommation nette d'electricite et d'une reduction de
#    42.4 EUR ... sur la redevance fixe (soit une reduction de base de 37.1 EUR
#    + 5.3 EUR supplementaires en cas de paiement par domiciliation bancaire)
#    ... Le montant total de la ristourne est plafonne a 848 EUR"
#
# and the footnote that sets the rule:
#
#   "(*) La ristourne vous est uniquement accordee apres douze mois
#    ininterrompus de consommation ... et est octroyee sur la premiere facture
#    de regularisation apres cette periode"
#
# which is the ANNIVERSARY shape, not a daily accrual. The numbers print with
# dot decimals here where the tariff rows use commas; to_float reads both.
#
# The October 2026 residential cards reworded the whole paragraph and changed
# when it is paid:
#
#   "vous beneficiez d'une ristourne (*) comprenant un avantage de 1.484
#    c EUR/kWh (TVA de 6 % incluse) sur le prix unitaire de l'energie
#    consommee ... et d'une reduction (*) de 145 EUR (TVA de 6 % incluse) sur
#    la redevance fixe"
#
# with "ristourne (*) de 5.3 c EUR/kWh" on the cards that grant the per-kWh
# half alone, and two cards (Cosy Flex, Smart Flex) dropping the unit:
# "ristourne (*) de 4.982 (TVA de 6 % incluse) sur le prix unitaire de
# l'energie consommee". A figure with no unit is read as per kWh only when
# that clause follows it. The professional cards kept the older wording.
_PER_KWH_UNIT = (
    r"(?:c€?\s*/?\s*kWh"
    r"|(?=\s*\((?:H?TVA|TVAC)[^)]*\)\s*sur\s+le\s+prix\s+unitaire\s+de\s+"
    r"l.[ée]nergie\s+consomm))"
)
_RISTOURNE_PER_KWH_RE = re.compile(
    r"ristourne(?:\s*\(\*+\))?\s+de\s+([\d.,]+)\s*" + _PER_KWH_UNIT + r"|"
    r"ristourne[\s\S]{0,200}?(?:r[ée]duction|avantage)\s+de\s+([\d.,]+)\s*"
    + _PER_KWH_UNIT,
    re.IGNORECASE,
)
_RISTOURNE_BASE_RE = re.compile(
    r"r[ée]duction\s+de\s+base\s+de\s+([\d.,]+)\s*€", re.IGNORECASE
)
# Three phrasings across the range, and the flat part has to be read from
# whichever one the product uses:
#
#   A  "une reduction de 42.4 EUR ... sur la redevance fixe ... (soit une
#       reduction de base de 37.1 EUR + 5.3 EUR supplementaires ...)"
#   B  "une reduction de 159 EUR ... sur la redevance fixe ... comme mentionne"
#       with no parenthetical at all, so the figure IS the base
#   C  "une ristourne (*) de 63,6 EUR (TVAC) ... (soit une reduction de base de
#       58,3 EUR + 5,3 EUR supplementaires ...)", flat only, no per-kWh term
#
# A and C carry the split and are read by _RISTOURNE_BASE_RE above; B does not,
# and reading only the split dropped its whole flat half, 159 EUR on Cosy Flex.
#
# October 2026 Cosy Fixed says "ristourne (*) de 275 EUR (TVA de 6 % incluse)
# sur la redevance fixe", and the November residential cards drop the clause
# for "ristourne fixe (*) de 175 EUR", "reduction fixe (*) de 105 EUR" or
# "reduction (*) fixe de 40 EUR", the second alternative. January 2027's Cosy
# cards put the fee before the amount: "une reduction sur la redevance fixe (*)
# de 91 EUR".
_RISTOURNE_FIXED_RE = re.compile(
    r"(?:r[ée]duction|ristourne)\s*(?:\(\*+\)\s*)?de\s+([\d.,]+)\s*€[^.]{0,120}?"
    r"sur\s+la\s+redevance\s+fixe|"
    r"(?:r[ée]duction|ristourne)\s*(?:\(\*+\)\s*)?(?:sur\s+la\s+redevance\s+)?"
    r"fixe\s*(?:\(\*+\)\s*)?"
    r"de\s+([\d.,]+)\s*€",
    re.IGNORECASE,
)
# Shape E, Dynamic and pro Dynamic: a flat total for the first year with the
# direct-debit share stated as what a household paying another way LOSES.
# "vous beneficiez d'une ristourne de 100,7 EUR (TVA de 6% incluse) pour votre
# premiere annee de souscription a ce produit ... Si vos paiements ne sont pas
# effectues par domiciliation bancaire, la ristourne sur la redevance fixe sera
# diminuee de 21,2 euros (TVAC)". No "reduction ... sur la redevance fixe", so
# none of the patterns above read it, and every Dynamic card up to September
# 2026 and every pro Dynamic card was taken to grant nothing.
_RISTOURNE_TOTAL_RE = re.compile(
    r"ristourne\s*(?:\(\*+\)\s*)?de\s+([\d.,]+)\s*€[^.]{0,40}?"
    r"pour\s+votre\s+premi[èe]re\s+ann[ée]e",
    re.IGNORECASE,
)
_RISTOURNE_DIMINISHED_RE = re.compile(
    r"ristourne[^.]{0,80}?diminu[ée]e\s+de\s+([\d.,]+)\s*(?:€|euros?)",
    re.IGNORECASE,
)
_RISTOURNE_DIRECT_DEBIT_RE = re.compile(
    r"\+\s*([\d.,]+)\s*€\s*suppl[ée]mentaires?\s+en\s+cas\s+de\s+paiement"
    r"\s+par\s+domiciliation",
    re.IGNORECASE,
)
# The cards of April 2024 to May 2025 that do not hang the whole ristourne on
# direct debit (below) state that supplement in a sentence of its own: "Si vos
# paiements sont effectues par domiciliation bancaire, la ristourne sur la
# redevance fixe sera majoree de 5,3 euros", or "de 10 (HTVA)" on some
# professional ones. Online Flex's of April and May 2025 cut the kWh price
# alone and state none. Pro Online Fixed's of January and February 2025 kept
# the residential card's "10,6 euros (TVA de 6% incluse)" among amounts
# before VAT: read as printed, 0,60 EUR too much, once.
_RISTOURNE_INCREASED_RE = re.compile(
    r"ristourne[^.]{0,80}?major[ée]e\s+de\s+([\d.,]+)", re.IGNORECASE
)
_RISTOURNE_CAP_RE = re.compile(
    r"ristourne(?:\s+de\s+bienvenue)?\s+est\s+plafonn[ée]e?\s+[àa]\s+([\d.,]+)\s*€",
    re.IGNORECASE,
)
# Shape D: the whole offer hangs on the direct debit instead of growing with
# it, and prints no reduced alternative. "Si vous souscrivez a un nouveau
# contrat Cosy Flex ET OPTEZ POUR LA DOMICILIATION, vous beneficiez d'une
# ristourne (*) composee de ...". Cosy Flex, Smart Fixed and both their pro
# twins say this, and Online Flex's of April to June 2024 did; every other
# card grants its ristourne either way. The Cosy Flex cards of March to August
# 2025, and pro Smart Fixed's up to May, print "soucrivez".
_RISTOURNE_CONDITIONAL_RE = re.compile(
    r"sous?crivez[^.]{0,160}?optez\s+pour\s+la\s+domiciliation[^.]{0,160}?ristourne",
    re.IGNORECASE,
)


# When it is paid. Every card before October 2026 granted the ristourne "apres
# douze mois ininterrompus" on the regularisation invoice, the anniversary
# shape. The October residential cards grant it from the first advance
# invoice instead, over the first year and by the day: "(*) Cette ristourne
# est accordee des la premiere facture d'acompte durant la premiere annee du
# contrat ... La reduction sur la redevance fixe est octroyee au prorata des
# jours de fourniture d'energie", or "La ristourne est octroyee, des la
# premiere facture d'acompte, au prorata des jours de fourniture d'energie".
# Cosy Fixed says "La reduction sur la redevance fixe est octroyee des la
# premiere facture d'acompte" in October and "Elle est prise en compte a
# partir de la premiere facture d'acompte" from November, Zen Fixed "La
# ristourne est octroyee au pro rata a partir du premier acompte".
_RISTOURNE_UPFRONT_RE = re.compile(
    r"\b(?:ristourne|r[ée]duction\s+sur\s+la\s+redevance\s+fixe|elle)\s+est\s+"
    r"(?:accord[ée]+e?|octroy[ée]+e?|prise\s+en\s+compte)[^.]{0,80}?"
    r"(?:d[èe]s|[àa]\s+partir\s+d[eu])\s+(?:la\s+)?"
    r"premi(?:[èe]re\s+facture\s+d.|er\s+)acompte",
    re.IGNORECASE,
)
# The residential cards of January 2027 name no invoice and no wait: "(*) Cette
# ristourne est accordee a tout client qui choisit ce produit. La ristourne est
# calculee sur la base de la consommation indiquee lors de la souscription et
# est ajustee, si necessaire, en fonction de la consommation reelle du client".
# An amount worked out on the volume expected at signing is paid while that
# volume is drawn. The sentence stands on 53 archived cards, October to December
# 2026, each naming the first advance invoice beside it, and on none that waits.
_RISTOURNE_ESTIMATED_RE = re.compile(
    r"\bristourne est calcul[ée]e sur la base de la consommation indiqu[ée]e "
    r"lors de la souscription\b",
    re.IGNORECASE,
)


def ristourne_kind(text: str) -> str:
    """How the card pays its ristourne: pro rata from the first advance
    invoice, or as a lump at the anniversary.

    Read per card because both shapes sit in the archive for the same
    product: a September 2026 Cosy Fixed signing waits twelve months for its
    credit, an October one has it accrue from the first invoice, and a January
    2027 one has it worked out on the volume expected at signing. A card
    stating none of these keeps the anniversary, which is what every card said
    until then.
    """
    flat = re.sub(r"\s+", " ", text)
    if _RISTOURNE_UPFRONT_RE.search(flat) or _RISTOURNE_ESTIMATED_RE.search(flat):
        return WELCOME_CREDIT_PRO_RATA
    return WELCOME_CREDIT_ANNIVERSARY


# "Le bonus est accorde, pendant toute la duree contractuelle, des la premiere
# facture d'acompte".
_BONUS_UPFRONT_RE = re.compile(
    r"\bbonus\s+est\s+accord[ée]+\b[^.]{0,80}?d[èe]s\s+la\s+"
    r"premi[èe]re\s+facture\s+d.acompte",
    re.IGNORECASE,
)


def bonus_kind(text: str) -> str:
    """How a feed-in card pays its bonus, for a contract whose own card grants
    no ristourne the bonus would follow: Online Fixed's since January 2027."""
    if _BONUS_UPFRONT_RE.search(re.sub(r"\s+", " ", text)):
        return WELCOME_CREDIT_PRO_RATA
    return WELCOME_CREDIT_ANNIVERSARY


# "le solde eventuel etant accorde lors de la premiere facture de
# regularisation periodique ou, si celle-ci intervient plus tot, lors de la
# facture de cloture", on Cosy Fixed since November 2026. Zen Fixed's "Le
# montant restant vous est accorde au moment de votre premiere facture de
# regularisation" promises nothing to a contract closed before one.
_RISTOURNE_REST_RE = re.compile(
    r"\bsolde [ée]ventuel [ée]tant accord[ée] [^.]{0,160}?\bfacture de cl[ôo]ture\b",
    re.IGNORECASE,
)


def ristourne_rest_on_leaving(text: str) -> bool:
    """True when the card grants what is left of its ristourne on the closing
    bill of a contract left within the year."""
    return _RISTOURNE_REST_RE.search(re.sub(r"\s+", " ", text)) is not None


def extract_ristourne(text: str) -> dict[str, float | None]:
    """Mega's first-year ristourne, or all-``None`` when the card grants none.

    Returned as the four snapshot fields it fills, so the caller does not
    restate which is which. The per-kWh reduction prints in c€/kWh and scales
    to EUR/kWh; the rest are already EUR.

    A card stating a per-kWh reduction and no flat one, or the other way
    round, is read for whichever half it prints: the two are independent
    lines of the same offer and Mega varies which appear per product.

    Whether a household gets any of it is a separate question, and a
    separate function: see :func:`ristourne_requires_direct_debit`.
    """
    flat = re.sub(r"\s+", " ", text)
    per_kwh = _RISTOURNE_PER_KWH_RE.search(flat)
    base = _RISTOURNE_BASE_RE.search(flat)
    supplement = _RISTOURNE_DIRECT_DEBIT_RE.search(
        flat
    ) or _RISTOURNE_INCREASED_RE.search(flat)
    cap = _RISTOURNE_CAP_RE.search(flat)
    fixed = _RISTOURNE_FIXED_RE.search(flat)
    total = _RISTOURNE_TOTAL_RE.search(flat)
    if per_kwh is None and base is None and fixed is None and total is None:
        return {
            "welcome_credit_eur": None,
            "welcome_credit_eur_per_kwh": None,
            "welcome_credit_cap_eur": None,
            "welcome_credit_direct_debit_eur": None,
        }
    # The split when the card prints one, the whole figure when it does not.
    # A card stating both agrees with itself: base + supplement is the total,
    # which is how the two readings were checked.
    flat_eur: float | None = None
    direct_debit_eur = to_float(supplement.group(1)) if supplement else None
    if base:
        flat_eur = to_float(base.group(1))
    elif whole := fixed or total:
        flat_eur = to_float(next(filter(None, whole.groups())))
        # Shape E states what a direct-debit payer gets and what anyone else
        # loses, so the base is the difference and the loss the supplement:
        # the split shape A prints outright. The pro Cosy Fixed cards of
        # October 2025 to January 2026 grant their whole flat half so, "et, si
        # vous optez pour la domiciliation, d'une reduction de 40 EUR".
        diminished = _RISTOURNE_DIMINISHED_RE.search(flat)
        if diminished and direct_debit_eur is None:
            loss = to_float(diminished.group(1))
            if 0.0 < loss <= flat_eur:
                flat_eur -= loss
                direct_debit_eur = loss
    return {
        "welcome_credit_eur": flat_eur,
        "welcome_credit_eur_per_kwh": (
            to_float(per_kwh.group(1) or per_kwh.group(2)) / 100.0 if per_kwh else None
        ),
        "welcome_credit_cap_eur": to_float(cap.group(1)) if cap else None,
        "welcome_credit_direct_debit_eur": direct_debit_eur,
    }


# "Les conditions tarifaires applicables a l'injection figurent dans la carte
# tarifaire d'injection correspondante. Cette carte est distincte de la presente
# carte tarifaire de prelevement", on every card of January 2027, the
# professional ones included. Every card before it prints a feed-in price.
_FEED_IN_APART_RE = re.compile(
    r"applicables [àa] l.injection figurent dans la carte tarifaire d.injection "
    r"correspondante",
    re.IGNORECASE,
)


def feed_in_apart(text: str) -> bool:
    """Whether the card says its feed-in terms are on a card of their own."""
    return _FEED_IN_APART_RE.search(re.sub(r"\s+", " ", text)) is not None


# The first-year feed-in bonus printed beside the ristourne since March 2025,
# on the Smart cards since September 2024 and on Dynamic's never:
#
#   "Si vous injectez de l'energie, en regime de commercialisation contrainte,
#    vous pouvez egalement beneficier d'un bonus (**) de 1,06 c EUR/kWh (TVA de
#    6% incluse) sur le prix de l'energie ... pour votre injection sur le reseau
#    de distribution pour votre premiere annee de souscription"
#
# The marker is "(**)" beside a ristourne and "(*)" on the Off-peak cards,
# the decimal a comma or a dot, the basis TVAC on a residential card and
# HTVA on a professional one, which the caller's VAT resolution handles as
# it does every other figure on the card. The Smart cards of July 2026 word
# it "pendant 12 mois a compter du debut de fourniture", Smart Fixed's as
# "visant votre injection", and add "et disposez d'une puissance de
# raccordement inferieure ou egale a 10 kVA", a condition the entry cannot
# answer: the flow asks for no connection power on the injection regime, so
# the bonus is credited as printed.
#
# Paid on the ristourne's wait. The bonus footnote states its own ("Le bonus
# vous est uniquement accorde apres douze mois ininterrompus d'injection")
# and it equals the ristourne's, fourteen included, on all but a few cards of
# March to May 2025, where one says a year and the other thirteen months.
#
# The October 2026 residential cards say "bonus (**) de 0.53 c EUR/kWh (TVA de
# 6 % incluse) sur le prix unitaire de l'energie injectee", and Smart Flex
# drops the unit there too.
_INJECTION_BONUS_RE = re.compile(
    r"bonus\s*(?:\(\*+\)\s*)?de\s+([\d.,]+)\s*"
    r"(?:c€\s*/\s*kWh|(?=\s*\((?:H?TVA|TVAC)))[^.]{0,200}?"
    r"(?:(?:pour|visant)\s+votre\s+injection|l.[ée]nergie\s+inject[ée]e)",
    re.IGNORECASE,
)


def extract_injection_bonus(text: str) -> float | None:
    """The first-year feed-in bonus in EUR/kWh, or None when the card grants none."""
    match = _INJECTION_BONUS_RE.search(re.sub(r"\s+", " ", text))
    if match is None:
        return None
    return to_float(match.group(1)) / 100.0


# How long the bonus runs. Its footnote said "(**) Le bonus est accorde,
# durant la premiere annee du contrat, des la premiere facture d'acompte" on
# Zen Fixed's October 2026 card and "pendant toute la duree contractuelle"
# from November, as Online Fixed's has from October. That term is the
# one the card opens on: "Votre contrat de fourniture d'electricite 100%
# verte a duree determinee de 3 ans", or "a duree indeterminee". The feed-in
# cards of January 2027 open on "Votre contrat d'injection d'electricite" and
# grant it "a chaque kWh injecte pendant toute la duree du contrat", but the
# professional ones, which keep the first year.
_BONUS_WHOLE_TERM_RE = re.compile(
    r"bonus\s+(?:vous\s+)?est\s+accord[ée]+,?\s+pendant\s+toute\s+la\s+"
    r"dur[ée]e\s+contractuelle"
    r"|Il\s+s.applique\s+[àa]\s+chaque\s+kWh\s+inject[ée]\s+pendant\s+toute\s+la\s+"
    r"dur[ée]e\s+du\s+contrat",
    re.IGNORECASE,
)
_CONTRACT_TERM_RE = re.compile(
    r"Votre\s+contrat\s+d(?:e\s+fourniture|.injection)\b[^.]{0,60}?\s[àa]\s+dur[ée]e\s+"
    r"(?:d[ée]termin[ée]e\s+de\s+(\d+)\s+ans?\b|(ind[ée]termin[ée]e))",
    re.IGNORECASE,
)


def injection_bonus_years(text: str) -> int | None:
    """How many contract years the feed-in bonus is credited over: the term
    the card states where its footnote grants it for the whole contract,
    None for a contract with no end, and one otherwise, or where the card
    states no term."""
    flat = re.sub(r"\s+", " ", text)
    term = _CONTRACT_TERM_RE.search(flat)
    if term is None or not _BONUS_WHOLE_TERM_RE.search(flat):
        return 1
    return int(term.group(1)) if term.group(1) else None


# How long the card makes the household wait. The footnote is "La ristourne
# vous est uniquement accordee apres DOUZE mois ininterrompus de consommation
# ... et octroyee sur la premiere facture de regularisation apres cette
# periode", and four products say "quatorze" instead: Zen Fixed and pro Zen
# Fixed up to September 2026, Smart Flex and pro Smart Flex from June 2025 to
# June 2026. Cards of March to May 2025 say "treize". Spelled out in words
# on every card seen, with digits allowed in case a later one prints them.
_RISTOURNE_MONTHS_WORDS: Final = {
    "six": 6,
    "douze": 12,
    "treize": 13,
    "quatorze": 14,
    "dix-huit": 18,
    "vingt-quatre": 24,
}
_RISTOURNE_MONTHS_RE = re.compile(
    r"ristourne[^.]{0,120}?accord[ée]e?\s+apr[èe]s\s+([\w-]+)\s+mois", re.IGNORECASE
)


def ristourne_wait_months(text: str) -> int:
    """How many uninterrupted months the card grants its ristourne after.

    Twelve unless the card says otherwise (above). The wait is when it is
    PAID; the amount stays measured over the first year, which is a
    different sentence on the same card ("pour votre premiere annee de
    consommation nette").

    An unreadable or unknown figure reads twelve rather than failing the
    fetch: the credit is one invoice line and the rest of the card is a
    year's pricing.
    """
    match = _RISTOURNE_MONTHS_RE.search(re.sub(r"\s+", " ", text))
    if match is None:
        return 12
    word = match.group(1).lower()
    if word.isdigit():
        return int(word)
    return _RISTOURNE_MONTHS_WORDS.get(word, 12)


def ristourne_requires_direct_debit(text: str) -> bool:
    """True when the card grants its whole ristourne only to a direct-debit payer.

    Separate from :func:`extract_ristourne` because it answers a different
    question about the same paragraph: that one reads how much, this one
    reads who gets it. Folding a bool into a dict of euros would widen the
    dict's type for every caller and every field.

    A card stating the supplement is offering the rest a SMALLER credit, not
    none, so the two readings are exclusive and the supplement wins: it is
    the more specific of the two, and a card printing both would be stating
    a reduced amount for the very household this would zero.
    """
    flat = re.sub(r"\s+", " ", text)
    if _RISTOURNE_DIRECT_DEBIT_RE.search(flat):
        return False
    return _RISTOURNE_CONDITIONAL_RE.search(flat) is not None


def _extract_energy_contribution(text: str) -> float:
    """Federal energy contribution; same row as the excise.

    The levy went to zero on 2026-08-01 and was folded into the special
    excise, so the August cards drop the row along with the whole tier
    table. An absent row is the abolished levy, not a layout drift:
    return 0 rather than failing the fetch and taking every Mega contract
    offline.
    """
    match = re.search(
        rf"Consommation entre\s*0\s*et\s*3000\s*kWh{GAP}[\d.,]+{GAP}([\d.,]+)",
        text,
    )
    if match is None:
        return 0.0
    return to_float(match.group(1)) / 100.0


def _extract_connection_fee(text: str) -> float:
    """Wallonia raccordement (`Redevance de raccordement 0,075` c€/kWh).

    Called only for Wallonia, where it is a mandatory charge; raise on a
    miss rather than silently zero it (matching the federal block).
    """
    match = re.search(rf"Redevance de raccordement{GAP}([\d.,]+)", text)
    if match is None:
        raise ExtractorError("Mega: Wallonia connection fee (raccordement) not found")
    return to_float(match.group(1)) / 100.0


_FLANDERS_LABELS = FLUVIUS_CARD_LABELS
# The column heading only the 2024 tables print, in either pypdf layout.
_TRANSPORT_COLUMN_RE = re.compile(r"Transport\s*\(c€/kWh\)")


def _extract_flanders_dsos(text: str) -> dict[str, DsoOverlay]:
    """Flanders Fluvius rows.

    Static cards print 6 numbers per row (digital + classic bundles):
      capacity_digital | dist_digital_normal | dist_digital_excl_night |
      terme_fixe_classic | dist_classic_normal | dist_classic_excl_night

    Dynamic cards up to June 2026 print only the 2 digital-meter numbers;
    from July 2026 they print the static table. Every card surfaces the
    ``Tarif de gestion des données`` fee in a separate ``18.92 €/an`` line
    outside the table.

    Distribution rates already include transport ('incluant déjà les
    coûts de transport'), same convention as Engie/Luminus Flanders.

    The 2024 cards open each row with a "Tous les compteurs" Transport
    column (c€/kWh) ahead of the capacity tariff. It is added to both
    distribution rates, as the later cards print them and Engie's 2024
    card does. Those cards name the areas of that year; only
    the three that kept their name (Antwerpen, Limburg, West) match a
    label, and the rest are left out, as on Engie's 2024 cards.
    """
    data_mgmt = 0.0
    # Both gaps stop at the next label and the fee is read from the start of
    # its digits: run on past the next label, a card of labels was read to
    # its end again from each, and tried from each digit of a long run, the
    # run was read again from every one.
    head = r"Tarif de gestion des données\s*\(€/an"
    data_match = re.search(
        rf"{head}(?:(?!{head})[^)])*\)(?:(?!{head}).)*?(?<!\d)(\d+(?:[.,]\d+)?)\s*€",
        text,
        re.S,
    )
    if data_match:
        data_mgmt = to_float(data_match.group(1))
    # Compensation-regime cards also print a Fluvius "Tarif Prosumer"
    # (EUR/kW/an) table whose per-DSO rate is billed on top of any supplier
    # forfait by _compute_prosumer. The distribution table below uses the same
    # "label then value" layout, so scope the match to the "Tarif Prosumer"
    # block (bounded by its footnote) to avoid picking up a distribution rate.
    # Dynamic cards up to June 2026 omit the table, so a miss is legitimate.
    prosumer_by_key: dict[str, float] = {}
    prosumer_block = re.search(r"Tarif Prosumer\b.*?(?=\*\s*Le\b|\Z)", text, re.S)
    if prosumer_block:
        block = prosumer_block.group(0)
        for label, key in _FLANDERS_LABELS.items():
            pmatch = re.search(rf"{re.escape(label)}{GAP}(\d+[.,]\d+)", block)
            if pmatch:
                prosumer_by_key[key] = to_float(pmatch.group(1))
    transport_first = _TRANSPORT_COLUMN_RE.search(text) is not None
    lead = rf"(?P<transport>[\d.,]+){GAP}" if transport_first else ""
    out: dict[str, DsoOverlay] = {}
    for label, key in _FLANDERS_LABELS.items():
        match = re.search(
            rf"{re.escape(label)}{GAP}{lead}(?P<capacity>[\d.,]+){GAP}"
            rf"(?P<normal>[\d.,]+)(?:{GAP}(?P<night>[\d.,]+))?",
            text,
            re.IGNORECASE,
        )
        if not match:
            continue
        transport = to_float(match["transport"]) if transport_first else 0.0
        capacity = to_float(match["capacity"])
        dist_normal = to_float(match["normal"]) + transport
        # Static cards print a third digital column, the exclusive-night
        # distribution rate (lower than normal); dynamic cards up to June
        # 2026 stop at two, so capture it optionally and only set it when
        # present.
        excl = match["night"]
        out[key] = DsoOverlay(
            distribution_single=dist_normal / 100.0,
            distribution_exclusive_night=(
                (to_float(excl) + transport) / 100.0 if excl else None
            ),
            transport=0.0,
            data_management_per_year=data_mgmt,
            capacity_eur_per_kw_year=capacity,
            prosumer_eur_per_kva_year=prosumer_by_key.get(key),
        )
    return out


_WALLONIA_LABELS: dict[str, str] = {
    "AIEG": DSO_AIEG,
    "AIESH": DSO_AIESH,
    "ORES (Brabant wallon)": DSO_ORES,
    "RESA": DSO_RESA,
    "Régie de Wavre": DSO_REW,
}


def _extract_wallonia_dsos(text: str) -> dict[str, DsoOverlay]:
    """Wallonia rows, vertical extraction.

    Layout (9 numbers per row):
      mono | jour | nuit | excl_nuit | terme_fixe (€/an) |
      PIC | MEDIUM | ECO | transport (c€/kWh)

    A card where no row of this layout reads is read as the one printed
    before the Impact bands (``_wallonia_2025_rows``).
    """
    # Mega lists prosumer rates in a separate small table further down.
    prosumer_by_key: dict[str, float] = {}
    prosumer_block = re.search(
        rf"Tarif Prosumer{GAP}\(€/kW/an\).+?(?=\(3\)|$)", text, re.S
    )
    if prosumer_block:
        prosumer_text = prosumer_block.group(0)
        for label, key in _WALLONIA_LABELS.items():
            match = re.search(
                rf"{re.escape(label)}{GAP}([\d.,]+)",
                prosumer_text,
                re.IGNORECASE,
            )
            if match:
                prosumer_by_key[key] = to_float(match.group(1))
    out: dict[str, DsoOverlay] = {}
    for label, key in _WALLONIA_LABELS.items():
        match = re.search(
            rf"{re.escape(label)}" + rf"{GAP}([\d.,]+)" * 9,
            text,
            re.IGNORECASE,
        )
        if not match:
            continue
        mono = to_float(match.group(1))
        peak = to_float(match.group(2))
        offpeak = to_float(match.group(3))
        excl_night = to_float(match.group(4))
        terme_fixe = to_float(match.group(5))
        pic = to_float(match.group(6))
        medium = to_float(match.group(7))
        eco = to_float(match.group(8))
        transport = to_float(match.group(9))
        out[key] = walloon_dso_overlay(
            mono=mono,
            peak=peak,
            offpeak=offpeak,
            excl_night=excl_night,
            pic=pic,
            medium=medium,
            eco=eco,
            transport=transport,
            terme_fixe=terme_fixe,
            prosumer=prosumer_by_key.get(key),
        )
    return out or _wallonia_2025_rows(text, prosumer_by_key)


def _wallonia_2025_rows(
    text: str, prosumer_by_key: dict[str, float]
) -> dict[str, DsoOverlay]:
    """The Walloon rows of a card from before the Impact bands.

    The cards up to December 2025 print six figures, one to a line after the
    row's label, under "Mono-horaire | Jour | Nuit | Exclusif nuit (c€/kWh) |
    Transport (c€/kWh) | Terme fixe (€/an)", and the prosumer tariff in a
    table of its own as the 2026 cards do. AIEG on the November 2025 card,
    9.46 9.56 7.65 6.99 2.98 19.08, is Eneco's row of that month, its 7,00
    rounded. The sixth figure has to be the row's last, so a longer row is
    never read as its first six.
    """
    out: dict[str, DsoOverlay] = {}
    for label, key in _WALLONIA_LABELS.items():
        match = re.search(
            rf"{re.escape(label)}" + rf"{GAP}([\d.,]+)" * 6 + r"(?![\d.,])(?!\s*\d)",
            text,
            re.IGNORECASE,
        )
        if match is None:
            continue
        mono, peak, offpeak, excl_night, transport, terme_fixe = (
            to_float(value) for value in match.groups()
        )
        out[key] = walloon_dso_overlay(
            mono=mono,
            peak=peak,
            offpeak=offpeak,
            excl_night=excl_night,
            transport=transport,
            terme_fixe=terme_fixe,
            prosumer=prosumer_by_key.get(key),
        )
    return out


def _extract_brussels_dsos(text: str) -> dict[str, DsoOverlay]:
    """Brussels Sibelga, 8-number row.

    Layout: mono | jour | nuit | excl_nuit | transport |
            mesure_comptage (€/an) | terme_fixe_<=13kVA (€/an) |
            terme_fixe_>13kVA (€/an)
    """
    match = re.search(
        "Sibelga" + rf"{GAP}([\d.,]+)" * 8,
        text,
    )
    if not match:
        return {}
    mono = to_float(match.group(1))
    peak = to_float(match.group(2))
    offpeak = to_float(match.group(3))
    excl_night = to_float(match.group(4))
    transport = to_float(match.group(5))
    mesure = to_float(match.group(6))
    # A Brussels connection is billed both the metering fee (mesure_comptage)
    # and the Sibelga power term for its band. Brussels has no separate
    # capacity charge (capacity is Flanders-only), so fold both flat annual
    # euros into data_management_per_year for the <=13kVA band, and carry the
    # >13kVA one (group 8) beside it: a 3x400 V / 25 A house is 17,3 kVA, so
    # the larger band is residential too.
    fixed_term_le13 = to_float(match.group(7))
    fixed_term_above = to_float(match.group(8))
    return {
        DSO_SIBELGA: brussels_sibelga_overlay(
            mono=mono,
            peak=peak,
            offpeak=offpeak,
            excl_night=excl_night,
            transport=transport,
            data_management_per_year=mesure + fixed_term_le13,
            power_term_above_13kva=mesure + fixed_term_above,
            osp_by_tier=_yearly_osp(parse_brussels_osp(text)),
        )
    }


# About half the smallest yearly 1,44 to 6 kVA OSP fee a Brussels card has
# printed (11,88), and almost six times the largest monthly one (1,05).
_OSP_MONTHLY_FLOOR: Final = 6.0


def _yearly_osp(tiers: dict[str, float] | None) -> dict[str, float] | None:
    """The Brugel OSP tiers as the yearly fees they are.

    Mega headed the table "(€/mois)" on its cards up to June 2024 and
    "(€/an)" from July 2024, but only those up to February 2024 print monthly
    figures under it (0,95 to 1,05 for the 1,44 to 6 kVA tier); from March to
    June 2024 the monthly heading tops the yearly ones (12,59, as Engie
    printed in March). The heading cannot tell them apart, the size can: that
    tier has come to 11,40 to 13,36 a year on every Brussels card since
    October 2023, and about 1 a month, so a figure under the floor is
    monthly and every tier is taken twelve times. A zero is no monthly fee:
    no card has printed one there, and read as one it would take every
    other tier twelve times.
    """
    if tiers is None:
        return None
    le6 = tiers.get(CONNECTION_KVA_TIER_LE6)
    if le6 is None or not 0.0 < le6 < _OSP_MONTHLY_FLOOR:
        return tiers
    return {tier: round(value * 12.0, 2) for tier, value in tiers.items()}
