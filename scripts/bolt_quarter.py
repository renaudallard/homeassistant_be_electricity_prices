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

"""The indices a closed quarter settled at, for Bolt cards that print none.

Up to December 2026 a variable card prints the indices the quarter before it
closed at, one per meter register and CWaPE band, and those settle that
quarter's months (``bolt.settle_month``). The cards of January 2027 print
none, so the fourth quarter of 2026 has nothing to settle on. The card archive
works them out here instead, for a home with no day-ahead source, which is
otherwise billed that quarter at the third one's.

An index is the mean of the day-ahead over the register's quarter-hours,
weighted by the Walloon load curve for the energy and by the solar profile for
the feed-in. Rounded to 0,01 EUR/MWh as the card prints them, all twelve of the
third quarter of 2026 are the October card's own. The second quarter's are too
with its one price over 1000 EUR/MWh, 1.038,25 on 24 June at 20:45, read as
1,03825, which Bolt's table seems to have done: at its value the single index
is 0,15 higher and the Pic band's 0,56. The feed-in of a quarter the clock
changes in may come out about 1 EUR/MWh low: the table of the fourth of 2025
has the solar profile an hour late from the change on, the one after has not.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import aiohttp
from homeassistant.util import dt as dt_util
from live_check import label_month  # type: ignore[import-not-found]

from custom_components.be_electricity_prices.api import fetch_day_ahead_or_fallback
from custom_components.be_electricity_prices.const import REGION_WALLONIA
from custom_components.be_electricity_prices.month_registers import register_means
from custom_components.be_electricity_prices.providers import bolt
from custom_components.be_electricity_prices.providers._bolt_cards import (
    _QUARTER_INDEX_RE,
)
from custom_components.be_electricity_prices.providers._bolt_days import (
    publication_month,
)
from custom_components.be_electricity_prices.providers._rates import VariableRates
from custom_components.be_electricity_prices.providers._settle import (
    settled_registers,
    settled_spp_registers,
    settles_registers,
)
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot
from custom_components.be_electricity_prices.spot_stats import quarter_start
from custom_components.be_electricity_prices.synergrid import (
    _PARTS_MAX_UNPACKED_BYTES,
    _SPP_MAX_CELLS,
    _SPP_MAX_ROWS,
    _SPP_MAX_UNPACKED_BYTES,
    _SPP_TOKENS,
    WorkbookZip,
    _accumulate_row,
    _download,
    _header_columns,
    _listed_url,
    _resolve_sheet_path,
    _shared_strings,
    _sheet_cells,
)
from custom_components.be_electricity_prices.synergrid_rlp import (
    _RLP_SUFFIXES,
    _RLP_TOKENS,
    _blend_curves,
    _xlsb_groups,
    _xml_groups,
)

_QUARTER_HOUR = timedelta(minutes=15)

# A weight under the month, day and hour its row names.
_Rows = Iterable[tuple[tuple[int, int, int], float]]


class QuarterIndices(NamedTuple):
    """What a quarter settled at, in EUR/kWh, by the rate each index prices."""

    energy: dict[str, float]
    feed_in: dict[str, float]


def quarter_after(day: date) -> date:
    """The first day of the quarter after ``day``'s."""
    return quarter_start(quarter_start(day) + timedelta(days=95))


def quarter_name(day: date) -> str:
    """``day``'s quarter as Bolt's table heads it, "Q4 2026"."""
    return f"Q{(day.month + 2) // 3} {day.year}"


async def work_out(session: aiohttp.ClientSession, start: date) -> QuarterIndices:
    """The indices of the closed quarter opening on ``start``.

    Raises where the day-ahead or a profile was not read or lacks one of the
    quarter's quarter-hours: a mean of the rest is another index.
    """
    hours = _quarter_hours(start, quarter_after(start))
    prices, _sources = await fetch_day_ahead_or_fallback(
        None, session, hours[0], hours[-1] + _QUARTER_HOUR, quarter_hourly=True
    )
    load = await _profile(session, start.year, _RLP_TOKENS, _RLP_SUFFIXES, _load_curve)
    solar = await _profile(session, start.year, _SPP_TOKENS, ".xlsx", _solar_curve)
    return quarter_means(start, prices, load, solar)


def quarter_means(
    start: date,
    prices: dict[datetime, float],
    load: dict[datetime, float],
    solar: dict[datetime, float],
) -> QuarterIndices:
    """The indices of the quarter opening on ``start`` on its day-ahead and
    curves, each by quarter-hour, rounded to the 0,01 EUR/MWh Bolt prints."""
    after = quarter_after(start)
    hours = _quarter_hours(start, after)
    for what, held in (("day-ahead", prices), ("load curve", load), ("solar", solar)):
        missing = len(hours) - sum(at in held for at in hours)
        if missing:
            raise ValueError(
                f"the {what} lacks {missing} quarter-hours of {quarter_name(start)}"
            )
    closing = after - timedelta(days=1)
    # The whole quarter under its last month, which is all a mean is asked of.
    bucket = {(closing.year, closing.month): [(at, prices[at]) for at in hours]}

    def means(curve: dict[datetime, float]) -> dict[str, float]:
        found = register_means(
            bucket, closing.year, closing.month, after, lambda at, _local: curve[at]
        )
        if found is None:
            raise ValueError(f"no mean of {quarter_name(start)}")
        return {register: round(index, 5) for register, index in found.items()}

    energy = means(load)
    # The card prints one figure for the night register and the night circuit.
    return QuarterIndices(
        {**energy, "exclusive_night": energy["offpeak"]}, means(solar)
    )


