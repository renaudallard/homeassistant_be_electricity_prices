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

"""Synergrid solar production profile (SPP) fetcher.

Some Belgian variable/injection contracts index the solar feed-in tariff to the
SPP-weighted average of the day-ahead price: the price weighted by the national
Synthetic Production Profile that Synergrid publishes for PV settlement. This
module downloads that profile so the coordinator can compute the weighted
average against the ENTSO-E prices it already caches.

Synergrid publishes it as a public, no-login workbook at
``synergrid.be/images/downloads/SLP-RLP-SPP/<year>/SPP_ex-ante_and_ex-post_<year>.xlsx``
in 2026; the address has changed every year, so when it is not served the
year's file is looked up on Synergrid's download page (``_listed_url``).
The file is ~52 MB, almost entirely the ex-post sheet, which we never touch: we
stream the download to a temp file and parse only the ex-ante sheet (a few MB of
XML) with the stdlib, keeping peak memory around 20 MB. The 2025 file carries
the national curve beside one per grid area, as ``ModelBE`` (``_VALUE_HEADERS``),
and on it 2025's months reproduce Energy Knights' Belpex-SPP-M to 0,004
EUR/MWh, where 2026's curve misses them by up to 0,14. The ex-post half lags by
about a year (the 2026 file stops in 2025S1), and that costs nothing: the
suppliers' own settled indices are computed on the ex-ante profile too, and
weighting it against the hourly day-ahead reproduces the Belpex-SPP-M Energy
Knights publishes to 0,007% over January to August 2026. Where a published index
disagrees it is over resolution, not profile vintage: see
``spot_stats._spp_month_mean``.

``fetch_spp_weights`` returns hourly-aggregated weights keyed by the UTC
``(month, day, hour)`` so they line up with the coordinator's hourly spot cache.
Any failure (download, format drift, 404 for a not-yet-published year) returns an
empty mapping so the caller degrades to the plain arithmetic mean.

The download, the page's fallback and the workbook reader serve the residential
load profile too (``synergrid_rlp.py``), and the reader the Fluvius and CWaPE
sheets.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import struct
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path, PurePosixPath
from typing import IO, Any, Final, get_args
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp

# The four parses below run over a REMOTE workbook. The stdlib parser
# already refuses an EXTERNAL entity (it raises ParseError rather than
# fetching the URL), so the exposure that matters here is entity
# EXPANSION: a bare xml.etree parse happily expands a nested-entity
# payload, which is a memory DoS on a file we do not control. defusedxml
# refuses the DTD outright. It is a declared requirement already, and its
# iterparse streams incrementally with el.clear() exactly like the stdlib
# one, so peak memory on the 52 MB file is unchanged.
from defusedxml import ElementTree as ET  # type: ignore[import-untyped]
from defusedxml.common import DefusedXmlException  # type: ignore[import-untyped]

from .const import LISTING_MAX_BYTES
from .providers._pdf import USER_AGENT, checked_request, read_text_capped
from .providers._rates import RlpBlend
from .providers.base import ExtractorError

_LOGGER = logging.getLogger(__name__)

_BASE_URL = "https://www.synergrid.be/images/downloads/SLP-RLP-SPP"
# The download page lists every edition. The folder and the file name changed
# every year from 2022 to 2027, so the address built from _BASE_URL is only a
# guess for the next year; the page is read when that guess is not served.
_SITE = "https://www.synergrid.be/"
_PAGE_URL = f"{_SITE}nl/documentencentrum/statistieken-gegevens/profielen-slp-spp-rlp"
_HREF_RE = re.compile(r'href="([^"]+)"', re.IGNORECASE)
# How far past a link's address its tag may close, and how much of the text
# after it is read. The page's tags close within 43 characters of the address
# and its link texts run to 52 (8 December 2026); each search stops there, so
# a page of tags that never close is still read in one pass.
_LINK_TAG_TAIL: Final = 512
_LINK_TEXT_MAX: Final = 256
_SPP_TOKENS = ("spp", "ex-ante")
# The ex-ante sheet's name and the national curve's column header, resolved by
# prefix and text rather than position so a layout change fails rather than
# misreads. 2026 names them SPP_ex-ante_2026 and SPPExanteBE. 2025 names its
# sheet "Ex-ante 2025 (IP8)" and carries one column per grid area beside the
# national model, ModelBE. 2024's has the areas alone, as Energy Knights'
# per-area 2024 indices show, and is refused rather than read off one area.
_SHEET_PREFIXES = ("SPP_ex-ante", "Ex-ante")
_VALUE_HEADERS = ("SPPExanteBE", "ModelBE")
# The ex-ante sheet is one row per quarter-hour of its year under a header
# row, nested five deep (worksheet, sheetData, row, c, v): measured on 6
# November 2026, 35.041 rows in 2025 and 2026 and 35.137 in 2024, a leap
# year. Past these the sheet is not the year's curve, and the work a sheet
# of empty rows asks for stays bounded with the memory. The load profile's
# XML sheet nests as deep. A row's cells are held until it ends, so they are
# counted too: 32 at most in 2025's ex-ante sheet, 7 in 2026's and 2027's
# (8 December 2026), four times the most.
_SPP_MAX_ROWS: Final = 40_000
_SPP_MAX_CELLS: Final = 128
_SHEET_MAX_DEPTH: Final = 64
# The workbook's first column is the true UTC instant (an Excel date serial);
# its Year/Month/Day/Hour columns are LOCAL Belgian wall-clock, so we key on
# this column to line up with the coordinator's UTC-keyed spot cache.
_UTC_HEADER = "UTC"
# Excel serial day 0 (the 1899-12-30 epoch absorbs Excel's 1900 leap-year bug
# for post-1900 dates).
_EXCEL_EPOCH = datetime(1899, 12, 30)
# The file is ~52 MB today; cap the stream well above that to bound a runaway
# download without rejecting a legitimately larger future edition.
_MAX_BYTES = 200 * 1024 * 1024
_TIMEOUT = 120
# What a workbook's members may inflate to, counted on the bytes read
# (``WorkbookZip``), measured on 6 November 2026. The parts read before the
# sheet, the workbook, its relationships and shared strings, take 9 KB in
# every RLP file from 2024 to 2026 (6 KB in 2027's) and 23 KB in the SPP
# ones; they are parsed whole, at some twenty times their size, so they get a
# budget of their own. Then the sheet: the SPP parse streams 9,5 MB of the
# 2026 file and 40,6 MB of the 2025 one, whose ex-ante sheet carries a curve
# per grid area, four times that. The RLP sheets' are in synergrid_rlp.py.
_PARTS_MAX_UNPACKED_BYTES: Final = 1024 * 1024
_SPP_MAX_UNPACKED_BYTES: Final = 160 * 1024 * 1024
# What a workbook's central directory may take. Every real one measured, 2024
# to 2026, runs 0,8 to 2,8 KB, and the largest workbook read here, RESA's
# grid, 13 KB for its 157 entries.
_MAX_DIRECTORY_BYTES: Final = 256 * 1024

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

# Hourly weights keyed by (month, day, hour) in UTC.
SppWeights = dict[tuple[int, int, int], float]


def spp_hour_weight(weights: SppWeights, ts: datetime) -> float | None:
    """The solar profile's weight for the hour at ``ts``, keyed by its UTC
    hour, or ``None`` where the profile has no row for it."""
    utc = ts.astimezone(UTC)
    return weights.get((utc.month, utc.day, utc.hour))


# (LOCAL month, day, hour) -> the hour's share of the year's residential load.
# Local, not UTC: Synergrid keys the RLP workbook's Year / Month / Day / h
# columns in Belgian local time with DST, and Eneco's published Belpex-RLP-M is
# reproduced to the cent only on that alignment. Keyed without the year, so a
# curve weights the days of its own year (``rlp_weights_for_year``).
RlpWeights = dict[tuple[int, int, int], float]

# Every reduction of the sheet a shipped card names. One download yields
# all of them, so the compare page can price each card on its own index.
RLP_BLENDS: Final[tuple[str, ...]] = get_args(RlpBlend)


async def fetch_spp_weights(session: aiohttp.ClientSession, year: int) -> SppWeights:
    """Return the year's hourly-aggregated ex-ante SPP weights, or ``{}``.

    Never raises: a download or parse failure logs and returns an empty mapping
    so the coordinator falls back to the plain arithmetic monthly mean.
    """
    url = f"{_BASE_URL}/{year}/SPP_ex-ante_and_ex-post_{year}.xlsx"
    try:
        path, url = await _download_edition(session, url, year, _SPP_TOKENS)
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as err:
        _LOGGER.warning("Synergrid SPP download failed (%s): %s", url, err)
        return {}
    try:
        return await asyncio.to_thread(_parse_hourly_weights, path)
    except (
        zipfile.BadZipFile,
        ET.ParseError,
        # defusedxml rejects entity expansion / external references with its
        # own exceptions, which are NOT ParseError subclasses. They do inherit
        # ValueError below, but name them so this stays covered if that ever
        # changes: the docstring promises this function never raises.
        DefusedXmlException,
        LookupError,  # KeyError (missing column) or IndexError (bad string index)
        ValueError,
        ArithmeticError,  # OverflowError from an out-of-range date serial
        OSError,
    ) as err:
        _LOGGER.warning("Synergrid SPP parse failed (%s): %s", url, err)
        return {}
    finally:
        # Syscall: off the loop like every other filesystem call here.
        await asyncio.to_thread(path.unlink, True)


async def _download_edition(
    session: aiohttp.ClientSession,
    url: str,
    year: int,
    tokens: tuple[str, ...],
    suffix: str | tuple[str, ...] = ".xlsx",
) -> tuple[Path, str]:
    """Download the year's workbook from ``url``, or from where the page lists it.

    Only an HTTP error sends it to the page: a timeout or a reset says nothing
    about the address. Returns the file and the address it came from, so a
    later log line names the one that was read. The file is named with that
    address's extension (``_download``), ``suffix`` being the ones a listed
    link may end in.
    """
    try:
        return await _download(session, url), url
    except aiohttp.ClientResponseError:
        listed = await _listed_url(session, year, tokens, suffix)
        if listed is None or listed == url:
            raise
    return await _download(session, listed), listed


async def _listed_url(
    session: aiohttp.ClientSession,
    year: int,
    tokens: tuple[str, ...],
    suffix: str | tuple[str, ...],
) -> str | None:
    """The download page's link to the year's workbook, or None.

    A link qualifies when it stays on Synergrid's site, its file name ends in
    the suffix, its path carries the year, in the folder or the file name, and
    its file name or the text it is shown under, lower-cased, carries every
    token. The year moved from the file name to the folder in 2027
    (``2027/RLP/Curves RLPU.xlsx``), and the file name lost the tokens its
    link text kept: "RLP0N 2027 Electricity all DSOs", as every year's since
    2022. The page lists a year's revisions oldest first (spp-2023-...-v1.0,
    then v1.1), so the last match is the current one.
    """
    try:
        async with checked_request(
            session, _PAGE_URL, timeout=30, headers={"User-Agent": USER_AGENT}
        ) as resp:
            if resp.status >= 400:
                return None
            html = await read_text_capped(resp, _PAGE_URL, limit=LISTING_MAX_BYTES)
    except (aiohttp.ClientError, TimeoutError, ExtractorError) as err:
        _LOGGER.debug("Synergrid download page unavailable: %s", err)
        return None
    found: str | None = None
    for href in _HREF_RE.finditer(html):
        url = urljoin(_PAGE_URL, href.group(1))
        path = unquote(urlsplit(url).path).lower()
        name = path.rsplit("/", 1)[-1]
        text = _link_text(html, href.end())
        if (
            url.startswith(_SITE)
            and name.endswith(suffix)
            and str(year) in path
            and any(all(token in shown for token in tokens) for shown in (name, text))
        ):
            found = url
    return found


def _link_text(html: str, at: int) -> str:
    """The text between the tag whose address ends at ``at`` and the next
    tag, its entities read and its spaces folded, lower-cased. Each search is
    bounded (``_LINK_TAG_TAIL``, ``_LINK_TEXT_MAX``)."""
    close = html.find(">", at, at + _LINK_TAG_TAIL)
    if close < 0:
        return ""
    start = close + 1
    end = html.find("<", start, start + _LINK_TEXT_MAX)
    text = html[start : end if end >= 0 else start + _LINK_TEXT_MAX]
    return " ".join(unescape(text).split()).lower()


# Bytes buffered in memory before a write is handed to the executor. The file
# is ~52 MB, so a 4 MB buffer is ~13 executor round-trips instead of ~800 at
# the old 64 KB read size, while holding a bounded slice rather than the lot.
_WRITE_BUFFER_BYTES = 4 * 1024 * 1024


async def _download(session: aiohttp.ClientSession, url: str) -> Path:
    """Stream ``url`` to a temp file (never into memory) and return its path.

    Every filesystem call goes through the executor. This runs on the event
    loop, the file is ~52 MB, and on the SD-card installs Home Assistant is
    commonly deployed to a write can block for a long time once the kernel
    starts throttling dirty pages: long enough for HA to log a blocking-call
    warning and for every other integration's callbacks to stall behind it.
    Chunks are accumulated into a bounded buffer so the offload happens a few
    times rather than once per network read. The file takes the address's
    extension, which tells the load profile's reader a binary workbook from
    an XML one.
    """
    suffix = PurePosixPath(urlsplit(url).path).suffix.lower()

    def _open_temp() -> IO[bytes]:
        # Named factory with a concrete return type: asyncio.to_thread cannot
        # resolve NamedTemporaryFile's overloads, so it picked the text one.
        return tempfile.NamedTemporaryFile(mode="w+b", delete=False, suffix=suffix)

    tmp = await asyncio.to_thread(_open_temp)
    written = 0
    buf = bytearray()

    def _flush(data: bytes) -> None:
        # Concrete signature: NamedTemporaryFile.write is overloaded, which
        # asyncio.to_thread cannot resolve under --strict.
        tmp.write(data)

    try:
        async with checked_request(
            session, url, timeout=_TIMEOUT, headers={"User-Agent": USER_AGENT}
        ) as resp:
            if resp.status >= 400:
                raise aiohttp.ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=resp.status,
                    message=f"HTTP {resp.status}",
                )
            async for chunk in resp.content.iter_chunked(1 << 16):
                written += len(chunk)
                if written > _MAX_BYTES:
                    raise ValueError(f"Synergrid file exceeds {_MAX_BYTES} bytes")
                buf += chunk
                if len(buf) >= _WRITE_BUFFER_BYTES:
                    await asyncio.to_thread(_flush, bytes(buf))
                    buf.clear()
            if buf:
                await asyncio.to_thread(_flush, bytes(buf))
    except BaseException as err:
        # close() flushes, so it is a write too; unlink is a syscall. Both go
        # through the executor like everything else on this path.
        await asyncio.to_thread(tmp.close)
        await asyncio.to_thread(Path(tmp.name).unlink, True)
        if isinstance(err, ExtractorError):
            # An address checked_request refused. The callers log a failed
            # download and degrade on the ValueError the size cap raises,
            # and a refusal is one more such failure.
            raise ValueError(str(err)) from err
        raise
    await asyncio.to_thread(tmp.close)
    return Path(tmp.name)


# The end of central directory record and the signature of the ZIP64 locator
# that would sit just before it, as zipfile reads them.
_END_RECORD: Final = struct.Struct("<4s4H2LH")
_END_SIGNATURE: Final = b"PK\x05\x06"
_ZIP64_LOCATOR: Final = b"PK\x06\x07"
_ZIP64_LOCATOR_SIZE: Final = 20
_MAX_ZIP_COMMENT: Final = 0xFFFF
# Stored and deflated are the methods every workbook here uses, and the two
# a read of a given size holds to that size. Python 3.13's ZipFile inflates
# the others with no limit on a single call: a 38 KB lzma member inflated
# its whole 256 MiB on a read of one MiB.
_READ_METHODS: Final = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
# Encrypted, patched or strongly encrypted members: ZipFile refuses them
# with RuntimeError or NotImplementedError, which the fetchers here do not
# expect, so they are refused before it opens them.
_UNREAD_FLAGS: Final = 0x01 | 0x20 | 0x40
_READ_PIECE: Final = 1024 * 1024


class WorkbookZip:
    """A workbook's zip, its members read through one budget of inflated bytes.

    A zip states how large each member unpacks to and nothing holds it to
    that: ZipFile.read inflates up to 2 GiB in one call before it compares
    the result with the size stated, so a capped sum of the stated sizes
    caps nothing. Every read here counts the bytes it really inflates, a
    workbook's members together, and refuses the workbook past ``budget``.
    The central directory is checked before ZipFile reads it, since it makes
    an object per entry for as many entries as the directory's size holds.

    It has the ZipFile surface pyxlsb's Workbook uses (``open`` and
    ``close``), so the RLP reader is held to the same budget. Refuses with
    BadZipFile or ValueError, and raises KeyError for a member the workbook
    does not hold, as ZipFile does.
    """

    def __init__(self, source: Path | bytes, budget: int) -> None:
        self._file: IO[bytes] = (
            source.open("rb") if isinstance(source, Path) else io.BytesIO(source)
        )
        try:
            _check_directory(self._file)
            self._zip = zipfile.ZipFile(self._file)
        except NotImplementedError as err:
            # A directory entry stating a zip version past what ZipFile reads.
            self._file.close()
            raise zipfile.BadZipFile(str(err)) from err
        except BaseException:
            self._file.close()
            raise
        self._left = budget
        self._vet: Callable[[bytes], None] | None = None

    def __enter__(self) -> WorkbookZip:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._zip.close()
        self._file.close()

    def open(self, name: str, mode: str = "r") -> _Member | io.BytesIO:
        """Member ``name`` as a file whose reads count against the budget,
        read whole and vetted first once :meth:`allow` was given a vet."""
        if mode != "r":
            raise ValueError(f"workbook members are read only, not {mode!r}")
        info = self._zip.getinfo(name)
        if info.compress_type not in _READ_METHODS or info.flag_bits & _UNREAD_FLAGS:
            raise ValueError(
                f"workbook member {name} is not plainly stored or deflated"
            )
        member = _Member(self._zip.open(info), self)
        if self._vet is None:
            return member
        with member:
            data = member.read()
        self._vet(data)
        return io.BytesIO(data)

    def read(self, name: str) -> bytes:
        """Member ``name`` whole, counted against the budget."""
        with self.open(name) as member:
            return member.read()

    def allow(self, more: int, vet: Callable[[bytes], None] | None = None) -> None:
        """Let the reads that follow inflate ``more`` bytes besides what the
        budget has left: a sheet gets its own, past what the parts read
        before it were allowed. With ``vet``, a member opened from then on is
        read whole and passed to it first, so a reader that builds what a
        sheet's records say as it opens the sheet, as pyxlsb does, is never
        handed one ``vet`` refuses."""
        self._left += more
        self._vet = vet

    def _take(self, fh: IO[bytes], size: int) -> bytes:
        """Up to ``size`` bytes of a member, all of it for a negative size.

        No read asks for more than one byte past what the budget has left:
        that byte tells a workbook that fits from one that does not. A read
        to the end goes a MiB at a time, since one inflate holds what it
        returns twice over as it finishes, and a member past the budget is
        refused before its pieces are joined.
        """
        try:
            if size >= 0:
                return self._count(fh.read(min(size, self._left + 1)))
            pieces = []
            while piece := self._count(fh.read(min(_READ_PIECE, self._left + 1))):
                pieces.append(piece)
        except zlib.error as err:
            # A stream that does not inflate: ZipFile lets zlib's own error
            # through, which the fetchers here do not expect.
            raise zipfile.BadZipFile(str(err)) from err
        return b"".join(pieces)

    def _count(self, data: bytes) -> bytes:
        self._left -= len(data)
        if self._left < 0:
            raise ValueError("workbook unpacks past the size cap")
        return data


class _Member:
    """One member of a :class:`WorkbookZip`, opened for reading."""

    def __init__(self, fh: IO[bytes], book: WorkbookZip) -> None:
        self._fh = fh
        self._book = book

    def __enter__(self) -> _Member:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._fh.close()

    def read(self, size: int = -1) -> bytes:
        return self._book._take(self._fh, size)


def _check_directory(fh: IO[bytes]) -> None:
    """Refuse a zip whose central directory is larger than a workbook's.

    The end record is found where zipfile looks for it, so the size checked
    is the one zipfile reads. That size is what bounds the entries: zipfile
    reads entries until it has read that many bytes, whatever count the
    record states, and an entry takes at least 46 of them. ZIP64 records are
    refused rather than read, since zipfile takes its sizes from them
    instead and no workbook needs them.
    """
    end = fh.seek(0, os.SEEK_END)
    fh.seek(max(end - _END_RECORD.size - _MAX_ZIP_COMMENT - _ZIP64_LOCATOR_SIZE, 0))
    tail = fh.read()
    # A record with no comment ends the file, and zipfile takes that one
    # before it searches for the last signature.
    at = len(tail) - _END_RECORD.size
    if at < 0 or not (
        tail.startswith(_END_SIGNATURE, at) and tail.endswith(b"\x00\x00")
    ):
        at = tail.rfind(_END_SIGNATURE)
    if at < 0 or len(tail) - at < _END_RECORD.size:
        raise zipfile.BadZipFile("File is not a zip file")
    if at >= _ZIP64_LOCATOR_SIZE and tail.startswith(
        _ZIP64_LOCATOR, at - _ZIP64_LOCATOR_SIZE
    ):
        raise ValueError("workbook zip carries ZIP64 records")
    size = _END_RECORD.unpack_from(tail, at)[5]
    if size > _MAX_DIRECTORY_BYTES:
        raise ValueError(f"workbook zip directory takes {size} bytes")


def _resolve_sheet_path(
    z: WorkbookZip, prefix: str | tuple[str, ...] = _SHEET_PREFIXES
) -> str:
    """Map the first sheet whose name starts with ``prefix``, or with one of
    them (the ex-ante sheet by default), to its worksheet XML member."""
    for name, path in sheet_paths(z):
        if name.startswith(prefix):
            return path
    raise KeyError(f"no sheet starting {prefix!r}")


def sheet_paths(z: WorkbookZip) -> list[tuple[str, str]]:
    """Each worksheet's name and XML member, in the workbook's order; a sheet
    whose relationship names no target is left out."""
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    targets = {
        rel.get("Id"): rel.get("Target") or ""
        for rel in rels.iter(_PKG_REL_NS + "Relationship")
    }
    paths: list[tuple[str, str]] = []
    for sheet in wb.iter(_NS + "sheet"):
        target = targets.get(sheet.get(_REL_NS + "id"))
        if target is not None:
            paths.append((sheet.get("name") or "", "xl/" + target.lstrip("/")))
    return paths


def sheet_rows(z: WorkbookZip, path: str, strings: list[str]) -> list[dict[str, str]]:
    """One worksheet's cells as text, one ``{column: text}`` per row, the
    shared strings resolved and blanks left out.

    Only an element's own children are read, here and for the strings: a
    workbook nests no row, cell or string in another, and a search of every
    descendant goes through a file that does once more for each level.
    """
    sheet = ET.fromstring(z.read(path))
    rows: list[dict[str, str]] = []
    for row in sheet.iterfind(f"{_NS}sheetData/{_NS}row"):
        cells: dict[str, str] = {}
        for cell in row.iterfind(_NS + "c"):
            kind = cell.get("t")
            if kind == "inlineStr":
                text = "".join(map(_string_text, cell.iterfind(_NS + "is")))
            else:
                value = cell.find(_NS + "v")
                if value is None or value.text is None:
                    continue
                text = strings[int(value.text)] if kind == "s" else value.text
            cells[_column_of(cell.get("r", ""))] = text.strip()
        rows.append(cells)
    return rows


def _shared_strings(z: WorkbookZip) -> list[str]:
    """The workbook's shared-string table (header cells reference it)."""
    try:
        data = z.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(data)
    return [_string_text(si) for si in root.iterfind(_NS + "si")]


