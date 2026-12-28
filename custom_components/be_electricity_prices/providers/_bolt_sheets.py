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

"""Bolt: the cards printed on sheets, from January 2027.

Up to December 2026 a card is one text for all three regions, with a rate
per meter register and its table of the last quarter's indices. The first
cards of January 2027, the Online ones, print the supply and the feed-in
apart, "Carte tarifaire de consommation" and "Carte tarifaire d'injection",
for Flanders alone. Each prints one price, none per meter register or band,
and with it the index it was worked out at and the formula:

    € 5,99/ mois 24,74 c€/kWh
    16,865 c€/kWh 1,179 × Belpex + 3,457 c€/kWh

The card calls that index the mean of the month before, but it is neither
October's nor November's: the December cards print their yearly estimate at
it. The bill is on "la cotation Belpex réelle", weighted by the load profile
over the period billed, as before, and no table of the quarter's indices is
printed any more.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from ._bolt_cards import (
    _RESIDENTIAL_VAT,
    _TABLE_TOLERANCE,
    _VAT_PHRASE_RE,
    _extract_yearly_fee,
)
from ._bolt_overlays import _extract_excise_bands
from ._parse import SIGN_CHARS, parse_sign, to_float
from ._pdf import vat_multiplier
from ._rates import EnergyRates, InjectionRates, VariableRates
from .base import ExtractorError, TaxOverlay


class Sheets(NamedTuple):
    """The two sheets of a card its prices are on."""

    consumption: str
    injection: str


_TITLE_RE = re.compile(
    r"^Carte tarifaire (?:de |d['’])(consommation|injection)[ \t]*$", re.MULTILINE
)
# "Flandres Électricité Résidentiel", under the title of each sheet.
_REGION_RE = re.compile(
    r"^(\w+) Électricité (?:Résidentiel|Professionnel)[ \t]*$", re.MULTILINE
)
_NUMBER = r"\d+(?:,\d+)?"
# "TTC", or "HTVA" on a professional card, over the one price.
_PRICE_RE = re.compile(
    r"^(TTC|HTVA)\s+Frais de plateforme \+ Prix de consommation\s+"
    rf"€\s*{_NUMBER}\s*/\s*mois\s+({_NUMBER})\s*c€/kWh",
    re.MULTILINE,
)
_FEED_IN_PRICE_RE = re.compile(
    rf"^Prix d['’]injection\s+(-?{_NUMBER})\s*c€/kWh", re.MULTILINE
)
# "16,865 c€/kWh 1,179 × Belpex + 3,457 c€/kWh": the index, then the formula,
# in one unit.
_FORMULA_RE = re.compile(
    rf"(?<![\d,-])(-?{_NUMBER})\s*c€/kWh\s+({_NUMBER})\s*×\s*Belpex\s*"
    rf"([{SIGN_CHARS}])\s*({_NUMBER})\s*c€/kWh"
)
# "1,179 × Belpex", which only a formula prints a figure before.
_FACTOR_RE = re.compile(rf"(?<!\d){_NUMBER}\s*[x×*]\s*Belpex")
_DECIMAL_RE = re.compile(r"(?<!\d)\d+,\d+")
# What follows the price on a sheet: the network table, or "Informations sur
# les éléments et la formule tarifaire d'injection".
_PRICES_END_RE = re.compile(r"^(?:Fluvius|Informations) ", re.MULTILINE)
_EXCISE = r"Droit d['’]accise spécial \(c€/kWh\)"
_FUND = r"Cotisation Fonds de l['’]énergie, non-résidentiel \(€/mois\)"
_CERTIFICATES = r"Certificats verts \(c€/kWh\)"
_COGENERATION = r"WKK \(c€/kWh\)"
_LEVY_PER_KWH_RE = re.compile(r"^.*\(c€/kWh\)", re.MULTILINE)
# The rates of the excise footnote, "0 - 3 000 kWh : 5,0329 c€/kWh".
_TIER_RATE_RE = re.compile(rf"kWh\s*:\s*({_NUMBER})\s*c€/kWh")
# "comprend le coût de l'énergie, les coûts des certi ficats verts et les
# coûts des certificats de cogénération", cut after "ficats" by the column
# beside it.
_GREEN_INCLUDED_RE = re.compile(
    r"prix indiqué pour l['’]énergie fournie comprend le coût de l['’]énergie, "
    r"les coûts des certi ?ficats"
)


def card_sheets(text: str) -> Sheets | None:
    """The sheets of a card printed on them, so that neither leg can be read
    off the other's, or ``None`` for a card printed as one text. A card
    without one of each is refused, and so is one for another region than
    Flanders, whose taxes and network no card on file shows."""
    _head, *parts = _TITLE_RE.split(text)
    if not parts:
        return None
    if parts[::2] != ["consommation", "injection"]:
        raise ExtractorError(
            f"Bolt: the card's sheets are {' and '.join(parts[::2])}, not one for "
            "the consumption and one for the injection"
        )
    regions = set(_REGION_RE.findall(text))
    if regions != {"Flandres"}:
        raise ExtractorError(
            "Bolt: a card on sheets for "
            f"{' and '.join(sorted(regions)) or 'no region'} is not read"
        )
    return Sheets(*parts[1::2])


def _require_one_price(sheet: str, read: str) -> None:
    """Refuse a sheet that prints a price beside those of ``read``, the row
    its one price is taken from: a day and a night price, say, which that one
    would be billed in place of."""
    prices = _PRICES_END_RE.split(sheet, maxsplit=1)[0]
    beside = set(_DECIMAL_RE.findall(prices)) - set(_DECIMAL_RE.findall(read))
    if beside:
        raise ExtractorError(
            f"Bolt: the card prints {' and '.join(sorted(beside))} beside its one price"
        )


def _formula(sheet: str) -> tuple[float, float, float, str]:
    """The index, factor and base of the one formula ``sheet`` prints, in
    EUR/kWh, and the formula as printed."""
    found = _FORMULA_RE.findall(sheet)
    if len(set(found)) != 1 or len(found) != len(_FACTOR_RE.findall(sheet)):
        raise ExtractorError("Bolt: a sheet of the card prints not one formula")
    index, factor, sign, base = found[0]
    return (
        to_float(index) / 100.0,
        to_float(factor),
        parse_sign(sign) * to_float(base) / 100.0,
        f"Belpex * {factor} {sign} {base} c€/kWh",
    )


def _require_formula_price(printed: float, priced: float) -> None:
    """Refuse a sheet whose formula, at the index beside it, is not the price
    it prints (``_bolt_cards.check_quarter_table``)."""
    if abs(printed - priced) > _TABLE_TOLERANCE:
        raise ExtractorError(
            f"Bolt: the card's formula gives {priced * 100.0:.2f} c/kWh at the "
            f"index beside it, but it prints {printed * 100.0:.2f}"
        )


def sheet_energy(sheets: Sheets, *, professional: bool = False) -> VariableRates:
    """The supply, at its one price in every meter register and CWaPE band.

    Each register carries the formula as its own pair, so all bill on the
    single index (``cohort_legs._quarter_leg``). They are filled in all the
    same: a contract signed on an older card bills each register on its own
    index, and reads those off the card of the month billed
    (``month_registers.on_indices_of``), which without them left it on its
    signing card's quarter.
    """
    sheet = sheets.consumption
    found = _PRICE_RE.search(sheet)
    basis = "HTVA" if professional else "TTC"
    if found is None or found.group(1) != basis:
        raise ExtractorError(f"Bolt: no consumption price {basis} on the card")
    _require_one_price(sheet, found.group())
    price = to_float(found.group(2)) / 100.0
    vat = (
        1.0
        if professional
        else vat_multiplier(sheet, _VAT_PHRASE_RE, default=_RESIDENTIAL_VAT)
    )
    _index, factor, base, _printed = _formula(sheet)
    factor *= vat
    base *= vat
    registers = ("peak", "offpeak", "exclusive_night")
    legs: dict[str, Any] = {
        **dict.fromkeys(registers, price),
        **{f"formula_factor_{register}": factor for register in registers},
        **{f"formula_base_{register}": base for register in registers},
        **dict.fromkeys(("impact_pic", "impact_medium", "impact_eco"), price),
    }
    return VariableRates(
        current=price,
        yearly_fixed_fee=_extract_yearly_fee(sheet),
        formula=f"Belpex * {factor:.6g} + {base:.6g}",
        formula_factor=factor,
        formula_base=base,
        quarter_indexed=True,
        rlp_indexed=True,
        rlp_blend="wallonia",
        **legs,
    )


def check_sheet_price(text: str, energy: EnergyRates) -> None:
    """Refuse a variable card on sheets whose price ``energy``'s formula does
    not give at the index the card names. ``text`` is the card the formula is
    read off."""
    sheets = card_sheets(text)
    if (
        sheets is None
        or not isinstance(energy, VariableRates)
        or energy.formula_factor is None
    ):
        return
    index = _formula(sheets.consumption)[0]
    _require_formula_price(
        energy.current, energy.formula_factor * index + (energy.formula_base or 0.0)
    )


def sheet_injection(sheets: Sheets) -> InjectionRates:
    """The feed-in, one price whatever the register, and the formula both
    settlements bill (``_bolt_cards.with_spp_registers``)."""
    found = _FEED_IN_PRICE_RE.search(sheets.injection)
    if found is None:
        raise ExtractorError("Bolt: no feed-in price on the card")
    _require_one_price(sheets.injection, found.group())
    price = to_float(found.group(1)) / 100.0
    index, factor, base, printed = _formula(sheets.injection)
    _require_formula_price(price, factor * index + base)
    return InjectionRates(
        current=price, factor=factor, base=base, formula=printed, slot_indexed=True
    )


def _row(table: str, label: str) -> float | None:
    """The figure printed against ``label``, past the number of its footnote,
    or ``None`` where its cell is blank or its row holds a second one. Every
    figure prints decimals, which a footnote's number does not."""
    row = re.search(rf"^{label}(?:\s+\d)?\s+(\d+,\d++)(?!.*,\d)", table, re.MULTILINE)
    return None if row is None else to_float(row.group(1))


