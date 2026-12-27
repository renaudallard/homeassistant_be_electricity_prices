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

"""Mega card parsers: the energy leg, the injection leg and the card's dates.

Split out of ``mega.py``, which was the largest module in the package. These
are the parsers that read a Mega tariff card's own product figures: the
formula coefficients, the realized-rate sentence, the per-meter rates, the
yearly fee, the publication month and the validity date. The grid and levy
overlays live in ``_mega_overlays.py``; ``mega.py`` keeps the URL resolution,
the archive and ``parse_snapshot``, which calls into both.

The split changed no behaviour. The settled legs a closed month takes off
the card after it (``_settled_energy``, ``_settled_injection``) live here
too, beside the sentence they read.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import Any

from ._parse import GAP, SIGN_CHARS, parse_sign, stated_unit, to_float
from ._pdf import (
    FR_MONTHS,
    vat_multiplier,
)
from ._rates import (
    DynamicRates,
    EnergyRates,
    FixedRates,
    ImpactRates,
    InjectionRates,
    RlpBlend,
    TariffKind,
    VariableRates,
)
from ._validity import end_of_month
from .base import ExtractorError

# Mega prints two distinct formulas in every Dynamic PDF:
#   - Consumption: "...la formule tarifaire suivante : Day Ahead ... * X + Y c€/kWh"
#     (HTVA, though the line does not say so; spot is in c€/kWh and the
#     result is in c€/kWh)
#   - Injection:   "...la formule suivante (HTVA) : Day Ahead ... * X - Y c€/kWh"
#     (HTVA but injection is VAT-exempt residential, so no scaling needed)
_FORMULA_TAIL = (
    r"Day[ -]Ahead [Ee][Pp][Ee][Xx]\s*[Ss][Pp][Oo][Tt](?:\s*Belgium)?\s*\*\s*"
    # Accept dot or comma decimals for the factor and base: pypdf already
    # extracts the energy table on these cards with dot decimals, so a
    # re-render of the formula as "* 1.05 + 1.35" must not dead-end the
    # Dynamic snapshot. to_float normalises either separator.
    rf"([\d.,]+)\s*([{SIGN_CHARS}])\s*([\d.,]+)\s*c€/kWh"
)
# The gap to the formula stops at the next sentence that opens one: a card of
# those sentences with no formula after them was read to its end from each.
_CONSUMPTION_FORMULA_RE = re.compile(
    r"formule\s+tarifaire suivante(?:(?!formule\s+tarifaire suivante)[^*])+?"
    + _FORMULA_TAIL,
    re.S,
)
_INJECTION_FORMULA_RE = re.compile(
    r"formule suivante\s*\(HTVA\)(?:(?!formule suivante)[^*])+?" + _FORMULA_TAIL,
    re.S,
)


# The Day Ahead both formulas multiply is stated once, after them: "la
# dernière valeur connue du paramètre pour le mois précédent (le 31/10 entre
# 23h45 et 24h) est la suivante (en c€/kWh): 23.226", in c€/kWh on every card
# since July 2025, the first archived. It ends 444 to 819 characters after
# the consumption factor and 1215 to 2308 after the feed-in one, which the
# card prints first, a distance that has moved by 500 from one month to the
# next. The sentence is the only one on the card stating a unit in brackets,
# so the reach can be wide.
_INDEX_UNIT_RE = re.compile(
    r"valeur\s+connue\s+du\s+param[eè]tre\s+pour\s+le\s+mois\s+pr[ée]c[ée]dent"
    r"\s*\([^()]{0,40}\)\s*est\s+la\s+suivante\s*\(en\s+([^()]{0,20})\)"
)
_INDEX_UNIT = "c€/kWh"
_INDEX_UNIT_REACH = 3500


def _index_unit(text: str, formula: re.Match[str]) -> str | None:
    """The unit the card states the Day Ahead in, behind ``formula``."""
    return stated_unit(text, _INDEX_UNIT_RE, formula.span(1), after=_INDEX_UNIT_REACH)


def _parse_formula(match: re.Match[str] | None) -> tuple[float, float] | None:
    if match is None:
        return None
    factor = to_float(match.group(1))
    base_cents = parse_sign(match.group(2)) * to_float(match.group(3))
    return factor, base_cents / 100.0


# Variable (Flex) cards print the indexation as prose (HTVA), e.g.
# "Compteur mono-horaire : Epex * 1,1095 + 3,6 c€/kWh". Unlike the dynamic
# formula this is ex-VAT, so it is grossed by the card's VAT below. Epex is in
# c€/kWh (same as the dynamic formula) so the factor maps directly to spot in
# EUR/kWh with no /MWh unit conversion.
#
# The unit ends each pattern and scales the base. Every formula says c€/kWh
# but one, the off-peak one of the Cosy Flex cards in Flanders since August 2026,
# "Epex * 0,999 + 3,35 €/kWh", the c dropped. A formula really restated in
# EUR/kWh would print the same unit and read a hundred times low as cents, so
# :func:`_cents_base` reads the misprint only on a base no such formula could
# have. The labels are matched in any case, the unit as the cards print it.
_FORMULA_UNIT = r"((?-i:c?€/kWh))"
# The index, which the cards up to December 2023 call Belpex.
_INDEX = r"(?:Epex|Belpex)"
# The page footer, "Sources d'énergie pour : ... www.mega.be", which falls in
# the middle of the sentence on some cards.
_FOOTER = r"(?:Sources\s+d.énergie(?:(?!www\.mega\.be)[^€]){0,450}www\.mega\.be\s*)?"
# Online Flex states one formula for every meter up to February 2024: "La
# formule tarifaire est la suivante (HTVA) : Epex * 1,15 + 2,15 c€/kWh".
_VARIABLE_MONO_FORMULA_RE = re.compile(
    r"(?:Compteur mono-horaire|formule tarifaire est la suivante \(HTVA\))"
    rf"\s*:\s*{_INDEX}\s*\*\s*([\d.,]+)\s*"
    rf"([{SIGN_CHARS}])\s*([\d.,]+)\s*{_FORMULA_UNIT}",
    re.IGNORECASE,
)
# The same sentence continues with the bi-hourly bands, which carry their own
# factors: "bi-horaire heures pleines : Epex * 1,3275 + 3,6 c€/kWh" and
# "heures creuses : Epex * 0,94 + 3,6 c€/kWh" against the mono 1,1095. Up to
# August 2025 the cards name them "Compteur bi-horaire - Jour :" and "- Nuit :".
_VARIABLE_BAND_FORMULA_RES: dict[str, re.Pattern[str]] = {
    "peak": re.compile(
        rf"(?:heures\s+pleines|bi-horaire\s*-\s*Jour)\s*:\s*{_FOOTER}{_INDEX}\s*\*\s*([\d.,]+)\s*"
        rf"([{SIGN_CHARS}])\s*([\d.,]+)\s*{_FORMULA_UNIT}",
        re.IGNORECASE,
    ),
    "offpeak": re.compile(
        rf"(?:heures\s+creuses|bi-horaire\s*-\s*Nuit)\s*:\s*{_FOOTER}{_INDEX}\s*\*\s*([\d.,]+)\s*"
        rf"([{SIGN_CHARS}])\s*([\d.,]+)\s*{_FORMULA_UNIT}",
        re.IGNORECASE,
    ),
    # And the dedicated night circuit, a FOURTH formula in the same sentence:
    # "Compteur exclusif nuit : Epex * 0,94 + 3,6 c€/kWh". It coincides with
    # the off-peak pair on this card generation and is still parsed on its own
    # key: they are separate contractual formulas and Mega can move one
    # without the other.
    #
    # It is last in the sentence, and on the Smart Flex cards of Flanders for
    # September 2025 and of Wallonia for February to June 2026 the footer
    # falls between its base and its unit, 333 to 350 characters of it, as it
    # does before the day formula of the professional ones of December 2024 to
    # March 2025. The unit is
    # required all the same, past that footer or right after the base, where
    # every other card prints it.
    "exclusive_night": re.compile(
        rf"exclusif\s+nuit\s*:\s*{_INDEX}\s*\*\s*([\d.,]+)\s*"
        rf"([{SIGN_CHARS}])\s*([\d.,]+)\s*" + _FOOTER + _FORMULA_UNIT,
        re.IGNORECASE,
    ),
}

# The bases of the sentence run from 0,85 to 3,6 c€/kWh on every card since
# January 2024, so the same bases restated in EUR/kWh would print 0,0085 to
# 0,036. A figure of 0,5 or more stated in €/kWh, half a euro on every kWh
# before the index, is the misprinted cents.
_MISPRINTED_CENTS = 0.5


def _cents_base(match: re.Match[str]) -> float | None:
    """The signed base in c€/kWh of a formula of the variable sentence, or
    None for one in a unit the cards have not used: "€/kWh" on a base it
    could really be in."""
    base = to_float(match.group(3))
    if match.group(4) != "c€/kWh" and base < _MISPRINTED_CENTS:
        return None
    return parse_sign(match.group(2)) * base


def _impact_band_formula_re(band: str) -> re.Pattern[str]:
    """Per-band Impact formula matcher.

    Case-insensitive on the label because the card mixes "Tarif ECO" with a
    lower-case "tarif PIC" in the same sentence.
    """
    return re.compile(
        rf"tarif\s+{band}\s*:\s*Epex\s*\*\s*([\d.,]+)\s*"
        rf"([{SIGN_CHARS}])\s*([\d.,]+)\s*c€/kWh",
        re.IGNORECASE,
    )


_IMPACT_BAND_RES = {
    band: _impact_band_formula_re(band) for band in ("pic", "medium", "eco")
}


# "ponderee par le RLP (publie par Synergrid)". Accents survive the text
# layer inconsistently and the line wraps, so tolerate both spellings and any
# run of whitespace.
_RLP_CLAUSE_RE = re.compile(
    r"pond[\u00e9e]r[\u00e9e]e?\s+par\s+le\s+RLP", re.IGNORECASE
)


# Mega's index weights every DSO column of the Synergrid workbook alike. The
# columns blend reproduces the rates Mega settled January to September 2026
# at to within 0,03 c/kWh on every RLP-indexed variable card, in each month
# whose card kept the coefficients of the month before; the distinct blend,
# Eneco's, ran up to 0,25 c/kWh under in those same months.
_RLP_BLEND: RlpBlend = "columns"


def _rlp_indexed(text: str) -> bool:
    """Whether the card says its monthly index is weighted by the RLP profile.

    Read from the card rather than assumed per product: Mega prints the clause
    on its variable residential and professional cards and drops it on the SME
    ones, and a product that stops printing it should go back to the plain
    mean without an edit here.
    """
    return bool(_RLP_CLAUSE_RE.search(re.sub(r"\s+", " ", text)))


def _variable_cohort_coefficients(
    text: str, *, professional: bool = False
) -> tuple[float | None, float | None]:
    """Numeric coefficients of the variable indexation formula, or
    ``(None, None)``.

    On a residential card the numbers are baked to the TVAC EUR/kWh basis the
    snapshot carries (``vat_rate`` 0). A professional card is published Hors
    TVA and its snapshot carries ``vat_rate`` 0,21, so its coefficients stay
    ex-VAT and the entry's own VAT preference resolves them later.

    That distinction has to be explicit. ``vat_multiplier`` falls back to the
    residential 1,06 when its pattern misses, and a professional card never
    prints "TVA N% incluse" (it prints "Hors TVA"), so the shared call baked
    6% into an ex-VAT formula and inflated a pro entry's whole energy leg.

    The formula line names the index "Epex" and nothing more, but the card
    does say which Epex elsewhere: a paragraph of its own reads "Le prix de
    l'electricite variable est indexe mensuellement selon la formule
    tarifaire. Il est base sur la moyenne des valeurs quart-horaires Day-Ahead
    EPEX SPOT Belgium, ponderee par le RLP (publie par Synergrid), sur le mois
    de fourniture." The INJECTION formula, a paragraph away, says "ponderee par
    le SPP" and writes "Epex SPP". So the pair is RLP for offtake and SPP for
    feed-in, which is what the two profiles are for, and the silence on the
    formula line is shorthand rather than a plain mean.

    Reading it as a plain mean billed 2,4 to 7,6 percent under the index Mega
    settles at, about 21 EUR a year at 3500 kWh. :func:`_rlp_indexed` reads the
    clause from the card, so a product that drops it, as the SME cards do,
    keeps the plain mean.
    """
    match = _VARIABLE_MONO_FORMULA_RE.search(re.sub(r"\s+", " ", text))
    base = None if match is None else _cents_base(match)
    if match is None or base is None:
        return None, None
    vat_mult = _cohort_vat_multiplier(text, professional=professional)
    return to_float(match.group(1)) * vat_mult, base * vat_mult / 100.0


# The residential rate as the cards state it: "(TVA de 6% incluse)" beside the
# ristourne and "TVAC (6%)" beside the welcome credit. The pattern read here
# before took "TVA 6% incluse" only, which no 2026 card prints, so every
# residential formula was grossed by vat_multiplier's default instead.
_VAT_PATTERNS = (
    re.compile(r"TVA\s*(?:de\s*)?(\d+)\s*%\s*incluse", re.I),
    re.compile(r"TVAC\s*\((\d+)\s*%\)", re.I),
)


def _cohort_vat_multiplier(text: str, *, professional: bool) -> float:
    """Basis multiplier for a cohort formula: 1 ex-VAT, the card's rate else."""
    if professional:
        return 1.0
    return vat_multiplier(text, *_VAT_PATTERNS)


