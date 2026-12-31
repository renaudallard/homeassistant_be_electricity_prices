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

"""The CWaPE's approved Walloon distribution tariffs.

The CWaPE approves each Walloon operator's periodic tariffs and publishes them
year by year as a workbook and a PDF, beside one grid for the transport costs
every operator re-invoices. Read for a custom Walloon entry that takes its
network from its operator's grid instead of typing it (:func:`cached_network`).

Both are found through the documents service the CWaPE's tariff page is built
from (``/rest/documents``), which lists every document with its type, its
operator, the years it applies to and its file. An operator's grid is read off
its workbook, or off its PDF where the workbook is the old binary format no
reader here opens (REW's) or gives no grid (RESA's of 2028), and from its
low-voltage page alone, a household's connection being low voltage without a
peak meter. The transport grid is read off its workbook. Only the 2026 to 2029
tariff structure is read, the first with the Impact bands; a month of a year
before it is billed on the running year's grids where the entry read them.

Every rate per kWh is the network use rate with the public service, surcharge
and regulatory balance rates added, which is how the cards print it, all
excluding VAT. With 6% VAT, each of the five operators' 2026 rates and the
transport rate are the CWaPE's own summary of that year's tariffs to the
rounding it prints at, and each fixed term to the cent.

A grid states the days it is valid. The one valid on a delivery month is
billed, else the latest that began before it, so from 1 January until the
year's grid is read the year before's stands in. Nothing read is kept over a
restart, so where a year's documents do not cover it the year before's are
read too. Every grid listed for a year is read: the CWaPE has published a
year's grids on two days, AIEG's, AIESH's and REW's 2023 grids each for part
of the year, and the 2025 transport grid for the whole year, then one from
1 March. A grid it approves again is listed beside the one it replaces, as
AIESH's and RESA's 2027 to 2029 grids were on 30 November 2026, so between
grids beginning on the same day the one published last is billed, and each
operator's year held asks the listing again once a day for such a grid.

Never raises, for the reason ``brugel.py`` gives: the fetch runs inside the
coordinator tick, and a failure leaves the entry on the figures it typed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any, Final
from urllib.parse import unquote

import aiohttp
from homeassistant.util import dt as dt_util

from .const import DSO_AIEG, DSO_AIESH, DSO_ORES, DSO_RESA, DSO_REW
from .providers._pdf import (
    USER_AGENT,
    checked_request,
    did_not_answer,
    error_text,
    fetch_text,
    read_capped,
    shown_text,
)
from .providers._pdf_render import extract_pdf_text_layout
from .synergrid import WorkbookZip, _shared_strings, sheet_paths, sheet_rows

_LOGGER = logging.getLogger(__name__)

_SITE: Final = "https://www.cwape.be"
# An operator's periodic tariffs for consumption, and the transport costs
# every operator re-invoices.
_GRID_TYPE: Final = "202"
_TRANSPORT_TYPE: Final = "210"
_LISTING_URL: Final = (
    f"{_SITE}/rest/documents?_format=json"
    f"&documents_types%5B%5D={_GRID_TYPE}&documents_types%5B%5D={_TRANSPORT_TYPE}"
)
# The CWaPE's id for each operator, and the name its files begin with, which
# is checked too: an id that came to mean another operator would otherwise
# bill its rates without a sign.
_OPERATORS: Final[Mapping[str, tuple[str, str]]] = {
    DSO_AIEG: ("213", "AIEG"),
    DSO_AIESH: ("214", "AIESH"),
    DSO_ORES: ("453", "ORES"),
    DSO_RESA: ("225", "RESA"),
    DSO_REW: ("224", "REW"),
}
FIRST_YEAR: Final = 2026
_TIMEOUT: Final = 30
_FAILURE_RETRY_S: Final = 6 * 3600
# How long a file that did not answer keeps the site's others from being asked.
# Shorter than its own wait, or one that never comes would be the only one ever
# asked.
_SITE_RETRY_S: Final = 3600
# How long a year whose grids are held goes without asking the listing for
# one published again.
_RELIST_S: Final = 24 * 3600
# What reading a workbook may inflate, counted on the bytes read rather than
# the sizes the zip states (synergrid's WorkbookZip). Measured on 6 November
# 2026 over the 2026 and 2027 grids: RESA's workbook unpacks to 1,8 MB, of
# which the read inflates 175 KB, the most of any.
_MAX_UNPACKED_BYTES: Final = 2 * 1024 * 1024
# The listing, measured on 6 November 2026: 1,9 MB of JSON for 496
# documents, growing by 50 to 110 KB a year. json.loads builds some twenty
# times what it reads, so a listing past four times that is not parsed.
_MAX_LISTING_CHARS: Final = 8 * 1024 * 1024
# A rate per kWh is cents and a yearly term tens of euro: bounds sized on a
# column read as another, not on what the network ought to cost.
_MAX_KWH: Final = 0.5
_MAX_YEARLY: Final = 500.0

_PERIOD_RE: Final = re.compile(
    r"(\d{2})\.(\d{2})\.(\d{4})\s*(?:au|à)\s*(\d{2})\.(\d{2})\.(\d{4})"
)
_LOW_VOLTAGE_RE: Final = re.compile(r"Pr[ée]l[èe]vement basse tension", re.IGNORECASE)
# RESA lists its gas grid among its electricity ones, titled as electricity.
_GAS_RE: Final = re.compile(r"\bGAZ\b", re.IGNORECASE)
# Where the teaser the listing renders for a document gives the day it was
# put on the service: its creation field, then the first date after it.
_CREATED: Final = "field-created"
_DATETIME_RE: Final = re.compile(r'<time datetime="(\d{4})-(\d{2})-(\d{2})T')
_CODE_RE: Final = re.compile(r"E\d{3}")
_NUMBER_RE: Final = re.compile(r"\d+(?:[.,]\d+)?(?:[eE]-?\d+)?")
# What a grid prints for a rate set municipality by municipality rather than
# one figure: AIEG's local taxes. The CWaPE's summary bills it as nothing.
_VARIABLE: Final = "V"
# The rates per kWh every register pays on top of its own: public service,
# road fee, corporate tax, other local taxes, regulatory balances.
_PER_KWH_CODES: Final = ("E215", "E891", "E850", "E890", "E410")
# The transport grid's rates for every connection's kWh on top of the rate
# itself: renewables support, public domain surcharge, regulatory balances.
_TRANSPORT_CODES: Final = ("E976", "E930", "E650")
_TRANSPORT_RATE_CODE: Final = "E520"
_NETWORK_CODE: Final = "E210"


@dataclass(frozen=True, slots=True)
class GridTerms:
    """One operator's network for a household, as one approved grid gives it,
    excluding VAT, and the days the grid is valid.

    Every rate per kWh carries the charges every register pays. The fixed
    term is the standard configuration's, which the Impact tariff does not
    bill (``fees.py``); the prosumer rate is per kVA of inverter a year.
    """

    valid_from: date
    valid_to: date
    single: float
    peak: float
    offpeak: float
    exclusive_night: float
    pic: float
    medium: float
    eco: float
    fixed_per_year: float
    prosumer_per_kva_year: float
    # The day the listing says it was published, which only ranks grids
    # beginning on the same day (:func:`valid_on`).
    published: date = field(default=date.min, compare=False)

    def overlay_fields(self) -> dict[str, float | None]:
        """The DSO overlay fields this grid sets, excluding VAT: every
        register and Impact band, for the entry's meter and tariff mode to
        choose from, the fixed term and the prosumer rate."""
        return {
            "distribution_single": self.single,
            "distribution_peak": self.peak,
            "distribution_offpeak": self.offpeak,
            "distribution_exclusive_night": self.exclusive_night,
            "distribution_pic": self.pic,
            "distribution_medium": self.medium,
            "distribution_eco": self.eco,
            "data_management_per_year": self.fixed_per_year,
            "prosumer_eur_per_kva_year": self.prosumer_per_kva_year,
        }


@dataclass(frozen=True, slots=True)
class TransportTerms:
    """The transport every operator re-invoices per kWh to a household,
    excluding VAT, and the days the grid is valid."""

    valid_from: date
    valid_to: date
    rate: float
    published: date = field(default=date.min, compare=False)

    def overlay_fields(self) -> dict[str, float | None]:
        """The DSO overlay field this grid sets, excluding VAT."""
        return {"transport": self.rate}


@dataclass(frozen=True, slots=True)
class _Document:
    kind: str
    operator: str
    year: int
    url: str
    # The day it was published, or the earliest day for one whose listing
    # does not say.
    published: date = date.min


@dataclass(frozen=True, slots=True)
class _Row:
    """A grid row: its label, its market code and the figures after it, one
    per column, as printed."""

    label: str
    code: str
    values: tuple[str, ...]


# Each document read, by its address, for the life of the process; one that
# did not read is asked again after the backoff. The listing is kept as long,
# answered or not, and asked again for an operator's year it covers once a
# day (_checked), for a grid published again.
_grids: dict[str, dict[str, GridTerms]] = {}
_transport: dict[str, TransportTerms] = {}
_failed_at: dict[str, datetime] = {}
_listing: tuple[datetime, list[_Document]] | None = None
# When each operator's year last went through the listing.
_checked: dict[tuple[str, int], datetime] = {}
# One read at a time: entries tick together, and the answer is the same.
_locks: dict[str, asyncio.Lock] = {}


def _lock() -> asyncio.Lock:
    """The module's lock, created on first use on the event loop."""
    lock = _locks.get("cwape")
    if lock is None:
        lock = _locks["cwape"] = asyncio.Lock()
    return lock


