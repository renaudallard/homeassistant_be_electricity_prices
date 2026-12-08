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

"""Synergrid residential load profile (RLP0N) fetcher.

Belgian cards indexed on a monthly Belpex weighted by the residential load
profile each read Synergrid's DSO curves their own way (``_weights_for_blend``).
Synergrid publishes the profile once a year with a column per DSO sub-area,
the workbook its download page lists as "RLP0N <year> Electricity all DSOs":
a binary workbook to 2026, read with pyxlsb, and from 2027 an XML one,
``SLP-RLP-SPP/2027/RLP/Curves RLPU.xlsx``, streamed with the stdlib parser the
solar profile's sheet is. Both hold the same ``RLP96UbyDGO`` sheet laid out
alike, so one grouping reduces both and every blend comes out of one download.

The 2027 folder also holds ``RLP Electricity.xlsx``, 32,8 MB: the model the
DSOs' curves are computed from, three cluster curves and a row of
coefficients per DSO, beside one DSO's estimate. Its description calls Curves
RLPU the "RLP by DGO rounded to 10 decimals and total sum equals to one". On 8
December 2026 its Fluvius, Walloon and Sibelga columns were the three cluster
curves to that tenth decimal in every quarter-hour but the year's last, which
takes what brings each to a sum of one (0,3% of that quarter for Fluvius), and
its AIESH column the estimate the model saves for AIESH, the same way.

The download, the page's fallback and the bounded workbook zip are
``synergrid.py``'s. Any failure returns an empty mapping, and the caller keeps
the plain arithmetic mean.
"""

from __future__ import annotations

import asyncio
import io
import logging
import struct
import zipfile
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import aiohttp

# The XML sheet is parsed by synergrid.py's streaming reader, through
# defusedxml; its exceptions are named here for the fetch that never raises.
from defusedxml import ElementTree as ET  # type: ignore[import-untyped]
from defusedxml.common import DefusedXmlException  # type: ignore[import-untyped]

from .synergrid import (
    _BASE_URL,
    _PARTS_MAX_UNPACKED_BYTES,
    RlpWeights,
    WorkbookZip,
    _download_edition,
    _Member,
    _resolve_sheet_path,
    _shared_strings,
    _sheet_cells,
)

_LOGGER = logging.getLogger(__name__)

# The newest address is the guess (synergrid's ``_download_edition``); every
# other year is found on the download page, by the year in its path and the
# tokens in its file name or link text.
_RLP_TOKENS = ("rlp", "elec", "all", "dso")
_RLP_SUFFIXES = (".xlsx", ".xlsb")
# What the sheet may inflate to (``WorkbookZip``), about three times what it
# takes: the binary sheet 20,8 MB in every file from 2024 to 2026 (measured on
# 6 November 2026), the XML one 47,6 MB in 2027's (8 December 2026).
_RLP_MAX_UNPACKED_BYTES: Final = 64 * 1024 * 1024
_RLP_XML_MAX_UNPACKED_BYTES: Final = 160 * 1024 * 1024


@dataclass(frozen=True)
class _RlpGroups:
    """The RLP sheet reduced to its distinct DSO curves, before any blend.

    Held between the read and the blends because the read is the expensive
    half: one workbook pass yields this, and every blend is a combination of
    ``curves`` that costs a fraction of it.
    """

    # One (month, day, hour) per sheet row, in row order; the sheet is
    # quarter-hourly, so several rows share a key and their weights add.
    keys: list[tuple[int, int, int]]
    curves: list[list[float]]
    # How many columns carried each curve, and under which sub-area names.
    counts: list[int]
    names: list[list[str]]


async def fetch_rlp_blends(
    session: aiohttp.ClientSession, year: int, blends: Collection[str]
) -> dict[str, RlpWeights]:
    """Every requested blend of the year's RLP profile, from one download.

    The blends are reductions of the same sheet, so asking for several is one
    download and one workbook read with a cheap reduction apiece: measured on a
    Raspberry Pi 5 over the 2026 file, 16 s to read the 35.043 rows and 2 s to
    reduce them to one curve. That is what lets the compare page price each
    card on the index its own card names without a download per blend.

    A blend whose reduction fails is left out rather than failing the others,
    since the flanders and wallonia ones can fail on their own (no Fluvius or
    ORES column). Never raises: a download or parse failure logs and returns
    what it has, and the caller keeps the plain arithmetic mean for whatever
    is missing.
    """
    wanted = list(dict.fromkeys(blends))
    if not wanted:
        return {}
    url = f"{_BASE_URL}/{year}/RLP/Curves%20RLPU.xlsx"
    try:
        path, url = await _download_edition(
            session, url, year, _RLP_TOKENS, _RLP_SUFFIXES
        )
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as err:
        _LOGGER.warning("Synergrid RLP download failed (%s): %s", url, err)
        return {}
    try:
        return await asyncio.to_thread(_parse_rlp_blends, path, wanted)
    except (
        ImportError,  # pyxlsb missing: the manifest requirement was not installed
        zipfile.BadZipFile,  # a workbook is a zip container; a non-workbook fails here
        struct.error,  # pyxlsb unpacks the binary records with struct
        ET.ParseError,  # the XML sheet does not parse
        # defusedxml's refusals of entity expansion and external references,
        # ValueErrors too today.
        DefusedXmlException,
        LookupError,
        ValueError,
        TypeError,
        AttributeError,
        ArithmeticError,
        OSError,
    ) as err:
        _LOGGER.warning("Synergrid RLP parse failed (%s): %s", url, err)
        return {}
    finally:
        await asyncio.to_thread(path.unlink, True)