async def prints_no_indices(
    session: aiohttp.ClientSession, contract_id: str, region: str, month: date
) -> bool:
    """Whether the live card is of the quarter after ``month``'s and heads no
    index table, so that nothing on it settles ``month``."""
    _url, text = await bolt._fetch_pdf_text(
        session, bolt._CONTRACTS_BY_ID[contract_id], region
    )
    text = text.replace("\u2028", "\n")
    named = label_month(publication_month(text))
    return (
        named is not None
        and quarter_start(date(named[0], named[1], 1)) == quarter_after(month)
        and _QUARTER_INDEX_RE.search(text) is None
    )


def settled_on(
    held: SupplierSnapshot, region: str, indices: QuarterIndices
) -> SupplierSnapshot:
    """``held``, a variable card's month, re-priced on what its quarter
    settled at, as ``bolt.settle_month`` re-prices it on a printed table.

    A card on sheets prints one price and one formula for every register, so
    all of them stand at the single index: a home on that card is billed the
    rates as they stand.
    """
    energy, injection = held.energy, held.injection
    if not isinstance(energy, VariableRates):
        return held
    on = indices.energy
    if energy.formula_factor_peak is not None:
        on = dict.fromkeys(on, on["current"])
    settled = settled_registers(energy, on)
    if settled is None:
        return held
    if injection is not None and settles_registers(injection):
        injection = settled_spp_registers(
            injection, indices.feed_in, bands=region == REGION_WALLONIA
        )
    return replace(held, energy=settled, injection=injection)


def _quarter_hours(start: date, end: date) -> list[datetime]:
    """Every quarter-hour of the local days from ``start`` up to ``end``, UTC."""
    first, last = (
        dt_util.start_of_local_day(day).astimezone(UTC) for day in (start, end)
    )
    return [first + n * _QUARTER_HOUR for n in range((last - first) // _QUARTER_HOUR)]


async def _profile(
    session: aiohttp.ClientSession,
    year: int,
    tokens: tuple[str, ...],
    suffix: str | tuple[str, ...],
    read: Callable[[Path, int], dict[datetime, float]],
) -> dict[datetime, float]:
    """The year's curve in the workbook Synergrid's page links for it."""
    url = await _listed_url(session, year, tokens, suffix)
    if url is None:
        raise ValueError(f"Synergrid's page links no {' '.join(tokens)} of {year}")
    path = await _download(session, url)
    try:
        return await asyncio.to_thread(read, path, year)
    finally:
        await asyncio.to_thread(path.unlink, True)


def _load_curve(path: Path, year: int) -> dict[datetime, float]:
    """The Walloon load curve by quarter-hour, its rows on the local clock."""
    groups = _xlsb_groups(path) if path.suffix == ".xlsb" else _xml_groups(path)
    curve = _blend_curves(groups.curves, groups.counts, groups.names, "wallonia")
    return _on_the_clock(year, zip(groups.keys, curve, strict=True), local=True)


def _solar_curve(path: Path, year: int) -> dict[datetime, float]:
    """The solar profile by quarter-hour, its rows on the UTC clock.
    ``synergrid._parse_hourly_weights`` reads the same sheet by the hour."""
    rows: list[tuple[tuple[int, int, int], float]] = []
    columns: tuple[str, str] | None = None
    with WorkbookZip(path, _PARTS_MAX_UNPACKED_BYTES) as z:
        target, strings = _resolve_sheet_path(z), _shared_strings(z)
        z.allow(_SPP_MAX_UNPACKED_BYTES)
        with z.open(target) as fh:
            for _number, cells in _sheet_cells(
                fh, _SPP_MAX_ROWS, _SPP_MAX_CELLS, "ex-ante sheet"
            ):
                if columns is None:
                    columns = _header_columns(cells, strings)
                    continue
                row: dict[tuple[int, int, int], float] = {}
                _accumulate_row(cells, columns, row)
                rows.extend(row.items())
    return _on_the_clock(year, rows, local=False)


def _on_the_clock(year: int, rows: _Rows, *, local: bool) -> dict[datetime, float]:
    """The weights of ``rows`` by quarter-hour, UTC: a row each from the start
    of the local year, which names its hour and not its minutes. Refused where
    a row names another hour than the one it would be put at."""
    at = dt_util.start_of_local_day(date(year, 1, 1)).astimezone(UTC)
    weights: dict[datetime, float] = {}
    for named, weight in rows:
        clock = dt_util.as_local(at) if local else at
        if named != (clock.month, clock.day, clock.hour):
            raise ValueError(f"a profile of {year} has {named} where {clock} comes")
        weights[at] = weight
        at += _QUARTER_HOUR
    return weights
