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

"""The monthly peaks Mijn Fluvius exports as a CSV file (discussion #246).

An entry averages only the months it banked itself, so for its first year the
capacity charge is billed on fewer months than Fluvius takes. Fluvius lets a
household download the peaks it bills on, whatever P1 integration reads the
meter.

Only the layout its site is known to write is taken, and a file that departs
from it is refused whole: a peak read wrongly moves a year of bills. The file
names the connection and the meter, which are neither kept nor logged."""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# A month is a line of some 130 bytes, so this is far over any export of
# peaks, while an upload can be a hundred megabytes.
_MAX_BYTES: Final = 1_000_000

_START: Final = "Van (datum)"
_START_TIME: Final = "Van (tijdstip)"
_END: Final = "Tot (datum)"
_END_TIME: Final = "Tot (tijdstip)"
_EAN: Final = "EAN-code"
_REGISTER: Final = "Register"
_VOLUME: Final = "Volume"
_UNIT: Final = "Eenheid"
_STATUS: Final = "Validatiestatus"
_HEADER: Final = [
    _START,
    _START_TIME,
    _END,
    _END_TIME,
    _EAN,
    "Meter",
    "Metertype",
    _REGISTER,
    _VOLUME,
    _UNIT,
    _STATUS,
    "Omschrijving",
]

_PEAK_REGISTER: Final = "Piekvermogen"
_NO_PEAK: Final = "geen piekvermogen"
_MIDNIGHT: Final = "00:00:00"
_KW_RE: Final = re.compile(r"[0-9]{1,3}(?:,[0-9]{1,6})?")


class PeakExportError(Exception):
    """A file no peak is taken from. ``reason`` is the form's error key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class PeakExport:
    """The peak of each whole month in kW, as measured, and the months the
    file names without one, both by the month's first day."""

    peaks: dict[str, float]
    missing: frozenset[str]


def parse_peak_export(raw: bytes) -> PeakExport:
    """Read the file's bytes, or raise :class:`PeakExportError`."""
    try:
        reader = csv.reader(
            io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=";", strict=True
        )
        lines = [line for line in reader if line]
    except (UnicodeDecodeError, csv.Error) as err:
        raise PeakExportError("peak_export_unreadable") from err
    # A line cut short by a broken download has too few cells.
    if (
        len(lines) < 2
        or lines[0] != _HEADER
        or any(len(line) != len(_HEADER) for line in lines)
    ):
        raise PeakExportError("peak_export_unreadable")
    rows = [dict(zip(_HEADER, line, strict=True)) for line in lines[1:]]
    if len({row[_EAN] for row in rows}) > 1:
        raise PeakExportError("peak_export_connections")
    peaks: dict[str, float] = {}
    missing: set[str] = set()
    for row in rows:
        month, kw = _month_peak(row)
        if kw is None:
            missing.add(month)
        elif peaks.setdefault(month, kw) != kw:
            raise PeakExportError("peak_export_conflict")
    return PeakExport(dict(sorted(peaks.items())), frozenset(missing - peaks.keys()))


def _month_peak(row: dict[str, str]) -> tuple[str, float | None]:
    """The month a row starts in and its peak. ``None`` where the row says it
    has none, or covers part of a month only: that is not the month's peak.
    Any other status is taken, as Fluvius bills on an estimate too."""
    if (
        row[_REGISTER] != _PEAK_REGISTER
        or row[_UNIT] != "kW"
        or not _KW_RE.fullmatch(row[_VOLUME])
    ):
        raise PeakExportError("peak_export_unreadable")
    try:
        start = datetime.strptime(row[_START], "%d-%m-%Y").date()
        end = datetime.strptime(row[_END], "%d-%m-%Y").date()
        month = start.replace(day=1)
        next_month = (month + timedelta(days=31)).replace(day=1)
    except (ValueError, OverflowError) as err:
        raise PeakExportError("peak_export_unreadable") from err
    kw = float(row[_VOLUME].replace(",", "."))
    whole = (start, end) == (month, next_month) and (
        row[_START_TIME] == row[_END_TIME] == _MIDNIGHT
    )
    if not whole or row[_STATUS].casefold() == _NO_PEAK or kw == 0.0:
        return month.isoformat(), None
    return month.isoformat(), kw


def read_uploaded_export(hass: HomeAssistant, file_id: str) -> PeakExport:
    """Read the file a form uploaded, which Home Assistant then deletes.
    Blocking: run it in the executor."""
    # Only ever needed by a form, so a Home Assistant without the frontend
    # still loads the integration.
    from homeassistant.components.file_upload import process_uploaded_file

    raw: bytes | None = None
    try:
        with process_uploaded_file(hass, file_id) as path, path.open("rb") as file:
            raw = file.read(_MAX_BYTES + 1)
    except (OSError, ValueError, KeyError) as err:
        # KeyError is the same upload sent twice at once. Past the read, only
        # deleting it failed, and Home Assistant empties the folder when it stops.
        if raw is None:
            raise PeakExportError("peak_export_upload") from err
        _LOGGER.warning("could not delete an uploaded file: %s", type(err).__name__)
    if len(raw) > _MAX_BYTES:
        raise PeakExportError("peak_export_unreadable")
    return parse_peak_export(raw)