def cached_network(
    day: date, dso: str
) -> tuple[GridTerms | None, TransportTerms | None]:
    """``dso``'s grid and the transport grid valid on ``day``, else the latest
    of each that began before it, never one that begins after, or ``None``
    for one not read yet. Synchronous: the snapshot resolver cannot await."""
    return valid_on(_grids.get(dso, {}).values(), day), valid_on(
        _transport.values(), day
    )


def valid_on[T: (GridTerms, TransportTerms)](held: Iterable[T], day: date) -> T | None:
    """The grid of ``held`` valid on ``day``, else the latest that began
    before it, never one that begins after, or ``None``. Of grids beginning
    on the same day, the one published last: a grid approved again. Of two
    published on the same day, the one read last: the CWaPE puts a file
    corrected in the place of the first, under the date of the first."""
    started = [terms for terms in held if terms.valid_from <= day]
    valid = [terms for terms in started if day <= terms.valid_to]
    if not (valid or started):
        return None
    return max(
        reversed(valid or started),
        key=lambda terms: (terms.valid_from, terms.published),
    )


def _covers[T: (GridTerms, TransportTerms)](held: Iterable[T], year: int) -> bool:
    """Whether every month of ``year`` has a grid valid on its first day."""
    periods = [(terms.valid_from, terms.valid_to) for terms in held]
    return all(
        any(start <= date(year, month, 1) <= end for start, end in periods)
        for month in range(1, 13)
    )