def _string_text(item: Any) -> str:
    """A shared or an inline string's text, that of its runs joined."""
    return "".join(
        t.text or ""
        for path in (_NS + "t", f"{_NS}r/{_NS}t")
        for t in item.iterfind(path)
    )


def _column_of(ref: str) -> str:
    """'AB12' -> 'AB' (the column letters of a cell reference)."""
    return ref.rstrip("0123456789")


def _cell_number(cell: tuple[str | None, str | None]) -> float | None:
    """Numeric value of a (type, text) cell, or ``None`` for a string/blank."""
    ctype, text = cell
    if text is None or ctype == "s":
        return None
    return float(text)


def _parse_hourly_weights(path: Path) -> SppWeights:
    """Parse the ex-ante sheet, summing the four quarters of each UTC hour.

    Streams the worksheet XML, dropping each element once read so peak memory
    stays a few tens of MB regardless of the 52 MB file. The UTC instant and value
    columns are resolved from the header row (by name, not fixed position); the
    hour is taken from the UTC column, not the local Year/Month/Day/Hour columns.
    A header naming neither curve raises there, before the rest of the sheet is
    read.
    """
    with WorkbookZip(path, _PARTS_MAX_UNPACKED_BYTES) as z:
        target = _resolve_sheet_path(z)
        strings = _shared_strings(z)
        z.allow(_SPP_MAX_UNPACKED_BYTES)
        columns: tuple[str, str] | None = None
        weights: SppWeights = {}
        with z.open(target) as fh:
            for number, cells in _sheet_cells(
                fh, _SPP_MAX_ROWS, _SPP_MAX_CELLS, "ex-ante sheet"
            ):
                if number == 1:
                    columns = _header_columns(cells, strings)
                elif columns is not None:
                    _accumulate_row(cells, columns, weights)
    if columns is None:
        raise KeyError("the ex-ante sheet has no header row")
    return weights


