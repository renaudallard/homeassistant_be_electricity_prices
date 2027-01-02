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

"""TotalEnergies card parsers: the energy leg, the injection leg and the card's
dates.

Split out of ``totalenergies.py``, which had reached the package's size
limit. These are the parsers that read a TotalEnergies card's own product
figures: the formulas and the index each billed figure solves to, the
consumption row and the indicative block, the green contribution a card
folds into its prices, the yearly fee, the feed-in leg, the publication month
and the Walloon connection fee. The grid and levy overlays live in
``_totalenergies_overlays.py``, the units each formula is read in in
``_totalenergies_formulas.py``; ``totalenergies.py`` keeps the registry, the
URLs, the fetch and ``parse_snapshot``, which calls into these.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from statistics import median

from ._included import without_included
from ._parse import LINE_BREAK, SIGN_CHARS, parse_sign, to_float
from ._pdf import vat_multiplier
from ._rates import (
    DynamicRates,
    EnergyRates,
    InjectionRates,
    TariffKind,
    VariableRates,
    fixed_or_variable_rates,
)
from ._totalenergies_formulas import (
    consumption_refused,
    injection_refused,
    row_price,
    unit_refused,
)
from ._totalenergies_overlays import (
    _extract_fee_and_renewables,
    cev_included,
    check_energy_headings,
    consumption_row,
)
from ._validity import label_month_end
from .base import ExtractorError

# ---- energy block -------------------------------------------------------------


# Brussels Dynamic prints "<factor> * BELPEXH +" on one line and the bases
# on the next: "0.1034 * BELPEXH + ... + Formule tarifaire\n3.85 3.85 ...".
# _resolve_consumption_formula handles both the same-line and split-line
# layouts via these two patterns. The factor is read from the start of its
# digits: tried from each digit of a long run, the run was read again from
# every one.
_FACTOR_ONLY_RE = re.compile(rf"(?<![\d.,])([\d.,]+)\s*\*\s*BELPEXH\s*([{SIGN_CHARS}])")
_BASE_AFTER_FORMULE_RE = re.compile(rf"Formule tarifaire{LINE_BREAK}([\d.,]+)")


def _resolve_consumption_formula(text: str) -> tuple[float, float, float] | None:
    """Return ``(factor, sign, base_cents)`` for the consumption formula.

    The consumption formula always appears before the injection formula
    in TotalEnergies's PDFs, so the FIRST ``factor * BELPEXH`` match is
    always the consumption one. Wallonia and Flanders print the base on
    the same line (``0.1034 * BELPEXH + 1.75``); Brussels splits the
    formula across two lines (``0.1034 * BELPEXH +`` then ``3.85`` after
    ``Formule tarifaire``).

    Raises for a formula stated in units the cards have never used, or not
    giving the price the card prints for it (:func:`consumption_refused`).
    """
    first_match = _FACTOR_ONLY_RE.search(text)
    if first_match is None:
        return None
    factor = to_float(first_match.group(1))
    sign = parse_sign(first_match.group(2))

    # Same-line base: a complete number, terminated by whitespace or
    # end-of-string, that is NOT followed by another ``* BELPEXH``
    # (which would be the next column's formula). The trailing
    # ``(?=\s|$)`` blocks the regex engine from backing off ``[\d.,]+``
    # to a shorter match (e.g. capturing ``0.103`` out of ``0.1034``).
    # Failing that, the split-line base after "Formule tarifaire".
    tail_re = re.compile(
        re.escape(first_match.group(0)) + r"\s*([\d.,]+)(?=\s|$)(?!\s*\*\s*BELPEXH)"
    )
    tail = tail_re.search(text) or _BASE_AFTER_FORMULE_RE.search(text)
    if tail is None:
        return None
    base = to_float(tail.group(1))

    vat = _vat_multiplier(text)
    refused = consumption_refused(
        text,
        first_match.span(1),
        (row_price(text, first_match.start()), factor * vat, sign * base * vat),
    )
    if refused is not None:
        raise ExtractorError(f"TotalEnergies dynamic {refused}")
    return factor, sign, base


# Impact prints its energy rate once per CWaPE band, every other card once per
# meter reading.
_IMPACT_BANDS = 3

# "TVA 6 % incluse" under the prices, and "(hors TVA 6%)" on the formulas.
_VAT_RE = re.compile(r"TVA\s*(\d+)\s*%")

# The professional cards print every figure and formula excluding VAT and say
# so under the title, "TVA non incluse" ("BTW niet inbegrepen"), with no rate.
_EX_VAT_RE = re.compile(r"TVA\s+non\s+incluse")


def _vat_multiplier(text: str) -> float:
    """What puts the card's formulas onto the basis its printed rates are on:
    1 + the rate a residential card states, and 1 on a professional card,
    whose rates exclude VAT like its formulas. Left at the residential 6%
    there, every formula came out 6% above the rate printed beside it."""
    if _EX_VAT_RE.search(text):
        return 1.0
    return vat_multiplier(text, _VAT_RE)


def _extract_energy(
    text: str,
    kind: TariffKind,
    columns: int = 4,
    *,
    yearly_fee: float | None = None,
) -> EnergyRates:
    """The card's energy leg. ``yearly_fee`` is the fee where the caller has
    read it already, as the professional cards print it on a row of their
    own; otherwise it is read here. Held to the energy block's headings once
    read, so a formula refused for its unit says so first."""
    energy = _read_energy(text, kind, columns, yearly_fee)
    check_energy_headings(text)
    return energy


def _read_energy(
    text: str, kind: TariffKind, columns: int, yearly_fee: float | None
) -> EnergyRates:
    if yearly_fee is None:
        yearly_fee = _extract_yearly_fee(text, columns)
    if kind == "dynamic":
        consumption = _resolve_consumption_formula(text)
        if consumption is None:
            raise ExtractorError("could not parse TotalEnergies dynamic formula")
        factor_pdf, sign, base_pre_vat_cents_value = consumption
        vat = _vat_multiplier(text)
        # PDF formula yields c€/kWh (HTVA) from BELPEX in EUR/MWh; spot
        # is EUR/kWh = EUR/MWh / 1000:
        #   factor_eur_kwh = factor_pdf * vat * 1000 / 100 = factor_pdf * vat * 10
        #   base_eur_kwh   = base_cents  * vat / 100
        return DynamicRates(
            factor=factor_pdf * vat * 10.0,
            base=sign * base_pre_vat_cents_value * vat / 100.0,
            yearly_fixed_fee=yearly_fee,
        )

    # Variable cards index monthly: the price actually billed is the
    # realized monthly indicative ("prix mensuels calcules sur base de la
    # derniere valeur connue du BELPEX_M_RLP"), not the Vlaamse-Nutsregulator
    # annual ESTIMATE in the table below. The realized block also carries
    # the flat supplier energy of the 3-band Impact card (printed as Heures
    # PIC/MEDIUM/ECO), which the standard 4-column table layout does not
    # expose. Prefer it; fall back to the table estimate only when absent.
    pairs = _consumption_month_formula(text) if kind == "variable" else None
    if kind == "variable":
        # A formula in another unit is read as one the card does not print.
        at = formula_index_at(text)
        refused = None if pairs is None else unit_refused(text, (at, at))
        if refused is not None:
            pairs = None
        if pairs is None and cev_included(text) is not None:
            # Every card stating the contribution in its footnote prints the
            # formula too, and without it no figure can be checked below.
            raise ExtractorError(
                f"TotalEnergies: variable {refused or 'formula not found'}"
            )
        realized = _indicative_consumption(text, pairs)
        if realized is not None:
            # The realized row is that indicative, so it is what a keyless
            # entry keeps; the formula beside it is what re-prices the
            # delivery month for one carrying an ENTSO-E key.
            return _with_month_formula(
                VariableRates(
                    current=realized[0],
                    peak=realized[1],
                    offpeak=realized[2],
                    exclusive_night=realized[3],
                    yearly_fixed_fee=yearly_fee,
                ),
                pairs,
                text,
            )

    # Static / variable table row: 4 space-separated values (mono / jour /
    # nuit / excl_nuit) on a single line. The layout drifts per contract:
    # asterisk count after "Consommation" varies (0-3); for static the
    # values follow directly, for variable a "Tarif mensuel" label sits
    # between. The four values are separated by [ \t]+ (never a newline)
    # and the row ends at the line break: a 3-column card must miss and
    # fail loud here rather than spanning the newline to grab the yearly
    # fee as exclusive_night. For fixed this is the actual fixed price; for
    # a variable card without a realized block it is the V-test fallback.
    #
    # The October 2026 fixed cards print the yearly fee as the row's first
    # figure and the header after the four rates, which the second pattern
    # reads; the first cannot match that row, since it ends at the fourth.
    #
    # Each run of blanks before the row is read once, up to its last line
    # break: tried from every line break of a run of blank lines, the rest of
    # the run was read again from each.
    consumption_match = re.search(
        r"Consommation\*{0,5}(?>\s*\n)(?:\s*Tarif\s+(?:annuel|mensuel)(?>\s*\n))?[ \t]*"
        r"([\d.,]+)[ \t]+([\d.,]+)[ \t]+([\d.,]+)[ \t]+([\d.,]+)[ \t]*(?:\n|$)",
        text,
    )
    if consumption_match:
        mono, peak, offpeak, excl_night = (
            to_float(c) / 100.0 for c in consumption_match.groups()
        )
    elif row := consumption_row(text, columns):
        if columns == _IMPACT_BANDS:
            # Impact's energy leg does not band: the three bands are the
            # network side, and the card prints the one rate in each.
            if len(set(row[1])) != 1:
                raise ExtractorError(
                    "TotalEnergies: Impact prints different energy rates per band"
                )
            mono, peak, offpeak, excl_night = row[1][0] / 100.0, None, None, None
        else:
            mono, peak, offpeak, excl_night = (rate / 100.0 for rate in row[1])
    else:
        raise ExtractorError(f"could not parse TotalEnergies {kind} consumption block")
    if kind == "variable" and not _priced_on_formula(
        (mono, peak, offpeak, excl_night), pairs, text
    ):
        raise ExtractorError(
            "TotalEnergies: the printed rates are not the card's formula at any index"
        )
    rates = fixed_or_variable_rates(
        kind,
        single=mono,
        peak=peak,
        offpeak=offpeak,
        exclusive_night=excl_night,
        yearly_fixed_fee=yearly_fee,
    )
    return _with_month_formula(rates, pairs, text)


# The variable cards index on BELPEXM_RLP, or on the plain BELPEXM from January
# 2027, over the DELIVERY month and print, beside the formula, "les prix
# mensuels calcules sur base de la derniere valeur connue du BELPEX_M_RLP (du
# mois precedent)". So the printed row is an
# indicative at LAST month's index, the same shape Cociter, Engie and Mega
# print, and billing it bills a month behind.
#
# The table flattens into two lines, the four factors on the first and the
# four bases on the second, one column per meter reading:
#
#   0.1099 * 0.1212 * 0.1 * BELPEXM_RLP + 0.1056 * Formule tarifaire
#   BELPEXM_RLP + 2.26 BELPEXM_RLP + 2.26 2.26 BELPEXM_RLP + 2.16
#
# Every dot-decimal number in the formula block, in the order printed, and
# whether a "*" follows it. Not a formula pattern despite where it is used,
# which is what the name used to claim, and energyvision.py has a real one
# under that name.
#
# A factor is a number followed by "*", wherever the index token lands, and
# every other number is a base. Told apart by size instead, a factor below 1
# and a base above it, the exclusive-night base of 0.97 to 0.99 the
# proEssential cards print from October 2025 to May 2026 ("0.1012 *
# BELPEXM_RLP + 0.98") and the off-peak base of 0.95 on myDrive's of
# December 2025 in Flanders and Brussels read as factors: the formula went
# unread and the month was billed at the index the month before closed at.
# A count the caller does not recognise is a layout it cannot read, and it
# then keeps the printed row rather than billing a half-read formula.
# Read from the start of the digits: tried from each digit of a long run, the
# run was read again from every one.
_DOT_DECIMAL_RE = re.compile(r"(?<!\d)(\d+\.\d+)(\s*\*)?")
# Every number in it, a decimal comma or none at all included, for the cards
# no dot-decimal reading pairs: February 2026's printed "0,1099 *" and
# "+ 1,98", May's and July's a base of "+ 2". Read from the start of the
# digits, as above.
_MONTH_FORMULA_NUMBER_RE = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)(\s*\*)?")


# The plain index or the weighted one, spelt "BELPEXM-RLP" in a column of the
# October 2026 myComfort card in Wallonia, and either as a formula goes on.
INDEX_NAME = r"BELPEXM(?:(?:[-_]|\s+)?RLP)?"
_WEIGHTED_RE = re.compile(r"BELPEXM(?:[-_]|\s+)?RLP")
_FORMULA_INDEX_RE = re.compile(
    rf"({INDEX_NAME})(?=(?:\s*[{SIGN_CHARS}]\s*|\s+)(?:\d|Formule|Tarie?f)|\s*$)"
)


def formula_index_at(text: str) -> int:
    """Where a variable card first names the index of its consumption formula,
    or -1 where it names none.

    That index is BELPEXM_RLP up to December 2026 and the plain BELPEXM from
    January 2027. The cards up to September 2026 print the feed-in formula on
    BELPEXM too, under an "Injection" heading, so the plain name counts only
    where the card has not spoken of the feed-in yet.
    """
    weighted = _WEIGHTED_RE.search(text)
    if weighted is not None:
        return weighted.start()
    at = text.find("BELPEXM")
    return -1 if "injecti" in text[: max(at, 0)].lower() else at


def rlp_weighted(text: str) -> bool:
    """Whether the card's consumption formula is on the load profile weighted
    index rather than on the month's plain mean.

    The formula says so, not the text around it: the professional cards of
    January 2027 still describe a BELPEX_M_RLP under formulas on BELPEXM, and
    print their rates at December's plain mean, 183,4 EUR/MWh, not at 187,4.
    """
    at = formula_index_at(text)
    return at >= 0 and _WEIGHTED_RE.match(text, at) is not None


def _consumption_month_formula(text: str) -> list[tuple[float, float]] | None:
    """The ``factor * index + base`` pairs the card prints, in column order,
    or ``None`` for a layout this cannot read.

    Two layouts. The four meter columns of a standard variable card print
    four pairs, verified on the September 2026 cards by inverting each
    against its own printed rate: all four solve to the same index to within
    0,3 EUR/MWh, which four independent columns only do when the pairing is
    right. Impact prints ONE pair repeated once per CWaPE band, because its
    energy leg does not band at all (the bands are the network side), and it
    inverts to the same 135,07 EUR/MWh the four sibling cards do for the same
    month.

    Any other count, or columns on two indices or on an unknown one, is
    refused rather than guessed at: billing a mispaired coefficient is worse
    than billing the printed row.
    """
    index = formula_index_at(text)
    if index < 0:
        return None
    line_start = text.rfind("\n", 0, index) + 1
    previous_start = text.rfind("\n", 0, max(0, line_start - 1)) + 1
    # The formula can be the last thing on the page (Impact keeps it on one
    # line), and a missing newline after it is the end of the text, not a
    # layout this cannot read.
    after = text.find("\n", index)
    line_end = text.find("\n", after + 1) if after >= 0 else -1
    end = line_end if line_end >= 0 else None
    block = re.sub(r"\s+", " ", text[previous_start:end])
    names = _FORMULA_INDEX_RE.findall(block)
    if len(names) != block.count("BELPEX") or len({"RLP" in n for n in names}) != 1:
        return None
    pairs = _month_formula_pairs(
        [(float(n), bool(star)) for n, star in _DOT_DECIMAL_RE.findall(block)]
    )
    if pairs is not None:
        return pairs

    # Older Flemish myComfort cards also print decimal commas and whole-cent
    # bases. Include the preceding line only when it holds factors, so the
    # fee and green contribution row cannot be mistaken for coefficients.
    if re.search(r"\d\s*\*", text[previous_start:line_start]):
        line_start = previous_start
    numbers = _MONTH_FORMULA_NUMBER_RE.findall(text[line_start:end])
    return _month_formula_pairs([(to_float(n), bool(star)) for n, star in numbers])


def _month_formula_pairs(
    numbers: list[tuple[float, bool]],
) -> list[tuple[float, float]] | None:
    """The pairs ``numbers`` print, each number with whether a "*" follows
    it, which makes it a factor; ``None`` for a count no card prints."""
    factors = [n for n, factor in numbers if factor]
    bases = [n for n, factor in numbers if not factor]
    if len(factors) != len(bases) or not factors:
        return None
    pairs = list(zip(factors, bases, strict=True))
    if len(pairs) == 4:
        return pairs
    if len(pairs) == 3 and len(set(pairs)) == 1:
        # Impact's three CWaPE bands, all printing the one formula its energy
        # leg has. Three IDENTICAL pairs and no other count: a single pair is
        # a four-column card of which one column was read, and returning it
        # would put one meter's coefficients on every meter.
        return pairs[:1]
    return None


def _with_month_formula(
    rates: EnergyRates, pairs: list[tuple[float, float]] | None, text: str
) -> EnergyRates:
    """Attach the delivery-month formula ``pairs`` to a variable leg, if the
    card has one.

    Returns ``rates`` untouched for any other shape, and for a layout
    :func:`_consumption_month_formula` cannot read or a formula refused for
    its unit, ``pairs`` then being None, which leaves the card billing its
    printed row exactly as before.

    A card printing ONE formula gets it on the single rate and nothing else.
    Impact is that card: it repeats the pair once per CWaPE band because its
    ENERGY leg does not band at all, the bands being the network side, and
    its leg carries no peak, off-peak or night column to hold a coefficient
    for. It solves to the same index as the four-column cards, 135,07 EUR/MWh
    on the September 2026 Wallonia set, so leaving it out kept one product of
    the range a month behind the rest.
    """
    if not isinstance(rates, VariableRates) or pairs is None:
        return rates
    # Same conversion the dynamic branch above states, because it is the same
    # card printing the same kind of formula: the PDF yields c EUR/kWh HTVA
    # from an index in EUR/MWh, while the engine holds spots in EUR/kWh.
    #
    #   factor_eur_kwh = factor_pdf * vat * 1000 / 100 = factor_pdf * vat * 10
    #   base_eur_kwh   = base_cents * vat / 100
    #
    # Dividing both by 100 instead left the factor a thousand times too small
    # and dropped the VAT: the September card's mono column resolved to
    # 0,02275 EUR/kWh against the 0,18140 it prints, about 555 EUR a year at
    # 3500 kWh. With this conversion it reproduces the printed figure exactly,
    # which is what says both the scale and the VAT reading are right.
    vat = _vat_multiplier(text)
    # BELPEXM_RLP is the day-ahead weighted by the residual load profile,
    # which the plain BELPEXM of the injection leg, and of the variable cards
    # from January 2027, is not (``rlp_weighted``).
    #
    # The card defines the profile as "la moyenne arithmétique des profils
    # de consommations RLP ... de tous les gestionnaires de réseau", every
    # DSO column alike: the columns blend. The index the cards' own monthly
    # rates solve to, for eleven months from September 2025 to September
    # 2026, is that blend's to within 0,3 EUR/MWh on the hourly reading
    # resolved here, where the distinct blend is up to 2,2 low in summer.
    weighted = rlp_weighted(text)
    rates = replace(
        rates,
        month_indexed=True,
        rlp_indexed=weighted,
        rlp_blend="columns" if weighted else "distinct",
    )
    if len(pairs) == 1:
        factor, base = pairs[0]
        return replace(
            rates,
            formula_factor=factor * vat * 10.0,
            formula_base=base * vat / 100.0,
        )
    (fm, bm), (fp, bp), (fo, bo), (fn, bn) = pairs
    return replace(
        rates,
        formula_factor=fm * vat * 10.0,
        formula_base=bm * vat / 100.0,
        formula_factor_peak=fp * vat * 10.0,
        formula_base_peak=bp * vat / 100.0,
        formula_factor_offpeak=fo * vat * 10.0,
        formula_base_offpeak=bo * vat / 100.0,
        formula_factor_exclusive_night=fn * vat * 10.0,
        formula_base_exclusive_night=bn * vat / 100.0,
    )


# How far apart, in EUR/kWh of index, the columns of one card solve. A card
# read the right way agrees to within 1,25 EUR/MWh on every TotalEnergies card
# of 1 October 2026, the figures being rounded to a hundredth of a cent; read
# the wrong way, with or without the contribution in its bases, the same cards
# miss by 3,04 EUR/MWh and more. A row the card prints as an estimate rather
# than at one index (the morning Electricité Variable card in Flanders, 1,77
# and 3,14) fits neither, and settles nothing. A next card settles a month
# only when another card of the range solves within the same distance of it.
_INDEX_FIT = 0.0013
_INDEX_MISFIT = 0.003


def _formulas_hold_contribution(rates: VariableRates, included: float) -> bool:
    """Whether the card's formula bases carry the contribution its footnote
    says they do.

    Every column of a card bills the formula at the same index, so the
    printed rates solve to one index under the right reading. The myEssential
    card in Brussels of 1 October 2026 says its formulas include the
    contribution and prints bases without it: its four columns solve to
    186,7 to 191,7 EUR/MWh with the contribution in the bases and to 164,7 to
    165,0 without, where every other card of the range agrees to within 1,3
    EUR/MWh with it in. The footnote stands unless the figures settle it the
    other way, and a card with one column cannot say.

    Nor can a Flemish card. The readings drift apart by the contribution times
    the spread of ``1 / factor`` across the columns, and Flanders' 1,57 c/kWh
    misses by only 2,65 to 2,69 EUR/MWh on the October 2026 cards, under
    ``_INDEX_MISFIT``: a Flemish formula printed without it would be read as
    the footnote says. None is printed that way.
    """
    columns = [
        (rate, factor, base)
        for rate, factor, base in (
            (rates.current, rates.formula_factor, rates.formula_base),
            (rates.peak, rates.formula_factor_peak, rates.formula_base_peak),
            (rates.offpeak, rates.formula_factor_offpeak, rates.formula_base_offpeak),
            (
                rates.exclusive_night,
                rates.formula_factor_exclusive_night,
                rates.formula_base_exclusive_night,
            ),
        )
        if rate is not None and factor and base is not None
    ]
    if len(columns) < 2:
        return True

    def spread(shift: float) -> float:
        indices = [(rate - shift - base) / factor for rate, factor, base in columns]
        return max(indices) - min(indices)

    return not (spread(0.0) >= _INDEX_MISFIT and spread(included) <= _INDEX_FIT)


# The first month whose cards bill VAT on the contribution their formulas
# hold (_without_renewables).
_CONTRIBUTION_TAXED_FROM = date(2026, 11, 1)


def _without_renewables(
    energy: EnergyRates, included: float, vat: float, label: str
) -> EnergyRates:
    """``energy`` with the green energy contribution taken back out.

    A card that says its prices and formulas include the contribution bills
    it inside every kWh, while the snapshot holds it apart in
    ``TaxOverlay`` like every other card. Leaving it in both places would
    bill it twice. A formula printed without it, against its own footnote,
    is left as printed (:func:`_formulas_hold_contribution`).

    A printed rate holds the footnote's figure once, so that comes off it.
    A formula holds the same figure in its base before VAT, and by now that
    base has been grossed up. The cards of October 2026, the first to fold
    it in, bill it without VAT, so the figure comes off the base grossed up
    too: taking the bare figure off left every formula high by the
    contribution's VAT, 0,09 to 0,20 c/kWh by region, their monthly rates
    solving to 162,5 to 164,0 EUR/MWh by region against 164,41 to 164,74 in
    all three, September's index. From November 2026 (the card's title,
    ``label``) the formula bills VAT on all of it, so only the bare figure
    comes off and the formula keeps the contribution's VAT: the December
    cards solve to 237,8 EUR/MWh in all three regions that way, as the
    professional cards without a contribution do, and to 238,5 to 239,7 the
    October way. Nothing in a card's text tells the two apart, nor can a
    card with one column, such as myDynamic's, be fitted, so its month
    decides; a card whose month cannot be read follows the current rule.
    """
    month = label_month_end(label)
    taxed = month is None or month >= _CONTRIBUTION_TAXED_FROM
    in_bases = 0.0
    if not isinstance(energy, VariableRates) or _formulas_hold_contribution(
        energy, included
    ):
        in_bases = included if taxed else included * vat
    return without_included(energy, included, in_bases)


def _extract_yearly_fee(text: str, columns: int = 4) -> float:
    fee, _ = _extract_fee_and_renewables(text, columns)
    return fee


def _extract_publication_month(text: str) -> str:
    # The October 2026 myComfort Fixe card in Flanders spells the brand
    # "Total Energies" in its title. The rest of the title line is one run:
    # as a word and then the rest, a long word was split between the two in
    # every way. It stops at the next title, which reads the same next line.
    # The November 2026 proComfort Fixe card in Flanders titles itself "pro
    # Comfort Fixe".
    match = re.search(
        r"Total\s?Energies\s+(?:my\w|pro\s?\w|Electricit[eé]|Impact)"
        r"(?:(?!Total\s?Energies\s+(?:my\w|pro\s?\w|Electricit[eé]|Impact))[^\n])*\n"
        r"([a-zéûÉ]+\s+\d{4})",
        text,
    )
    return match.group(1) if match else ""


# The realized monthly indicative block: "A titre indicatif ... les prix
# mensuels calcules sur base de la derniere valeur connue du BELPEX_M_RLP".
# This is the price actually billed; the consumption/injection rows in the
# table above it are the Vlaamse-Nutsregulator ANNUAL ESTIMATE.
# Under its Dutch heading too: the French Smart feed-in card of December 2026
# in Wallonia prints it, over French rows.
_MONTHLY_BLOCK_RE = re.compile(r"(?:prix mensuels|maandelijkse prijzen)[\s\S]{0,420}")


def _realized_monthly_consumption(
    text: str,
) -> tuple[float, float | None, float | None, float | None] | None:
    """Realized monthly consumption rates (single/peak/offpeak/excl_night).

    In the block the consumption column is printed first and the injection
    column second, so the consumption value is the first match of each
    meter label. The Impact card prints a single flat supplier rate under
    Heures PIC/MEDIUM/ECO (the band split is DSO-side), so when the
    standard bi-hourly labels are absent the PIC value is the single rate.
    Returns None when the block is absent.
    """
    block = _MONTHLY_BLOCK_RE.search(text)
    if block is None:
        return None
    body = block.group(0)

    def first(label: str) -> float | None:
        m = re.search(label + r"\s*:\s*([\d.,]+)", body)
        return to_float(m.group(1)) / 100.0 if m else None

    mono = first(r"Compteur Simple")
    peak = first(r"Heures Pleines")
    offpeak = first(r"Heures Creuses")
    excl_night = first(r"Compteur Excl\.?\s*Nuit")
    if mono is not None and peak is not None and offpeak is not None:
        return mono, peak, offpeak, excl_night
    # Impact card: flat supplier energy printed as Heures PIC/MEDIUM/ECO.
    pic = first(r"Heures PIC")
    if pic is not None:
        return pic, None, None, None
    return None


def _indicative_consumption(
    text: str, pairs: list[tuple[float, float]] | None
) -> tuple[float, float | None, float | None, float | None] | None:
    """The block's consumption rates where they are the card's formula at an
    index, else ``None`` and the card bills its table row."""
    realized = _realized_monthly_consumption(text)
    if realized is None or not _priced_on_formula(realized, pairs, text):
        return None
    return realized


def monthly_rates_printed(text: str) -> tuple[bool, bool]:
    """Whether the card's consumption and feed-in rates are the "prix
    mensuels" block's, the formula at the last known index.

    Where the block is not read the parser falls back to the table row, the
    regulator's annual estimate: on the October 2026 Electricité Variable
    card in Wallonia that row solves to about 151 EUR/MWh where the block
    solves to September's 164,7, so only the block's figures say what index
    the card is printed at.
    """
    if is_dutch_card(text):
        text = in_french(text)
    pairs = _consumption_month_formula(text)
    return (
        _indicative_consumption(text, pairs) is not None,
        _realized_monthly_injection(text) is not None,
    )


# The lowest index a printed figure may solve to, in EUR/MWh. A figure is a
# price only when the card's formula yields it at a real index, and no month
# of the day-ahead market has averaged anywhere near zero; a figure printed
# at no index at all solves to zero give or take the rounding of its last
# digit, which is a few hundredths.
_MIN_INDEX = 1.0


def _priced_on_formula(
    rates: tuple[float | None, ...],
    pairs: list[tuple[float, float]] | None,
    text: str,
) -> bool:
    """Whether every one of ``rates`` is the card's formula at an index.

    ``rates`` are EUR/kWh as printed, VAT included; ``pairs`` are the
    ``factor * index + base`` the card prints beside them, HTVA, in
    the same column order (one pair for Impact). Solving each rate for the
    index must give a positive one: a figure at or below its formula's base
    is no price at any index.

    The October 2026 cards printed their "A titre indicatif" block with the
    index term left out, the formula's base standing where the price should
    be (3,87 under "Compteur Simple" beside "0.1098 * BELPEXM_RLP + 3.87").
    Read as the price it billed 2,30 c/kWh where the card's own monthly rate
    is 22,87. The myComfort card in Brussels printed 7.01 under every meter
    where its exclusive-night base is 6.91, so no comparison of figures with
    bases could catch every variant; solving for the index does, since each
    of those figures is below its base once the VAT comes off.

    A card without a readable formula cannot be checked, and passes.
    """
    if pairs is None:
        return True
    vat = _vat_multiplier(text)
    indices = [
        (rate * 100.0 / vat - base) / factor
        for rate, (factor, base) in zip(rates, pairs, strict=False)
        if rate is not None
    ]
    return bool(indices) and min(indices) >= _MIN_INDEX


def _realized_monthly_injection(text: str) -> float | None:
    """Realized monthly injection indicative.

    Injection is the last "Compteur Simple" value in the block (the
    second/injection column on a variable card, the only one on a fixed
    card). Returns None when the block is absent.
    """
    block = _MONTHLY_BLOCK_RE.search(text)
    # From October 2026 the product cards print no feed-in block and head
    # theirs with "Consommation" alone, the offer moving to a card of its own.
    # Its last "Compteur Simple" is then a consumption figure, which credited
    # 3,87 c/kWh of feed-in the product card does not print.
    if block is None or "Injection" not in block.group(0):
        return None
    # Injection is the last "Compteur Simple" value (standard cards) or the
    # last "Heures PIC" value (Impact cards); both are the second/injection
    # column on the line, uniform across meters/bands.
    vals = re.findall(r"Compteur Simple\s*:\s*([\d.,]+)", block.group(0)) or re.findall(
        r"Heures PIC\s*:\s*([\d.,]+)", block.group(0)
    )
    if not vals:
        return None
    return to_float(vals[-1]) / 100.0


# The non-dynamic cards print the injection formula under the
# "Injection*** (Compensation ...)" heading. Anchoring on that heading is
# required rather than reusing the dynamic branch's column-1 prefix: on two of
# the three fixtures the formula lands in the LAST column, not the first.
#
# The two optional "/" allow for the "Compteur excl. nuit" column printing a
# literal slash between the factor and the index, or between the index and the
# sign, depending on the card. \s* spans the newline that carries all three
# layouts.
#
# BELPEXM(?!_) is the guard that matters. The CONSUMPTION formula on the same
# page reads "0.1099 * BELPEXM_RLP + 2.03", a DIFFERENT, load-profile-weighted
# index; without the lookahead the search returns that instead and credits
# injection at roughly six times the right coefficient. The product cards of
# January 2027 print theirs on BELPEXM, but no injection heading to read from.
#
# The heading's line is read up to the next heading on it, which ends at the
# same line break, the factor from the start of its digits, and each slash
# with the blanks after it as one optional piece: run on to the line's end
# from each heading, tried from each digit of a long run, or with runs of
# blanks either side of an optional slash, each read its run again from every
# place in it.
_INJECTION_HEADING_RE = re.compile(
    r"Injection\*{0,5}\s*\(Compensation"
    r"(?:(?!Injection\*{0,5}\s*\(Compensation)[^\n])*\n"
)
_MONTH_FORMULA_RE = re.compile(
    r"(?<![\d.,])([\d.,]+)\s*\*\s*(?:/\s*)?BELPEXM(?!_)\s*(?:/\s*)?"
    rf"([{SIGN_CHARS}])\s*([\d.,]+)"
)


def _extract_injection(text: str, kind: TariffKind) -> InjectionRates | None:
    # The heading's line is read up to the next "Injection" on it, which
    # reads the same figures below: run on to the line's end from each, a
    # line of them was read again from every one.
    indicative = re.search(
        r"Injection\*{0,5}(?:(?!Injection)[^\n])*\n\s*([\d.,]+)",
        text,
    )
    current = to_float(indicative.group(1)) / 100.0 if indicative else None

    factor: float | None = None
    base: float | None = None
    formula: str | None = None
    month_indexed = False
    if kind == "dynamic":
        if "injection" not in text.lower():
            # From October 2026 the product card does not mention injection
            # at all: the offer is on the feed-in card beside it, which
            # totalenergies.fetch reads when this returns None.
            return None
        # Every card read prints the injection formula cleanly on one line
        # ("0.1 * BELPEXH -1.3 ..."); myDynamic's Brussels cards before
        # April 2026 put the base on the next line and are not read
        # (totalenergies._READ_FROM). Anchor the search after "Injection"
        # so the consumption formula above can never be picked up. Its
        # line stops at the next "Injection", as the indicative's does.
        match = re.search(
            r"Injection\*{0,5}(?:(?!Injection)[^\n])*\n[^\n]*\n\s*([\d.,]+)\s*\*\s*"
            rf"BELPEXH\s*([{SIGN_CHARS}])\s*([\d.,]+)",
            text,
        )
        if match is None:
            # A dynamic contract must price injection off the live spot via
            # factor*BELPEXH + base. Without the formula the snapshot would
            # silently fall back to the flat monthly indicative for every
            # hour - fail loud like the consumption side rather than ship a
            # wrong-shaped credit.
            raise ExtractorError(
                "TotalEnergies dynamic injection: BELPEXH formula not found"
            )
        f_pdf = to_float(match.group(1))
        b_cents = parse_sign(match.group(2)) * to_float(match.group(3))
        refused = injection_refused(
            text,
            match.span(1),
            (None if current is None else current * 100.0, f_pdf, b_cents),
        )
        if refused is not None:
            raise ExtractorError(f"TotalEnergies dynamic injection {refused}")
        # Injection is VAT-exempt residential.
        factor = f_pdf * 10.0
        base = b_cents / 100.0
        formula = match.group(0)
    else:
        # Non-dynamic injection is monthly-indexed: the table value read
        # above is the Vlaamse-Nutsregulator ANNUAL ESTIMATE, while the
        # printed monthly figure is the formula at the LAST KNOWN value of
        # the index. The card says so: "Les prix mensuels de l'injection
        # calcules sur base de la derniere valeur connue du Belpex_M", and
        # the Impact card adds "La valeur exacte de l'indice repris dans
        # votre formule n'est connue qu'a la fin du mois en cours". Prefer
        # the printed figure over the annual estimate, then index it.
        realized = _realized_monthly_injection(text)
        if realized is not None:
            current = realized
        head = _INJECTION_HEADING_RE.search(text)
        match = _MONTH_FORMULA_RE.search(text, head.end()) if head else None
        if match is not None and unit_refused(text, match.span(1)) is not None:
            # Read as a formula the card does not print: the monthly figure
            # stands, unindexed.
            match = None
        if match is not None:
            # c/kWh per EUR/MWh of index, HTVA, and residential injection is
            # VAT-exempt, so neither coefficient is grossed.
            factor = to_float(match.group(1)) * 10.0
            base = parse_sign(match.group(2)) * to_float(match.group(3)) / 100.0
            month_indexed = True
            formula = " ".join(match.group(0).split())

    if current is None and factor is None:
        return None
    return InjectionRates(
        current=current,
        factor=factor,
        base=base,
        formula=formula,
        month_indexed=month_indexed,
    )


# ---- taxes --------------------------------------------------------------------


def _extract_connection_fee(text: str) -> float:
    # Called only for Wallonia, where the raccordement is mandatory; raise
    # on a miss rather than silently zero it.
    match = re.search(r"Redevance de raccordement\s+([\d.,]+)", text)
    if match is None:
        raise ExtractorError("TotalEnergies: Wallonia connection fee not found")
    return to_float(match.group(1)) / 100.0


# TotalEnergies prints every card in French and in Dutch, on the same layout
# and with the same figures. The parsers above anchor on the French labels, so
# a Dutch card has those labels put in French before it is read: the October
# 2026 myComfort card for Wallonia was served in Dutch at its French address.
# Only the labels a parser anchors on are listed. A Dutch card using a label
# missing here fails the way a French card would.
_DUTCH_LABELS: tuple[tuple[str, str], ...] = (
    (
        r"omvatten de (?:Bijdrage Groene Energie \(BGE\), waarvan het bedrag als "
        r"volgt wordt vastgesteld|Groene Energiebijdrage \(CEV\), waarvan het "
        r"bedrag is vastgesteld op:)",
        "comprennent la Contribution Énergie Verte (CEV), dont le montant est fixé à :",
    ),
    (r"(?m)^Verbruik(?=\**$)", "Consommation"),
    (r"Maandelijkstarief", "Tarif mensuel"),
    (r"Jaarlijkstarief", "Tarif annuel"),
    (r"BTW\s*(\d+)\s*%\s*inbegrepen", r"TVA \1 % incluse"),
    (r"BTW\s+niet\s+inbegrepen", "TVA non incluse"),
    (r"TotalEnergies Elektriciteit", "TotalEnergies Electricité"),
    (r"Verbruik tussen ([\d.]+) & ([\d.]+) kWh", r"Consommation entre \1 et \2 kWh"),
    (r"Bijdrage op de energie", "Cotisation sur l’énergie"),
    (r"Aansluitingsvergoeding", "Redevance de raccordement"),
    (r"Ter beschikking gesteld vermogen", "Terme de puissance"),
    (
        r"Hoofdverblijfplaats zonder sociaal tarief",
        "Résidence principale sans tarif social",
    ),
    (
        r"Bijdrage voor openbaredienstverplichtingen",
        "Droit pour le financement des Obligations de Service Public",
    ),
    (r"maandelijkse prijzen", "prix mensuels"),
    # The feed-in block's heading, on the feed-in cards published beside the
    # product cards since October 2026 and on the product cards before, which
    # mark it with their footnote's two to four stars ("Injectie***").
    (
        r"Injectie(\**)\s*\(Vergoeding voor de overdracht\)",
        r"Injection\1 (Compensation pour la rétrocession)",
    ),
    (r"(?m)^Injectie$", "Injection"),
    # The monthly block's heading on the variable product cards before
    # October 2026, its consumption and feed-in columns side by side.
    (r"(?m)^Verbruik Injectie$", "Consommation Injection"),
    (r"maandelijkse injectieprijzen", "prix mensuels de l'injection"),
    (r"Enkelvoudige Meter:", "Compteur Simple :"),
    (r"Piekuren:", "Heures Pleines :"),
    (r"Daluren:", "Heures Creuses :"),
    (r"Meter Excl\. Nacht:", "Compteur Excl. Nuit :"),
    (r"PIEKuren:", "Heures PIC :"),
)

_DUTCH_MONTHS: dict[str, str] = {
    "januari": "janvier",
    "februari": "février",
    "maart": "mars",
    "april": "avril",
    "mei": "mai",
    "juni": "juin",
    "juli": "juillet",
    "augustus": "août",
    "september": "septembre",
    "oktober": "octobre",
    "november": "novembre",
    "december": "décembre",
}
_DUTCH_MONTH_RE = re.compile(rf"\b({'|'.join(_DUTCH_MONTHS)})(?=\s+\d{{4}})")


def is_dutch_card(text: str) -> bool:
    """Whether the card is the Dutch edition: its title says Tariefkaart."""
    return "Tariefkaart" in text


def in_french(text: str) -> str:
    """The Dutch card's text with the labels the parsers read put in French,
    and its months, so the publication label reads as on a French card."""
    for pattern, french in _DUTCH_LABELS:
        text = re.sub(pattern, french, text)
    return _DUTCH_MONTH_RE.sub(lambda m: _DUTCH_MONTHS[m.group(1)], text)


def _printed_energy_index(energy: EnergyRates) -> float | None:
    """The index a card's month-indexed rates are printed at, solved off
    their own formulas, or ``None`` for a leg without one.

    The median of the columns, Impact having one: on some cards they solve a
    few tenths of a EUR/MWh apart, far more than the hundredth of a cent each
    rate is rounded to (myDrive and myEssential in Wallonia, October 2026:
    164,26 to 164,72 across the columns), so no single one sets the month.
    """
    if not (isinstance(energy, VariableRates) and energy.month_indexed):
        return None
    indices = [
        (rate - base) / factor
        for rate, factor, base in (
            (energy.current, energy.formula_factor, energy.formula_base),
            (energy.peak, energy.formula_factor_peak, energy.formula_base_peak),
            (
                energy.offpeak,
                energy.formula_factor_offpeak,
                energy.formula_base_offpeak,
            ),
            (
                energy.exclusive_night,
                energy.formula_factor_exclusive_night,
                energy.formula_base_exclusive_night,
            ),
        )
        if rate is not None and factor and base is not None
    ]
    return median(indices) if indices else None
