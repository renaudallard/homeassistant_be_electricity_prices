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

"""The feed-in price of an Eneco card."""

from __future__ import annotations

import re

from ._eneco_index import FEED_IN_HEADING_RE
from ._eneco_overlays import _NUM
from ._eneco_units import (
    _BULLET,
    _FIGURE,
    _INJECTION_UNITS,
    _ROW_START,
    _unit_mismatch,
)
from ._parse import SIGN_CHARS, parse_sign, to_float
from ._rates import InjectionRates
from .base import ExtractorError


def _extract_injection(
    text: str, contract_id: str, heading: re.Pattern[str] = FEED_IN_HEADING_RE
) -> InjectionRates:
    """Parse the injection block of an Eneco tariff card.

    Layout (every contract):

      AFNAME EN INJECTIE [/ VALORISATIE]
       ... [optional 'Zie afname' recap block on Power Dynamic] ...
       INJECTIE
        <c/kWh value(s)> Geschatte jaarprijs
        [<c/kWh value(s)> Maandprijs]                    (Fix/Flex only)
        <factor> X BELPEX[-H] [+-] <base> Tariefformule

    Power Fix and Flex use Belpex monthly; Power Dynamic uses Belpex-H
    (hourly). Injection is VAT-exempt for residential, so values are
    EUR/kWh = c/kWh / 100.

    The July 2026 cards dropped the "/ VALORISATIE" suffix from the
    section heading, so anchor on the stable "AFNAME EN INJECTIE" prefix
    (present on both the old and the new cards) instead. Since January 2027
    the block is a card of its own (``_eneco_sheets.py``), under the
    ``heading`` it prints, with one formula per register.
    """
    anchor = heading.search(text)
    if not anchor:
        raise ExtractorError("Eneco: feed-in section not found")
    section = text[anchor.end() :]
    # Restrict to the section before the next ALL-CAPS heading so unrelated
    # blocks ('ENERGIEDELEN', 'BELASTINGEN', ...) don't pollute the matches.
    cutoff = re.search(
        r"\n(?:ENERGIEDELEN|BELASTINGEN|TAXES|De opgewekte|Voorwaarden)", section
    )
    if cutoff:
        section = section[: cutoff.start()]

    # Numeric prefix only: dodges "Zie afname Geschatte jaarprijs" lines on
    # Power Dynamic (the Zie-afname block is the consumption recap).
    maand = re.search(
        rf"({_ROW_START}(?:{_FIGURE}){{1,4}}){_BULLET}Maandprijs", section
    )
    yearly = re.search(
        rf"({_ROW_START}(?:{_FIGURE}){{1,4}}){_BULLET}Geschatte jaarprijs", section
    )
    formula = re.search(
        rf"(0,\d+)\s*X\s*BELPEX[\w\-]*\s*([{SIGN_CHARS}])\s*(\d+(?:,\d+)?)",
        section,
    )
    # Its index is footnoted past the section's end, so the units are looked
    # for on the whole card. Under one it no longer states, the formula is
    # dropped like one that does not match and the printed credit stands.
    if formula and _unit_mismatch(
        text,
        (anchor.end() + formula.start(1), anchor.end() + formula.end(1)),
        _INJECTION_UNITS,
    ):
        formula = None

    def _first_num(m: re.Match[str] | None) -> float | None:
        if m is None:
            return None
        first = re.search(_NUM, m.group(1))
        return to_float(first.group(0)) if first else None

    current_cents = _first_num(maand)
    if current_cents is None:
        current_cents = _first_num(yearly)
    # A card that prints a numeric injection row we could not read has to
    # fail the card instead of storing a snapshot with an empty leg. The
    # '>' bullet nulled current on 49 archived issues (26 Fix, 23
    # Dynamic) that archive_validity_check waved through, and a keyless
    # entry then credits nothing for those months. Live, this raises and
    # surfaces a Repairs card; on the archive path fetch_for_month
    # swallows it and the month falls back to the current card, which is
    # still silent but at least credits a figure the supplier published.
    # The "Zie afname" recap rows carry the same two labels with no
    # figure, so key the guard on a row that starts with a number, and
    # match whatever glyph sits between it and the label rather than
    # reusing _BULLET, so the next change of that kind is caught too. The
    # row is read from its own line's start and its number taken whole:
    # spanning lines, a run of blank lines was walked again from each one,
    # and each group of a grouped number sent the line's rest to be read
    # again.
    if current_cents is None and re.search(
        rf"^[^\S\n]*(?>{_NUM})[^\n]*(?:Maandprijs|Geschatte jaarprijs)", section, re.M
    ):
        raise ExtractorError("Eneco injection row is printed but unreadable")

    factor: float | None = None
    base: float | None = None
    # Power Dynamic indexes injection on the HOURLY spot (Belpex-H); Fix and
    # Flex settle on the monthly Belpex-injectie. Both surface the same
    # coefficients, and ``month_indexed`` is what keeps them apart: it makes
    # the engine resolve them against the delivery month's mean and refuses
    # them to the per-hour path outright. Without that flag these coefficients
    # would be priced at the current slot's spot the moment a card stopped
    # printing its Maandprijs, which is the 0.6.7 mis-credit.
    month_indexed = contract_id != "power_dynamic"
    if formula:
        # One credit is kept for every register, so a register on another
        # formula would be credited wrong.
        registers = {" ".join(m.group(0).split()) for m in formula.re.finditer(section)}
        if len(registers) > 1:
            raise ExtractorError("Eneco: the feed-in formula differs by register")
        factor_pdf = to_float(formula.group(1))
        base_pdf_cents = parse_sign(formula.group(2)) * to_float(formula.group(3))
        # PDF formula yields c/kWh (no VAT) from BELPEX in EUR/MWh; spot is
        # EUR/kWh = EUR/MWh / 1000:
        #   factor_eur_kwh = factor_pdf * 1000 / 100 = factor_pdf * 10
        #   base_eur_kwh   = base_cents / 100
        factor = factor_pdf * 10.0
        base = base_pdf_cents / 100.0

    if current_cents is None and factor is None:
        raise ExtractorError("Eneco: feed-in price not found")
    return InjectionRates(
        current=current_cents / 100.0 if current_cents is not None else None,
        factor=factor,
        base=base,
        month_indexed=month_indexed and factor is not None,
        formula=formula.group(0) if formula else None,
    )