def _variable_band_coefficients(
    text: str, *, professional: bool = False
) -> dict[str, tuple[float, float]]:
    """Per-band coefficients of the variable indexation formula.

    Mega prints one formula per meter in the same sentence as the mono one,
    and the bands differ by a fifth: mono ``Epex x 1,1095 + 3,6``, peak
    ``x 1,3275 + 3,6``, off-peak ``x 0,94 + 3,6``, and a dedicated night
    circuit ``x 0,94 + 3,6``. A signing cohort on a bi-hourly meter was
    re-priced onto the mono pair for every hour, which over-charges its peak
    hours and under-charges its off-peak ones; a night circuit was billed the
    mono pair all day, 12 to 14% high on the meter that draws the volume.

    Same basis conversion as the mono formula. Empty for a card that prints a
    single formula, and the mono pair then applies to every meter.
    """
    flat = re.sub(r"\s+", " ", text)
    vat_mult = _cohort_vat_multiplier(text, professional=professional)
    out: dict[str, tuple[float, float]] = {}
    for band, pattern in _VARIABLE_BAND_FORMULA_RES.items():
        match = pattern.search(flat)
        base = None if match is None else _cents_base(match)
        if match is None or base is None:
            continue
        out[band] = (to_float(match.group(1)) * vat_mult, base * vat_mult / 100.0)
    return out