def _sheet_cells(
    fh: _Member | io.BytesIO, max_rows: int, max_cells: int, what: str
) -> Iterator[tuple[int, dict[str, tuple[str | None, str | None]]]]:
    """A worksheet's rows streamed off ``fh``: each row's number and its cells
    by column letters, as their type and the text of their first value.

    A sheet of more than ``max_rows`` rows, a row of more than ``max_cells``
    cells, which are held until the row ends, or a sheet nested deeper than
    ``_SHEET_MAX_DEPTH`` is refused, the refusal calling it ``what``.
    """
    cell, row, value = _NS + "c", _NS + "row", _NS + "v"
    row_cells: dict[str, tuple[str | None, str | None]] = {}
    # The open elements, and for each open cell whether its first value
    # has been read and its text. Every element is dropped from its
    # parent once it ends, so the tree holds the open path and no more:
    # a cleared element still hangs off its parent, and a sheet of empty
    # rows inside the budget held 470 MB that way. The tree runs up to a
    # chunk ahead of the events, so nothing is looked up in it: a cell's
    # value is read off its value's own end event.
    open_path: list[Any] = []
    values: list[tuple[bool, str | None]] = []
    rows = cells = 0
    for event, el in ET.iterparse(fh, events=("start", "end")):
        if event == "start":
            open_path.append(el)
            if len(open_path) > _SHEET_MAX_DEPTH:
                raise ValueError(f"the {what} nests too deep")
            if el.tag == cell:
                values.append((False, None))
            continue
        open_path.pop()
        if el.tag == value:
            if open_path and open_path[-1].tag == cell and not values[-1][0]:
                values[-1] = (True, el.text)
        elif el.tag == cell:
            cells += 1
            if cells > max_cells:
                raise ValueError(f"the {what} holds a row of over {max_cells} cells")
            row_cells[_column_of(el.get("r", ""))] = (el.get("t"), values.pop()[1])
        elif el.tag == row:
            rows += 1
            if rows > max_rows:
                raise ValueError(f"the {what} holds more than a year")
            yield int(el.get("r", "0")), row_cells
            row_cells = {}
            cells = 0
        if open_path:
            del open_path[-1][:]


