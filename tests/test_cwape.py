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

"""The CWaPE's approved Walloon grids, and the custom entry that takes them."""

from __future__ import annotations

import io
import json
import logging
import zipfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.be_electricity_prices import cwape, synergrid
from custom_components.be_electricity_prices.const import DSO_ORES, DSO_RESA, DSO_REW
from tests import FakeBody

_FIXTURES = Path(__file__).parent / "fixtures"
# The service's listing of 5 November 2026, trimmed to the records of the
# five operators and the transport grid for 2025 to 2027.
_LISTING = (_FIXTURES / "cwape_documents.json").read_text(encoding="utf-8")
_TRANSPORT_2026 = (_FIXTURES / "cwape_transport_2026.xlsx").read_bytes()

# The CWaPE's own summary of the 2026 tariffs, with 6% VAT: the fixed term in
# EUR a year, then c/kWh single, off-peak, peak, ECO, MEDIUM, PIC and
# exclusive night. Its transport rate is 2,74252 c/kWh for every operator.
_SUMMARY_2026 = {
    "aieg": (19.50, 10.86965, 6.66291, 12.05279, 4.55953, 9.81796, 15.07640, 6.66291),
    "aiesh": (17.93, 13.63965, 8.21312, 15.16586, 5.49986, 12.28302, 19.06618, 8.21312),
    "ores": (14.10, 11.98070, 7.38666, 13.27278, 5.08965, 10.83219, 16.57474, 7.38666),
    "resa": (26.50, 11.06315, 7.01273, 12.20232, 4.98753, 10.05054, 15.11356, 7.01273),
    "rew": (26.44, 12.47514, 7.83587, 13.77995, 5.51623, 11.31533, 17.11443, 7.83587),
}
# The prosumer rate the cards printed for January 2026, with VAT, EUR/kVA.
_PROSUMER_2026 = {
    "aieg": 81.03,
    "aiesh": 99.29,
    "ores": 85.84,
    "resa": 84.22,
    "rew": 93.00,
}
_GRID_2026 = {
    "aieg": "cwape_aieg_2026.xlsx",
    "aiesh": "cwape_aiesh_2026.xlsx",
    "ores": "cwape_ores_2026.xlsx",
    "resa": "cwape_resa_2026.xlsx",
    "rew": "cwape_rew_2026.pdf",
}


def _grid(dso: str, year: int = 2026) -> cwape.GridTerms:
    name = _GRID_2026[dso] if year == 2026 else f"cwape_{dso}_{year}.xlsx"
    terms = cwape.parse_grid((_FIXTURES / name).read_bytes(), pdf=name.endswith(".pdf"))
    assert terms is not None
    return terms


@pytest.fixture(autouse=True)
def _forget() -> Iterator[None]:
    """The module holds what it read for the life of the process."""

    def clear() -> None:
        cwape._grids.clear()
        cwape._transport.clear()
        cwape._failed_at.clear()
        cwape._locks.clear()
        cwape._listing = None
        cwape._checked.clear()

    clear()
    yield
    clear()


@pytest.mark.parametrize("dso", sorted(_SUMMARY_2026))
def test_each_operator_s_2026_grid_is_the_cwape_s_summary(dso: str) -> None:
    """With 6% VAT, every rate per kWh of the five operators' grids is the
    summary's to the rounding it prints at, and the fixed term to the cent:
    AIEG's and AIESH's fixed terms are 19,49 and 17,92 on the grid and on all
    but one of the cards, a cent under the summary. REW's grid is read off its
    PDF, its workbook being the old binary format."""
    terms = _grid(dso)
    assert (terms.valid_from, terms.valid_to) == (date(2026, 1, 1), date(2026, 12, 31))
    fixed, *rates = _SUMMARY_2026[dso]
    read = (
        terms.single,
        terms.offpeak,
        terms.peak,
        terms.eco,
        terms.medium,
        terms.pic,
        terms.exclusive_night,
    )
    for got, want in zip(read, rates, strict=True):
        assert abs(got * 1.06 * 100 - want) < 2e-5, (dso, got, want)
    assert abs(terms.fixed_per_year * 1.06 - fixed) <= 0.011
    assert round(terms.prosumer_per_kva_year * 1.06, 2) == _PROSUMER_2026[dso]


def test_a_rate_set_by_municipality_bills_nothing() -> None:
    """AIEG's grid prints its other local taxes as "V", variable by
    municipality, and the summary's single rate is what the other charges add
    up to without them: 8,43334 + 0,64001 + 0,35565 + 0,38043 + 0,44496
    c/kWh."""
    terms = _grid("aieg")
    assert terms.single == pytest.approx(
        0.0843334 + 0.0064001 + 0.0035565 + 0.0038043 + 0.0044496, abs=1e-7
    )


def test_the_transport_grid_is_the_summary_s() -> None:
    """The "tous les raccordements" rate and the three rates below it: 2,74252
    c/kWh with VAT, the summary's for every operator."""
    terms = cwape.parse_transport(_TRANSPORT_2026)
    assert terms is not None
    assert terms.rate == pytest.approx(0.0243981 + 0.0007764 + 0.000331 + 0.0003673)
    assert round(terms.rate * 106, 5) == 2.74252
    assert (terms.valid_from, terms.valid_to) == (date(2026, 1, 1), date(2026, 12, 31))


