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

"""The indices the card archive works out for a Bolt quarter that no card
prints (``scripts/bolt_quarter.py``), on the third quarter of 2026, which one
does: its day-ahead (``bolt_register_months_2026.json``) and Synergrid's curves
by quarter-hour (``bolt_quarter_curves_2026_q3.json``).
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import snapshot_months, synergrid
from custom_components.be_electricity_prices.api import EntsoeError
from custom_components.be_electricity_prices.const import ENERGY_CHARTS_URL
from custom_components.be_electricity_prices.month_registers import (
    registers_from,
    resolve_month_registers,
)
from custom_components.be_electricity_prices.providers import bolt
from custom_components.be_electricity_prices.providers._bolt_cards import (
    quarter_indices,
    quarter_injection_indices,
)
from custom_components.be_electricity_prices.providers._rates import VariableRates
from custom_components.be_electricity_prices.providers._settle import is_settled
from custom_components.be_electricity_prices.snapshot_codec import _snapshot_to_dict
from custom_components.be_electricity_prices.snapshot_months import (
    _archived_card_from_github,
)
from tests import FIXTURES, fixture_text
from tests.test_month_registers import _source, data
from tests.test_synergrid_rlp import _rlpu_workbook, _site
from tests.test_synergrid_spp import _build_xlsx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import bolt_quarter as bq  # type: ignore[import-not-found]

__all__ = ["data"]  # the fixture

_START = date(2026, 7, 1)
_QUARTER_HOUR = timedelta(minutes=15)


def _table() -> bq.QuarterIndices:
    """What the October 2026 card prints for the quarter."""
    text = _card().replace("\u2028", "\n")
    energy, feed_in = quarter_indices(text), quarter_injection_indices(text)
    assert energy is not None and feed_in is not None
    assert energy[0] == feed_in[0] == bq.quarter_name(_START) == "Q3 2026"
    return bq.QuarterIndices(energy[1], feed_in[1])


def _card(label: str = "Octobre 2026") -> str:
    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    return text.replace("Octobre 2026", label)


def _by_quarter_hour(name: str) -> dict[datetime, float]:
    """The quarter's day-ahead ("spots"), or a curve, by quarter-hour."""
    first = dt_util.start_of_local_day(_START).astimezone(UTC)
    if name == "spots":
        held = json.loads((FIXTURES / "bolt_register_months_2026.json").read_text())
        block = next(b for b in held["spots"] if b["start"] == first.timestamp())
        values = [price / 1000.0 for price in block["price"]]
    else:
        held = json.loads((FIXTURES / "bolt_quarter_curves_2026_q3.json").read_text())
        values = held[name]
    assert len(values) == 92 * 96
    return {first + n * _QUARTER_HOUR: value for n, value in enumerate(values)}


def _inputs() -> dict[str, dict[datetime, float]]:
    return {name: _by_quarter_hour(name) for name in ("spots", "load", "solar")}


def _assert_the_table(worked: bq.QuarterIndices) -> None:
    table = _table()
    assert worked.energy == pytest.approx(table.energy, abs=1e-9)
    assert worked.feed_in == pytest.approx(table.feed_in, abs=1e-9)


def test_the_third_quarter_comes_out_as_its_card_prints_it() -> None:
    """All thirteen figures, to the digit printed: the single, day and night
    registers, the night circuit and the three bands, and the feed-in's."""
    _assert_the_table(bq.quarter_means(_START, *_inputs().values()))


def test_the_registers_follow_the_clock_over_its_change() -> None:
    """The fourth quarter has an hour more than its days, and its day register
    opens at 6 UTC from 25 October on, at 5 before."""
    start = date(2026, 10, 1)
    first = dt_util.start_of_local_day(start).astimezone(UTC)
    slots = [first + n * _QUARTER_HOUR for n in range(92 * 96 + 4)]
    prices = {}
    for at in slots:
        opens = 5 if at < datetime(2026, 10, 25, 1, tzinfo=UTC) else 6
        weekday = at.weekday() < 5
        prices[at] = 0.1 if weekday and opens <= at.hour < opens + 15 else 0.02
    level = dict.fromkeys(slots, 1.0)
    worked = bq.quarter_means(start, prices, level, level)
    for table in (worked.energy, worked.feed_in):
        assert (table["peak"], table["offpeak"]) == (0.1, 0.02)
    del prices[slots[-1]]
    with pytest.raises(ValueError, match="lacks 1 quarter-hours of Q4 2026"):
        bq.quarter_means(start, prices, level, level)


@pytest.mark.parametrize("name", ["spots", "load", "solar"])
def test_a_quarter_is_worked_out_whole_or_not_at_all(name: str) -> None:
    inputs = _inputs()
    del inputs[name][sorted(inputs[name])[-1]]
    with pytest.raises(ValueError, match="lacks 1 quarter-hours of Q3 2026"):
        bq.quarter_means(_START, *inputs.values())