def _header_columns(
    cells: dict[str, tuple[str | None, str | None]], strings: list[str]
) -> tuple[str, str]:
    """The UTC and national curve column letters off the header row.

    The first of ``_VALUE_HEADERS`` the row names is the curve; a row naming
    none, or no UTC column, raises KeyError.
    """
    header: dict[str, str] = {}
    for col, (ctype, text) in cells.items():
        name = strings[int(text)] if ctype == "s" and text is not None else text
        if name:
            header[name] = col
    value = next((header[name] for name in _VALUE_HEADERS if name in header), None)
    if _UTC_HEADER not in header or value is None:
        raise KeyError(f"{_UTC_HEADER!r} or one of {_VALUE_HEADERS!r} not found")
    return header[_UTC_HEADER], value


def _accumulate_row(
    cells: dict[str, tuple[str | None, str | None]],
    columns: tuple[str, str],
    weights: SppWeights,
) -> None:
    utc_column, value_column = columns
    try:
        serial = _cell_number(cells[utc_column])
        value = _cell_number(cells[value_column])
        if serial is None or value is None:
            return
        # Excel serial -> UTC datetime; +30s absorbs float imprecision before
        # the hour is floored (the quarter's minute is irrelevant once
        # aggregated). An out-of-range serial raises OverflowError: skip that
        # row rather than aborting the whole parse.
        utc = _EXCEL_EPOCH + timedelta(days=serial) + timedelta(seconds=30)
    except (KeyError, TypeError, ValueError, OverflowError):
        return
    key = (utc.month, utc.day, utc.hour)
    weights[key] = weights.get(key, 0.0) + value