@pytest.mark.parametrize(
    "dropped", ["Redevance de voirie", "Heures ECO", "Tarif prosumer"]
)
def test_a_grid_missing_a_rate_gives_nothing(dropped: str) -> None:
    """A row the grid stops printing refuses it: the entry keeps what it
    typed rather than billing a network short of a charge."""
    from custom_components.be_electricity_prices.providers._pdf_render import (
        extract_pdf_text_layout,
    )

    text = extract_pdf_text_layout((_FIXTURES / "cwape_rew_2026.pdf").read_bytes())
    assert dropped in text
    kept = "\n".join(line for line in text.splitlines() if dropped not in line)
    with patch.object(cwape, "extract_pdf_text_layout", return_value=kept):
        assert cwape.parse_grid(b"", pdf=True) is None
    with patch.object(cwape, "extract_pdf_text_layout", return_value=text):
        assert cwape.parse_grid(b"", pdf=True) is not None


def test_only_the_low_voltage_page_is_read() -> None:
    """The grid's first page is the higher voltages', with the same labels
    and codes: REW's fixed term there is 480,95 EUR a year for a T-BT
    connection, a household's is 24,94."""
    assert _grid("rew").fixed_per_year == pytest.approx(24.94)


def _held(dso: str, *grids: cwape.GridTerms) -> None:
    cwape._grids[dso] = {f"grid-{i}": grid for i, grid in enumerate(grids)}


def test_the_grid_valid_on_the_month_is_billed_and_the_year_before_stands_in() -> None:
    """From 1 January until the year's grid is read the year before's stands
    in; once read, the year's own; never a later year's for an earlier month."""
    old, new = _grid("ores", 2026), _grid("ores", 2027)
    _held(DSO_ORES, old)
    assert cwape.cached_network(date(2027, 1, 1), DSO_ORES)[0] == old
    _held(DSO_ORES, old, new)
    assert cwape.cached_network(date(2027, 1, 1), DSO_ORES)[0] == new
    assert cwape.cached_network(date(2026, 12, 1), DSO_ORES)[0] == old
    _held(DSO_ORES, new)
    assert cwape.cached_network(date(2026, 12, 1), DSO_ORES) == (None, None)


def test_a_grid_still_valid_wins_over_a_later_one_that_has_ended() -> None:
    """A grid published for a few months inside another's year bills those
    months, and the year's own the months after it."""
    year = _grid("ores", 2026)
    march = replace(
        year, valid_from=date(2026, 3, 1), valid_to=date(2026, 3, 31), single=0.2
    )
    _held(DSO_ORES, year, march)
    assert cwape.cached_network(date(2026, 3, 1), DSO_ORES)[0] == march
    assert cwape.cached_network(date(2026, 4, 1), DSO_ORES)[0] == year


def test_a_grid_whose_period_ends_early_still_bills_until_another_begins() -> None:
    """RESA's 2027 workbook of July 2025 said its low-voltage page was valid
    until 31 January, its other page and its PDF until 31 December: such a
    grid is billed every month as the latest begun, and the year counts as
    not covered, so the listing is asked again for a grid that would take
    over, as RESA's of 30 November 2026 did."""
    old, new = _grid("resa", 2026), _grid("resa", 2027)
    assert new.valid_to == date(2027, 1, 31)
    _held(DSO_RESA, old, new)
    assert cwape.cached_network(date(2027, 6, 1), DSO_RESA)[0] == new
    assert cwape._covered(DSO_RESA, 2027) == (False, False)


def test_the_listing_gives_each_document_its_year_operator_and_address() -> None:
    documents = cwape.parse_listing(_LISTING)
    assert len(documents) == 36, "the 2026 to 2029 record spans years"
    ores, rew = cwape._OPERATORS[DSO_ORES], cwape._OPERATORS[DSO_REW]
    assert _read_in_turn(
        partial(cwape._wanted, documents, 2026, ores, False, False)
    ) == [
        "ORES%20-%20Tarifs%20p%C3%A9riodiques%20de%20pr%C3%A9l%C3%A8vement%202026_0.xlsx",
        "GRD%27s-Tarifs%20de%20refacturation%20du%20transport%202026.xlsx",
    ]
    # REW's workbook is the old binary format: its PDF is read instead.
    assert _read_in_turn(partial(cwape._wanted, documents, 2026, rew, False, True)) == [
        "REW%20-%20Tarifs%20p%C3%A9riodiques%20de%20pr%C3%A9l%C3%A8vement%202026.pdf"
    ]
    # An id that came to name another operator's files is not taken for it.
    other = ("453", "RESA")
    assert not _read_in_turn(
        partial(cwape._wanted, documents, 2026, other, False, True)
    )


class _Response:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status = status
        self.content_length = None
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
        self.history = ()
        self.content = FakeBody(body)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_a: object) -> bool:
        return False


class _Session:
    """The listing and the documents the tests hold, by address."""

    def __init__(self, listing: str = _LISTING) -> None:
        self.pages: dict[str, bytes] = {cwape._LISTING_URL: listing.encode()}
        for doc in cwape.parse_listing(listing):
            file = doc.url.rsplit("/", 1)[-1]
            if doc.kind == cwape._TRANSPORT_TYPE and file.endswith("2026.xlsx"):
                self.pages[doc.url] = _TRANSPORT_2026
            elif file.startswith("ORES") and file.endswith("2026_0.xlsx"):
                self.pages[doc.url] = (_FIXTURES / "cwape_ores_2026.xlsx").read_bytes()
            elif file.startswith("ORES") and file.endswith("2027_1.xlsx"):
                self.pages[doc.url] = (_FIXTURES / "cwape_ores_2027.xlsx").read_bytes()
        self.asked: list[str] = []
        # Addresses whose next download fails, as a transient error would.
        self.failing: set[str] = set()

    def get(self, url: str, *_a: object, **_k: object) -> _Response:
        self.asked.append(url)
        if url in self.failing:
            self.failing.discard(url)
            return _Response(b"", 503)
        body = self.pages.get(url)
        return _Response(b"", 404) if body is None else _Response(body)