@pytest.mark.parametrize(
    ("day", "after"),
    [
        (date(2026, 1, 1), date(2026, 4, 1)),
        (date(2026, 6, 30), date(2026, 7, 1)),
        (date(2026, 9, 1), date(2026, 10, 1)),
        (date(2026, 12, 31), date(2027, 1, 1)),
        (date(2028, 1, 1), date(2028, 4, 1)),
    ],
)
def test_the_quarter_after(day: date, after: date) -> None:
    assert bq.quarter_after(day) == after


_FOLDER = "/images/downloads/SLP-RLP-SPP/2026"


def _published(drop: str = "") -> dict[str, Any]:
    """The pages the job asks, less ``drop``: Synergrid's workbooks of 2026,
    which hold the quarter's own weights and zero for the rest of the year,
    its download page, and the quarter's day-ahead."""
    inputs = _inputs()
    first = dt_util.start_of_local_day(date(2026, 1, 1)).astimezone(UTC)
    slots = [first + n * _QUARTER_HOUR for n in range(365 * 96)]
    load: list[list[Any]] = [
        [None] * 6 + ["RLP", "ORES (Namur)"],
        [None] * 6 + ["DGO", "ORES (Namur)"],
        ["CET", "Year", "Month", "Day", "h", "Min", "Date", "5414490000504"],
    ]
    for at in slots:
        local = dt_util.as_local(at)
        clock = (local.year, local.month, local.day, local.hour, local.minute)
        load.append([0.0, *map(float, clock), 0.0, inputs["load"].get(at, 0.0)])
    solar = [(at.replace(tzinfo=None), inputs["solar"].get(at, 0.0)) for at in slots]
    if drop == "a row":
        # Every row after it is then read a quarter-hour early.
        del load[3 + 100]
    prices = inputs["spots"]
    pages = {
        synergrid._PAGE_URL: (
            f'<a href="{_FOLDER}/curves.xlsx">RLP0N 2026 Electricity all DSOs</a>'
            f'<a href="{_FOLDER}/solar.xlsx">SPP 2026 ex-ante and ex-post</a>'
        ).encode(),
        f"https://www.synergrid.be{_FOLDER}/curves.xlsx": _rlpu_workbook(load),
        f"https://www.synergrid.be{_FOLDER}/solar.xlsx": _build_xlsx(solar),
        ENERGY_CHARTS_URL: json.dumps(
            {
                "unix_seconds": [int(at.timestamp()) for at in prices],
                "price": [
                    None if drop == "a price" and not n else price * 1000.0
                    for n, price in enumerate(prices.values())
                ],
            }
        ).encode(),
    }
    return {url: body for url, body in pages.items() if not drop or drop not in url}


async def test_the_quarter_is_worked_out_from_what_is_published() -> None:
    """Off the workbooks and the day-ahead as they are served, with no key."""
    _assert_the_table(await bq.work_out(_site(_published()), _START))


@pytest.mark.parametrize(
    ("drop", "raised", "said"),
    [
        (ENERGY_CHARTS_URL, EntsoeError, "404"),
        ("a price", ValueError, "day-ahead lacks 1 quarter-hours"),
        (synergrid._PAGE_URL, ValueError, "links no rlp"),
        ("curves.xlsx", aiohttp.ClientResponseError, "404"),
        ("solar.xlsx", aiohttp.ClientResponseError, "404"),
        ("a row", ValueError, "a profile of 2026 has"),
    ],
)
async def test_a_source_that_fails_or_is_short_works_nothing_out(
    drop: str, raised: type[Exception], said: str
) -> None:
    with pytest.raises(raised, match=said):
        await bq.work_out(_site(_published(drop)), _START)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("january", True, id="January's sheets"),
        pytest.param("december", False, id="December's card, with a table"),
        pytest.param("untabled", False, id="December's card, its table lost"),
        pytest.param("tabled", False, id="January's card, with a table"),
        pytest.param("april", False, id="a card two quarters on"),
    ],
)
@pytest.mark.parametrize("region", ["flanders", "wallonia", "brussels"])
async def test_only_a_card_of_the_quarter_after_without_a_table_says_so(
    monkeypatch: pytest.MonkeyPatch, region: str, text: str, expected: bool
) -> None:
    """The January 2027 sheets are for Flanders alone and are the card the
    listing links for every region, so they answer for all three."""
    january = fixture_text("bolt_online_jan_2027.pdf", layout=True)
    cards = {
        "january": january,
        "april": january.replace("Janvier 2027", "Avril 2027"),
        "december": _card("Décembre 2026"),
        "untabled": _card("Décembre 2026").replace("Belpex Q3 2026", "Belpex"),
        "tabled": _card("Janvier 2027").replace("Belpex Q3 2026", "Belpex Q4 2026"),
    }
    served = MagicMock()

    async def fetched(_session: Any, contract: Any, asked: str) -> tuple[str, str]:
        served(contract.contract_id, asked)
        return "", cards[text]

    monkeypatch.setattr(bolt, "_fetch_pdf_text", fetched)
    october = date(2026, 10, 1)
    assert (
        await bq.prints_no_indices(MagicMock(), "bolt_online", region, october)
        is expected
    )
    served.assert_called_once_with("bolt_online", region)


