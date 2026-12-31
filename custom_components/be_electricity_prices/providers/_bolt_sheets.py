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
per meter register and its table of the last quarter's indices. The cards of
January 2027 are for one region each and print the supply and the feed-in
apart, "Carte tarifaire de consommation" and "Carte tarifaire d'injection".
Each prints one price, none per meter register or band, and, but for a fixed
price, the index it was worked out at and the formula:

    € 8,99/ mois 26,58 c€/kWh
    18,341 c€/kWh 1,179 × Belpex + 3,452 c€/kWh

The card calls that index the mean of the month before, and 183,41 is
December's. The bill is on "la cotation Belpex réelle", weighted by the load
profile over the period billed, as before, and no table of the quarter's
indices is printed any more.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, NamedTuple

from ..const import REGION_BRUSSELS, REGION_FLANDERS, REGION_WALLONIA
from ._bolt_cards import (
    _RESIDENTIAL_VAT,
    _TABLE_TOLERANCE,
    _VAT_PHRASE_RE,
    Promotion,
    _extract_promotion,
    _extract_yearly_fee,
)
from ._bolt_overlays import _extract_excise_bands
from ._parse import SIGN_CHARS, parse_sign, to_float
from ._pdf import vat_multiplier
from ._rates import (
    EnergyRates,
    FixedRates,
    InjectionRates,
    TariffKind,
    VariableRates,
)
from .base import ExtractorError, TaxOverlay


class Sheets(NamedTuple):
    """The region a card is for and the two sheets its prices are on."""

    region: str
    consumption: str
    injection: str