async def test_a_year_is_read_once_off_one_listing(freezer: Any) -> None:
    session: Any = _Session()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert len(session.asked) == 3, session.asked
    assert session.asked[0] == cwape._LISTING_URL
    grid, transport = cwape.cached_network(date(2026, 11, 1), DSO_ORES)
    assert grid is not None and grid.fixed_per_year == pytest.approx(13.30)
    assert transport is not None and round(transport.rate * 106, 5) == 2.74252
    session.asked.clear()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [], "a year held was read again"
    # A year covered asks the listing again once a day, for a grid published
    # again, and reads nothing it holds.
    freezer.tick(timedelta(seconds=cwape._FAILURE_RETRY_S + 1))
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == []
    freezer.tick(timedelta(days=1))
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [cwape._LISTING_URL]


async def test_the_live_check_reads_a_year_as_it_is_now() -> None:
    """``read_network`` holds nothing and picks what ``cached_network``
    would, a year with no grid of its own gives nothing, and a listing that
    does not answer raises, where the integration logs, so the live check can
    tell a network error from a grid that stopped reading."""
    session: Any = _Session()
    documents = await cwape.read_listing(session)
    grid, transport = await cwape.read_network(
        session, documents, date(2026, 11, 1), DSO_ORES
    )
    assert grid == _grid("ores")
    assert transport is not None and round(transport.rate * 106, 5) == 2.74252
    assert cwape.cached_network(date(2026, 11, 1), DSO_ORES) == (None, None)
    nothing = await cwape.read_network(session, documents, date(2030, 1, 1), DSO_ORES)
    assert nothing == (None, None)
    del session.pages[cwape._LISTING_URL]
    with pytest.raises(Exception, match="404"):
        await cwape.read_listing(session)


async def test_a_year_without_its_transport_grid_reads_the_year_before_s() -> None:
    """The 2027 grids are out, the 2027 transport grid is not: the 2026 one is
    read to stand in, and nothing else of 2026."""
    session: Any = _Session()
    await cwape.ensure_network(session, 2027, DSO_ORES)
    files = [url.rsplit("/", 1)[-1] for url in session.asked[1:]]
    assert files == [
        "ORES%20-%20Tarifs%20p%C3%A9riodiques%20de%20pr%C3%A9l%C3%A8vement%202027_1.xlsx",
        "GRD%27s-Tarifs%20de%20refacturation%20du%20transport%202026.xlsx",
    ]
    grid, transport = cwape.cached_network(date(2027, 1, 1), DSO_ORES)
    assert grid is not None and grid.valid_from == date(2027, 1, 1)
    assert transport is not None and transport.valid_to == date(2026, 12, 31)


async def test_nothing_is_read_before_2026_or_off_another_operator() -> None:
    session: Any = _Session()
    await cwape.ensure_network(session, 2025, DSO_ORES)
    await cwape.ensure_network(session, 2026, "sibelga")
    assert session.asked == []


async def test_files_that_hang_behind_their_listing_cost_one_timeout(
    freezer: Any,
) -> None:
    """The listing answered and the files hung: from 1 January four of them
    were waited for in turn, 120 s inside the tick, and as many again for an
    entry on another operator."""

    class _Hung(_Session):
        def get(self, url: str, *_a: object, **_k: object) -> _Response:
            if url == cwape._LISTING_URL:
                return super().get(url)
            self.asked.append(url)
            raise TimeoutError

    session: Any = _Hung()
    for _tick in range(2):
        for dso in (DSO_ORES, DSO_RESA):
            await cwape.ensure_network(session, 2027, dso)
    assert len(session.asked) == 2, session.asked
    # One file refused says nothing about the others.
    freezer.tick(timedelta(seconds=cwape._FAILURE_RETRY_S + 1))
    answering: Any = _Session()
    answering.failing = {url for url in answering.pages if "2027_1" in url}
    await cwape.ensure_network(answering, 2027, DSO_ORES)
    assert len(answering.asked) > 2


async def test_a_document_that_does_not_read_waits_for_the_backoff(
    freezer: Any,
) -> None:
    session: Any = _Session()
    for url in list(session.pages):
        if url != cwape._LISTING_URL:
            session.pages[url] = b"<html>maintenance</html>"
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert cwape.cached_network(date(2026, 11, 1), DSO_ORES) == (None, None)
    session.asked.clear()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [], "the backoff did not hold"
    freezer.tick(timedelta(seconds=cwape._FAILURE_RETRY_S + 1))
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked[0] == cwape._LISTING_URL
    # The workbook, the PDF in its place and the transport grid.
    assert len(session.asked) == 4


