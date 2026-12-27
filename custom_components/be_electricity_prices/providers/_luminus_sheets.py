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

"""Luminus: the sheets a card is printed on.

Until December 2026 a card is one text, its feed-in row in the table of its
energy prices. The cards of January 2027 print the two apart, "Fiche tarifaire
: consommation" and "Fiche tarifaire : injection", each with its prices, its
index and its formulas, after the terms of the contract and ahead of the
discounts. The social card is printed the same way.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from .base import ExtractorError


class Sheets(NamedTuple):
    """The parts of a card, each the whole text on a card printed as one."""

    terms: str
    consumption: str
    injection: str


_SHEET_RE = re.compile(
    r"Fiche\s+tarifaire\s*:\s*(consommation|injection)\b", re.IGNORECASE
)
# "Pour les contrats conclus en Novembre 2026" heads the terms, "Fiche
# tarifaire : injection ComfyFlex Electricité • Novembre 2026" a sheet.
_SHEET_MONTH_RE = re.compile(
    r"(?:Fiche\s+tarifaire\s*:[^•\n]{0,80}•|contrats\s+conclus\s+en)"
    r"\s*([^\W\d_]+)\s+(20\d{2})\b",
    re.IGNORECASE,
)
_TRANSITIONAL_HEADING = "Informations sur le prix transitoire"
# SmartFlex prints on both its sheets the MaxxFlex prices it bills while its
# own conditions are not met, in the words of its own, ahead of the sentences
# that hold for either.
_TRANSITIONAL_RE = re.compile(
    rf"{_TRANSITIONAL_HEADING}(?:(?!Les\s+montants\s+mentionnés).)*", re.DOTALL
)


def card_sheets(text: str) -> Sheets:
    """``text`` cut into its sheets, so that neither leg can be read off the
    other's. A card missing one of the two is refused."""
    titles = list(_SHEET_RE.finditer(text))
    if not titles:
        return Sheets(text, text, text)
    parts = {"consommation": "", "injection": ""}
    ends = [title.start() for title in titles[1:]] + [len(text)]
    for title, end in zip(titles, ends, strict=True):
        parts[title.group(1).lower()] += text[title.start() : end]
    missing = [name for name, part in parts.items() if not part]
    if missing:
        raise ExtractorError(f"Luminus: the card has no {missing[0]} sheet")
    return Sheets(
        text[: titles[0].start()],
        *(_TRANSITIONAL_RE.sub("", part) for part in parts.values()),
    )


def sheets_month(text: str) -> str:
    """The "novembre 2026" the titles of a card printed on sheets name, or ""
    on a card printed as one text. Titles that name none, or not the same one,
    are of no month's card and are refused."""
    if _SHEET_RE.search(text) is None:
        return ""
    named = {
        " ".join(month.groups()).lower() for month in _SHEET_MONTH_RE.finditer(text)
    }
    if len(named) != 1:
        raise ExtractorError(
            f"Luminus: the card's sheets name {' and '.join(sorted(named)) or 'no month'}"
        )
    return named.pop()