def test_a_month_settles_on_them_as_on_a_printed_table() -> None:
    """Every register and band of the energy on its own index. The Walloon
    feed-in keeps its single figure and its bands, as ``settle_month`` has it."""
    table = _table()
    for region, registers in (
        ("flanders", ("current", "peak", "offpeak")),
        ("wallonia", ("current", "impact_eco", "impact_medium", "impact_pic")),
    ):
        held = bolt.parse_snapshot("bolt_online", _card("Novembre 2026"), region)
        assert not is_settled(held)
        settled = bq.settled_on(held, region, table)
        assert is_settled(settled)
        energy, feed_in = settled.energy, settled.injection
        assert isinstance(energy, VariableRates) and feed_in is not None
        assert energy.index_realised == table.energy["current"]
        assert energy.formula_factor is not None and energy.formula_base is not None
        for register, index in table.energy.items():
            assert getattr(energy, register) == pytest.approx(
                energy.formula_factor * index + energy.formula_base
            )
        assert feed_in.factor is not None and feed_in.base is not None
        for register in registers:
            assert getattr(feed_in, register) == pytest.approx(
                feed_in.factor * table.feed_in[register] + feed_in.base
            )


@pytest.mark.parametrize(
    ("region", "name", "factor", "base"),
    [
        ("flanders", "bolt_online_jan_2027.pdf", 1.179, 0.03457),
        ("wallonia", "bolt_online_wallonia_2027-01.pdf", 1.189, 0.0462),
    ],
)
def test_a_card_on_sheets_settles_on_the_single_index_in_every_register(
    region: str, name: str, factor: float, base: float
) -> None:
    """It prints one price and one formula whatever the meter, and a home on
    it with no day-ahead source is billed the row's rates as they stand, with
    the certificates a Walloon card prints beside the price that holds them."""
    held = bolt.parse_snapshot("bolt_online", fixture_text(name, layout=True), region)
    settled = bq.settled_on(held, region, _table())
    assert is_settled(settled)
    energy = settled.energy
    assert isinstance(energy, VariableRates)
    beside = settled.taxes.wallonia_renewables if region == "wallonia" else 0.0
    single = (factor * 0.13936 + base) * 1.06
    for register in ("current", "peak", "offpeak", "exclusive_night"):
        assert getattr(energy, register) + beside == pytest.approx(single), register


async def test_an_installation_takes_a_row_worked_out_as_settled(
    hass: Any, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that asked before the archive's run of 1 January holds November as
    it was caught, and asks again a day later, for the January card settles
    nothing. It then takes the row as any settled one, past the key it does
    not know: billed with no key, kept, and not asked of Bolt again."""
    held = bolt.parse_snapshot("bolt_online", _card("Novembre 2026"), "flanders")
    settled = bq.settled_on(held, "flanders", _table())
    january = fixture_text("bolt_online_jan_2027.pdf", layout=True)

    def row(snap: Any, **own: str) -> str:
        keys = {"_via": "live", "_seen_on": "2026-11-29", **own}
        return json.dumps(_snapshot_to_dict(snap, dt_util.utcnow()) | keys)

    archive = AsyncMock(return_value=row(held))
    asked = AsyncMock(return_value=("", january))
    monkeypatch.setattr(snapshot_months, "fetch_text", archive)
    # The harness answers for the archive with nothing.
    monkeypatch.setattr(
        snapshot_months, "_archived_card_from_github", _archived_card_from_github
    )
    monkeypatch.setattr(bolt, "_fetch_pdf_text", asked)

    async def november(at: str) -> Any:
        freezer.move_to(f"{at}+01:00")
        return await snapshot_months._snapshot_for_month(
            hass,
            MagicMock(),
            bolt.EXTRACTOR,
            "bolt_online",
            "flanders",
            date(2026, 11, 1),
            bolt.parse_snapshot("bolt_online", january, "flanders"),
        )

    first = await november("2027-01-01 00:30:00")
    assert first.provisional and first.energy == held.energy
    assert asked.await_count == 1

    archive.return_value = row(settled, _worked_out="Q4 2026")
    for at in ("2027-01-02 12:00:00", "2027-01-05 12:00:00", "2027-04-02 12:00:00"):
        month = await november(at)
        assert not month.provisional
        assert month.energy == settled.energy
        assert month.injection == settled.injection
    assert archive.await_count == 2
    assert asked.await_count == 1


@pytest.mark.parametrize("region", ["flanders", "wallonia", "brussels"])
def test_a_home_with_a_day_ahead_source_bills_the_month_s_own_indices_still(
    data: dict[str, Any], region: str
) -> None:
    """Whether or not the row was settled on the quarter's."""
    held = bolt.parse_snapshot("bolt_online", _card(), region)
    entry: Any = SimpleNamespace(
        data={"supplier": "bolt", "region": region, "api_key": "k"}, runtime_data=None
    )
    september = date(2026, 9, 1)
    with registers_from(_source(data, date(2026, 12, 21))):
        own = resolve_month_registers(held, entry, september)
        settled = resolve_month_registers(
            bq.settled_on(held, region, _table()), entry, september
        )
    assert own != held
    assert (settled.energy, settled.injection) == (own.energy, own.injection)