@pytest.mark.parametrize(
    ("body", "logged"),
    [
        (None, "could not be read"),
        # A grid listed as the transport grid reads as no transport grid.
        ((_FIXTURES / "cwape_ores_2026.xlsx").read_bytes(), "gives no household"),
    ],
    ids=["unreadable", "no rates"],
)
async def test_a_listed_address_is_logged_cut_and_escaped(
    caplog: pytest.LogCaptureFixture, body: bytes | None, logged: str
) -> None:
    """The address of a document is the listing's own text: a newline in it
    forged a log line, and only the cap on the listing bounded its length."""
    url = cwape._SITE + "/sites/default/files/x.xlsx\nforged line " + "a" * 5000
    doc = cwape._Document(cwape._TRANSPORT_TYPE, "1", 2026, url)
    session: Any = _Session()
    if body is not None:
        session.pages[url] = body
    with caplog.at_level("WARNING", logger=cwape.__name__):
        await cwape._read(session, doc, DSO_ORES)
    [record] = [r for r in caplog.records if r.name == cwape.__name__]
    message = record.getMessage()
    assert logged in message
    assert "\n" not in message
    assert len(message) < 1200


async def test_a_listing_that_does_not_answer_never_raises() -> None:
    session: Any = _Session()
    session.pages[cwape._LISTING_URL] = b"<html>not json</html>"
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert cwape.cached_network(date(2026, 11, 1), DSO_ORES) == (None, None)
    session.asked.clear()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [], "a listing that failed was asked again at once"


@pytest.mark.parametrize(
    "answer",
    [{"message": "Service unavailable"}, None, [], [{"field_document_type": "202"}]],
    ids=["an error", "null", "empty", "unreadable"],
)
async def test_a_listing_that_names_no_document_is_logged(
    caplog: pytest.LogCaptureFixture, answer: object
) -> None:
    """It read as the CWaPE publishing nothing, and left the entry on the
    figures typed into it for six hours without a word."""
    session: Any = _Session()
    session.pages[cwape._LISTING_URL] = json.dumps(answer).encode()
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [cwape._LISTING_URL]
    own = [r.getMessage() for r in caplog.records if r.name == cwape.__name__]
    assert own == ["CWaPE document listing could not be read: it lists no document"]
    # The live check and the card archive are told too, rather than handed a
    # listing with nothing in it.
    with pytest.raises(ValueError, match="it lists no document"):
        await cwape.read_listing(session)


def _listing_of(*documents: tuple[str, int, str]) -> str:
    """The listing of ``documents``, each its type, year and file name."""
    return json.dumps(
        [
            {
                "field_document_type": kind,
                "field_grd": cwape._OPERATORS[DSO_ORES][0],
                "field_date_application": f"{year} - {year}",
                "field_file": f"/sites/default/files/{name}",
            }
            for kind, year, name in documents
        ]
    )


_GRID, _TRANSPORT = cwape._GRID_TYPE, cwape._TRANSPORT_TYPE
_LACKS_GRID = "CWaPE lists no 2027 network grid of ORES"
_LACKS_TRANSPORT = "CWaPE lists no 2027 transport grid"


@pytest.mark.parametrize(
    ("documents", "lacks"),
    [
        # A file named another way, both of another kind, a type renumbered.
        (
            [(_GRID, 2027, "Tarifs ORES.xlsx"), (_TRANSPORT, 2027, "t.xlsx")],
            [_LACKS_GRID],
        ),
        (
            [(_GRID, 2027, "ORES.ods"), (_TRANSPORT, 2027, "t.ods")],
            [_LACKS_GRID, _LACKS_TRANSPORT],
        ),
        ([(_GRID, 2027, "ORES.xlsx"), ("999", 2027, "t.xlsx")], [_LACKS_TRANSPORT]),
        # The year before's still there, as in February 2024.
        (
            [(_GRID, 2027, "ORES.xlsx"), (_TRANSPORT, 2026, "t.xlsx")],
            [_LACKS_TRANSPORT],
        ),
        ([(_GRID, 2027, "ORES.xlsx"), (_TRANSPORT, 2027, "t.xlsx")], []),
    ],
)
async def test_a_listing_whose_grids_are_named_another_way_is_warned_of(
    caplog: pytest.LogCaptureFixture,
    freezer: Any,
    documents: list[tuple[str, int, str]],
    lacks: list[str],
) -> None:
    """It left the entry on older figures, or those typed into it, without a
    word."""
    freezer.move_to("2027-01-05 12:00:00+01:00")
    session: Any = _Session(_listing_of(*documents))

    async def lines(year: int = 2027) -> list[str]:
        """What a tick says of the listing, not of the files this session
        does not hold, nor what asyncio says of the clock moved."""
        caplog.clear()
        await cwape.ensure_network(session, year, DSO_ORES)
        said = [r.getMessage() for r in caplog.records if r.name == cwape.__name__]
        return [message for message in said if "could not be read" not in message]

    first = await lines()
    assert [message.split(":")[0] for message in first] == lacks
    # Every tick asks, and one in six hours reads the listing again.
    assert await lines() == []
    freezer.tick(timedelta(seconds=cwape._FAILURE_RETRY_S + 1))
    assert await lines() == first
    # The next year's are still to be published, and a closed year's are not
    # coming.
    assert await lines(2028) == await lines(2026) == []