def _shifted_excise(table: str) -> float | None:
    """The household excise off the energy fund's row, or ``None`` where the
    figure there is the fund's own, or can be: an excise is no higher than
    the highest rate its footnote prints, where the fund's 10,07 is, and not
    the 0,00 of a fund a household does not owe."""
    figure = _row(table, _FUND) or 0.0
    rates = map(to_float, _TIER_RATE_RE.findall(table))
    return figure if 0.0 < figure <= max(rates, default=0.0) else None


def sheet_taxes(sheets: Sheets, *, professional: bool = False) -> TaxOverlay:
    """The levies of the Flemish card, on its own basis.

    The household card prints its figures one row low in French: the excise
    cell is blank and its 4,155 stands against the energy fund of a
    connection that is not residential, which a household does not owe. The
    Dutch card prints it against the excise. It prints no row for the green
    and cogeneration certificates, which it says its price includes; the
    professional card prints both beside its price. Any other levy per kWh is
    refused, not left out.
    """
    basis = "HTVA" if professional else "TTC"
    head = re.search(
        rf"^Taxes et redevances {basis}[ \t]*$", sheets.consumption, re.MULTILINE
    )
    if head is None:
        raise ExtractorError(f"Bolt: no taxes {basis} on the card")
    table = sheets.consumption[head.end() :]
    for label in _LEVY_PER_KWH_RE.findall(table):
        if not re.fullmatch(f"{_EXCISE}|{_CERTIFICATES}|{_COGENERATION}", label):
            raise ExtractorError(f"Bolt: the levy '{label}' is not read")
    excise, fund = _row(table, _EXCISE), _row(table, _FUND)
    if not professional:
        excise = _shifted_excise(table) if excise is None else excise
        fund = 0.0
    if excise is None:
        raise ExtractorError("Bolt: 'Droit d'accise spécial' row not found")
    if fund is None:
        raise ExtractorError("Bolt: 'Cotisation Fonds de l'énergie' row not found")
    rows = (_row(table, _CERTIFICATES), _row(table, _COGENERATION))
    green = [rate for rate in rows if rate is not None]
    included = _GREEN_INCLUDED_RE.search(table) is not None
    if len(green) != (0 if included else 2):
        raise ExtractorError(
            "Bolt: the card neither prints both certificate rows nor says its "
            "price includes them"
        )
    return TaxOverlay(
        federal_excise=excise / 100.0,
        federal_excise_bands=_extract_excise_bands(table, excise / 100.0),
        energy_contribution=0.0,
        flanders_renewables=sum(green) / 100.0,
        renewables_in_energy=included,
        energy_fund_eur_per_month=fund,
    )