async def ensure_network(session: aiohttp.ClientSession, year: int, dso: str) -> None:
    """Read ``dso``'s grids and the transport grids listed for ``year`` not
    held yet, and the year before's where those do not cover the year, never
    raising. A year they cover asks the listing again once a day, for a grid
    published again.

    Only for a custom Walloon entry that takes its network from its operator's
    grid, a withdrawn product past its last card's year and one whose cards
    may print an earlier year's network. Nothing for another operator or a
    year before :data:`FIRST_YEAR`.
    """
    operator = _OPERATORS.get(dso)
    if operator is None or year < FIRST_YEAR:
        return
    checked = _checked.get((dso, year))
    if (
        _covered(dso, year) == (True, True)
        and checked is not None
        and (dt_util.utcnow() - checked).total_seconds() < _RELIST_S
    ):
        return
    async with _lock():
        documents = await _listed(session)
        _warn_of_unlisted(documents, year, dso)
        _checked[(dso, year)] = dt_util.utcnow()
        for wanted in (year, year - 1):
            # Every document of the year not held yet, and of the year
            # before only the kinds the year's do not cover.
            grid, transport = (False, False)
            if wanted != year:
                grid, transport = _covered(dso, year)
            if (grid and transport) or wanted < FIRST_YEAR:
                return
            held = _grids.setdefault(dso, {})
            for doc in _wanted(documents, wanted, operator, grid, transport, held):
                # Every file is on the one site: once it did not answer, none
                # of them is asked for until its backoff ends.
                if _backing_off(_SITE):
                    return
                if not _held_or_backing_off(doc.url):
                    await _read(session, doc, dso)