async def test_a_grid_held_and_listed_no_more_is_not_warned_of(
    caplog: pytest.LogCaptureFixture, freezer: Any
) -> None:
    """What is held covers the year, whatever the listing names by now."""
    freezer.move_to("2026-10-24 12:00:00+02:00")
    session: Any = _Session()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    freezer.tick(timedelta(days=2))
    session.pages[cwape._LISTING_URL] = _listing_of((_GRID, 2026, "x.ods")).encode()
    session.asked.clear()
    caplog.clear()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [cwape._LISTING_URL]
    assert not [r for r in caplog.records if r.name == cwape.__name__]


def test_the_listing_is_parsed_off_the_event_loop() -> None:
    """Close to 2 MB of JSON: the HA family rule for big bodies."""
    import inspect

    assert "read_listing(session)" in inspect.getsource(cwape._listed)
    source = inspect.getsource(cwape.read_listing)
    assert "asyncio.to_thread(parse_listing" in source


def test_a_sheet_listed_many_times_is_read_once() -> None:
    """A workbook may list one sheet under many names, and each listing was a
    parse of its own: 22 KB listing a 7,8 MB sheet 2000 times ran 234 s. A
    sheet is read once, and the grid read as it was."""
    real = (_FIXTURES / "cwape_ores_2026.xlsx").read_bytes()
    listed = "".join(
        f'<sheet name="BT {i}" sheetId="{i + 3}" r:id="rId{1 + i % 2}"/>'
        for i in range(2000)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(real)) as source, zipfile.ZipFile(buf, "w") as z:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "xl/workbook.xml":
                data = data.replace(b"</sheets>", listed.encode() + b"</sheets>")
            z.writestr(info, data)
    reads: list[str] = []

    def _rows(z: Any, path: str, strings: list[str]) -> list[dict[str, str]]:
        reads.append(path)
        return synergrid.sheet_rows(z, path, strings)

    expected = cwape.parse_grid(real)
    assert expected is not None
    with patch.object(cwape, "sheet_rows", _rows):
        assert cwape.parse_grid(buf.getvalue()) == expected
    assert len(reads) == len(set(reads)) == 2, reads[:4]


def test_a_listing_past_its_cap_is_refused_before_it_is_parsed() -> None:
    """The listing is 1,9 MB of JSON, which json.loads builds at some twenty
    times its size: a body of 63 MiB took 14,7 s and 1,7 GB. One past its own
    cap is refused unparsed, the listing as served parses as it did."""
    assert len(cwape.parse_listing(_LISTING)) == 36
    with pytest.raises(ValueError, match="CWaPE listing runs"):
        cwape.parse_listing(_LISTING + " " * (9 * 1024 * 1024))


# The service's listing of 2 December 2026, trimmed the same way for 2025 to
# 2029. On 30 November 2026 the CWaPE published AIESH's and RESA's grids for
# 2027 to 2029 again, listed beside the July 2025 ones they replace.
_LISTING_DECEMBER = (_FIXTURES / "cwape_documents_2026_12.json").read_text(
    encoding="utf-8"
)
_PERIODIC = "Tarifs%20p%C3%A9riodiques%20de%20pr%C3%A9l%C3%A8vement%20"
_AIESH_2027 = f"AIESH%20{_PERIODIC}2027.xlsx"
_AIESH_2027_SUPERSEDED = f"AIESH%20-%20{_PERIODIC}2027.xlsx"
_RESA_2027 = f"RESA%20ELEC%20{_PERIODIC}2027.xlsx"
_RESA_2027_SUPERSEDED = f"RESA%20-%20{_PERIODIC}2027.xlsx"
# The 2025 transport grid published on 29 November 2024, and the one from 1
# March 2025 published on 18 February 2025.
_TRANSPORT_2025 = "Tarifs%20de%20transport%202025%20-%20proposition%20de%20grille.xlsx"
_TRANSPORT_2025_MARCH = "Tarifs%20de%20transport%202025%20-%20proposition%20de%20grille%20-%201er%20mars.xlsx"


def _december_session() -> Any:
    files = {
        _AIESH_2027: "cwape_aiesh_2027.xlsx",
        _AIESH_2027_SUPERSEDED: "cwape_aiesh_2027_superseded.xlsx",
        f"AIESH%20-%20{_PERIODIC}2026.xlsx": "cwape_aiesh_2026.xlsx",
        _RESA_2027: "cwape_resa_elec_2027.xlsx",
        _RESA_2027_SUPERSEDED: "cwape_resa_2027.xlsx",
        f"RESA%20-%20{_PERIODIC}2026.xlsx": "cwape_resa_2026.xlsx",
        "GRD%27s-Tarifs%20de%20refacturation%20du%20transport%202026.xlsx": (
            "cwape_transport_2026.xlsx"
        ),
        _TRANSPORT_2025: "cwape_transport_2025.xlsx",
        _TRANSPORT_2025_MARCH: "cwape_transport_2025_march.xlsx",
    }
    session = _Session(_LISTING_DECEMBER)
    for doc in cwape.parse_listing(_LISTING_DECEMBER):
        name = files.get(doc.url.rsplit("/", 1)[-1])
        if name is not None:
            session.pages[doc.url] = (_FIXTURES / name).read_bytes()
    return session


def _files(urls: list[str]) -> list[str]:
    return [url.rsplit("/", 1)[-1] for url in urls]


def _read_in_turn(pick: Callable[[set[str]], Iterable[Any]]) -> list[str]:
    """The files ``pick`` asks for when each reads."""
    read: set[str] = set()
    urls: list[str] = []
    for doc in pick(read):
        urls.append(doc.url)
        read.add(doc.url)
    return _files(urls)


