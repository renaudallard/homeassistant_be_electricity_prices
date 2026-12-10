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

"""The Flemish energy fund a connection without a domicile pays.

Only a natural person domiciled at the connection is a residential customer
for the energy fund, and pays nothing. Every other low-voltage connection, a
second home among them, pays the non-residential rate. The residential cards
print the domiciled figure, which is what every entry bills by default. The
Flemish government publishes the other rate per calendar year on
vlaanderen.be, a table of the current year, the years before it and the next
one once voted, and an entry whose household says nobody is domiciled at the
address bills it from there (``resolve_domicile``).

Read once a day by such an entry alone, held for the process, and kept in its
store so a restart without the network still knows it. The card archive reads
the page every day too and keeps every year it gave in ``law.json``, so a
year the page drops is still known to an entry that lets the archive be read.
Until a year has been read either way, the card's own figure is billed.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import date, datetime
from html import unescape
from typing import Any, Final

import aiohttp
from homeassistant.util import dt as dt_util

from .archive_table import ArchiveTable
from .const import ENERGY_FUND_URL, LAW_TABLE_URL
from .providers._markup import strip_tags
from .providers._parse import finite_number, to_float
from .providers._pdf import fetch_text, shown_text
from .providers.base import ExtractorError, SupplierSnapshot

_LOGGER = logging.getLogger(__name__)

_REFRESH_S: Final = 24 * 3600
_FAILURE_RETRY_S: Final = 6 * 3600
# A rate outside these is a misread, not a rate: the table started at 9,54
# EUR a month in 2023.
_MIN_EUR: Final = 1.0
_MAX_EUR: Final = 100.0
_FIRST_YEAR: Final = 2000
_LAST_YEAR: Final = 2100

# The page runs to 84 KB.
_MAX_PAGE_BYTES: Final = 1 << 20
_TABLE_OPEN: Final = "<table"
_TABLE_CLOSE: Final = "</table>"
# Split on rather than matched to their closing tags, so a page of unclosed
# ones still costs a single pass.
_ROW_SPLIT_RE = re.compile(r"<tr\b", re.IGNORECASE)
_CELL_SPLIT_RE = re.compile(r"<t[dh]\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\((\d{4})\)")
# Three digits at most, which the bounds allow and float() always reads.
_FIGURE_RE = re.compile(r"\d{1,3},\d{2}")
_LABEL: Final = "niet-residentiële afnemer"
_TARIFF: Final = "tarief in euro"

# Year -> the non-residential rate, EUR a month, no VAT.
_HELD: dict[int, float] = {}
# The same as the card archive kept it, under this key of law.json, for a
# year the page no longer lists.
ARCHIVE_KEY: Final = "energy_fund"
_ARCHIVED: dict[int, float] = {}
_fetched_at: datetime | None = None
_failed_at: datetime | None = None
# Entries tick together, and one read serves them all.
_LOCK: Final = asyncio.Lock()


class EnergyFundError(ExtractorError):
    """The page came back and its table did not read."""


def _rows(table: str) -> Iterator[list[str]]:
    """Each row of ``table`` as the text of its cells. A cell starts past
    the end of its own tag, and its closing tags are stripped with the rest."""
    for row in _ROW_SPLIT_RE.split(table)[1:]:
        yield [
            " ".join(unescape(strip_tags(cell.partition(">")[2])).split())
            for cell in _CELL_SPLIT_RE.split(row)[1:]
        ]


def _tables(page: str) -> list[str]:
    """Every table of ``page``, found by plain searches, so the page costs
    one pass however many unclosed tags it holds."""
    out: list[str] = []
    start = page.find(_TABLE_OPEN)
    while start != -1:
        end = page.find(_TABLE_CLOSE, start)
        if end == -1:
            break
        out.append(page[start:end])
        start = page.find(_TABLE_OPEN, end)
    return out


def _parse_table(table: str) -> dict[int, float] | None:
    years: list[int] = []
    figures: list[float] | None = None
    for cells in _rows(table):
        text = " ".join(cells).lower()
        if _TARIFF in text and not years:
            years = [int(year) for year in _YEAR_RE.findall(text)]
        elif any(cell.lower() == _LABEL for cell in cells):
            if figures is not None:
                raise EnergyFundError("two non-residential rows")
            figures = [to_float(c) for c in cells if _FIGURE_RE.fullmatch(c)]
    if not years and figures is None:
        return None
    if not years or figures is None:
        raise EnergyFundError("no year header or no non-residential row")
    if len(years) != len(figures):
        raise EnergyFundError(f"{len(years)} years for {len(figures)} rates")
    if (
        years != sorted(set(years))
        or not _FIRST_YEAR <= years[0] <= years[-1] <= _LAST_YEAR
    ):
        raise EnergyFundError(f"years {years}")
    for rate in figures:
        if not _MIN_EUR <= rate < _MAX_EUR:
            raise EnergyFundError(f"rate {rate}")
    return dict(zip(years, figures, strict=True))


def parse(page: str) -> dict[int, float]:
    """The non-residential rate per year, read off the tariff table.

    Raises :class:`EnergyFundError` when no table holds it, or the one that
    does fails a check: a year header and one row of figures that pair up,
    the years ascending and each rate within bounds.
    """
    for table in _tables(page):
        read = _parse_table(table)
        if read is not None:
            return read
    raise EnergyFundError("no tariff table")


async def read_rates(session: aiohttp.ClientSession) -> dict[int, float]:
    """The table read off the page now. Raises :class:`ExtractorError` where
    it does not answer or does not read."""
    return parse(
        await fetch_text(session, ENERGY_FUND_URL, timeout=15, limit=_MAX_PAGE_BYTES)
    )


def non_residential_fund(year: int) -> float | None:
    """The non-residential rate of ``year``, EUR a month, off the page or
    else the card archive, or ``None`` when neither gave it. Synchronous,
    since the resolver cannot await."""
    rate = _HELD.get(year)
    return rate if rate is not None else _ARCHIVED.get(year)


def resolve_domicile(
    snapshot: SupplierSnapshot, month: date, *, domiciled: bool
) -> SupplierSnapshot:
    """Bill the non-residential rate of ``month``'s year where nobody is
    domiciled, once it is known. Identity otherwise: the card prints the
    domiciled figure."""
    if domiciled:
        return snapshot
    rate = non_residential_fund(month.year)
    if rate is None:
        return snapshot
    taxes = replace(snapshot.taxes, energy_fund_eur_per_month=rate)
    return replace(snapshot, taxes=taxes)


def _rates(table: Any) -> dict[int, float]:
    out: dict[int, float] = {}
    if not isinstance(table, Mapping):
        return out
    for label, raw in table.items():
        try:
            year = int(label)
        except (TypeError, ValueError):
            continue
        rate = finite_number(raw)
        if (
            _FIRST_YEAR <= year <= _LAST_YEAR
            and rate is not None
            and _MIN_EUR <= rate < _MAX_EUR
        ):
            out[year] = rate
    return out


def hold_read(table: Mapping[int, float]) -> None:
    """Hold what :func:`parse` read off the page."""
    _HELD.update(table)


def _hold_archive(table: Mapping[str, Any]) -> None:
    """Hold the years ``law.json`` keeps, replacing what was held, unless it
    keeps none while something is held."""
    years = _rates(table.get(ARCHIVE_KEY))
    if years or not _ARCHIVED:
        _ARCHIVED.clear()
        _ARCHIVED.update(years)


_ARCHIVE: Final = ArchiveTable(LAW_TABLE_URL, _hold_archive)


async def ensure_energy_fund_archive(session: aiohttp.ClientSession) -> None:
    """Refresh the archived years once a day (archive_table.py)."""
    await _ARCHIVE.ensure(session)


def restore(table: Any) -> None:
    """Hold ``table`` from an entry's store, for a year nothing holds yet:
    another entry may already have read the page."""
    for year, rate in _rates(table).items():
        _HELD.setdefault(year, rate)


def held_table() -> dict[str, float]:
    """What is held, the page's year over the archive's, in the shape
    :func:`restore` reads, for an entry's store."""
    held = {**_ARCHIVED, **_HELD}
    return {str(year): rate for year, rate in sorted(held.items())}