def _warn_of_unlisted(documents: Sequence[_Document], year: int, dso: str) -> None:
    """Warn, once a listing, of a grid the running year has neither held nor
    listed: published late, or named or filed another way, and the entry bills
    older figures. The next year's is still to be published, a closed year's is
    not coming, and a listing that did not read has been warned of."""
    checked = _checked.get((dso, year))
    seen = checked is not None and _listing is not None and checked >= _listing[0]
    if seen or not documents or year != dt_util.now().year:
        return
    operator = _OPERATORS[dso]
    grid_held, transport_held = _covered(dso, year)
    for what, found in (
        (
            f"network grid of {operator[1]}",
            grid_held or [*_grid_documents(documents, year, operator, ())],
        ),
        ("transport grid", transport_held or _transport_documents(documents, year)),
    ):
        if not found:
            _LOGGER.warning(
                "CWaPE lists no %d %s: the latest earlier one read stands in, "
                "else the entry's own figures or its card's",
                year,
                what,
            )


def _covered(dso: str, year: int) -> tuple[bool, bool]:
    return _covers(_grids.get(dso, {}).values(), year), _covers(
        _transport.values(), year
    )


def _held_or_backing_off(url: str) -> bool:
    if url in _transport or any(url in held for held in _grids.values()):
        return True
    return _backing_off(url)


def _backing_off(url: str) -> bool:
    failed = _failed_at.get(url)
    if failed is None:
        return False
    wait = _SITE_RETRY_S if url == _SITE else _FAILURE_RETRY_S
    if (dt_util.utcnow() - failed).total_seconds() < wait:
        return True
    del _failed_at[url]
    return False


def _wanted(
    documents: Sequence[_Document],
    year: int,
    operator: tuple[str, str],
    grid_held: bool,
    transport_held: bool,
    read: Container[str],
) -> Iterator[_Document]:
    """The documents to read for ``year``: the operator's grid and the
    transport grid, each unless what is held already covers the year asked."""
    if not grid_held:
        yield from _grid_documents(documents, year, operator, read)
    if not transport_held:
        yield from _transport_documents(documents, year)


def _grid_documents(
    documents: Sequence[_Document],
    year: int,
    operator: tuple[str, str],
    read: Container[str],
) -> Iterator[_Document]:
    """The operator's grids for ``year``, the last published first, each day's
    off its workbook, else off its PDF: RESA published its new 2028 grid as
    a PDF alone beside the workbook of the one it replaces, and the workbook
    it added in December prints "#REF!" for the days it is valid.

    One at a time, since ``read`` is looked at between two: the addresses the
    caller read a grid off, where a day's workbooks have to be by the time its
    PDF would be next."""
    grd, name = operator
    grids = [
        doc
        for doc in documents
        if doc.kind == _GRID_TYPE
        and doc.operator == grd
        and doc.year == year
        and _names(doc.url, name)
        and _GAS_RE.search(_file_name(doc.url)) is None
    ]
    for day in sorted({doc.published for doc in grids}, reverse=True):
        published = [doc for doc in grids if doc.published == day]
        workbooks = [doc for doc in published if doc.url.lower().endswith(".xlsx")]
        yield from workbooks
        if not any(doc.url in read for doc in workbooks):
            yield from (doc for doc in published if doc.url.lower().endswith(".pdf"))


def _transport_documents(documents: Sequence[_Document], year: int) -> list[_Document]:
    """The transport grids for ``year``, off their workbooks."""
    return [
        doc
        for doc in documents
        if doc.kind == _TRANSPORT_TYPE
        and doc.year == year
        and doc.url.lower().endswith(".xlsx")
    ]


def _file_name(url: str) -> str:
    return unquote(url.rsplit("/", 1)[-1])


def _names(url: str, name: str) -> bool:
    """Whether the file ``url`` points at is named after operator ``name``."""
    file = _file_name(url)
    return re.match(rf"{re.escape(name)}(?![A-Za-z])", file, re.IGNORECASE) is not None


async def _listed(session: aiohttp.ClientSession) -> list[_Document]:
    """Every document the service lists, kept for the backoff, answered or
    not, so a CWaPE that does not answer costs one timeout per six hours."""
    global _listing
    now = dt_util.utcnow()
    if _listing is not None and (now - _listing[0]).total_seconds() < _FAILURE_RETRY_S:
        return _listing[1]
    try:
        documents = await read_listing(session)
    except Exception as err:  # the docstring promises no raise
        _LOGGER.warning("CWaPE document listing could not be read: %s", err)
        documents = []
    _listing = (now, documents)
    return documents