async def test_a_grid_published_again_replaces_the_one_before(
    caplog: pytest.LogCaptureFixture, freezer: Any
) -> None:
    """AIESH's 2027 grid of 30 November 2026 names its Impact bands red,
    orange and green hours and raises the regulatory balances to 0,0085821.
    It is listed beside the July 2025 grid it replaces, valid on the same
    days: both are read and the one published last is billed. The July 2025
    one, read first, billed every month of 2027 0,0053442 short."""
    # From January on, a listing with no 2027 transport grid is warned about.
    freezer.move_to("2026-12-02 12:00:00+01:00")
    session = _december_session()
    with caplog.at_level("WARNING", logger=cwape.__name__):
        await cwape.ensure_network(session, 2027, "aiesh")
    assert not [r for r in caplog.records if r.name == cwape.__name__]
    grid, _transport = cwape.cached_network(date(2027, 1, 1), "aiesh")
    assert grid is not None
    assert grid.single == pytest.approx(0.1396906, abs=1e-7)
    superseded = cwape.parse_grid(
        (_FIXTURES / "cwape_aiesh_2027_superseded.xlsx").read_bytes()
    )
    assert superseded is not None
    for band in ("pic", "medium", "eco"):
        moved = getattr(grid, band) - getattr(superseded, band)
        assert moved == pytest.approx(0.0085821 - 0.0032379, abs=1e-7), band


async def test_a_grid_published_again_wins_the_days_both_cover(
    freezer: Any,
) -> None:
    """RESA's 2027 grid of 30 November 2026 fails its first download: the
    July 2025 grid it replaces, valid through January, stands in. Once the
    new one reads it is billed from January, where both begin, which went to
    the one read first."""
    session = _december_session()
    resa = next(url for url in session.pages if url.endswith(_RESA_2027))
    session.failing.add(resa)
    await cwape.ensure_network(session, 2027, DSO_RESA)
    grid, _transport = cwape.cached_network(date(2027, 1, 1), DSO_RESA)
    assert grid is not None
    assert grid.single == pytest.approx(0.1077724, abs=1e-7)
    freezer.tick(timedelta(seconds=cwape._FAILURE_RETRY_S + 1))
    await cwape.ensure_network(session, 2027, DSO_RESA)
    grid, _transport = cwape.cached_network(date(2027, 1, 1), DSO_RESA)
    assert grid is not None
    assert grid.single == pytest.approx(0.1197949, abs=1e-7)


async def test_a_file_that_never_comes_leaves_the_others_their_turn(
    freezer: Any,
) -> None:
    """RESA's newest grid ran past the time allowed at every try. It held the
    others back for as long as itself and was asked first again, so neither
    the grid before it nor the transport was ever read."""
    session = _december_session()
    get = session.get

    def slow(url: str, *args: object, **kwargs: object) -> _Response:
        if not url.endswith(_RESA_2027):
            return get(url, *args, **kwargs)  # type: ignore[no-any-return]
        session.asked.append(url)
        raise TimeoutError

    session.get = slow
    await cwape.ensure_network(session, 2027, DSO_RESA)
    assert _files(session.asked)[1:] == [_RESA_2027]
    freezer.tick(timedelta(seconds=cwape._SITE_RETRY_S + 1))
    await cwape.ensure_network(session, 2027, DSO_RESA)
    grid, transport = cwape.cached_network(date(2027, 1, 1), DSO_RESA)
    assert grid is not None and transport is not None
    assert grid.single == pytest.approx(0.1077724, abs=1e-7)
    assert _files(session.asked).count(_RESA_2027) == 1


def _published_again(session: Any, listing: list[Any], file: str, day: str) -> str:
    """List ``file``'s record again as published on ``day``, served as AIEG's
    2026 workbook to tell it apart, and give the new file's name."""
    held = next(item for item in listing if item["field_file"].endswith(file))
    again = {
        **held,
        "field_file": held["field_file"].replace(".xlsx", "%20bis.xlsx"),
        "rendered_entity": (
            f'<div class="field-created"><time datetime="{day}T10:00:00+01:00">'
            "</time></div>"
        ),
    }
    listing.append(again)
    session.pages[cwape._LISTING_URL] = json.dumps(listing).encode()
    session.pages[cwape._SITE + again["field_file"]] = (
        _FIXTURES / "cwape_aieg_2026.xlsx"
    ).read_bytes()
    return str(again["field_file"]).rsplit("/", 1)[-1]