def _impact_band_coefficients(
    text: str, *, professional: bool = False
) -> dict[str, float | None]:
    """Per-band coefficients of the Impact indexation formulas.

    Same basis conversion as :func:`_variable_cohort_coefficients`, and for
    the same reason: the formula block is printed Hors TVA in c€/kWh while a
    residential card's resolved band rates are TVAC EUR/kWh. Verified against
    the real Walloon card, where inverting all three bands on the TVAC
    reading yields one consistent Epex (8,47 c€/kWh) while the ex-VAT reading
    does not.

    Missing or unparseable bands come back ``None`` individually, so a card
    that prints only some of them still contributes what it has.
    """
    flat = re.sub(r"\s+", " ", text)
    vat_mult = 1.0 if professional else vat_multiplier(text, *_VAT_PATTERNS)
    out: dict[str, float | None] = {}
    for band, pattern in _IMPACT_BAND_RES.items():
        match = pattern.search(flat)
        if match is None:
            out[f"{band}_factor"] = None
            out[f"{band}_base"] = None
            continue
        out[f"{band}_factor"] = to_float(match.group(1)) * vat_mult
        out[f"{band}_base"] = (
            parse_sign(match.group(2)) * to_float(match.group(3)) * vat_mult / 100.0
        )
    return out


def _extract_energy(
    text: str, kind: TariffKind, *, professional: bool = False
) -> EnergyRates:
    yearly_fee = _extract_yearly_fee(text)
    if kind == "dynamic":
        match = _CONSUMPTION_FORMULA_RE.search(text)
        consumption = _parse_formula(match)
        if match is None or consumption is None:
            raise ExtractorError("could not parse Mega dynamic consumption formula")
        unit = _index_unit(text, match)
        if unit != _INDEX_UNIT:
            # The factor is used as printed only because the Day Ahead is in
            # c€/kWh, so a card stating another unit is refused.
            raise ExtractorError(
                f"Mega dynamic index in {unit or 'no stated unit'}, not {_INDEX_UNIT}"
            )
        # The formula is printed excluding VAT, like the variable and Impact
        # ones on the same cards: the residential card's table prices it at the
        # year's forecast and adds 6% (15,827 c/kWh at 145,02 EUR/MWh, printed
        # 16,78 in October 2026), and the professional card, priced Hors TVA,
        # prints the same formula and a table exactly 1,06 lower. Spot is in
        # c/kWh on the formula line, so `factor` maps EUR/kWh-spot to
        # EUR/kWh-energy as it stands; a residential card is grossed by its
        # stated rate onto the TVAC basis its snapshot carries.
        vat_mult = _cohort_vat_multiplier(text, professional=professional)
        factor, base = consumption
        return DynamicRates(
            factor=factor * vat_mult,
            base=base * vat_mult,
            yearly_fixed_fee=yearly_fee,
        )

    # A variable / Impact card's headline table is a 12-month forward
    # simulation; the rates it actually bills are printed below it as "les
    # derniers prix constates et utilises pour le calcul de votre facture de
    # regularisation". Prefer those, and fall back to the table on a card
    # that carries no such sentence.
    realized = _realized_rates(text) if kind in ("variable", "tou_impact") else {}

    if kind == "tou_impact":
        pic = realized.get("pic") or _extract_impact_tier(text, "PIC")
        medium = realized.get("medium") or _extract_impact_tier(text, "MEDIUM")
        eco = realized.get("eco") or _extract_impact_tier(text, "ECO")
        if pic is None or medium is None or eco is None:
            raise ExtractorError("could not parse Mega Off-peak Impact energy block")
        formula_match = re.search(
            r"La formule tarifaire est la suivante"
            r"(?:(?!La formule tarifaire)(?:[^\s.]|\s++))+?(?=\s*Cette formule)",
            text,
            re.S | re.I,
        )
        formula = (
            re.sub(r"\s+", " ", formula_match.group(0)).strip()
            if formula_match
            else None
        )
        coefficients = _impact_band_coefficients(text, professional=professional)
        return ImpactRates(
            pic=pic,
            medium=medium,
            eco=eco,
            yearly_fixed_fee=yearly_fee,
            formula=formula,
            # All three bands or none. The re-priced leg prices each band off
            # its own pair, and a partial set would leave the engine falling
            # back to the PIC formula for the two it could not read: the
            # dearest band applied to the cheapest hours.
            month_indexed=all(
                coefficients[f"{band}_factor"] is not None
                for band in ("pic", "medium", "eco")
            ),
            # The same "ponderee par le RLP" paragraph as the variable cards.
            rlp_indexed=_rlp_indexed(text),
            rlp_blend=_RLP_BLEND,
            pic_factor=coefficients["pic_factor"],
            pic_base=coefficients["pic_base"],
            medium_factor=coefficients["medium_factor"],
            medium_base=coefficients["medium_base"],
            eco_factor=coefficients["eco_factor"],
            eco_base=coefficients["eco_base"],
        )

    mono = _extract_meter_value(text, "Compteur mono-horaire")
    peak = _extract_meter_value(text, "Tarif jour")
    offpeak = _extract_meter_value(text, "Tarif nuit")
    excl_night = _extract_meter_value(text, "Exclusif nuit")
    if not mono:  # or 0, as on Zen Fixed's January 2026 draft
        raise ExtractorError(f"could not parse Mega {kind} energy block")
    impact_pair = bool(_IMPACT_PAIR_RE.search(text))
    if kind == "fixed":
        return FixedRates(
            single=mono,
            peak=peak,
            offpeak=offpeak,
            exclusive_night=excl_night,
            yearly_fixed_fee=yearly_fee,
            day_night_under_impact=impact_pair,
        )
    f_factor, f_base = _variable_cohort_coefficients(text, professional=professional)
    bands = _variable_band_coefficients(text, professional=professional)
    ceiling = _energy_price_ceiling(text)
    return VariableRates(
        current=realized.get("mono", mono),
        peak=realized.get("peak", peak),
        offpeak=realized.get("offpeak", offpeak),
        exclusive_night=realized.get("exclusive_night", excl_night),
        yearly_fixed_fee=yearly_fee,
        # The card prints the formula and, beside it, the rates it settled the
        # PREVIOUS month at; the flag is what re-prices the delivery month off
        # the formula instead of billing that figure. The bands below are
        # optional and fall back to the mono pair, so the mono coefficients
        # alone decide.
        month_indexed=f_factor is not None,
        rlp_indexed=_rlp_indexed(text),
        rlp_blend=_RLP_BLEND,
        formula_factor=f_factor,
        formula_base=f_base,
        formula_factor_peak=bands.get("peak", (None, None))[0],
        formula_base_peak=bands.get("peak", (None, None))[1],
        formula_factor_offpeak=bands.get("offpeak", (None, None))[0],
        formula_base_offpeak=bands.get("offpeak", (None, None))[1],
        formula_factor_exclusive_night=bands.get("exclusive_night", (None, None))[0],
        formula_base_exclusive_night=bands.get("exclusive_night", (None, None))[1],
        ceiling_single=ceiling.get("mono"),
        ceiling_peak=ceiling.get("peak"),
        ceiling_offpeak=ceiling.get("offpeak"),
        ceiling_exclusive_night=ceiling.get("exclusive_night"),
        day_night_under_impact=impact_pair,
    )