async def read_listing(session: aiohttp.ClientSession) -> list[_Document]:
    """Every document the service lists, read now. Raises where the service
    does not answer, for the live check to tell that from a listing changed."""
    text = await fetch_text(session, _LISTING_URL, timeout=_TIMEOUT)
    # Close to 2 MB of JSON, parsed off the event loop.
    return await asyncio.to_thread(parse_listing, text)


def parse_listing(text: str) -> list[_Document]:
    """The listing's documents that apply to one year, each with its type,
    operator, year, address and the day it was published. Raises ValueError
    for a listing past ``_MAX_LISTING_CHARS``, before it is parsed, and for
    one that names none: an error answered as JSON read as the CWaPE
    publishing nothing, and left a custom entry on its typed figures for six
    hours without a word."""
    if len(text) > _MAX_LISTING_CHARS:
        raise ValueError(f"CWaPE listing runs {len(text)} characters")
    payload: Any = json.loads(text)
    documents: list[_Document] = []
    for item in payload if isinstance(payload, list) else ():
        if not isinstance(item, dict):
            continue
        kind, grd, years, path = (
            item.get(key)
            for key in (
                "field_document_type",
                "field_grd",
                "field_date_application",
                "field_file",
            )
        )
        if not all(isinstance(field, str) for field in (kind, grd, years, path)):
            continue
        span = re.fullmatch(r"(\d{4}) - (\d{4})", str(years).strip())
        if span is None or span[1] != span[2] or not str(path).startswith("/"):
            continue
        documents.append(
            _Document(
                str(kind),
                str(grd),
                int(span[1]),
                _SITE + str(path),
                _published(item.get("rendered_entity")),
            )
        )
    if not documents:
        raise ValueError("it lists no document")
    return documents


def _published(teaser: object) -> date:
    """The day the listing's teaser says a document was published, or the
    earliest day where it does not say."""
    if not isinstance(teaser, str) or (start := teaser.find(_CREATED)) < 0:
        return date.min
    found = _DATETIME_RE.search(teaser, start)
    if found is None:
        return date.min
    try:
        return date(int(found[1]), int(found[2]), int(found[3]))
    except ValueError:
        return date.min


async def _read(session: aiohttp.ClientSession, doc: _Document, dso: str) -> None:
    """Read one document into the caches, or note it for the backoff."""
    # The address is the listing's own text, whose length only the cap on
    # the listing bounds, and a newline in it would forge a log line: it is
    # logged cut and escaped, and the error cut.
    shown = shown_text(doc.url)
    try:
        terms = await read_document(session, doc)
    except Exception as err:  # the docstring promises no raise
        _LOGGER.warning("CWaPE %r could not be read: %s", shown, error_text(err))
        _failed_at[doc.url] = dt_util.utcnow()
        if did_not_answer(err):
            _failed_at[_SITE] = _failed_at[doc.url]
        return
    if terms is None:
        _LOGGER.warning("CWaPE %r gives no household network rates", shown)
        _failed_at[doc.url] = dt_util.utcnow()
    elif isinstance(terms, TransportTerms):
        _transport[doc.url] = terms
    else:
        _grids.setdefault(dso, {})[doc.url] = terms


async def read_document(
    session: aiohttp.ClientSession, doc: _Document
) -> GridTerms | TransportTerms | None:
    """What one listed document gives, with the day it was published, or
    ``None`` where it does not read as a household's network. Raises on a
    network error or a file that is no workbook or PDF."""
    payload = await _download(session, doc.url)
    terms: GridTerms | TransportTerms | None
    if doc.kind == _TRANSPORT_TYPE:
        terms = await asyncio.to_thread(parse_transport, payload)
    else:
        pdf = not doc.url.lower().endswith(".xlsx")
        terms = await asyncio.to_thread(parse_grid, payload, pdf=pdf)
    return None if terms is None else replace(terms, published=doc.published)


async def read_network(
    session: aiohttp.ClientSession,
    documents: Sequence[_Document],
    day: date,
    dso: str,
) -> tuple[GridTerms | None, TransportTerms | None]:
    """``dso``'s grid and the transport grid valid on ``day``, read now off
    the listed documents of its year, as :func:`cached_network` picks them.
    Raises as :func:`read_grids` does."""
    grids = await read_grids(session, documents, day.year, dso)
    transports = await read_transports(session, documents, day.year)
    return valid_on(grids, day), valid_on(transports, day)