async def test_a_covered_year_reads_a_grid_published_again(freezer: Any) -> None:
    """RESA's and AIESH's 2026 grids and the 2026 transport grid are held,
    so 2026 is covered for both, when AIESH's 2026 grid is approved again.
    Within a day nothing is asked. The next day RESA's entry asks first, and
    AIESH's, asking right after, still reads its own new grid, which the
    listing asked for RESA's alone left unread. Each year of an operator
    has its own day too: ORES's 2027 entry asking first does not hold back
    its 2026 grid published again, which a backfill asks for."""
    session = _december_session()
    listing = json.loads(_LISTING_DECEMBER)
    for doc in cwape.parse_listing(_LISTING_DECEMBER):
        for year, fixture in ((2026, "_0"), (2027, "_1")):
            if doc.url.endswith(f"ORES%20-%20{_PERIODIC}{year}{fixture}.xlsx"):
                session.pages[doc.url] = (
                    _FIXTURES / f"cwape_ores_{year}.xlsx"
                ).read_bytes()
    for year, dso in (
        (2026, DSO_RESA),
        (2026, "aiesh"),
        (2026, DSO_ORES),
        (2027, DSO_ORES),
    ):
        await cwape.ensure_network(session, year, dso)
    for dso in (DSO_RESA, "aiesh", DSO_ORES):
        assert cwape._covered(dso, 2026) == (True, True), dso
    grid, _transport = cwape.cached_network(date(2026, 12, 1), "aiesh")
    assert grid == _grid("aiesh")
    aiesh = _published_again(
        session, listing, f"AIESH%20-%20{_PERIODIC}2026.xlsx", "2026-12-05"
    )
    ores = _published_again(
        session, listing, f"ORES%20-%20{_PERIODIC}2026_0.xlsx", "2026-12-05"
    )
    session.asked.clear()
    freezer.tick(timedelta(seconds=cwape._FAILURE_RETRY_S + 1))
    await cwape.ensure_network(session, 2026, DSO_RESA)
    await cwape.ensure_network(session, 2026, "aiesh")
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [], "a covered year asked the listing within a day"
    freezer.tick(timedelta(days=1))
    for year, dso in (
        (2026, DSO_RESA),
        (2026, "aiesh"),
        (2027, DSO_ORES),
        (2026, DSO_ORES),
    ):
        await cwape.ensure_network(session, year, dso)
    assert sorted(_files(session.asked)[1:]) == sorted([aiesh, ores])
    for dso in ("aiesh", DSO_ORES):
        grid, _transport = cwape.cached_network(date(2026, 12, 1), dso)
        assert grid == _grid("aieg"), dso


async def test_a_file_put_in_the_place_of_another_is_billed(freezer: Any) -> None:
    """The CWaPE puts a file corrected in the record of the first, under its
    date: RESA's 2028 grid of 30 November 2026 gained a workbook in December.
    The file read first billed until Home Assistant restarted."""
    session = _december_session()
    file = f"AIESH%20-%20{_PERIODIC}2026.xlsx"
    first = next(
        doc for doc in cwape.parse_listing(_LISTING_DECEMBER) if doc.url.endswith(file)
    )
    await cwape.ensure_network(session, 2026, "aiesh")
    listing = json.loads(_LISTING_DECEMBER)
    _published_again(session, listing, file, first.published.isoformat())
    session.pages[cwape._LISTING_URL] = json.dumps(
        [item for item in listing if not item["field_file"].endswith(file)]
    ).encode()
    freezer.tick(timedelta(days=1, seconds=1))
    await cwape.ensure_network(session, 2026, "aiesh")
    grid, _transport = cwape.cached_network(date(2026, 12, 1), "aiesh")
    assert grid == _grid("aieg")


def _grid_files(
    documents: list[Any], year: int, operator: tuple[str, str]
) -> list[str]:
    return _read_in_turn(partial(cwape._grid_documents, documents, year, operator))


def test_every_publication_of_a_year_is_read() -> None:
    """Each day a year's grid was published gives its workbook, else its PDF:
    RESA's 2028 grid of 30 November 2026 is listed as a PDF alone, beside a
    gas workbook titled as electricity, which is left out, and the July 2025
    workbook it replaces."""
    documents = cwape.parse_listing(_LISTING_DECEMBER)

    def grids(dso: str, year: int) -> list[str]:
        return _grid_files(documents, year, cwape._OPERATORS[dso])

    assert grids(DSO_RESA, 2028) == [
        f"RESA%20ELEC%20{_PERIODIC}2028.pdf",
        f"RESA%20-%20{_PERIODIC}2028.xlsx",
    ]
    assert grids("aiesh", 2027) == [_AIESH_2027, _AIESH_2027_SUPERSEDED]
    assert grids(DSO_RESA, 2027) == [_RESA_2027, _RESA_2027_SUPERSEDED]
    assert grids(DSO_ORES, 2027) == [f"ORES%20-%20{_PERIODIC}2027_1.xlsx"]
    assert grids(DSO_REW, 2027) == [f"REW%20-%20{_PERIODIC}2027.pdf"]


_RESA_2028 = f"RESA%20ELEC%20{_PERIODIC}2028.pdf"
_RESA_2028_WORKBOOK = f"RESA%20ELEC%20{_PERIODIC}2028_0.xlsx"


def _resa_2028_session() -> Any:
    """The service as of 27 December 2026: the workbook added to the record of
    RESA's 2028 grid, beside the PDF of 30 November, and no July 2025 one."""
    listing = [
        item
        for item in json.loads(_LISTING_DECEMBER)
        if f"RESA%20-%20{_PERIODIC}2028" not in item["field_file"]
    ]
    grid = next(item for item in listing if item["field_file"].endswith(_RESA_2028))
    book = grid["field_file"].replace(_RESA_2028, _RESA_2028_WORKBOOK)
    listing.append({**grid, "field_file": book})
    session = _december_session()
    session.pages[cwape._LISTING_URL] = json.dumps(listing).encode()
    for item, file in ((book, "xlsx"), (grid["field_file"], "pdf")):
        session.pages[cwape._SITE + item] = (
            _FIXTURES / f"cwape_resa_elec_2028.{file}"
        ).read_bytes()
    return session