# Every Walloon fixed and variable card since mid 2025 says how an Impact
# connection is billed: "Si vous optez pour la structure tarifaire incitative
# a trois niveaux (eco / medium / pic) ... et qu'aucun prix d'energie
# specifique n'est prevu dans votre contrat pour ces tranches horaires, vos
# consommations seront facturees comme suit : - plages "medium" et "pic":
# tarif bi-horaire heures pleines ; - plage "eco" : tarif bi-horaire heures
# creuses." See FixedRates.day_night_under_impact. Read on the words alone,
# since quotes, colons and dashes sit between them and a page footer can
# split the sentence ahead of the rule. Off-peak Impact prints its own band
# prices and words its sentence otherwise.
_IMPACT_PAIR_RE = re.compile(
    r"plages\W+medium\W+et\W+pic\W+tarif\W+bi\W*horaire\W+heures\W+pleines"
    r"\W+plage\W+[ée]co\W+tarif\W+bi\W*horaire\W+heures\W+creuses",
    re.IGNORECASE,
)


# The word holding "limit" is read from its own start and taken whole, and
# the bracket stops at the next "limit": tried from each "limit" of a long
# word, or run on to the bracket a later sentence closes, each read its run
# again from every place in it. The sentence is read with its blanks
# collapsed, so no run of them is longer than one.
_CEILING_RE = re.compile(
    r"\b(?>\w*?limit)\w++\s+[\u00e0a]\s+un plafond de\s*:?\s*"
    r"\((?:(?!limit)[^)])*\)\s*"
    r"Compteur\s+mono-horaire\s*:\s*(?P<mono>\d+[.,]\d+)\s*;\s*"
    r"Jour\s*:\s*(?P<peak>\d+[.,]\d+)\s*;\s*"
    r"Nuit\s*:\s*(?P<offpeak>\d+[.,]\d+)\s*;\s*"
    r"Exclusif\s+nuit\s*:\s*(?P<exclusive_night>\d+[.,]\d+)",
    re.IGNORECASE,
)


