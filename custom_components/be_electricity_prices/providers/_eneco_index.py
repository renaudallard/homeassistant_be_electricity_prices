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

"""Eneco's indexation parameters, the quarter's Belpex-RLP among them.

The Flex cards up to March 2023 bill each delivery quarter on its Belpex-RLP,
and Eneco still bills a contract signed on one of them so, a 2025 bill on the
October 2022 card pricing every month at "0,1 x BELPEX-RLP + 5,966" on its
quarter's value. No later card prints that value. Eneco lists
it in "Indexatieparameters elektriciteit", one row per month: the quarter's
Belpex-RLP, repeated over its three months and left out until the quarter
is over, then Belpex-RLP-M and Belpex - Injectie. The older months are in a
second document, which adds Belpex, Endex103 and Endex213 columns and leaves
Belpex-RLP-M out before March 2023.

Belpex-RLP-M and Belpex - Injectie are on the cards as well: each card
footnotes the values its printed prices were computed on, those of the month
before its own, which is how ``eneco.py`` settles a closed month on the card
after it.
"""

from __future__ import annotations

import logging
import re
from datetime import date

import aiohttp

from ._parse import to_float
from ._pdf import NL_MONTHS, fetch_pdf_text
from .base import ExtractorError

_LOGGER = logging.getLogger(__name__)

_BASE_URL = "https://cdn.eneco.be/downloads/nl/b2c/acq"
# The current document, then the one with the older months, which it wins
# over on a month both list.
_DOCUMENTS = (
    f"{_BASE_URL}/indexatieparameters-elek.pdf",
    f"{_BASE_URL}/indexatieparameters-elek-oud.pdf",
)
_COLUMN_RE = re.compile(r"Belpex - Injectie|Belpex-RLP-M|Belpex-RLP|Belpex|Endex\d+")
_HEADER_RE = re.compile(r"^[^\n]*Belpex-RLP-M[^\n]*$", re.M)
_ROW_RE = re.compile(
    rf"^({'|'.join(NL_MONTHS)})[^\S\n]+(\d{{4}})"
    r"((?:[^\S\n]+(?>\d+(?:,\d+)?))+)[^\S\n]*$",
    re.M | re.I,
)

# "laatst gekende waarde van Belpex-RLP-M (08/2026: €133,4366/MWh)": the month
# the printed Maandprijs was computed on and the value it settled at. Belpex-
# RLP-M is only known at month end, so the card printed in September carries
# August's realised value, which is what August is billed at.
_INDEX_FOOTNOTE_RE = re.compile(
    r"Belpex-RLP-M\s*\((\d{2})/(\d{4}):\s*€\s*([\d.,]+)\s*/MWh\)"
)
# The same footnote for the feed-in credit, on the injection page of every
# card but Dynamic: "laatst gekende waarde van Belpex-injectie (09/2026:
# €156,4069/MWh)". A different index from the one above (162,88 against
# 156,4069 for September), so it has a pattern of its own. The yearly
# estimate beside it, "Belpex-injectie (€122,1988/MWh)", names no month and
# does not match. From the October 2022 card at least to the April 2024 one
# the page named it plain Belpex, "Belpex (12/2023: €69,4009/MWh)", and meant
# the document's Belpex - Injectie (69,40 for December 2023, where its own
# Belpex column holds 82,33). Either name is read after the feed-in page's
# heading alone, never off the consumption page before it.
_INJECTION_FOOTNOTE_RE = re.compile(
    r"Belpex(?:-injectie)?\s*\((\d{2})/(\d{4}):\s*€\s*([\d.,]+)\s*/MWh\)"
)
# That heading, "AFNAME EN INJECTIE", with " / VALORISATIE" after it until
# the June 2026 card.
FEED_IN_HEADING_RE = re.compile(r"AFNAME\s+EN\s+INJECTIE")


def parse_index_document(text: str) -> dict[date, tuple[float, float]]:
    """Each month's Belpex-RLP and Belpex-RLP-M, in EUR/kWh, off one document.

    Only a row with a figure in every column is read: the figures carry no
    position, so in a shorter row nothing says which one is missing, and the
    running quarter's months are such rows until it is over. Raises
    ExtractorError when its heading does not name each column once.
    """
    header = _HEADER_RE.search(text)
    columns = _COLUMN_RE.findall(header.group(0)) if header else []
    if columns.count("Belpex-RLP") != 1 or columns.count("Belpex-RLP-M") != 1:
        raise ExtractorError("Eneco indexation document has no Belpex-RLP column")
    quarter, month = columns.index("Belpex-RLP"), columns.index("Belpex-RLP-M")
    out: dict[date, tuple[float, float]] = {}
    for row in _ROW_RE.finditer(text):
        figures = row.group(3).split()
        name = row.group(1).lower()
        # A name only Unicode case folding matched, a long s for an s.
        if len(figures) != len(columns) or name not in NL_MONTHS:
            continue
        out[date(int(row.group(2)), NL_MONTHS.index(name) + 1, 1)] = (
            to_float(figures[quarter]) / 1000.0,
            to_float(figures[month]) / 1000.0,
        )
    return out


async def published_quarters(
    session: aiohttp.ClientSession,
) -> dict[date, tuple[float, float]]:
    """Every month Eneco lists, with its quarter's Belpex-RLP and its own
    Belpex-RLP-M in EUR/kWh. The current document has to be read; the older
    one only adds months before it, and is left out when it cannot be."""
    out = parse_index_document(await fetch_pdf_text(session, _DOCUMENTS[0]))
    try:
        older = parse_index_document(await fetch_pdf_text(session, _DOCUMENTS[1]))
    except ExtractorError as err:
        _LOGGER.debug("Eneco's older indexation document was not read: %s", err)
        return out
    return older | out


def published_index(text: str) -> tuple[date, float] | None:
    """The Belpex-RLP-M value a card prints, as ``(month, EUR/kWh)``.

    Every Flex card footnotes the index its Maandprijs was computed on, which
    is the last month closed at publication: "de maandprijs berekend op basis
    van de laatst gekende waarde van Belpex-RLP-M (08/2026: €133,4366/MWh)".
    Eneco's own indexation page defines the parameter as the RLP-weighted mean
    of the delivery month, known only at month end, so this figure is what the
    named month is finally billed at. Four decimals, straight from Eneco.
    """
    return _footnoted_index(_INDEX_FOOTNOTE_RE, text)


def published_injection_index(text: str) -> tuple[date, float] | None:
    """The Belpex-injectie value a card prints, as ``(month, EUR/kWh)``.

    The feed-in twin of :func:`published_index`: the printed Maandprijs of the
    credit is its formula at the previous month's Belpex-injectie, and the
    card for the month after names what the month settled at. Read on the
    feed-in page, which named the index plain Belpex up to the April 2024
    card: read off the whole card, that name could be taken off another page.
    """
    page = FEED_IN_HEADING_RE.search(text)
    if page is None:
        return None
    return _footnoted_index(_INJECTION_FOOTNOTE_RE, text, page.end())


def _footnoted_index(
    pattern: re.Pattern[str], text: str, start: int = 0
) -> tuple[date, float] | None:
    match = pattern.search(text, start)
    if match is None:
        return None
    return (
        date(int(match.group(2)), int(match.group(1)), 1),
        to_float(match.group(3)) / 1000.0,
    )