_TITLE_RE = re.compile(
    r"^Carte tarifaire (?:de |d['’])(consommation|injection)[ \t]*$", re.MULTILINE
)
# "Flandres Électricité Résidentiel", under the title of each sheet.
_REGION_RE = re.compile(
    r"^(\w+) Électricité (?:Résidentiel|Professionnel)[ \t]*$", re.MULTILINE
)
_REGIONS = {
    "Flandres": REGION_FLANDERS,
    "Wallonie": REGION_WALLONIA,
    "Bruxelles": REGION_BRUSSELS,
}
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
# What follows the price on a sheet: the heading or the first row of the network
# table, or "Informations sur les éléments et la formule tarifaire d'injection".
_PRICES_END_RE = re.compile(r"^(?:Coûts|Fluvius|Informations) ", re.MULTILINE)
_EXCISE = r"Droit d['’]accise spécial \(c€/kWh\)"
_FUND = r"Cotisation Fonds de l['’]énergie, non-résidentiel \(€/mois\)"
_CERTIFICATES = r"Certificats verts \(c€/kWh\)"
_COGENERATION = r"WKK \(c€/kWh\)"
_CONNECTION = r"Redevance de raccordement \(c€/kWh\)"
# The rows of each region's tax table, and those of its certificates.
_LEVIES = {
    REGION_FLANDERS: (_EXCISE, _FUND, _CERTIFICATES, _COGENERATION),
    REGION_WALLONIA: (_EXCISE, _CONNECTION, _CERTIFICATES),
    REGION_BRUSSELS: (_EXCISE, _CERTIFICATES),
}
_GREEN = (_CERTIFICATES, _COGENERATION)
_LEVY_RE = re.compile(r"^.*\((?:c€/kWh|€/mois)\)", re.MULTILINE)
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
    without one of each is refused, and so is one that names no region or
    several."""
    _head, *parts = _TITLE_RE.split(text)
    if not parts:
        return None
    if parts[::2] != ["consommation", "injection"]:
        raise ExtractorError(
            f"Bolt: the card's sheets are {' and '.join(parts[::2])}, not one for "
            "the consumption and one for the injection"
        )
    named = sorted(set(_REGION_RE.findall(text)))
    region = _REGIONS.get(named[0]) if len(named) == 1 else None
    if region is None:
        raise ExtractorError(
            f"Bolt: a card on sheets for {' and '.join(named) or 'no region'} "
            "is not read"
        )
    return Sheets(region, *parts[1::2])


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


def _price_row(sheet: str, *, professional: bool) -> re.Match[str]:
    """The row of the one price a consumption sheet prints, on the basis of
    its contract."""
    found = _PRICE_RE.search(sheet)
    basis = "HTVA" if professional else "TTC"
    if found is None or found.group(1) != basis:
        raise ExtractorError(f"Bolt: no consumption price {basis} on the card")
    return found


def sheet_energy(
    sheets: Sheets, kind: TariffKind, *, professional: bool = False
) -> EnergyRates:
    """The supply, at its one price in every meter register and CWaPE band,
    without the certificates' cost where the card prints the one its price
    includes (``_green_cost``).

    Each register of a variable card carries the formula as its own pair, so
    all bill on the single index (``cohort_legs._quarter_leg``). They are
    filled in all the same: a contract signed on an older card bills each
    register on its own index, and reads those off the card of the month
    billed (``month_registers.on_indices_of``), which without them left it on
    its signing card's quarter.
    """
    sheet = sheets.consumption
    found = _price_row(sheet, professional=professional)
    _require_one_price(sheet, found.group())
    green, included = _green_cost(sheets, professional=professional)
    held = green if included and green is not None else 0.0
    price = to_float(found.group(2)) / 100.0 - held
    fee = _extract_yearly_fee(sheet)
    if kind == "fixed":
        if _FACTOR_RE.search(sheet):
            raise ExtractorError("Bolt: a fixed card prints a formula for its price")
        return FixedRates(
            single=price,
            peak=price,
            offpeak=price,
            exclusive_night=price,
            yearly_fixed_fee=fee,
        )
    vat = (
        1.0
        if professional
        else vat_multiplier(sheet, _VAT_PHRASE_RE, default=_RESIDENTIAL_VAT)
    )
    _index, factor, base, _printed = _formula(sheet)
    factor *= vat
    base = base * vat - held
    registers = ("peak", "offpeak", "exclusive_night")
    legs: dict[str, Any] = {
        **dict.fromkeys(registers, price),
        **{f"formula_factor_{register}": factor for register in registers},
        **{f"formula_base_{register}": base for register in registers},
        **dict.fromkeys(("impact_pic", "impact_medium", "impact_eco"), price),
    }
    return VariableRates(
        current=price,
        yearly_fixed_fee=fee,
        formula=f"Belpex * {factor:.6g} + {base:.6g}",
        formula_factor=factor,
        formula_base=base,
        quarter_indexed=True,
        rlp_indexed=True,
        rlp_blend="wallonia",
        **legs,
    )


def check_sheet_price(
    text: str, energy: EnergyRates, *, professional: bool = False
) -> None:
    """Refuse a variable card on sheets whose price ``energy``'s formula does
    not give at the index the card names, both with the certificates
    ``energy`` leaves out. ``text`` is the card the formula is read off."""
    sheets = card_sheets(text)
    if (
        sheets is None
        or not isinstance(energy, VariableRates)
        or energy.formula_factor is None
    ):
        return
    index = _formula(sheets.consumption)[0]
    found = _price_row(sheets.consumption, professional=professional)
    printed = to_float(found.group(2)) / 100.0
    held = printed - energy.current
    _require_formula_price(
        printed,
        energy.formula_factor * index + (energy.formula_base or 0.0) + held,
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


def sheet_promotion(
    sheets: Sheets, *, professional: bool = False, dutch_text: str | None = None
) -> Promotion | None:
    """The new-signing offer, the cut in the price worded on one sheet and
    the feed-in bonus on the other."""
    supply, feed_in = (
        _extract_promotion(
            sheet, sheets.region, professional=professional, dutch_text=dutch_text
        )
        for sheet in (sheets.consumption, sheets.injection)
    )
    if supply is None or feed_in is None:
        return supply or feed_in
    return replace(supply, injection_per_kwh=feed_in.injection_per_kwh)


def _row(table: str, label: str) -> float | None:
    """The figure printed against ``label``, past the numbers of its
    footnotes, "4 5 0,075", or ``None`` where its cell is blank or its row
    holds a second one. Every figure prints decimals, which a footnote's
    number does not."""
    row = re.search(
        rf"^{label}(?:\s+\d){{0,2}}\s+(\d+,\d++)(?!.*,\d)", table, re.MULTILINE
    )
    return None if row is None else to_float(row.group(1))


def _tax_table(sheets: Sheets, *, professional: bool) -> str:
    """The levies of the consumption sheet and what follows them. A levy the
    region's table is not known to print is refused, not left out."""
    basis = "HTVA" if professional else "TTC"
    head = re.search(
        rf"^Taxes et redevances {basis}[ \t]*$", sheets.consumption, re.MULTILINE
    )
    if head is None:
        raise ExtractorError(f"Bolt: no taxes {basis} on the card")
    table = sheets.consumption[head.end() :]
    for label in _LEVY_RE.findall(table):
        if not re.fullmatch("|".join(_LEVIES[sheets.region]), label):
            raise ExtractorError(f"Bolt: the levy '{label}' is not read")
    return table