def _energy_price_ceiling(text: str) -> dict[str, float]:
    """Per-meter ceiling on the energy component, in EUR/kWh.

    Mega Cap was the one product that capped what the commodity can cost: "la
    composante energie facturee est limitee a un plafond de ... vous payez le
    minimum entre les prix variables mensuels et ce plafond", guaranteed a
    year from the start of supply. It was retired in September 2026; this
    keys off the sentence rather than off the product, so it stays and costs
    nothing until a card prints one again. The card prints the four meter
    columns on
    the same basis as its rates, TVAC on the residential edition and HTVA on
    the professional one, so nothing here has to know which it is reading.

    Empty for every other card, which prints no such sentence.
    """
    match = _CEILING_RE.search(" ".join(text.split()))
    if match is None:
        return {}
    return {
        name: to_float(value) / 100.0
        for name, value in match.groupdict().items()
        if value is not None
    }


def _realized_rates(text: str) -> dict[str, float]:
    """The rates Mega says it actually bills, in EUR/kWh.

    On a variable or Off-peak Impact card the headline table is a forward
    simulation, and the card says so: "Les prix affiches dans le tableau
    ci-dessus et utilises pour realiser une simulation tarifaire sont calcules
    sur base d'une prevision des prix de l'energie pour une livraison les 12
    prochains mois." The billed figures are in the sentence after it, "Les
    derniers prix constates et utilises pour le calcul de votre facture de
    regularisation pour le mois de <month>", printed in c€/kWh.

    Two label sets, one per product family:
      variable      Compteur mono-horaire / Jour / Nuit / Exclusif nuit
      Off-peak Imp. tarif ECO / tarif MEDIUM / tarif PIC
    both followed by Injection. Returns whatever it finds keyed by
    mono / peak / offpeak / exclusive_night / eco / medium / pic / injection;
    an empty mapping means the sentence is absent (a fixed card, or a layout
    change) and the caller keeps the table.

    The text layer wraps mid-word, so every label tolerates internal
    whitespace and soft hyphens.
    """
    # The gap between the two anchors must tolerate a colon. On a card where
    # the sentence straddles a page break the extractor splices the page
    # footer into it, and that footer is full of colons ("Sources d'energie
    # pour :", "votre produit :", "(telles qu'approuvees par la CWaPE) :").
    # A [^:]* gap then fails to match and the whole override quietly no-ops
    # for that month, so one month of a year-to-date walk sits on the
    # simulation table while its neighbours use the realized rates. Both
    # anchors are specific enough that a non-greedy bounded gap is safe.
    #
    # The bound was 400, which the Walloon Smart Flex card published in July
    # 2026 overran: its spliced footer puts 543 characters between the
    # anchors, so it silently fell back to the simulation table and billed
    # June on a forecast, 0,1593 against the 0,17990 that month settled at,
    # 11,5% low. That card is the only one of the 149 carrying both anchors
    # that runs past 400, and the next longest gap is 190, so 1200 leaves
    # better than twice the headroom while staying far short of the next
    # occurrence of either anchor on any archived card.
    block = re.search(
        r"derniers prix constat.{0,1200}?sont les suivants \(c€/kWh\)\s*:(.{0,400})",
        text,
        re.S | re.I,
    )
    if block is None:
        return {}
    body = re.sub(r"-\s*\n\s*", "", block.group(1))
    body = re.sub(r"\s+", " ", body)
    labels = (
        ("mono", r"Compteur mono-?horaire"),
        ("peak", r"Jour"),
        ("offpeak", r"Nuit"),
        ("exclusive_night", r"Exclusif nuit"),
        ("eco", r"tarif ECO"),
        ("medium", r"tarif MEDIUM"),
        ("pic", r"tarif PIC"),
        ("injection", r"Injection"),
    )
    out: dict[str, float] = {}
    for key, label in labels:
        # "Nuit" also matches inside "Exclusif nuit", so require the label to
        # start the item: after the colon-separated list separator or the
        # start of the block.
        # Match the digits exactly, never a trailing sentence period: the
        # list ends "Injection : 2.32." and a greedy [\d.,]+ ate the stop.
        # A leading minus is part of the value: the May 2026 cards print
        # "Injection : -0.32", a month the customer PAYS to inject. Without
        # it the key went missing and the caller fell back to the 12-month
        # simulation table, crediting +2,42 c€/kWh against a billed -0,32,
        # the wrong sign, 82 EUR out over 3000 kWh injected. The soft-hyphen
        # join above has already run, so a minus left here is a real one.
        # The value needs a right-hand boundary as well. Without one the
        # pattern takes the first well-formed PREFIX of a malformed token, and
        # the June 2026 Flanders cards collide two runs in the text layer:
        # "Compteur mono- horaire : 16.76.38". That yielded mono = 16,76,
        # which is the Jour value, so mono == peak while offpeak was 14,20, a
        # combination the card cannot print. Refusing the token drops the key.
        # On the live path the caller then falls back to the headline table,
        # and on the archive path it re-prices the band from the ones the
        # sentence does state (_with_unstated_bands); taking a prefix
        # that belongs to another row is neither. A trailing
        # sentence period still has to pass ("Injection : 2.32."), so the
        # boundary rejects only a further DIGIT or a decimal group.
        # Two slips are read: "11;42" (pro Smart Flex, May 2025) and
        # "Injection -0,35 : ." (Cosy Flex, September 2025).
        m = re.search(
            rf"(?:^|[;:,])\s*{label}\s*:?\s*(-?\d+(?:[.,;]\d+)?)(?!\d|[.,;]\d)",
            body,
            re.I,
        )
        if m is not None:
            out[key] = to_float(m.group(1).replace(";", ",")) / 100.0
    return out