_RLP_SHEET = "RLP96UbyDGO"
# Row layout of that sheet: 0 = DSO names, 1 = "DGO" labels, 2 = EAN codes,
# then one quarter-hour per row as CET | Year | Month | Day | h | Min | Date |
# one unit curve per DSO column. Only the local-time columns and the curves
# are read; the CET serial is fixed UTC+1 and is not used.
_RLP_FIRST_CURVE_COLUMN = 7
_RLP_MONTH_COLUMN, _RLP_DAY_COLUMN, _RLP_HOUR_COLUMN = 2, 3, 4
_RLP_YEAR_COLUMN = 1
_RLP_CURVE_ROUNDING = 12
# The sheet's size, measured on 6 November 2026 over the 2024 to 2026 files:
# 32 columns, and 35.041 to 35.139 rows, one per quarter-hour of the year
# under its header rows. pyxlsb builds every row as wide as the dimension
# the sheet declares, and every row up to the last one a record numbers,
# empty or not, so both are held to these: a 596 byte file declaring four
# billion columns ran 27 s and took 1,4 GB. 2027's XML sheet has 29 columns
# and 35.043 rows.
_RLP_MAX_COLUMNS: Final = 64
_RLP_MAX_ROWS: Final = 40_000
# And its records, measured on the same files: 1.261.502 to 1.265.018, three
# of them column records (BrtColInfo). pyxlsb walks every record as it reads
# the sheet, and keeps every column record ahead of the data: a 153 KB file
# of three and a half million of them held 376 MB for 132 s inside the
# budget. So the sheet is scanned before pyxlsb is handed it, and refused past
# a column record per column it may declare, or past the records the largest
# sheet it may declare holds, a row record and a cell per column a row.
_BIFF12_COLUMN: Final = 0x003C
_RLP_MAX_RECORDS: Final = _RLP_MAX_ROWS * (_RLP_MAX_COLUMNS + 1)


def _parse_rlp_blends(path: Path, blends: Collection[str]) -> dict[str, RlpWeights]:
    """Read the workbook once and reduce it to each requested blend.

    The read is the expensive half, so the sheet is grouped into its distinct
    DSO curves once and every blend is a combination of those groups. A blend
    that cannot be reduced is dropped from the result; the others stand. The
    file's extension says which reader: the binary workbook's, or the XML
    one's from 2027 (``_download`` names the file after its address).
    """
    groups = _xlsb_groups(path) if path.suffix == ".xlsb" else _xml_groups(path)
    out: dict[str, RlpWeights] = {}
    for blend in dict.fromkeys(blends):
        try:
            out[blend] = _weights_for_blend(groups, blend)
        except ValueError as err:
            _LOGGER.warning("Synergrid RLP blend %s unusable: %s", blend, err)
    if not out:
        raise ValueError("RLP sheet yielded no usable blend")
    return out


def _xlsb_groups(path: Path) -> _RlpGroups:
    """The binary workbook's sheet, grouped (``_rlp_groups_from_rows``)."""
    from pyxlsb import Workbook

    # pyxlsb reads each member whole through the zip it is handed, which
    # open_workbook would make a plain ZipFile. Opening the workbook reads
    # its parts; the sheet is read by get_sheet.
    with (
        WorkbookZip(path, _PARTS_MAX_UNPACKED_BYTES) as z,
        Workbook(fp=z) as workbook,
    ):
        z.allow(_RLP_MAX_UNPACKED_BYTES, vet=_check_rlp_records)
        with workbook.get_sheet(_RLP_SHEET) as sheet:
            return _rlp_groups_from_rows(_rlp_rows(sheet))


