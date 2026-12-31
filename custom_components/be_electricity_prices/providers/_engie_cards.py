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

"""Engie: the product legs its card prints.

The EPEX DAM formulas and their coefficients, the Flextime slot rates and the
feed-in leg. Engie names two different EPEX DAM indices on the same card and
they are not interchangeable, which is most of why this is the long half.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import Any

from ._engie_overlays import _GREEN_OPTION_HEAD_RE, _row_unit
from ._parse import (
    LINE_BREAK,
    SIGN_CHARS,
    UNIT_WORD,
    parse_sign,
    stated_unit,
    to_float,
)
from ._pdf import _MONTH_NAMES, vat_multiplier
from ._rates import (
    DynamicRates,
    EnergyRates,
    InjectionRates,
    TariffKind,
    TimeOfUseRates,
    VariableRates,
    fixed_or_variable_rates,
)
from ._validity import label_month_end
from .base import ExtractorError


def _index_formulas(
    text: str, printed: float, vat: float, index: str = "EPEXDAM"
) -> dict[str, tuple[float, float]]:
    """Per-band ``(factor, base)`` in EUR/kWh for the leg printing ``printed``,
    on the formulas over ``index``: EPEXDAM, or the ENDEX101 of Easy Variable.

    Both legs' formula blocks live on the same card and the two-column PDF
    interleaves them, so binding by document order is exactly the mistake the
    OCTA+ card punished. Bind by ARITHMETIC instead: evaluate each candidate at
    the index the card states and keep the block whose unlabelled-or-Normal row
    reproduces the price this leg actually prints. That is self-verifying, it
    survives a reordering, and it fails closed - no match means the caller
    keeps the printed value rather than billing a formula bound to the wrong
    leg. A block whose card says its formulas give another unit than c€/kWh,
    or says nothing on a card that should (``_result_holds``), is refused the
    same way.

    ``vat`` is the multiplier this leg is printed on: 1.06 for a residential
    consumption row, 1.0 for injection, which is VAT-exempt.
    """
    value = _card_index(text, index)
    if value is None:
        return {}
    # Group into contiguous blocks. Each block opens on its Normal / bare row
    # and its band rows follow, so a band can never be lifted out of the other
    # leg's block - which is exactly what a flat scan did, pairing this leg's
    # Normal with the other leg's Heures pleines.
    blocks: list[dict[str, tuple[float, float]]] = []
    # Where each block's last row ends, which its result sentence follows.
    ends: list[int] = []
    for row in _INDEX_FORMULA_RES[index].finditer(text):
        label, sign, base_s, factor_s = row.groups()
        # The card states c/kWh per EUR/MWh of index, so onto a EUR/kWh spot
        # the factor carries a x10 and the base a /100.
        factor = to_float(factor_s) * 10.0 * vat
        base = parse_sign(sign or "+") * to_float(base_s) / 100.0 * vat
        slot = " ".join((label or "").split()).lower()
        key = _EPEXDAM_BAND.get(slot)
        if key == "single" or (key is not None and not blocks):
            blocks.append({})
            ends.append(row.end())
        elif blocks:
            # A row of the open block, read or not: the sentence comes after
            # the last of them.
            ends[-1] = row.end()
        if key is None:
            # A label this card generation invented.
            continue
        blocks[-1].setdefault(key, (factor, base))
    for block, end in zip(blocks, ends, strict=True):
        single = block.get("single")
        if single is None:
            continue
        if abs((single[0] * value / 1000.0 + single[1]) - printed) <= 1e-4:
            return block if _result_holds(text, _result_unit(text, end)) else {}
    # No block reproduces this leg's printed price: the caller keeps that
    # price rather than billing a formula bound to the wrong leg.
    return {}


def _band_coefficients(
    text: str,
    printed_single: float,
    vat: float,
    bands: tuple[str, ...],
    printed_bands: tuple[float, ...],
    index_name: str = "EPEXDAM",
) -> tuple[tuple[float, float], ...] | None:
    """The ``(factor, base)`` pair of each of ``bands``, the three Flextime
    slots or the two registers, of the leg printing ``printed_single`` on its
    Normal row, or ``None``.

    Bound through :func:`_index_formulas`, so the block is the one whose
    Normal row reproduces this leg's printed figure, and then held to the
    same test per band: each pair has to reproduce the band's own printed
    figure in ``printed_bands`` at the index the card states. A row that does
    not is a layout the card has not printed before, and the answer is the
    printed figures, not some formulas and a guess.
    """
    coefs = _index_formulas(text, printed_single, vat, index_name)
    index = _card_index(text, index_name)
    if index is None or any(band not in coefs for band in bands):
        return None
    pairs = tuple(coefs[band] for band in bands)
    for (factor, base), printed in zip(pairs, printed_bands, strict=True):
        if abs((factor * index / 1000.0 + base) - printed) > 1e-4:
            return None
    return pairs


def _extract_energy(
    text: str, kind: TariffKind, *, professional: bool = False
) -> EnergyRates:
    # Engie prints the yearly fee in three different layouts:
    #
    # 1. Standard cards (Easy / Dynamic / Empty House): the fee sits on
    #    the same logical row as "Type d'usage", e.g. "65,00 €/an Type
    #    d'usage".
    # 2. Empower variants (Variable / Flextime): the fee is the first
    #    number on the "Prix mensuels" row, just before "Consommation(2)".
    #    The card has no "Type d'usage" anchor at all.
    # 3. The Flemish Empower cards of June 2025: beside its heading,
    #    "Redevance fixe(1) 85,00 €/an".
    #
    # Try the standard anchor first, fall back to the Empower layouts, and
    # raise if none matches: every residential Engie card the
    # integration covers carries a yearly fee, so a miss is a layout drift
    # rather than a fee-free contract.
    #
    # The fee is read from the start of its digits, and the blanks before
    # "Type" and "d'usage", a line break among them, as one run: tried from
    # each digit of a long number, and with "\s*\n?\s*" free to split a run
    # of blanks at any place, each cost the square of its run. The Empower
    # row's line break is read one way for the same reason.
    fee_match = re.search(r"(?<!\d)(\d+[,.]\d+)\s*€/an\s*Type\s*d[©']usage", text)
    if fee_match is None:
        fee_match = re.search(
            rf"Prix\s+mensuels{LINE_BREAK}(\d+[,.]\d+)\s+Consommation", text
        )
        if fee_match is not None:
            fee_unit = stated_unit(
                text, _FEE_HEADER_RE, fee_match.span(1), before=_HEADER_REACH
            )
            if fee_unit != _FEE_UNIT:
                raise ExtractorError(
                    f"Engie: yearly fee headed {fee_unit!r}, expected {_FEE_UNIT!r}"
                )
    fee_match = fee_match or _FEE_BESIDE_HEADER_RE.search(text)
    if fee_match is None:
        raise ExtractorError("Engie: yearly fee row not found")
    yearly_fee = to_float(fee_match.group(1))

    if kind == "dynamic":
        match = _FORMULA_RE.search(text)
        if not match:
            raise ExtractorError("could not parse Engie dynamic consumption formula")
        problem = _dynamic_unit_problem(text, match)
        if problem is not None:
            raise ExtractorError(f"Engie: dynamic consumption formula {problem}")
        # Groups: (base_sign, base_magnitude, factor_sign, factor_magnitude,
        # quarter-hour suffix).
        base_pre_vat_cents, factor_pdf = _signed_pair(match)
        vat = _vat_multiplier(text, professional=professional)
        # PDF formula yields c€/kWh hors TVA from BELPEX in EUR/MWh; spot
        # is EUR/kWh = EUR/MWh / 1000:
        #   factor_eur_kwh = factor_pdf * vat * 1000 / 100 = factor_pdf * vat * 10
        #   base_eur_kwh   = base_cents  * vat / 100
        # The grid is the one the card's index names. From October 2025 the
        # formula is (B x eSpot_15) + A, eSpot_15 being the Belgian day-ahead
        # EPEX price for that specific quarter-hour (engie.be/dynamic-tarief),
        # so keep the native 15-minute slots rather than the hourly mean.
        # The cards before it name the hourly eSpot.
        return DynamicRates(
            factor=factor_pdf * vat * 10.0,
            base=base_pre_vat_cents * vat / 100.0,
            yearly_fixed_fee=yearly_fee,
            quarter_hourly=match.group(5) is not None,
        )

    # Capture the whole Consommation(2) row up to the newline. Most
    # contracts have 4 prices + 1 trailing renewables column; Empty House
    # and similar mono-only tariffs have just 1 price + 1 renewables.
    consumption = re.search(r"Consommation\(2\)([^\n]+)", text)
    if not consumption:
        raise ExtractorError(f"could not parse Engie {kind} consumption block")
    row_unit = _row_unit(text)
    unit = row_unit or stated_unit(
        text, _ROW_HEADER_RE, consumption.span(), before=_HEADER_REACH
    )
    if unit not in _PRICE_HEADERS:
        raise ExtractorError(
            f"Engie: {kind} prices headed {unit!r}, expected one of "
            f"{sorted(_PRICE_HEADERS)!r}"
        )
    nums = [to_float(n) for n in re.findall(r"[\d,.]+", consumption.group(1))]
    # Last column is the regional renewables levy; drop it, what remains
    # is the price columns. A row stating its own unit holds prices alone.
    prices = nums[:-1] if len(nums) >= 2 and row_unit is None else nums
    start = consumption.start()
    if _GREEN_OPTION_HEAD_RE.search(text, max(0, start - _HEADER_REACH), start):
        # The pro Direct Online cards, and the pro Easy and Flow and the
        # residential Direct ones up to September 2025, head a green option
        # column, "Option énergie verte(4)", before the renewables one. The household takes it or
        # not, so the rates are read without it and resolve_green_option adds
        # it where the registry asks.
        prices = prices[:-1]
    peak: float | None
    offpeak: float | None
    excl_night: float | None
    if len(prices) == 4:
        # Standard layout: Normal | Bi-pleines | Bi-creuses | Excl. nuit
        mono, peak, offpeak, excl_night = (p / 100.0 for p in prices)
    elif len(prices) == 7:
        # Empower Variable with Flextime: Normal | Bi-pleines | Bi-creuses
        # | Flextime pleines | Flextime creuses | Flextime super-creuses |
        # Exclusif nuit. The variable contract uses the bi-horaire pair;
        # the Flextime contract returns the TOU triplet directly.
        if kind == "tou":
            tou = TimeOfUseRates(
                peak=prices[3] / 100.0,
                transition=prices[4] / 100.0,
                offpeak=prices[5] / 100.0,
                yearly_fixed_fee=yearly_fee,
                weekend_rule="weekend_no_peak",
            )
            # The same EPEXDAM sentence as Empower Variable, printed on the
            # same card: each Flextime band is a formula on the DELIVERY
            # month's mean and the triplet above is last month's. Bound by
            # the Normal row this leg prints, like the bi-hourly pairs.
            flex = _band_coefficients(
                text,
                prices[0] / 100.0,
                _vat_multiplier(text, professional=professional),
                _FLEXTIME_BANDS,
                (tou.peak, tou.transition, tou.offpeak),
            )
            if flex is None:
                return tou
            (f_peak, b_peak), (f_trans, b_trans), (f_off, b_off) = flex
            return replace(
                tou,
                month_indexed=True,
                formula_factor_peak=f_peak,
                formula_base_peak=b_peak,
                formula_factor_transition=f_trans,
                formula_base_transition=b_trans,
                formula_factor_offpeak=f_off,
                formula_base_offpeak=b_off,
            )
        mono = prices[0] / 100.0
        peak = prices[1] / 100.0
        offpeak = prices[2] / 100.0
        excl_night = prices[6] / 100.0
    elif len(prices) == 1:
        # Mono-only tariffs (e.g. Empty House for vacant properties).
        mono = prices[0] / 100.0
        peak = offpeak = excl_night = None
    else:
        raise ExtractorError(
            f"unexpected price column count for Engie {kind}: {len(prices)}"
        )

    if kind == "tou":
        # 7-price Empower Variable layout was the only path here; if we
        # arrive with kind="tou" but a 4-price row, the user picked
        # Flextime on a card that doesn't carry it.
        raise ExtractorError(
            "Engie Empower Flextime requires the 7-price Empower row "
            "(Flextime triplet); not present in this card."
        )

    rates = fixed_or_variable_rates(
        kind,
        single=mono,
        peak=peak,
        offpeak=offpeak,
        exclusive_night=excl_night,
        yearly_fixed_fee=yearly_fee,
    )
    # Empty House prints the footnote over its one price, with no pair to band.
    if _IMPACT_PAIR_RE.search(text) or (
        offpeak is not None and _IMPACT_FOOTNOTE_RE.search(text)
    ):
        rates = replace(rates, day_night_under_impact=True)
    if not isinstance(rates, VariableRates) or mono is None:
        return rates
    # Empower Variable and Empty House index consumption on the DELIVERY
    # month's EPEXDAM and print a price computed from the last month whose
    # value is known.
    vat = _vat_multiplier(text, professional=professional)
    coefs = _index_formulas(text, mono, vat)
    if coefs:
        return replace(rates, month_indexed=True, **_formula_fields(coefs))
    # Easy Variable indexes on ENDEX101 instead, the futures average of the
    # month BEFORE delivery, and names the month's value, so its rates are
    # the month's own and stay billed as printed. Its formulas are "valables
    # pour tous les contrats conclus en <mois>": they are kept for a signing
    # cohort, which bills them at each later month's value.
    endex = _card_index(text, "ENDEX101")
    coefs = _index_formulas(text, mono, vat, "ENDEX101")
    if not coefs or endex is None:
        return rates
    return replace(
        rates,
        forward_indexed=True,
        index_realised=endex / 1000.0,
        **_formula_fields(coefs),
    )


def _formula_fields(coefs: dict[str, tuple[float, float]]) -> dict[str, Any]:
    """The ``formula_*`` fields of a variable leg, from the per-band pairs
    :func:`_index_formulas` bound."""
    none2: tuple[float | None, float | None] = (None, None)
    return {
        "formula_factor": coefs["single"][0],
        "formula_base": coefs["single"][1],
        "formula_factor_peak": coefs.get("peak", none2)[0],
        "formula_base_peak": coefs.get("peak", none2)[1],
        "formula_factor_offpeak": coefs.get("offpeak", none2)[0],
        "formula_base_offpeak": coefs.get("offpeak", none2)[1],
        # The card prices a night circuit separately, "Exclusif nuit = 2,4510
        # + (0,1005 x EPEXDAM)", between the mono 0,1171 and the off-peak
        # 0,0988. Routing it onto either neighbour is wrong on the meter that
        # draws the volume.
        "formula_factor_exclusive_night": coefs.get("exclusive_night", none2)[0],
        "formula_base_exclusive_night": coefs.get("exclusive_night", none2)[1],
    }


def _extract_injection(
    text: str, kind: TariffKind, *, professional: bool = False
) -> InjectionRates:
    # The first "Injection(3)" row is the applicable rate (a second row is
    # the annual estimate, "Prix annuels estimés", the same formulas on the
    # VREG's estimated annual index). Its columns mirror the consumption row:
    #   normal | bi-pleines | bi-creuses | flextime pleines |
    #   flextime creuses | flextime super-creuses | ...
    row = re.search(r"Injection\(3\)\s+([^\n]+)", text)
    nums = (
        [to_float(t) for t in row.group(1).split() if re.fullmatch(r"[\d,.]+", t)]
        if row
        else []
    )
    current = nums[0] / 100.0 if nums else None

    peak: float | None = None
    transition: float | None = None
    offpeak: float | None = None
    slot_coefs: tuple[tuple[float, float], ...] | None = None
    register_coefs: tuple[tuple[float, float], ...] | None = None
    bi_hourly = False
    if kind in ("fixed", "variable") and len(nums) >= 3 and nums[1:3] != nums[:1] * 2:
        # The cards up to February 2025 print one feed-in rate per register,
        # "Injection(3) 6,654 8,059 3,167" under Normal, Bihoraire heures
        # pleines and Bihoraire heures creuses, where the later ones print
        # the Normal rate three times. A two-register meter is credited each
        # register at its own (``bi_hourly``), a single-register one at the
        # Normal rate.
        peak = nums[1] / 100.0
        offpeak = nums[2] / 100.0
        bi_hourly = True
    if kind == "tou" and len(nums) >= 6:
        # Empower Flextime: the feed-in tariff varies by slot, so surface
        # the per-slot triplet (columns 4-6) the pricing engine selects via
        # tou_slot(). Columns 1-3 are the single / bi-horaire rates the
        # non-Flextime variants use; they're identical to each other here.
        peak = nums[3] / 100.0
        transition = nums[4] / 100.0
        offpeak = nums[5] / 100.0
        # And each slot is its own EPEXDAM formula, printed at the previous
        # month's index like the rest of the card. Not grossed: injection is
        # exempt on the residential edition and HTVA throughout on the
        # professional one, which is credited as printed.
        if current is not None:
            slot_coefs = _band_coefficients(
                text, current, 1.0, _FLEXTIME_BANDS, (peak, transition, offpeak)
            )

    formulas = list(_FORMULA_RE.finditer(text))
    factor: float | None = None
    base: float | None = None
    formula: str | None = None
    # Only Dynamic cards carry a spot injection formula (the second
    # BELPEX formula on the card). Gate on kind so a future indexed or
    # variable card that happens to print a price formula can't flip the
    # injection taxonomy to a spot factor/base shape. A formula its card
    # states in another unit is left out as a missing one is, and the
    # printed Injection(3) figure credited.
    if (
        kind == "dynamic"
        and len(formulas) >= 2
        and _dynamic_unit_problem(text, formulas[1]) is None
    ):
        injection_match = formulas[1]
        # Groups: (base_sign, base_magnitude, factor_sign, factor_magnitude).
        base_pdf_cents, factor_pdf = _signed_pair(injection_match)
        # Both sides are printed on the card's own VAT basis and credited on
        # it: residential injection is VAT-exempt, professional injection is
        # HTVA.
        factor = factor_pdf * 10.0
        base = base_pdf_cents / 100.0
        formula = injection_match.group(0)
    month_indexed = False
    forward_indexed = False
    if kind == "variable" and current is not None:
        # The same EPEXDAM story as the energy leg: "Les prix d'injection sont
        # indexes en utilisant le parametre EPEXDAM. La valeur du EPEXDAM du
        # mois en cours ne sera connue qu'en fin de mois", so the printed
        # Injection(3) figure is the formula on the PREVIOUS month.
        #
        # Restricted to the variable kind on purpose. Flextime matches the
        # same anchor but prints THREE distinct injection coefficient pairs,
        # one per TOU slot, which travel on the per-slot fields above: writing
        # its Normal row here as well would store a fourth formula that
        # nothing reads, because the per-slot rates win. The ENDEX101 cards
        # name a futures average published in ADVANCE, so their printed figure
        # is the billed rate with no lag to correct, and their pair is kept
        # for a signing cohort alone (``forward_indexed``).
        #
        # Injection is not grossed on either edition: residential is exempt,
        # and a professional card is HTVA throughout and credited as printed.
        # The card proves it - its injection formula reproduces the printed
        # figure with no 1,06 while the energy one needs it.
        for index in ("EPEXDAM", "ENDEX101"):
            single = _index_formulas(text, current, 1.0, index).get("single")
            if single is not None:
                factor, base = single
                month_indexed = index == "EPEXDAM"
                forward_indexed = not month_indexed
                formula = f"{base * 100.0:.4f} + ({factor / 10.0:.4f} x {index})"
                if peak is not None and offpeak is not None:
                    # Each register has its own formula beside the Normal one,
                    # "Tarif bihoraire heures pleines = 0,0300 + (0,0737 x
                    # EPEXDAM)", bound and checked the same way. A pair whose
                    # formulas do not reproduce it is credited as printed, as
                    # a Flextime triplet is.
                    register_coefs = _band_coefficients(
                        text, current, 1.0, ("peak", "offpeak"), (peak, offpeak), index
                    )
                break
    if slot_coefs is not None:
        month_indexed = True
        formula = "Flextime: " + "; ".join(
            f"{slot} {b * 100.0:.4f} + ({f / 10.0:.4f} x EPEXDAM)"
            for slot, (f, b) in zip(
                ("peak", "transition", "offpeak"), slot_coefs, strict=True
            )
        )
    if current is None and factor is None and peak is None:
        raise ExtractorError("Engie: feed-in price not found")
    none2: tuple[float | None, float | None] = (None, None)
    peak_c, trans_c, off_c = slot_coefs if slot_coefs is not None else (none2,) * 3
    if register_coefs is not None:
        peak_c, off_c = register_coefs
    return InjectionRates(
        current=current,
        factor=factor,
        base=base,
        formula=formula,
        month_indexed=month_indexed,
        forward_indexed=forward_indexed,
        peak=peak,
        transition=transition,
        offpeak=offpeak,
        bi_hourly=bi_hourly,
        factor_peak=peak_c[0],
        base_peak=peak_c[1],
        factor_transition=trans_c[0],
        base_transition=trans_c[1],
        factor_offpeak=off_c[0],
        base_offpeak=off_c[1],
        # "Le prix d'injection est soumis a la TVA (21%)" on the
        # professional card, against "n'est pas soumis a la TVA" on the
        # residential one.
        vat_applies=professional,
        # The card only prints the figure. The injection conditions fix it:
        # "Le prix d'injection de votre Contrat est toujours du meme type
        # (variable ou fixe) que le prix d'electricite de votre contrat de
        # fourniture" (art. 7.1, version 202510), and engie.be says a fixed
        # contract keeps both prices "pour la duree de votre contrat". So a
        # signing cohort keeps the figure its own card printed (issue #177).
        # Read off the heading, so a redesign that drops it falls back to a
        # figure that tracks each month's card.
        fixed_for_term=kind == "fixed" and bool(_FIXED_PRICES_RE.search(text)),
    )


def _signed_pair(formula: re.Match[str]) -> tuple[float, float]:
    """The base and the factor of an eSpot formula, signed, as printed."""
    return (
        parse_sign(formula.group(1) or "+") * to_float(formula.group(2)),
        parse_sign(formula.group(3) or "+") * to_float(formula.group(4)),
    )


def _dynamic_unit_problem(text: str, formula: re.Match[str]) -> str | None:
    """How the units the Dynamic card states for its table formula
    ``formula`` differ from the ones its cards have printed, or None.

    The readers take the formula in c€/kWh on eSpot in €/MWh, which the
    formula itself does not say. Three statements do: the heading of the
    column it is printed in, the sentence under the footnote restating it,
    and the footnote's unit for eSpot.
    """
    header = stated_unit(text, _PRICE_HEADER_RE, formula.span(), before=_HEADER_REACH)
    if header not in _PRICE_HEADERS:
        expected = " or ".join(sorted(_PRICE_HEADERS))
        return f"priced in {header or 'no stated unit'}, expected {expected}"
    pair = _signed_pair(formula)
    copy = next(
        (
            restated
            for restated in _ESPOT_FORMULA_RE.finditer(text, formula.end())
            if _signed_pair(restated) == pair
        ),
        None,
    )
    result = None if copy is None else _result_unit(text, copy.end())
    if not _result_holds(text, result):
        return f"stated to give {result or 'no stated unit'}, expected {_RESULT_UNIT}"
    index = stated_unit(text, _ESPOT_UNIT_RE, formula.span(), after=_ESPOT_REACH)
    if index != _ESPOT_UNIT:
        return f"on eSpot in {index or 'no stated unit'}, expected {_ESPOT_UNIT}"
    return None


def _result_unit(text: str, end: int) -> str | None:
    """The unit the sentence under a formula, or a block of them, ending at
    ``end`` says they give, or None where the card prints none."""
    return stated_unit(text, _RESULT_UNIT_RE, (end, end), after=_RESULT_REACH)


def _result_holds(text: str, unit: str | None) -> bool:
    """Whether ``unit``, what the sentence under a formula says it gives
    (:func:`_result_unit`), is the unit the formula is read in: c€/kWh, or no
    sentence at all on a card for a month before the cards printed one.

    A card from October 2025 on, or one naming no month, has to print it: the
    heading over the formulas states the unit of the printed prices, which a
    formula restated in €/MWh with its sentence dropped would leave true.
    """
    if unit is not None:
        return unit == _RESULT_UNIT
    month = label_month_end(_extract_publication_month(text))
    return month is not None and month < _RESULT_SINCE


def _extract_publication_month(text: str) -> str:
    """The month the card is for, "contrats conclus en Novembre 2026"."""
    match = re.search(
        r"contrats conclus en\s+([A-Za-zéûÉÛ]+\s+\d{4})",
        text,
    )
    return match.group(1) if match else ""


# Engie's formula prints either "Formule de prix hors TVA -1,3135 + (0,1095 x
# eSpot_15)" (consumption: positive base usually, negative for injection),
# but a future re-render could flip either side to a Unicode minus or any
# of the dashes from _parse.SIGN_CHARS. Accept the full sign-class on both
# the base and the factor so the regex doesn't silently miss after a
# punctuation drift, and route through parse_sign for the magnitude.
#
# The index is eSpot_15 from the October 2025 card on and the hourly eSpot
# before it ("1,3163 + (0,1019 x eSpot)" in September 2025), so the fifth
# group records which one the card names. The blanks before the base's sign
# are taken whole: shared with those after it when no sign is printed, a run
# of blanks was split between the two in every way.
_FORMULA_RE = re.compile(
    rf"Formule de prix\s+hors\s+TVA\s++([{SIGN_CHARS}]?)\s*([\d,.]+)\s*\+\s*"
    rf"\(([{SIGN_CHARS}]?)\s*([\d,.]+)\s*x\s*eSpot(_15)?\)"
)
# The footnote under the table restates each formula without the lead
# ("0,7134 + (0,1039 x eSpot_15)"), in the same groups. A copy starts at its
# sign or at the first of its digits, the sign taking the blanks after it:
# found from inside a run of digits or blanks, each place of a long run was a
# start of its own and read the rest of the run again.
_ESPOT_FORMULA_RE = re.compile(
    rf"(?:([{SIGN_CHARS}])\s*+)?(?<![\d,.])([\d,.]++)\s*\+\s*"
    rf"\(([{SIGN_CHARS}]?)\s*([\d,.]+)\s*x\s*eSpot(_15)?\)"
)
# The Dynamic card heads the column its two formulas are printed in "Prix par
# kWh (€cent/kWh)" up to December 2025 and "Prix par kWh (c€/kWh)" from
# January 2026, its only heading of the kind, which ends 143 to 309
# characters ahead of the formulas on every archived card.
_PRICE_HEADER_RE = re.compile(r"Prix\s+par\s+kWh\s*\(([^)\n]{0,30})\)")
_PRICE_HEADERS = frozenset({"€cent/kWh", "c€/kWh"})
_HEADER_REACH = 450
# The other cards head their "Consommation(2)" row's prices the same way, or
# "Prix de consommation par kWh (c€/kWh)" on Empower Flextime, and it is the
# only statement of their unit: a price restated in €/kWh would read a
# hundredth of itself. Every archived card prints one, ending 216 characters
# ahead of the row at the farthest. The Flextime cards print their fee as the
# row's first figure under "Redevance fixe(1) €/an", 237 characters ahead at
# the farthest, where the others print it beside its unit.
_ROW_HEADER_RE = re.compile(
    r"Prix\s+(?:de\s+consommation\s+)?par\s+kWh(?:\(\d+\))?\s*\(([^()\n]{0,30})\)"
)
_FEE_HEADER_RE = re.compile(r"Redevance\s+fixe\(\d+\)\s*([^\s()]{1,30})")
_FEE_UNIT = "€/an"
_FEE_BESIDE_HEADER_RE = re.compile(r"Redevance\s+fixe\(\d+\)\s+(\d+[,.]\d+)\s*€/an")
# The heading of every fixed card, Easy and Empower, residential and pro, on
# every archived month since November 2023: "Prix fixes électricité pour les
# contrats conclus en Août 2026". The variable cards read "Prix variables".
_FIXED_PRICES_RE = re.compile(
    r"Prix\s+fixes\s+[ée]lectricit[ée]\s+pour\s+les\s+contrats\s+conclus"
)
# The footnote under the table quotes the index "Les cotations eSpot_15 sont
# exprimées en €/MWh" ("eSpot" up to September 2025), the card's only sentence
# of the kind, which ends 1811 to 3658 characters after the formulas.
_ESPOT_UNIT_RE = re.compile(rf"eSpot(?:_15)?\s+sont\s+exprimées\s+en\s+{UNIT_WORD}")
_ESPOT_UNIT = "€/MWh"
_ESPOT_REACH = 4500
# What a formula gives, in the sentence under it: "Le résultat de cette
# formule est un montant exprimé en c€/kWh", or "de ces formules" under a
# block of them. Every archived card for October 2025 on prints it under
# every formula and block, ending 61 or 62 characters past the formula or the
# block's last row, and none for an earlier month does, so a formula with
# nothing under it reads as it always did on those cards only. The reach
# leaves a few lines of room, now that a sentence beyond it refuses the
# formula, and stays well short of the next block's sentence, 1306
# characters on at the nearest, which says the same and would stand in for
# one dropped.
_RESULT_UNIT_RE = re.compile(
    r"Le\s+résultat\s+de\s+(?:cette\s+formule|ces\s+formules)\s+est\s+un\s+"
    rf"montant\s+exprimé\s+en\s+{UNIT_WORD}"
)
_RESULT_UNIT = "c€/kWh"
_RESULT_REACH = 300
_RESULT_SINCE = date(2025, 10, 1)
# Empower Variable / Empty House index BOTH legs on the monthly EPEXDAM and say
# so: "Le prix de l'electricite est indexe mensuellement. Le parametre
# d'indexation est la moyenne arithmetique des cotations journalieres Day Ahead
# EPEX SPOT Belgium (ci-apres EPEXDAM) durant le mois de fourniture", and "La
# valeur du EPEXDAM du mois en cours ne sera connue qu'en fin de mois. A titre
# informatif, les prix indiques sont bases sur la derniere valeur du EPEXDAM
# connue (Mars 2026: 92,57 EUR/MWh)."
#
# Two spellings, both on cards in the tree:
#   Empower     "- Normal = 2,1552 + (0,1171 x EPEXDAM)", one row per band
#   Empty House "3,2150 + (0,2150 x EPEXDAM)", bare, one row full stop
# Easy Variable prints the first over ENDEX101: "- Normal = 2,6113 + (0,1152 x
# ENDEX101)".
#
# A row starts at its dash, its sign or its first digit, never inside a run of
# blanks or digits, and the label starts past the blanks after its dash. A
# formula found from a blank or from inside a number is the one found from
# where these start, but each place of a long run was a start of its own and
# read the rest of the run again: the square of the run.
#
# The January 2024 cards write the index "EPEX DAM", with a space, in the
# formulas and in the sentence naming its value; every card since writes
# "EPEXDAM".
_EPEXDAM = r"EPEX\s?DAM"
_INDEX_SPELLINGS: dict[str, str] = {"EPEXDAM": _EPEXDAM, "ENDEX101": "ENDEX101"}
_INDEX_FORMULA_RES: dict[str, re.Pattern[str]] = {
    index: re.compile(
        rf"(?:[-\u2013]\s*([^=\s][^=\n]{{0,43}}?)\s*=\s*)?"
        rf"(?:([{SIGN_CHARS}])\s*)?(?<!\d)(\d+[,.]\d+)\s*\+\s*"
        rf"\((\d+[,.]\d+)\s*x\s*{spelling}\)",
        re.IGNORECASE,
    )
    for index, spelling in _INDEX_SPELLINGS.items()
}
# Exact labels, never a substring. The Empower card prints SEVEN energy rows,
# and "Flextime Heures pleines" contains "heures pleines": a substring match
# binds the Flextime band to the bi-hourly meter, 0,1388 against 0,1264 on the
# April card, ~10% high. An unmapped label is dropped rather than guessed - the
# Flextime triplet belongs to the tou kind, which carries no coefficients at
# all. The empty key is the Empty House card, whose single formula is printed
# bare with no "- <label> =" prefix.
_EPEXDAM_BAND: dict[str, str] = {
    "": "single",
    "normal": "single",
    "tarif bihoraire heures pleines": "peak",
    "tarif bihoraire heures creuses": "offpeak",
    "exclusif nuit": "exclusive_night",
    # The Empower card's three Flextime rows, on both legs. They ride in the
    # same block as the bi-hourly rows and are bound by the same Normal row.
    "flextime heures pleines": "flex_peak",
    "flextime heures creuses": "flex_transition",
    "flextime heures super-creuses": "flex_offpeak",
}
_FLEXTIME_BANDS: tuple[str, ...] = ("flex_peak", "flex_transition", "flex_offpeak")
# The Walloon cards head the day/night pair, beside "Normal", "Bihoraire /
# IMPACT (19) Heures pleines / PIC-MEDIUM | Heures creuses / ECO", and the
# Empower card "Bihoraire(17) / Impact(19)" over the same two: an Impact
# connection pays the pair by band whatever its meter (see
# FixedRates.day_night_under_impact). The slash is required, since the
# Dynamic and Empty House cards print "(Normal, Bihoraire ou IMPACT)" over
# their one formula.
_IMPACT_PAIR_RE = re.compile(
    r"Bihoraire\s*(?:\(\d+\)\s*)?/\s*IMPACT\b.{0,120}?creuses\s*/\s*ECO\b",
    re.IGNORECASE | re.DOTALL,
)
# The Walloon cards with a pair from November 2024 state the same rule in a footnote,
# kept under the head from April 2026: "Si vous optez pour la structure tarifaire
# incitative du gestionnaire de réseau ... le prix de l'énergie pour
# l'électricité consommée pendant les 2 plages horaires les plus chères ...
# est égal à celui du tarif bihoraire heures pleines. Et ... la plage horaire
# la moins chère ... heures creuses." The whole sentence is required: the
# Brussels cards print it for the "structure tarifaire évoluée" of 2028.
_IMPACT_FOOTNOTE_RE = re.compile(
    r"structure\s+tarifaire\s+incitative\b.{0,400}?plages\s+horaires\s+les\s+plus\s+"
    r"ch[eè]res\b.{0,120}?tarif\s+bihoraire\s+heures\s+pleines\b.{0,200}?plage\s+"
    r"horaire\s+la\s+moins\s+ch[eè]re\b.{0,120}?tarif\s+bihoraire\s+heures\s+creuses\b",
    re.IGNORECASE | re.DOTALL,
)


def _card_index(text: str, index: str) -> float | None:
    """The EUR/MWh value of ``index`` the card's printed prices were computed
    at."""
    match = _INDEX_VALUE_RES[index].search(text)
    return to_float(match.group(1)) if match else None


# "(Mars 2026: 92,57 EUR/MWh)" - the index the printed prices were computed at,
# and Easy Variable's "calcule sur la base du parametre ENDEX101 du mois =
# 118,12 EUR/MWh, d'application pour Aout 2026", the delivery month's own.
# The EPEXDAM value is read from the start of its digits, its bracket stops at
# the next "EPEXDAM connue (", which reads the same value, and in both the euro
# sign with the blanks after it is one optional piece: tried from each digit
# of a long run, run on from every heading, or with runs of blanks either side
# of an optional sign, each read its run again from every place in it.
_INDEX_VALUE_RES: dict[str, re.Pattern[str]] = {
    "EPEXDAM": re.compile(
        rf"{_EPEXDAM}\s+connue\s*\((?:(?!{_EPEXDAM}\s+connue\s*\()[^)])*?"
        r"(?<!\d)(\d+[,.]\d+)\s*(?:€\s*)?/\s*MWh",
        re.IGNORECASE,
    ),
    "ENDEX101": re.compile(
        r"ENDEX101\s+du\s+mois\s*=\s*(\d+[,.]\d+)\s*(?:€\s*)?/\s*MWh",
        re.IGNORECASE,
    ),
}
# The same sentence with the month it names: "connue (Septembre 2026: 156,41
# EUR/MWh)", with or without a space before the colon.
_EPEXDAM_NAMED_RE = re.compile(
    rf"{_EPEXDAM}\s+connue\s*\(\s*([^\W\d_]+)\s+(20\d{{2}})\s*:\s*(\d+[,.]\d+)"
    r"\s*(?:€\s*)?/\s*MWh",
    re.IGNORECASE,
)


def published_index(text: str) -> tuple[date, float] | None:
    """The EPEXDAM a card names for the month before it, as
    ``(month, EUR/kWh)``, or ``None``.

    "La valeur du EPEXDAM du mois en cours ne sera connue qu'en fin de mois. A
    titre informatif, les prix indiques sont bases sur la derniere valeur du
    EPEXDAM connue (Septembre 2026: 156,41 EUR/MWh)": the month that index
    closed at, and so what that month is billed on. The plain monthly mean
    of the day-ahead prices reproduces every value Engie printed from May to
    September 2026.
    """
    match = _EPEXDAM_NAMED_RE.search(text)
    if match is None:
        return None
    number = _MONTH_NAMES.get(match.group(1).lower())
    if number is None:
        return None
    return date(int(match.group(2)), number, 1), to_float(match.group(3)) / 1000.0


def _vat_multiplier(text: str, *, professional: bool = False) -> float:
    # The Dynamic formula is printed pre-VAT and scaled by this multiplier
    # (the only caller), so the phrase is mandatory: a reworded header
    # would otherwise fall back to vat_multiplier's 6% default silently
    # and mask a VAT-rate or wording change. Fail loud instead.
    if professional:
        # The professional card prices everything excluding VAT, so the
        # formula needs no scaling here; the snapshot carries vat_rate and
        # _resolve.apply_vat resolves it for the entry. Assert the header all
        # the same, so a card that starts printing VAT-inclusive numbers
        # fails loudly instead of silently under-pricing by 21%.
        if _VAT_EXCLUDED_RE.search(text) is None:
            raise ExtractorError("Engie: professional card is not marked tva exclue")
        return 1.0
    if _VAT_RE.search(text) is None:
        raise ExtractorError("could not parse Engie dynamic VAT multiplier")
    return vat_multiplier(text, _VAT_RE)


# Read from the start of the digits: tried from each digit of a long run, the
# run was read again from every one.
_VAT_RE = re.compile(r"(?<!\d)(\d+)\s*%\s*de\s*tva\s*comprise", re.IGNORECASE)
_VAT_EXCLUDED_RE = re.compile(r"Prix\s+tva\s+exclue", re.IGNORECASE)
