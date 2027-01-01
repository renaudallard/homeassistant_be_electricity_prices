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
after it, up to November 2026.

Since January 2027 the cards are indexed on Belpex-AVG-M, the plain mean of the
month's day-ahead prices, which is what the document calls Belpex - Injectie:
174,19 for October 2026 and 232,86 for November, the means to the cent. They
name that index alone, where a contract signed before is still on Belpex-RLP-M,
and January's name 236,21 for December 2026, the mean of its first 18 days: the
month closed at 183,41. So a month from December 2026 on settles on the
document (``settle_on_document``).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import date

import aiohttp
from homeassistant.util import dt as dt_util

from ._parse import to_float
from ._pdf import NL_MONTHS, fetch_pdf_text, is_transient_fetch_error
from ._rates import VariableRates
from ._settle import (
    has_unsettled_index,
    held_settlement,
    settled_as,
    settled_energy,
    settled_injection,
)
from .base import ExtractorError, SupplierSnapshot

_LOGGER = logging.getLogger(__name__)

_BASE_URL = "https://cdn.eneco.be/downloads/nl/b2c/acq"
# The current document, then the one with the older months, which it wins
# over on a month both list.
_DOCUMENTS = (
    f"{_BASE_URL}/indexatieparameters-elek.pdf",
    f"{_BASE_URL}/indexatieparameters-elek-oud.pdf",
)
_QUARTER, _RLP, _PLAIN, _AVG = (
    "Belpex-RLP",
    "Belpex-RLP-M",
    "Belpex - Injectie",
    "Belpex-AVG-M",
)
_COLUMN_RE = re.compile(rf"{_PLAIN}|{_AVG}|{_RLP}|{_QUARTER}|Belpex|Endex\d+")
# The first month that settles on the document, see above.
DOCUMENT_FROM = date(2026, 12, 1)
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


def _rows(text: str) -> tuple[list[str], list[tuple[date, list[float]]]]:
    """The columns a document names and its rows, in EUR/kWh, a row as many
    figures long as it prints."""
    header = _HEADER_RE.search(text)
    columns = _COLUMN_RE.findall(header.group(0)) if header else []
    if columns.count(_QUARTER) != 1 or columns.count(_RLP) != 1:
        raise ExtractorError("Eneco indexation document has no Belpex-RLP column")
    rows = []
    for row in _ROW_RE.finditer(text):
        name = row.group(1).lower()
        # A name only Unicode case folding matched, a long s for an s.
        if name in NL_MONTHS:
            month = date(int(row.group(2)), NL_MONTHS.index(name) + 1, 1)
            rows.append((month, [to_float(f) / 1000.0 for f in row.group(3).split()]))
    return columns, rows


def parse_index_document(text: str) -> dict[date, tuple[float, float]]:
    """Each month's Belpex-RLP and Belpex-RLP-M, in EUR/kWh, off one document.

    Only a row with a figure in every column is read: the figures carry no
    position, so in a shorter row nothing says which one is missing, and the
    running quarter's months are such rows until it is over. Raises
    ExtractorError when its heading does not name each column once.
    """
    columns, rows = _rows(text)
    quarter, month = columns.index(_QUARTER), columns.index(_RLP)
    return {
        name: (figures[quarter], figures[month])
        for name, figures in rows
        if len(figures) == len(columns)
    }


def _month_means(text: str) -> Iterator[tuple[date, float, float]]:
    """Each month's Belpex-RLP-M and plain mean, in EUR/kWh, off the current
    document.

    The months of a quarter that is not over have no Belpex-RLP yet: after the
    last full row, a row one figure short is such a month's. With no full row
    nothing says which figure a short one lacks, an older row lacking a column
    the document gained being as short, and none is read. Held to what the
    two are, a mean weighted to the hours households draw in and the plain one:
    at most 6,3% apart on the 35 months of 2024 to 2026."""
    columns, rows = _rows(text)
    plain = _AVG if _AVG in columns else _PLAIN
    if columns.count(plain) != 1:
        raise ExtractorError("Eneco indexation document has no plain Belpex column")
    running = [column for column in columns if column != _QUARTER]
    last_full = max(
        (name for name, figures in rows if len(figures) == len(columns)),
        default=date.max,
    )
    for name, figures in rows:
        if len(figures) == len(columns):
            named = dict(zip(columns, figures, strict=True))
        elif len(figures) == len(running) and name > last_full:
            named = dict(zip(running, figures, strict=True))
        else:
            continue
        if abs(named[_RLP] - named[plain]) <= 0.1 * abs(named[plain]):
            yield name, named[_RLP], named[plain]


async def settle_on_document(
    session: aiohttp.ClientSession, snap: SupplierSnapshot, month: date
) -> SupplierSnapshot:
    """``snap``, the card of ``month``, at the indices Eneco lists for it.

    Each leg takes its own: Belpex-RLP-M on the cards up to December 2026, the
    plain mean on the later ones and for every feed-in credit. Until the month
    is listed the printed estimate stands and the card is ``provisional``, so it
    is asked for again. A replay of the card archive puts back what the stored
    row settled at instead (``settling_as``).
    """
    energy, injection = snap.energy, snap.injection
    settles_energy = isinstance(energy, VariableRates) and energy.month_indexed
    settles_injection = injection is not None and injection.month_indexed
    if not settles_energy and not settles_injection:
        return snap
    held = held_settlement()
    if held is not None:
        snap = settled_as(snap, held)
        return replace(snap, provisional=has_unsettled_index(snap))
    waiting = replace(snap, provisional=True)
    today = dt_util.now().date()
    if month >= today.replace(day=1):
        return waiting
    try:
        listed = {
            name: (rlp, plain)
            for name, rlp, plain in _month_means(
                await fetch_pdf_text(session, _DOCUMENTS[0])
            )
        }
    except ExtractorError as err:
        # A timeout or a 5xx says nothing about the month: raise, so the month
        # cache asks again instead of keeping the estimate.
        if is_transient_fetch_error(str(err)):
            raise
        _LOGGER.warning("Eneco's indexation document was not read: %s", err)
        return waiting
    if month not in listed:
        return waiting
    rlp, plain = listed[month]
    if settles_energy:
        weighted = getattr(energy, "rlp_indexed", False)
        snap = replace(snap, energy=settled_energy(energy, rlp if weighted else plain))
    if injection is not None and settles_injection:
        snap = replace(snap, injection=settled_injection(injection, plain))
    return snap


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