def _xml_groups(path: Path) -> _RlpGroups:
    """The XML workbook's sheet, grouped (``_rlp_groups_from_rows``). It is
    streamed, each element dropped once read, as the solar profile's is."""
    with WorkbookZip(path, _PARTS_MAX_UNPACKED_BYTES) as z:
        target = _resolve_sheet_path(z, _RLP_SHEET)
        strings = _shared_strings(z)
        z.allow(_RLP_XML_MAX_UNPACKED_BYTES)
        with z.open(target) as fh:
            return _rlp_groups_from_rows(_xml_rows(fh, strings))


def _xml_rows(fh: _Member | io.BytesIO, strings: list[str]) -> Iterator[list[Any]]:
    """The XML sheet's rows as pyxlsb yields the binary one's: a value per
    column from A, a number as a float, a shared string as its text, a blank
    as None.

    The first row, the DSO names, sets how wide every row is built, held to
    ``_RLP_MAX_COLUMNS``; a later cell past it, or one naming no column, is
    refused, and so is a sheet of more than ``_RLP_MAX_ROWS`` rows or a row
    of more than ``_RLP_MAX_COLUMNS`` cells.
    """
    width: int | None = None
    for _number, cells in _sheet_cells(
        fh, _RLP_MAX_ROWS, _RLP_MAX_COLUMNS, "RLP sheet"
    ):
        placed = [(_column_number(column), cell) for column, cell in cells.items()]
        if width is None:
            width = max((index for index, _cell in placed), default=0)
            if width > _RLP_MAX_COLUMNS:
                raise ValueError(f"RLP sheet names {width} columns")
        row: list[Any] = [None] * width
        for index, (kind, text) in placed:
            if index > width:
                raise ValueError(f"RLP sheet holds a cell past its {width} columns")
            row[index - 1] = _xml_value(kind, text, strings)
        yield row


def _column_number(letters: str) -> int:
    """'A' -> 1, 'AC' -> 29. Refuses what is no column of a sheet: no
    letters, others than A to Z, or more than three."""
    if not (
        0 < len(letters) <= 3
        and letters.isascii()
        and letters.isalpha()
        and letters.isupper()
    ):
        raise ValueError(f"RLP sheet cell names no column: {letters!r}")
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


def _xml_value(kind: str | None, text: str | None, strings: list[str]) -> Any:
    """A cell's value as pyxlsb gives it: a float for a number, the text of
    a shared string or of any other kind of cell, None for a blank."""
    if text is None:
        return None
    if kind == "s":
        return strings[int(text)]
    if kind in (None, "n"):
        return float(text)
    return text


def _check_rlp_records(data: bytes) -> None:
    """Refuse an RLP sheet holding more records or column records than the
    RLP sheet may, or a record running past the sheet's end. Each record's
    type and size are read as pyxlsb's reader reads them: the type's bytes
    low first while the top bit is set, the size seven bits a byte, at most
    four bytes each, and a type or size cut short ends the sheet."""
    at, end = 0, len(data)
    records = columns = 0
    while at < end:
        kind = 0
        for shift in (0, 8, 16, 24):
            if at == end:
                return
            byte = data[at]
            at += 1
            kind += byte << shift
            if not byte & 0x80:
                break
        size = 0
        for shift in (0, 7, 14, 21):
            if at == end:
                return
            byte = data[at]
            at += 1
            size += (byte & 0x7F) << shift
            if not byte & 0x80:
                break
        at += size
        if at > end:
            raise ValueError("RLP sheet holds a record running past its end")
        records += 1
        if records > _RLP_MAX_RECORDS:
            raise ValueError(f"RLP sheet holds more than {_RLP_MAX_RECORDS} records")
        if kind == _BIFF12_COLUMN:
            columns += 1
            if columns > _RLP_MAX_COLUMNS:
                raise ValueError(
                    f"RLP sheet holds more than {_RLP_MAX_COLUMNS} column records"
                )


def _rlp_rows(sheet: Any) -> Iterator[list[Any]]:
    """The sheet's rows as values, refusing a sheet wider or longer than the
    RLP's: the width before a row is built, the length as the rows come."""
    dimension = sheet.dimension
    width = None if dimension is None else dimension.c + dimension.w
    if width is None or width > _RLP_MAX_COLUMNS:
        raise ValueError(f"RLP sheet declares {width} columns")
    for count, row in enumerate(sheet.rows(), 1):
        if count > _RLP_MAX_ROWS:
            raise ValueError(f"RLP sheet holds more than {_RLP_MAX_ROWS} rows")
        yield [c.v for c in row]