def _due(now: datetime) -> bool:
    if _fetched_at is not None and (now - _fetched_at).total_seconds() < _REFRESH_S:
        return False
    return _failed_at is None or (now - _failed_at).total_seconds() >= _FAILURE_RETRY_S


async def ensure_energy_fund(session: aiohttp.ClientSession) -> None:
    """Read the table once a day. A failure keeps what is held and is
    retried after ``_FAILURE_RETRY_S``; nothing here raises, since the caller
    is the coordinator tick."""
    global _fetched_at, _failed_at
    if not _due(dt_util.utcnow()):
        return
    async with _LOCK:
        now = dt_util.utcnow()
        if not _due(now):
            return
        try:
            table = await read_rates(session)
        except ExtractorError as err:
            # A page that came back and does not read is a layout change or a
            # bot check, worth a warning whatever is held, since a new year
            # waits on it. One that did not come back is news only while
            # nothing is held: the card's own figure is billed until then.
            unread = isinstance(err, EnergyFundError)
            log = _LOGGER.debug if _HELD and not unread else _LOGGER.warning
            log(
                "The Flemish energy fund rates could not be read, so the "
                "card's own figure is billed until they are: %s",
                shown_text(str(err)),
            )
            _failed_at = now
            return
        hold_read(table)
        _fetched_at = now
        _failed_at = None
        year = dt_util.now().year
        if year not in table:
            # The page read, but not for this year yet: once a day, as read.
            _LOGGER.warning(
                "The Flemish energy fund table lists no rate for %s yet, so "
                "the card's own figure is billed for its months",
                year,
            )