def _green_cost(sheets: Sheets, *, professional: bool) -> tuple[float | None, bool]:
    """What the card prints for the green and cogeneration certificates, in
    EUR/kWh on its own basis, or ``None`` where it prints no row, and whether
    it says its price includes them.

    The household card says so, and prints the figure beside in Wallonia and
    Brussels and none in Flanders. The professional card prints it in every
    region and leaves the certificates out of the costs its base covers. One
    of a region's rows without the other or without its figure is refused,
    and so is a card that does neither.
    """
    table = _tax_table(sheets, professional=professional)
    included = _GREEN_INCLUDED_RE.search(table) is not None
    rows = [row for row in _LEVIES[sheets.region] if row in _GREEN]
    if included and not re.search("|".join(rows), table):
        return None, included
    printed = [rate for row in rows if (rate := _row(table, row)) is not None]
    if len(printed) != len(rows):
        raise ExtractorError(
            "Bolt: the card neither prints each certificate row nor says its "
            "price includes them"
        )
    return sum(printed) / 100.0, included


def _shifted_excise(table: str) -> float | None:
    """The household excise off the energy fund's row, or ``None`` where the
    figure there is the fund's own, or can be: an excise is no higher than
    the highest rate its footnote prints, where the fund's 10,07 is, and not
    the 0,00 of a fund a household does not owe."""
    figure = _row(table, _FUND) or 0.0
    rates = map(to_float, _TIER_RATE_RE.findall(table))
    return figure if 0.0 < figure <= max(rates, default=0.0) else None


def sheet_taxes(sheets: Sheets, *, professional: bool = False) -> TaxOverlay:
    """The levies of the card's region, on its own basis.

    The first Flemish household card of January 2027 prints its figures one
    row low in French: the excise cell is blank and its 4,155 stands against
    the energy fund of a connection that is not residential, which a
    household does not owe. The Dutch card, and every later one, prints it
    against the excise. The certificates are in the price or beside it
    (``_green_cost``).
    """
    table = _tax_table(sheets, professional=professional)
    excise = _row(table, _EXCISE)
    if excise is None and not professional:
        excise = _shifted_excise(table)
    if excise is None:
        raise ExtractorError("Bolt: 'Droit d'accise spécial' row not found")
    fund: float | None = 0.0
    if professional and sheets.region == REGION_FLANDERS:
        fund = _row(table, _FUND)
    if fund is None:
        raise ExtractorError("Bolt: 'Cotisation Fonds de l'énergie' row not found")
    connection: float | None = 0.0
    if sheets.region == REGION_WALLONIA:
        connection = _row(table, _CONNECTION)
    if connection is None:
        raise ExtractorError("Bolt: 'Redevance de raccordement' row not found")
    green, included = _green_cost(sheets, professional=professional)
    taxes = TaxOverlay(
        federal_excise=excise / 100.0,
        federal_excise_bands=_extract_excise_bands(table, excise / 100.0),
        energy_contribution=0.0,
        renewables_in_energy=green is None,
        renewables_signed=green is not None and included,
        region_connection_fee=connection / 100.0,
        energy_fund_eur_per_month=fund,
    )
    if sheets.region == REGION_FLANDERS:
        return replace(taxes, flanders_renewables=green or 0.0)
    if sheets.region == REGION_WALLONIA:
        return replace(taxes, wallonia_renewables=green or 0.0)
    return replace(taxes, brussels_renewables=green or 0.0)