# The coefficient pair each settled band is the formula of, per leg kind.
_BAND_COEFFICIENTS: dict[type, dict[str, tuple[str, str]]] = {
    VariableRates: {
        "mono": ("formula_factor", "formula_base"),
        "peak": ("formula_factor_peak", "formula_base_peak"),
        "offpeak": ("formula_factor_offpeak", "formula_base_offpeak"),
        "exclusive_night": (
            "formula_factor_exclusive_night",
            "formula_base_exclusive_night",
        ),
    },
    ImpactRates: {
        "pic": ("pic_factor", "pic_base"),
        "medium": ("medium_factor", "medium_base"),
        "eco": ("eco_factor", "eco_base"),
    },
}


def _settled_energy(
    energy: EnergyRates, realized: dict[str, float], stating: EnergyRates
) -> EnergyRates:
    """M's energy leg at the figures the M+1 card states for it.

    Those figures are that card's own formulas at M's index, not M's: Online
    Flex Flanders states 0,1864 for August 2026, the September card's
    2,703 c base at 135,09 EUR/MWh, where August's own 2,438 c base gives
    0,18375 at the same index. So the leg is flagged ``settled_as_stated``
    and bills the stated figures with or without an ENTSO-E key, while its
    coefficients stay M's, which a contract signed in M keeps, and the index
    the stating card's coefficients solve the figures to is recorded as
    ``index_realised``, which such a contract bills M at. A band the sentence
    leaves out is priced through the stating card's pair, or M's own where
    that card's text layer lost it. A stating card printing no formula for
    the leg gives no index, and the caller asks another region's.
    """
    pairs = _BAND_COEFFICIENTS.get(type(energy), {})
    basis = energy
    carried = type(stating) is type(energy) and getattr(stating, "month_indexed", False)
    if carried:
        coefficients: dict[str, Any] = {}
        for band, values in _band_pairs(stating).items():
            coefficients.update(zip(pairs[band], values, strict=True))
        basis = replace(energy, **coefficients)
    rates: dict[str, Any] = {
        "current" if band == "mono" else band: rate
        for band, rate in _with_unstated_bands(realized, basis).items()
        if band in pairs
    }
    if not rates:
        return energy
    rates["settled_as_stated"] = True
    rates["index_realised"] = _stated_index(realized, basis) if carried else None
    return replace(energy, **rates)


def _settled_injection(
    injection: InjectionRates, stated: float, stating: InjectionRates | None
) -> InjectionRates:
    """M's feed-in leg at the figure the M+1 card states for it.

    The same shape as the energy leg: July 2026's stated 3,01 c is the August
    card's "Epex SPP x 0,80 - 2" at the 62,65 EUR/MWh EBEM and Trevion
    publish for July, where July's own 0,85 gives 3,33. The leg is credited
    the stated figure, keeps July's pair for a contract signed in July, and
    records the index the stating card's formula solves it to. A stating
    card printing no formula, or one on another index than M's, gives none.
    """
    index = None
    if (
        stating is not None
        and stating.spp_indexed
        and not injection.month_indexed
        and stating.factor
        and stating.base is not None
    ):
        index = (stated - stating.base) / stating.factor
    return replace(
        injection, current=stated, settled_as_stated=True, index_realised=index
    )


def _band_pairs(energy: EnergyRates) -> dict[str, tuple[float, float]]:
    """Each band's coefficient pair the leg prints, by band."""
    pairs = {
        band: (getattr(energy, factor), getattr(energy, base))
        for band, (factor, base) in _BAND_COEFFICIENTS.get(type(energy), {}).items()
    }
    return {
        band: pair
        for band, pair in pairs.items()
        if pair[0] is not None and pair[1] is not None
    }