def _rlp_groups_from_rows(rows: Iterable[list[Any]]) -> _RlpGroups:
    """The sheet's distinct DSO curves, which every blend is built from.

    Synergrid's workbook lists one column per DSO sub-area, but only three
    curves are distinct (Fluvius, the Walloon DSOs with the small ones,
    Sibelga): the same Fluvius curve appears eight times. Curves are
    deduplicated by value, not by name, so a sub-area that gains its own curve
    counts once, and each group keeps how many columns share it and the names
    they were printed under, which is what the blends select on.

    Raises ``ValueError`` when the sheet holds no complete curve, which is what
    a wrong sheet or a truncated download looks like.
    """
    header: list[Any] | None = None
    keys: list[tuple[int, int, int]] = []
    curves: list[list[float]] = []
    for row in rows:
        if header is None:
            header = list(row)
            continue
        year = row[_RLP_YEAR_COLUMN] if len(row) > _RLP_YEAR_COLUMN else None
        if not isinstance(year, (int, float)):
            continue
        values = row[_RLP_FIRST_CURVE_COLUMN:]
        if not curves:
            curves = [[] for _ in values]
        if len(values) != len(curves):
            raise ValueError("RLP sheet row has a different column count")
        keys.append(
            (
                int(row[_RLP_MONTH_COLUMN]),
                int(row[_RLP_DAY_COLUMN]),
                int(row[_RLP_HOUR_COLUMN]),
            )
        )
        for curve, value in zip(curves, values, strict=True):
            curve.append(
                float(value) if isinstance(value, (int, float)) else float("nan")
            )
    col_names = list(header[_RLP_FIRST_CURVE_COLUMN:]) if header else []
    # Group the columns by value: each distinct curve, how many columns share
    # it, and the sub-area names it was printed under (for the flanders blend).
    sigs: dict[tuple[float, ...], int] = {}
    group_curves: list[list[float]] = []
    group_counts: list[int] = []
    group_names: list[list[str]] = []
    for idx, curve in enumerate(curves):
        if any(value != value for value in curve):  # a column with gaps
            continue
        sig = tuple(round(v, _RLP_CURVE_ROUNDING) for v in curve)
        group = sigs.get(sig)
        if group is None:
            group = len(group_curves)
            sigs[sig] = group
            group_curves.append(curve)
            group_counts.append(0)
            group_names.append([])
        group_counts[group] += 1
        group_names[group].append(str(col_names[idx]) if idx < len(col_names) else "")
    if not group_curves or not keys:
        raise ValueError("RLP sheet holds no complete curve")
    return _RlpGroups(keys, group_curves, group_counts, group_names)


def _weights_for_blend(groups: _RlpGroups, blend: str) -> RlpWeights:
    """One DSO blend of the grouped curves, summed to local clock hours.

    Three suppliers read the same sheet three ways, and each reproduces its own
    published values to the cent, so the blend is what the caller asks for:

      - "distinct": the equal mean of the three distinct curves. Eneco's
        Belpex-RLP-M; averaging the columns as printed instead weights Flanders
        eight to one and misses Eneco by up to 2,2 EUR/MWh in summer.
      - "columns": the mean over every column, i.e. each distinct curve
        weighted by how many sub-areas share it. energie.be's Belpex_RLP,
        which its card defines as the mean "van de verschillende
        distributienetbeheerders" read literally.
      - "flanders": the Fluvius curve alone, identified by name. Energy Knights
        sells in Flanders only and bills on the customer's DSO.
      - "wallonia": the Walloon DSOs' curve alone (ORES and the DSOs sharing
        its curve), identified by name. Bolt's printed quarterly Belpex index
        is this curve's RLP-weighted quarter mean, in every region.

    Raises ``ValueError`` when the flanders or wallonia blend finds no column
    of its own, or
    when the weights do not sum to about one over the year.
    """
    chosen = _blend_curves(groups.curves, groups.counts, groups.names, blend)
    weights: RlpWeights = {}
    for index, key in enumerate(groups.keys):
        weights[key] = weights.get(key, 0.0) + chosen[index]
    total = sum(weights.values())
    if not 0.99 < total < 1.01:
        raise ValueError(f"RLP weights sum to {total:.4f}, expected 1")
    return weights


def _blend_curves(
    group_curves: list[list[float]],
    group_counts: list[int],
    group_names: list[list[str]],
    blend: str,
) -> list[float]:
    """Reduce the distinct DSO groups to one per-quarter curve for ``blend``."""
    length = len(group_curves[0])
    named = {"flanders": "Fluvius", "wallonia": "ORES"}.get(blend)
    if named is not None:
        for curve, names in zip(group_curves, group_names, strict=True):
            if any(n.strip().lower().startswith(named.lower()) for n in names):
                return curve
        raise ValueError(f"RLP sheet has no {named} curve for the {blend} blend")
    if blend == "columns":
        total_cols = float(sum(group_counts))
        return [
            sum(
                curve[i] * count
                for curve, count in zip(group_curves, group_counts, strict=True)
            )
            / total_cols
            for i in range(length)
        ]
    count = float(len(group_curves))
    return [sum(curve[i] for curve in group_curves) / count for i in range(length)]