async def read_grids(
    session: aiohttp.ClientSession,
    documents: Sequence[_Document],
    year: int,
    dso: str,
) -> list[GridTerms]:
    """``dso``'s grids listed for ``year`` that read, read now.
    Raises on a network error, for the live check and the card archive to
    tell it from a grid that does not read; ``KeyError`` for a key that is
    not a Walloon operator."""
    grids: dict[str, GridTerms] = {}
    for doc in _grid_documents(documents, year, _OPERATORS[dso], grids):
        terms = await read_document(session, doc)
        if isinstance(terms, GridTerms):
            grids[doc.url] = terms
    return list(grids.values())


async def read_transports(
    session: aiohttp.ClientSession, documents: Sequence[_Document], year: int
) -> list[TransportTerms]:
    """The transport grids listed for ``year`` that read, read now;
    raises as :func:`read_grids` does."""
    transports: list[TransportTerms] = []
    for doc in _transport_documents(documents, year):
        terms = await read_document(session, doc)
        if isinstance(terms, TransportTerms):
            transports.append(terms)
    return transports


async def _download(session: aiohttp.ClientSession, url: str) -> bytes:
    async with checked_request(
        session, url, timeout=_TIMEOUT, headers={"User-Agent": USER_AGENT}
    ) as resp:
        resp.raise_for_status()
        return await read_capped(resp, url)


def parse_grid(payload: bytes, *, pdf: bool = False) -> GridTerms | None:
    """A household's network off an operator's grid, its workbook or with
    ``pdf`` its PDF, or ``None`` when the grid has no low-voltage page, a
    rate is missing or a figure is out of bounds. Raises on a payload that is
    neither; the caller logs it.

    Every rate is required: one the grid stops printing, or prints under
    another label, refuses it rather than billing a network short of a
    charge, and the entry keeps the figures it typed.
    """
    page = _pdf_page(payload) if pdf else _workbook_page(payload, _LOW_VOLTAGE_RE)
    if page is None:
        return None
    text, rows = page
    period = _period(text)
    if period is None:
        return None

    def standard(label: str) -> float | None:
        return _figure(_row(rows, label, _NETWORK_CODE), -1)

    def incitative(label: str) -> float | None:
        return _figure(_row(rows, label, _NETWORK_CODE), 0)

    rates = {
        "single": standard(r"heures normales"),
        "peak": standard(r"heures pleines"),
        "offpeak": standard(r"heures creuses"),
        "exclusive_night": incitative(r"exclusif de nuit"),
        # AIESH's grids of 30 November 2026 name the bands by colour.
        "pic": incitative(r"\b(?:PIC|rouges?)\b"),
        "medium": incitative(r"\b(?:MEDIUM|orange)\b"),
        "eco": incitative(r"\b(?:ECO|vertes?)\b"),
    }
    fixed = _figure(_row(rows, r"terme fixe", "E270"), -1)
    prosumer = _figure(_row(rows, r"prosumer"), 0)
    charges = [_figure(_row(rows, "", code), 0) for code in _PER_KWH_CODES]
    if (
        fixed is None
        or prosumer is None
        or any(rate is None for rate in rates.values())
        or any(charge is None for charge in charges)
    ):
        return None
    per_kwh = sum(charge or 0.0 for charge in charges)
    billed = {key: (rate or 0.0) + per_kwh for key, rate in rates.items()}
    if not (
        all(0.0 < rate <= _MAX_KWH for rate in billed.values())
        and billed["offpeak"] <= billed["peak"]
        and billed["eco"] <= billed["medium"] <= billed["pic"]
        and all(0.0 <= (charge or 0.0) <= _MAX_KWH for charge in charges)
        and 0.0 <= fixed <= _MAX_YEARLY
        and 0.0 <= prosumer <= _MAX_YEARLY
    ):
        return None
    return GridTerms(
        valid_from=period[0],
        valid_to=period[1],
        single=billed["single"],
        peak=billed["peak"],
        offpeak=billed["offpeak"],
        exclusive_night=billed["exclusive_night"],
        pic=billed["pic"],
        medium=billed["medium"],
        eco=billed["eco"],
        fixed_per_year=fixed,
        prosumer_per_kva_year=prosumer,
    )