def _stated_index(realized: dict[str, float], energy: EnergyRates) -> float | None:
    """The index the first band ``realized`` states solves to through the
    leg's coefficients, or ``None``."""
    return next(
        (
            (realized[band] - base) / factor
            for band, (factor, base) in _band_pairs(energy).items()
            if band in realized and factor
        ),
        None,
    )


def _with_unstated_bands(
    realized: dict[str, float], energy: EnergyRates
) -> dict[str, float]:
    """``realized`` with every band it leaves out re-priced at the month's
    index, solved from a band it states through the leg's coefficients,
    which on the archive path are the stating card's.

    The June 2026 Flanders Cosy Flex and Smart Flex cards print "Compteur
    mono- horaire : 16.76.38" for May, which is refused, beside a readable
    Jour and Nuit. Keeping the May card's own mono billed May at April's
    settled 13,81 c/kWh where the bands put it at 15,38. All bands solve to
    one index on every other month, so the missing one is the formula at it.
    A card printing no coefficients leaves ``realized`` as it is.
    """
    index = _stated_index(realized, energy)
    if index is None:
        return realized
    return {
        **{
            band: factor * index + base
            for band, (factor, base) in _band_pairs(energy).items()
        },
        **realized,
    }


def _extract_impact_tier(text: str, tier: str) -> float | None:
    """Pull one ECO / MEDIUM / PIC rate from an Off-peak Impact card.

    The energy block prints ``Tarif <TIER>\\n<consumption>\\n<injection>``,
    on one line from pypdf 7.2; we want the first number after the label.
    The cards in circulation use bare ``PIC`` (not ``Tarif PIC``) on the
    last row, and lowercase ``tarif`` in the footnote formula, so the regex
    is intentionally permissive on the ``Tarif`` prefix.
    """
    match = re.search(rf"(?:Tarif\s+)?{tier}{GAP}([\d.,]+)", text)
    return to_float(match.group(1)) / 100.0 if match else None


def _extract_meter_value(text: str, label: str) -> float | None:
    """Pull the consumption rate that follows a meter-type label.

    pypdf puts labels and values on separate lines up to 7.1 and on one from
    7.2; the consumption rate is the first number after the label and the
    injection rate is the second. Tarif jour / Tarif nuit / Exclusif nuit
    are only meaningful under the ``Compteur bi-horaire`` header; anchor on
    it so a later mention in dynamic-formula footnotes can't shadow the
    energy-block value.
    """
    scope = text
    if label in ("Tarif jour", "Tarif nuit", "Exclusif nuit"):
        # pypdf splits "Compteur bi-horaire" across a newline on every
        # current Mega card, so a literal ``find("Compteur bi-horaire")``
        # never matched. Match either the joined or the split spelling.
        anchor_match = re.search(r"Compteur\s+bi-horaire", text)
        if anchor_match is not None:
            scope = text[anchor_match.start() :]
    match = re.search(
        rf"{re.escape(label)}{GAP}([\d.,]+)",
        scope,
    )
    return to_float(match.group(1)) / 100.0 if match else None


def _extract_yearly_fee(text: str) -> float:
    # Mega's dynamic card splits the heading across two lines
    # ('Redevance fixe\n(€/an)\n42.4'); fixed cards keep them together
    # ('Redevance fixe (€/an)\n111.3'). Accept either layout.
    match = re.search(r"Redevance fixe\s*\(€/an\)\s*([\d.,]+)", text)
    if match is None:
        # The standing charge (42-111 EUR/yr) is on every card; raise on a
        # miss rather than silently drop it, matching every other Mega line.
        raise ExtractorError("Mega: yearly fixed fee (Redevance fixe) not found")
    return to_float(match.group(1))


_FR_MONTH_NAMES = FR_MONTHS


def _extract_publication_month(text: str) -> str:
    # Smart Fixed cards prefix the version + month ("V2 avril 2026").
    # Include û so August ("août") keeps its version prefix.
    match = re.search(r"V(\d+\s+[a-zéû]+\s+\d{4})", text)
    if match:
        return match.group(1)
    # Smart Flex and Dynamic cards drop the version prefix and only print
    # "Prix du mois MM/YYYY". Surface MM/YYYY as "<month-name> YYYY" so
    # the publication_label sensor still tells the user which month the
    # snapshot covers.
    fallback = re.search(r"mois\s+(\d{2})/(\d{4})", text)
    if fallback:
        month = int(fallback.group(1))
        year = fallback.group(2)
        if 1 <= month <= 12:
            return f"{_FR_MONTH_NAMES[month - 1]} {year}"
    return ""


def _extract_valid_until(text: str) -> date | None:
    """Mega cards are valid for the printed month; use end-of-month."""
    fallback = re.search(r"mois\s+(\d{2})/(\d{4})", text)
    if not fallback:
        return None
    month = int(fallback.group(1))
    year = int(fallback.group(2))
    if not 1 <= month <= 12:
        return None
    return end_of_month(year, month)


# The monthly feed-in formula on a variable / Impact card, kept apart from the
# dynamic anchor (see its use site). Up to November 2023 on the plain mean,
# "Belpex * 0.6 - 1 c€/kWh", after words no consumption formula follows.
_VARIABLE_INJECTION_RE = re.compile(
    rf"(?:{_INDEX}\s*(SPP)|(?<=formule suivante \(HTVA\) : ){_INDEX})"
    rf"\s*\*\s*([\d.,]+)\s*([{SIGN_CHARS}])\s*([\d.,]+)\s*c€/kWh",
    re.IGNORECASE,
)