async def test_a_workbook_giving_no_grid_leaves_the_day_to_its_pdf(
    freezer: Any,
) -> None:
    """The workbook of RESA's 2028 grid prints "#REF!" where the others say the
    days they are valid, so it cannot be billed, and it kept the PDF published
    beside it from being asked for: RESA had no 2028 grid at all. The live
    check and the card archive read it off the PDF the same way."""
    session = _resa_2028_session()
    documents = await cwape.read_listing(session)
    [grid] = await cwape.read_grids(session, documents, 2028, DSO_RESA)
    assert (grid.valid_from, grid.valid_to) == (date(2028, 1, 1), date(2028, 12, 31))
    assert grid.single == pytest.approx(0.1200413, abs=1e-7)
    assert grid.pic == pytest.approx(0.1621753, abs=1e-7)
    assert (grid.fixed_per_year, grid.prosumer_per_kva_year) == (25.0, 81.26)
    session.asked.clear()
    for _tick in range(2):
        await cwape.ensure_network(session, 2028, DSO_RESA)
        assert cwape.cached_network(date(2028, 6, 1), DSO_RESA)[0] == grid
    assert _files(session.asked)[1:3] == [_RESA_2028_WORKBOOK, _RESA_2028]
    assert _files(session.asked).count(_RESA_2028) == 1
    # A workbook put right is billed over the PDF, and the PDF not read again.
    corrected = replace(grid, single=0.13)
    session.asked.clear()
    freezer.tick(timedelta(days=1, seconds=1))
    with patch.object(cwape, "parse_grid", return_value=corrected):
        await cwape.ensure_network(session, 2028, DSO_RESA)
    assert _files(session.asked).count(_RESA_2028) == 0
    assert cwape.cached_network(date(2028, 6, 1), DSO_RESA)[0] == corrected


async def test_a_workbook_that_reads_keeps_its_pdf_unread() -> None:
    """One grid is read off each day: a PDF read after its workbook would be
    billed in its place, and takes seconds to lay out. One of another year's
    days is no reason to read it either, and bills those days alone."""
    session = _resa_2028_session()
    for url in session.pages:
        if url.endswith(_RESA_2028_WORKBOOK):
            session.pages[url] = (_FIXTURES / "cwape_resa_elec_2027.xlsx").read_bytes()
    await cwape.ensure_network(session, 2028, DSO_RESA)
    assert _RESA_2028_WORKBOOK in _files(session.asked)
    assert _RESA_2028 not in _files(session.asked)
    assert cwape._covered(DSO_RESA, 2028)[0] is False


async def test_a_site_that_hangs_is_not_asked_for_the_pdf_too() -> None:
    session = _resa_2028_session()
    get = session.get

    def slow(url: str, *args: object, **kwargs: object) -> _Response:
        if not url.endswith(_RESA_2028_WORKBOOK):
            return get(url, *args, **kwargs)  # type: ignore[no-any-return]
        session.asked.append(url)
        raise TimeoutError

    session.get = slow
    await cwape.ensure_network(session, 2028, DSO_RESA)
    assert _files(session.asked)[1:] == [_RESA_2028_WORKBOOK]


async def test_a_year_split_in_two_grids_bills_each_part() -> None:
    """The 2025 transport grid was published on 29 November 2024 and the one
    from 1 March 2025 on 18 February 2025: both are read, so January bills
    the first, which a read of the last publication alone left to 2024's."""
    session = _december_session()
    documents = cwape.parse_listing(_LISTING_DECEMBER)
    held = await cwape.read_transports(session, documents, 2025)
    assert len(held) == 2
    january = cwape.valid_on(held, date(2025, 1, 15))
    june = cwape.valid_on(held, date(2025, 6, 1))
    assert january is not None and january.rate == pytest.approx(0.0301821)
    assert june is not None and june.valid_from == date(2025, 3, 1)


def test_a_grid_for_the_first_months_published_last_bills_only_those() -> None:
    """AIEG published its grid from 1 March 2023 on 20 February 2023 and the
    one for January and February the day after: both are read, and June
    bills the one from March, where the last publication alone billed the
    January grid all year as the latest begun."""
    url = cwape._SITE + "/sites/default/files/cwape-documents/"
    march_file = (
        "AIEG-Tarifs%202023%20pr%C3%A9l%C3%A8vement%20-du%2001032023%20au%2031122023"
    )
    january_file = (
        "AIEG-Tarifs%20p%C3%A9riodiques%20-%20Pr%C3%A9l%C3%A8vement%20-%20"
        "01%2001%202023%20au%2028%2002%202023"
    )
    documents = [
        cwape._Document(cwape._GRID_TYPE, "213", 2023, f"{url}{name}.{ext}", published)
        for name, published in (
            (march_file, date(2023, 2, 20)),
            (january_file, date(2023, 2, 21)),
        )
        for ext in ("xlsx", "pdf")
    ]
    files = _grid_files(documents, 2023, cwape._OPERATORS["aieg"])
    assert files == [f"{january_file}.xlsx", f"{march_file}.xlsx"]
    year = _grid("aieg")
    january = replace(
        year,
        valid_from=date(2023, 1, 1),
        valid_to=date(2023, 2, 28),
        published=date(2023, 2, 21),
    )
    march = replace(
        year,
        valid_from=date(2023, 3, 1),
        valid_to=date(2023, 12, 31),
        single=0.2,
        published=date(2023, 2, 20),
    )
    assert cwape.valid_on([january, march], date(2023, 6, 1)) == march
    assert cwape.valid_on([january, march], date(2023, 1, 1)) == january