def parse_transport(payload: bytes) -> TransportTerms | None:
    """The transport a household pays per kWh off the transport grid's
    workbook, or ``None`` when a rate is missing or out of bounds.

    The rate is the "tous les raccordements" column, the last of its row,
    which every low-voltage connection without a peak meter is billed, with
    the three rates below it added, each the last of its row too.
    """
    page = _workbook_page(payload, None)
    if page is None:
        return None
    text, rows = page
    period = _period(text)
    if period is None:
        return None
    figures = [_figure(_row(rows, r"heures normales", _TRANSPORT_RATE_CODE), -1)]
    figures += [_figure(_row(rows, "", code), -1) for code in _TRANSPORT_CODES]
    if any(figure is None for figure in figures):
        return None
    rate = sum(figure or 0.0 for figure in figures)
    if not 0.0 < rate <= _MAX_KWH:
        return None
    return TransportTerms(valid_from=period[0], valid_to=period[1], rate=rate)


def _workbook_page(
    payload: bytes, title: re.Pattern[str] | None
) -> tuple[str, list[_Row]] | None:
    """The text and coded rows of the first sheet ``title`` is found on, or
    with no title of the first sheet holding coded rows."""
    with WorkbookZip(payload, _MAX_UNPACKED_BYTES) as z:
        strings = _shared_strings(z)
        # A sheet listed more than once is read once, at its first listing,
        # which is where the page would be found: a 22 KB workbook listing
        # one sheet two thousand times ran four minutes, each listing a parse.
        paths = dict.fromkeys(path for _name, path in sheet_paths(z))
        sheets = [sheet_rows(z, path, strings) for path in paths]
    for cells in sheets:
        lines = [
            [row[column] for column in sorted(row, key=lambda c: (len(c), c))]
            for row in cells
        ]
        text = "\n".join(" ".join(line) for line in lines)
        rows = [coded for line in lines for coded in _coded(line)]
        if (title is None and rows) or (title is not None and title.search(text)):
            return text, rows
    return None


def _pdf_page(payload: bytes) -> tuple[str, list[_Row]] | None:
    """The text and coded rows of a grid's low-voltage page, off its PDF:
    from the page's title on. A row is looked up as the first that matches,
    so the page's own come before anything a later page prints."""
    lines = extract_pdf_text_layout(payload).splitlines()
    start = next(
        (i for i, line in enumerate(lines) if _LOW_VOLTAGE_RE.search(line)), None
    )
    if start is None:
        return None
    page = lines[start:]
    rows = [coded for line in page for coded in _coded(line.split())]
    return "\n".join(page), rows


def _coded(tokens: Sequence[str]) -> list[_Row]:
    """The row ``tokens`` print, split at its market code, or none without
    one."""
    for index, token in enumerate(tokens):
        if _CODE_RE.fullmatch(token):
            label = " ".join(tokens[:index])
            return [_Row(label, token, tuple(tokens[index + 1 :]))]
    return []


def _row(rows: Sequence[_Row], label: str, code: str | None = None) -> _Row | None:
    """The first row with ``code`` whose label ``label`` is found in."""
    pattern = re.compile(label, re.IGNORECASE)
    for row in rows:
        if (code is None or row.code == code) and pattern.search(row.label):
            return row
    return None


def _figure(row: _Row | None, index: int) -> float | None:
    """The figure in column ``index`` of ``row``: ``None`` for a dash, a
    missing row or a missing column, nothing for a rate marked variable."""
    if row is None or not row.values:
        return None
    try:
        value = row.values[index]
    except IndexError:
        return None
    if value == _VARIABLE:
        return 0.0
    if _NUMBER_RE.fullmatch(value) is None:
        return None
    return float(value.replace(",", "."))


def _period(text: str) -> tuple[date, date] | None:
    """The days a grid says it is valid, or ``None``."""
    found = _PERIOD_RE.search(text)
    if found is None:
        return None
    day, month, year, end_day, end_month, end_year = (
        int(part) for part in found.groups()
    )
    try:
        start, end = date(year, month, day), date(end_year, end_month, end_day)
    except ValueError:
        return None
    return (start, end) if start <= end else None