def _extract_injection(text: str, kind: TariffKind) -> InjectionRates | None:
    """Mega prints injection rates in the same energy block, second column.

    On a variable / Impact card that block is the 12-month simulation, so the
    realized "derniers prix constates" sentence wins here as well: reading the
    table credited 3,84 c€/kWh where the card bills 2,32.
    """
    realized_injection = (
        _realized_rates(text).get("injection")
        if kind in ("variable", "tou_impact")
        else None
    )
    if kind == "tou_impact":
        # Off-peak Impact cards lack the ``Compteur mono-horaire`` anchor;
        # injection sits as the second number under any of the three tier
        # labels (all three rows print the same value, so pick the first
        # one we find).
        inj_match = re.search(
            rf"(?:Tarif\s+)?(?:ECO|MEDIUM|PIC){GAP}[\d.,]+{GAP}([\d.,]+)",
            text,
        )
        current = to_float(inj_match.group(1)) / 100.0 if inj_match else None
    else:
        pattern = re.compile(
            rf"Compteur mono-horaire{GAP}[\d.,]+{GAP}([\d.,]+)",
        )
        match = pattern.search(text)
        current = to_float(match.group(1)) / 100.0 if match else None

    if realized_injection is not None:
        current = realized_injection

    factor: float | None = None
    base: float | None = None
    formula: str | None = None
    spp_indexed = month_indexed = False
    if kind == "dynamic":
        # Distinct anchor: injection is the formula after "(HTVA)".
        # Residential injection is VAT-exempt so the HTVA value is
        # already what the user receives.
        inj_match = _INJECTION_FORMULA_RE.search(text)
        if inj_match is not None and _index_unit(text, inj_match) != _INDEX_UNIT:
            # On a Day Ahead in another unit, read as a formula the card does
            # not print: the table's figure stands.
            inj_match = None
        parsed = _parse_formula(inj_match)
        if parsed is not None and inj_match is not None:
            factor, base = parsed
            formula = inj_match.group(0)
    elif kind in ("variable", "tou_impact"):
        # The variable and Impact cards state their own monthly formula: "le
        # prix de rachat de votre energie injectee est indexe mensuellement
        # selon la formule tarifaire. Il est base sur la moyenne des valeurs
        # quart-horaires Day-Ahead EPEX SPOT Belgium, ponderee par le SPP
        # (publie par Synergrid), sur le mois de fourniture ... : Epex SPP *
        # 0,85 - 2,2 c€/kWh". The figure read above is the PREVIOUS month's
        # regularisation, so it is the fallback and the formula is the
        # contract.
        #
        # A separate anchor from the dynamic one on purpose. Both contain the
        # literal "formule suivante (HTVA)", so widening _INJECTION_FORMULA_RE
        # would price this MONTHLY formula at the current slot's spot.
        month = _VARIABLE_INJECTION_RE.search(re.sub(r"\s+", " ", text))
        if month is not None:
            # In c€/kWh throughout, index included, so only the base scales.
            # Not the x10 rule, which is for a card quoting c/kWh per EUR/MWh.
            factor = to_float(month[2])
            base = parse_sign(month[3]) * to_float(month[4]) / 100.0
            formula = month[0]
            # Which mean it is of, the commodity leg's being another.
            spp_indexed = month[1] is not None
            month_indexed = not spp_indexed

    if current is None and factor is None:
        return None
    return InjectionRates(
        current=current,
        factor=factor,
        base=base,
        formula=formula,
        spp_indexed=spp_indexed,
        month_indexed=month_indexed,
        # Read off the card, so a redesign that drops the sentence falls back
        # to a figure that tracks each month's card, as every Mega fixed row
        # did before.
        fixed_for_term=kind == "fixed"
        and bool(_INJECTION_FIXED_FOR_TERM.search(re.sub(r"\s+", " ", text))),
    )


# "Tarif d'injection : dans le cas ou vous avez souscrit au tarif fixe pour
# votre consommation, le prix de rachat de votre energie injectee sur le
# reseau sera fixe egalement pour une duree d'un an" (deux ans, trois ans),
# on every fixed card and no other.
_INJECTION_FIXED_FOR_TERM = re.compile(
    r"prix de rachat de votre [ée]nergie inject[ée]e sur le r[ée]seau "
    r"sera fix[ée] [ée]galement",
    re.IGNORECASE,
)


def _injection_vat_applies(text: str, professional: bool) -> bool:
    """Whether this card's feed-in prices are quoted excluding VAT.

    Read off the card rather than assumed from the edition. Every Mega card
    prints one of two sentences, in French even on the Flemish ones, and they
    do not split the way the edition does: the residential cards are all
    exempt, the professional FIXED and SMART cards are "a majorer de la TVA,
    sauf si vous etes soumis au regime d'exoneration", and the professional
    DYNAMIC card is exempt like its residential twin. Keying on
    ``professional`` grossed that one card's credit by 21%.

    Falls back to the edition when a card prints neither sentence, which is
    what this did for every card before, so a redesign that drops the wording
    degrades to the old assumption rather than to a silent zero.
    """
    if _INJECTION_VAT_EXEMPT.search(text):
        return False
    if _INJECTION_VAT_DUE.search(text):
        return True
    return professional


_INJECTION_VAT_EXEMPT = re.compile(
    r"prix d[\u2019']injection sont exempt", re.IGNORECASE
)
_INJECTION_VAT_DUE = re.compile(
    r"prix d[\u2019']injection sont [\u00e0a] majorer de la TVA", re.IGNORECASE
)
