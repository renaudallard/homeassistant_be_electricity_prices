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

"""EnergyVision's document index and the versions of a month's card it
gives (``providers/_energyvision_index.py``), on the listing, its script and
the documents after its snapshot as read on 18 December 2026."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import date
from typing import Any
from unittest.mock import AsyncMock

import pytest
from yarl import URL

from custom_components.be_electricity_prices.providers import (
    _energyvision_index as idx,
)
from custom_components.be_electricity_prices.providers import energyvision as ev
from custom_components.be_electricity_prices.providers.base import ExtractorError
from tests import FIXTURES, fixture_text

# The reader itself: the suite's autouse fixture stands an empty one in.
INDEX_FILES = idx.index_files
DOCUMENT = idx._document
LISTING = (FIXTURES / "energyvision_tariefkaart.html").read_text()
SCRIPT = (FIXTURES / "energyvision_tariefkaarten_2_29.js").read_text()
SCRIPT_URL = f"{idx.SITE}/sites/default/files/ftp/tariefkaarten-new.min.js?v=2.29"
# What each document after the snapshot answered: its file, or 404.
WALK = {
    int(doc): (None if status == "404" else URL(url).path)
    for doc, status, url in (
        line.split()
        for line in (FIXTURES / "energyvision_document_walk.txt")
        .read_text()
        .splitlines()
    )
}
V1 = "/sites/default/files/2026-12/EV-1226-GS1800V-nl.pdf"
V2 = "/sites/default/files/2026-12/EV-1226-GS1800V-nl-2_0412_1.pdf"
GS1800V = "energyvision_tiered_1800"


class _Site:
    """The listing, its script and the documents, as they answered, with
    what was asked."""

    def __init__(self, walk: dict[int, str | None] | None = None) -> None:
        self.walk = WALK if walk is None else walk
        self.pages: list[str] = []
        self.documents: list[int] = []

    async def text(self, _session: Any, url: str, **_k: Any) -> str:
        self.pages.append(url)
        return {idx.LISTING_URL: LISTING, SCRIPT_URL: SCRIPT}[url]

    async def document(self, _session: Any, url: str) -> str | None:
        doc = int(url.rsplit("/", 1)[1])
        self.documents.append(doc)
        return self.walk.get(doc)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> _Site:
    held = _Site()
    monkeypatch.setattr(idx, "index_files", INDEX_FILES)
    monkeypatch.setattr(idx, "fetch_text", held.text)
    monkeypatch.setattr(idx, "_document", held.document)
    return held


async def test_the_index_is_the_snapshot_and_the_documents_after_it(
    site: _Site,
) -> None:
    """The snapshot's files, then every document after it until twelve in
    a row answer nothing, eight at a time; only cards are kept."""
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert site.pages == [idx.LISTING_URL, SCRIPT_URL]
    # 8586 to 8597 answered nothing: the batch holding the twelfth ends it.
    assert site.documents == list(range(8491, 8603))
    assert files[8562] == V2
    assert files[8510] == V1
    assert 8494 not in files  # a press release
    assert all(path.startswith("/sites/default/files/") for path in files.values())
    # The snapshot built into the script is kept too.
    assert files[8188] == "/sites/default/files/2026-08/EV-0926-GS1800V-nl.pdf"


async def test_the_index_is_asked_again_from_where_it_stopped(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held for an hour, then walked from the last document found on; the
    script is read again once a day."""
    await idx.index_files(None)  # type: ignore[arg-type]
    asked = len(site.documents)
    await idx.index_files(None)  # type: ignore[arg-type]
    assert len(site.documents) == asked
    held = idx._HELD
    assert held.walked_to == 8585
    assert held.walked_at is not None and held.script_at is not None
    held.walked_at -= idx._WALK_TTL_S
    site.walk = {**WALK, 8590: "/sites/default/files/2026-12/EV-0127-GSDYN-nl.pdf"}
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert site.documents[asked:] == list(range(8586, 8610))
    assert files[8590].endswith("EV-0127-GSDYN-nl.pdf")
    assert site.pages == [idx.LISTING_URL, SCRIPT_URL]
    held.script_at -= idx._SCRIPT_TTL_S
    await idx.index_files(None)  # type: ignore[arg-type]
    assert site.pages[2:] == [idx.LISTING_URL, SCRIPT_URL]


async def test_a_failed_walk_serves_what_was_held(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk that fails leaves the index held, served until the next walk
    is due, which waits an hour rather than coming on every call."""
    await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    assert held.walked_at is not None
    held.walked_at -= idx._WALK_TTL_S
    failing = AsyncMock(side_effect=ExtractorError("HTTP 503 fetching"))
    monkeypatch.setattr(idx, "_document", failing)
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert files[8562] == V2
    asked = failing.await_count
    assert await idx.index_files(None) == files  # type: ignore[arg-type]
    assert failing.await_count == asked


async def test_a_first_read_that_fails_raises_for_an_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(idx, "index_files", INDEX_FILES)
    failing = AsyncMock(side_effect=ExtractorError("HTTP 503 fetching"))
    monkeypatch.setattr(idx, "fetch_text", failing)
    with pytest.raises(ExtractorError, match="503"):
        await idx.index_files(None)  # type: ignore[arg-type]
    # Held as what it was, so a 503 stays a failure that passes, for the
    # few seconds every card of a tick asks within.
    with pytest.raises(ExtractorError, match="HTTP 503 fetching"):
        await idx.index_files(None)  # type: ignore[arg-type]
    assert failing.await_count == 1
    # A retry a little later, as the live check and the card archive make,
    # reads again: with no index held, an hour's wait failed every one.
    held = idx._HELD
    assert held.failed_at is not None
    held.failed_at -= idx._UNREAD_RETRY_S
    with pytest.raises(ExtractorError, match="503"):
        await idx.index_files(None)  # type: ignore[arg-type]
    assert failing.await_count == 2


async def test_a_walk_cut_short_is_no_index(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script read, the walk failing on its way: the snapshot and part of
    what came after it would give December no second version, so the read
    raises until a walk has run to its end, and is served from then on."""
    walk = site.document

    async def failing_from_8530(session: Any, url: str) -> str | None:
        if int(url.rsplit("/", 1)[1]) >= 8530:
            raise ExtractorError(f"network error fetching {url}: TimeoutError")
        return await walk(session, url)

    monkeypatch.setattr(idx, "_document", failing_from_8530)
    with pytest.raises(ExtractorError, match="network error fetching"):
        await idx.index_files(None)  # type: ignore[arg-type]
    with pytest.raises(ExtractorError, match="network error fetching"):
        await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    assert not held.complete and held.failed_at is not None
    held.failed_at -= idx._UNREAD_RETRY_S
    monkeypatch.setattr(idx, "_document", walk)
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert held.complete
    assert files[8562] == V2


class _Answer:
    def __init__(self, status: int, path: str) -> None:
        self.status = status
        self.url = URL(idx.SITE + path)


class _Request:
    def __init__(self, answer: _Answer) -> None:
        self.answer = answer

    async def __aenter__(self) -> _Answer:
        return self.answer

    async def __aexit__(self, *_a: object) -> None:
        return None


def _answering(statuses: dict[int, list[int]]) -> Any:
    """Each document answering as it did on 18 December, but for those
    given, which answer each status of their list in turn, then as they did."""
    asked: dict[int, int] = {}

    def request(_session: Any, url: str, **_k: Any) -> _Request:
        doc = int(url.rsplit("/", 1)[1])
        turn = asked.get(doc, 0)
        asked[doc] = turn + 1
        given = statuses.get(doc, [])
        if turn < len(given):
            return _Request(_Answer(given[turn], f"/nl-be/document/{doc}"))
        path = WALK.get(doc)
        return _Request(_Answer(404, "/x") if path is None else _Answer(200, path))

    return request


async def test_a_refusal_that_passes_is_asked_again(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 or a 403 on December's second version is no missing document:
    asked again at the walk's end, it answers, and the version is found."""
    monkeypatch.setattr(idx, "_document", DOCUMENT)
    monkeypatch.setattr(idx, "checked_request", _answering({8562: [429], 8495: [403]}))
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert files[8562] == V2
    assert idx._HELD.walked_to == 8585
    assert idx._HELD.complete


async def test_a_document_refused_twice_is_passed_over(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused again, a document with documents found after it is passed
    over and the index stands; a 410 is a document gone."""
    monkeypatch.setattr(idx, "_document", DOCUMENT)
    monkeypatch.setattr(
        idx, "checked_request", _answering({8495: [403, 403], 8496: [410]})
    )
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert files[8562] == V2
    assert 8495 not in files
    assert idx._HELD.complete


async def test_a_site_that_does_not_answer_fails_the_walk(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(_session: Any, url: str) -> str | None:
        raise ExtractorError(f"network error fetching {url}: TimeoutError")

    monkeypatch.setattr(idx, "_document", down)
    with pytest.raises(ExtractorError, match="network error fetching"):
        await idx.index_files(None)  # type: ignore[arg-type]
    assert not idx._HELD.complete


async def test_a_site_answering_every_document_with_one_page_is_down(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It answered as three thousand documents, and the walk held no later
    one until the script was read again a day later."""
    asked: list[int] = []
    pages = _answering({doc: [200] for doc in range(8480, 8500)})

    async def document(session: Any, url: str) -> str | None:
        asked.append(int(url.rsplit("/", 1)[1]))
        return await DOCUMENT(session, url)

    monkeypatch.setattr(idx, "_document", document)
    monkeypatch.setattr(idx, "checked_request", pages)
    with pytest.raises(ExtractorError, match=r"network error.*a page, not a file"):
        await idx.index_files(None)  # type: ignore[arg-type]
    assert asked == [*range(8491, 8499), 8490]
    # A run of pages on a site that answers the snapshot's last document is
    # a run of documents that are no cards.
    idx.forget()
    site.walk = {**WALK, **dict.fromkeys(range(8491, 8499), "")}
    monkeypatch.setattr(idx, "_document", site.document)
    assert (await idx.index_files(None))[8562] == V2  # type: ignore[arg-type]


async def test_a_walk_whose_addresses_hang_ends_on_its_budget(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One address in eight hanging held every batch of the walk for its
    whole timeout, 480 s inside the probe that setup waits for. The next walk
    goes on from where this one stood."""
    hanging = True

    async def one_in_eight(session: Any, url: str) -> str | None:
        if hanging and int(url.rsplit("/", 1)[1]) % 8 == 0:
            await asyncio.sleep(0.05)
            raise ExtractorError(f"network error fetching {url}: TimeoutError")
        return await site.document(session, url)

    monkeypatch.setattr(idx, "_document", one_in_eight)
    monkeypatch.setattr(idx, "_READ_BUDGET_S", 0.25)
    with pytest.raises(ExtractorError, match=r"network error.*no index within"):
        await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    assert not held.complete and held.pending
    stood = held.walked_to
    assert stood > held.snapshot_max
    hanging = False
    assert held.failed_at is not None
    held.failed_at -= idx._UNREAD_RETRY_S
    monkeypatch.setattr(idx, "_READ_BUDGET_S", 60.0)
    site.documents.clear()
    assert (await idx.index_files(None))[8562] == V2  # type: ignore[arg-type]
    assert site.documents[0] == stood + 1
    assert held.complete and not held.pending


async def test_a_run_of_timeouts_ends_no_walk_early(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twelve timeouts in a row end a walk as twelve misses do, but they are
    asked again, and a document found then walks on from it."""
    walk = site.document
    failed: set[int] = set()

    async def timing_out(session: Any, url: str) -> str | None:
        doc = int(url.rsplit("/", 1)[1])
        if 8540 <= doc < 8560 and doc not in failed:
            failed.add(doc)
            raise ExtractorError(f"network error fetching {url}: TimeoutError")
        return await walk(session, url)

    monkeypatch.setattr(idx, "_document", timing_out)
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert files[8562] == V2
    assert idx._HELD.walked_to == 8585


async def test_the_walk_stops_three_thousand_past_the_snapshot(
    site: _Site,
) -> None:
    """Where every id answers, all walks together go no further than three
    thousand ids past the snapshot, as the listing's script bounds its own."""
    site.walk = {
        doc: "/sites/default/files/2026-12/Persbericht.pdf"
        for doc in range(8491, 20000)
    }
    await idx.index_files(None)  # type: ignore[arg-type]
    first = len(site.documents)
    assert idx._HELD.walked_to <= 8490 + idx._MAX_WALK
    held = idx._HELD
    assert held.walked_at is not None
    held.walked_at -= idx._WALK_TTL_S
    await idx.index_files(None)  # type: ignore[arg-type]
    assert len(site.documents) == first


@pytest.mark.parametrize(
    "shape", ["script link", "src", "snapshot", "setting", "id", "digits"]
)
async def test_a_crafted_listing_is_read_in_time_linear_in_it(
    monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """The page and the script were read on the event loop by patterns that
    took the square of their length: 7 s for 40 kB of ".js"."""
    listing, script = LISTING, SCRIPT
    if shape == "script link":
        listing = 'src="/tariefkaarten' + ".js" * 300_000
    elif shape == "src":
        listing = 'src="/tariefkaarten' * 60_000
    elif shape == "snapshot":
        head = "docSnapshot:{max:1,files:{"
        script = SCRIPT.replace(head[:12], "x") + head * 40_000
    elif shape == "setting":
        script += "filesPath:" * 50_000
        script = script.replace('filesPath:"', "x")
    elif shape == "id":
        script = script.replace("files:{", "files:{" + "1" * 5_000, 1)
    else:
        script = script.replace("files:{", "files:{" + "1" * 1_000_000, 1)
    assert (listing, script) != (LISTING, SCRIPT)

    async def text(_session: Any, url: str, **_k: Any) -> str:
        return listing if url == idx.LISTING_URL else script

    monkeypatch.setattr(idx, "fetch_text", text)
    started = time.process_time()
    with contextlib.suppress(ExtractorError):
        await idx._read_script(None, idx._Held())  # type: ignore[arg-type]
    assert time.process_time() - started < 1.0


def test_a_setting_reads_quoted_or_bare() -> None:
    for name, value in (("filesPath", "/sites/default/files/"), ("documentGap", "12")):
        assert idx._setting(SCRIPT, name, "") == value
    assert idx._setting("documentGap:30}", "documentGap", "12") == "30"
    assert idx._setting("documentGap||30,", "documentGap", "12") == "12"


async def test_a_script_off_the_site_is_refused(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = LISTING.replace(
        'src="/sites/default/files/ftp/tariefkaarten-new.min.js',
        'src="https://cdn.example/tariefkaarten-new.min.js',
    )

    async def text(_session: Any, url: str, **_k: Any) -> str:
        assert url == idx.LISTING_URL
        return elsewhere

    monkeypatch.setattr(idx, "fetch_text", text)
    with pytest.raises(ExtractorError, match="not on its site"):
        await idx.index_files(None)  # type: ignore[arg-type]


def test_only_a_card_in_the_files_folder_is_a_path() -> None:
    assert idx._card_path(V2) == V2
    assert idx._card_path("/sites/default/files/2026-12/EV-1226-GS3JV%26GSG-nl.pdf")
    assert idx._card_path("/elsewhere/EV-1226-GS1800V-nl.pdf") is None
    assert idx._card_path("/sites/default/files/2026-11/Persbericht.pdf") is None


def test_the_index_keeps_the_newest_document_of_each_version() -> None:
    """Per month, product, language and version: a dated name over one
    without, else the newest document; a day of another month is none of
    the card's versions."""
    index = idx.build_index(
        {
            1: "/sites/default/files/2026-12/EV-1226-GS1800V-nl.pdf",
            2: "/sites/default/files/2026-12/EV-1226-GS1800V-nl_0.pdf",
            3: "/sites/default/files/2026-12/EV-1226-GS1800V-nl-2_0412.pdf",
            4: "/sites/default/files/2026-12/EV-1226-GS1800V-nl-2.pdf",
            5: "/sites/default/files/2026-12/EV-1226-GS1800V-nl-3_0511.pdf",
            6: "/sites/default/files/2026-12/EV-1226-GS1800V-WAL-fr-2_1012.pdf",
        }
    )
    assert index[idx.Key("2026-12", "GS1800V", "nl", 1)].doc == 2
    assert index[idx.Key("2026-12", "GS1800V", "nl", 2)] == idx.Indexed(
        "/sites/default/files/2026-12/EV-1226-GS1800V-nl-2_0412.pdf", 4, 3
    )
    assert idx.Key("2026-12", "GS1800V", "nl", 3) not in index
    assert index[idx.Key("2026-12", "GS1800V-WAL", "fr", 2)].day == 10


async def test_a_later_version_is_in_force_from_its_day(site: _Site) -> None:
    """December's second GS1800V version is sold from the 4th: before it
    the first is, and once December has passed the second stands for it."""
    index = idx.build_index(await idx.index_files(None))  # type: ignore[arg-type]
    december = date(2026, 12, 1)

    def later(day: date) -> str | None:
        found = idx.later_version(index, "GS1800V", "nl", december, day)
        return None if found is None else found.path

    assert later(date(2026, 12, 3)) is None
    assert later(date(2026, 12, 4)) == V2
    assert later(date(2027, 1, 15)) == V2
    assert later(date(2026, 11, 30)) is None
    assert idx.has_later_versions(index, "GS1800V", "nl", december)
    assert not idx.has_later_versions(index, "GSDYN", "nl", december)
    # November's Flemish one-year group buy is only up under its dated name.
    november = date(2026, 11, 1)
    found = idx.later_version(index, "GGS1JVG-PRO", "nl", november, date(2026, 11, 30))
    assert found is not None and found.path.endswith("-nl-2_1011_1.pdf")


def test_a_card_is_named_in_the_index_as_its_file_is() -> None:
    contract = ev._CONTRACTS_BY_ID[GS1800V]
    flanders = contract.card("flanders")
    brussels = contract.card("brussels")
    assert flanders is not None and brussels is not None
    assert idx.indexed_as(contract, flanders) == ("GS1800V", "nl")
    assert idx.indexed_as(contract, brussels) is None
    walloon = next(
        (c, card)
        for c in ev._CONTRACTS
        for region, card in c.cards.items()
        if region == "wallonia" and card.index_url is None
    )
    assert idx.indexed_as(*walloon) == (f"{walloon[0].code}-WAL", "fr")


def test_the_version_day_is_not_the_end_of_the_card() -> None:
    """The second December version prints "V04/12/2026" in its title: it
    still runs to the end of December, and grants no welcome discount."""
    first = ev.parse_snapshot(
        GS1800V,
        fixture_text("energyvision_tiered_1800_dec.pdf", layout=True),
        idx.SITE + V1,
        region="flanders",
    )
    second = ev.parse_snapshot(
        GS1800V,
        fixture_text("energyvision_tiered_1800_dec_v2.pdf", layout=True),
        idx.SITE + V2,
        region="flanders",
    )
    assert first.valid_until == second.valid_until == date(2026, 12, 31)
    assert (first.welcome_credit_eur, second.welcome_credit_eur) == (35.0, 0.0)
    assert first.energy == second.energy


@pytest.fixture
def indexed(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """The index as read on 18 December, and the cards read by address:
    either December GS1800V version, as its text."""
    files = {
        **{doc: path for doc, path in WALK.items() if path and idx._card_path(path)},
    }
    monkeypatch.setattr(idx, "index_files", AsyncMock(return_value=files))
    # The products the script of 25 November lists, as a read of it holds.
    monkeypatch.setattr(idx._HELD, "listed", idx.listed_products(SCRIPT))
    read: dict[str, list[str]] = {"cards": []}
    texts = {
        idx.SITE + V1: "energyvision_tiered_1800_dec.pdf",
        idx.SITE + V2: "energyvision_tiered_1800_dec_v2.pdf",
    }

    async def text(_session: Any, url: str, **_k: Any) -> str:
        read["cards"].append(url)
        return fixture_text(texts[url], layout=True)

    monkeypatch.setattr(ev, "fetch_pdf_text_layout", text)
    return read


async def test_todays_card_is_the_version_in_force(
    indexed: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """From the 4th the listing shows December's second version: fetched
    and probed so, its first found by name before."""

    async def head(_session: Any, url: str, **_k: Any) -> str:
        if url == idx.SITE + V1:
            return "Mon, 30 Nov 2026 10:00:00 GMT"
        raise ExtractorError(f"HTTP 404 fetching {url}")

    monkeypatch.setattr(ev, "head_or_raise", head)
    freezer.move_to("2026-12-18 12:00:00+01:00")
    snap = await ev.fetch(None, GS1800V, "flanders")  # type: ignore[arg-type]
    assert snap.source_url == idx.SITE + V2
    assert snap.welcome_credit_eur == 0.0
    assert await ev.probe(None, GS1800V, "flanders") == f"{idx.SITE + V2} None"  # type: ignore[arg-type]
    freezer.move_to("2026-12-03 12:00:00+01:00")
    assert await ev.probe(None, GS1800V, "flanders") == (  # type: ignore[arg-type]
        f"{idx.SITE + V1} Mon, 30 Nov 2026 10:00:00 GMT"
    )


async def test_without_the_index_today_s_card_is_not_taken_for_the_first(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """An index that cannot be read fails the fetch as a failure that passes:
    the entry keeps the card it holds and the card archive the row it has,
    where the first version would have stood in for a later one. The probe
    gives no key, so the TTL takes over."""
    from custom_components.be_electricity_prices.providers._pdf import (
        is_transient_fetch_error,
    )

    monkeypatch.setattr(
        idx,
        "index_files",
        AsyncMock(side_effect=ExtractorError("HTTP 503 fetching the listing")),
    )
    monkeypatch.setattr(ev, "head_or_raise", AsyncMock(return_value=None))
    freezer.move_to("2026-12-18 12:00:00+01:00")
    assert await ev.probe(None, GS1800V, "flanders") is None  # type: ignore[arg-type]
    with pytest.raises(ExtractorError) as raised:
        await ev.fetch(None, GS1800V, "flanders")  # type: ignore[arg-type]
    assert is_transient_fetch_error(str(raised.value))


async def test_the_signing_day_picks_its_version(
    indexed: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A household signing on 3 December signed the first version, with its
    welcome discount; one signing on the 4th the second, without. A month
    with one version has no day's card: the month's stands."""
    freezer.move_to("2027-01-10 12:00:00+01:00")
    archived = AsyncMock(
        return_value=ev.parse_snapshot(
            GS1800V,
            fixture_text("energyvision_tiered_1800_dec.pdf", layout=True),
            idx.SITE + V1,
            region="flanders",
        )
    )
    monkeypatch.setattr(ev, "_archived_card", archived)
    third = await ev.fetch_on_day(None, GS1800V, "flanders", date(2026, 12, 3))  # type: ignore[arg-type]
    assert third is not None and third.welcome_credit_eur == 35.0
    assert archived.await_args is not None
    assert archived.await_args.args[4] == date(2026, 12, 1)
    fourth = await ev.fetch_on_day(None, GS1800V, "flanders", date(2026, 12, 4))  # type: ignore[arg-type]
    assert fourth is not None and fourth.source_url == idx.SITE + V2
    assert fourth.welcome_credit_eur == 0.0
    assert (
        await ev.fetch_on_day(None, GS1800V, "flanders", date(2026, 10, 9))  # type: ignore[arg-type]
        is None
    )
    assert (
        await ev.fetch_on_day(None, GS1800V, "brussels", date(2026, 12, 9))  # type: ignore[arg-type]
        is None
    )
    assert ev.EXTRACTOR.fetch_on_day is ev.fetch_on_day


async def test_a_day_whose_card_does_not_read_raises(
    indexed: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    freezer.move_to("2027-01-10 12:00:00+01:00")
    monkeypatch.setattr(ev, "_archived_card", AsyncMock(return_value=None))
    with pytest.raises(ExtractorError, match="in force on 2026-12-02"):
        await ev.fetch_on_day(None, GS1800V, "flanders", date(2026, 12, 2))  # type: ignore[arg-type]


async def test_a_closed_month_is_its_last_days_version(
    indexed: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """December as the listing showed it when it closed: the second
    version, without asking the first's uploads."""
    freezer.move_to("2027-01-10 12:00:00+01:00")
    archived = AsyncMock(return_value=None)
    monkeypatch.setattr(ev, "_archived_card", archived)
    snap = await ev.fetch_for_month(None, GS1800V, "flanders", date(2026, 12, 1))  # type: ignore[arg-type]
    assert snap is not None and snap.source_url == idx.SITE + V2
    assert archived.await_count == 0
    # A month with no later version is read as before.
    await ev.fetch_for_month(None, GS1800V, "flanders", date(2026, 10, 1))  # type: ignore[arg-type]
    assert archived.await_count == 1


async def test_without_the_index_a_month_is_asked_again(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """An index that cannot be read raises for a closed month too, so the
    month cache asks again rather than file it on its first version."""
    freezer.move_to("2027-01-10 12:00:00+01:00")
    monkeypatch.setattr(
        idx,
        "index_files",
        AsyncMock(side_effect=ExtractorError("network error fetching the listing")),
    )
    archived = AsyncMock(return_value=None)
    monkeypatch.setattr(ev, "_archived_card", archived)
    with pytest.raises(ExtractorError, match="network error fetching"):
        await ev.fetch_for_month(None, GS1800V, "flanders", date(2026, 12, 1))  # type: ignore[arg-type]
    assert archived.await_count == 0


async def test_a_replay_reads_the_row_s_own_cards_as_the_index(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The card archive's replay reads no listing: inside ``replayed_index``
    the index is the row's own cards, so a row read on December's second
    version reads it again, one read on the first does not meet the second,
    and the site is never asked."""
    monkeypatch.setattr(idx, "index_files", INDEX_FILES)
    asked = AsyncMock(side_effect=AssertionError("the site was asked"))
    monkeypatch.setattr(idx, "fetch_text", asked)
    monkeypatch.setattr(idx, "_document", asked)
    freezer.move_to("2026-12-18 12:00:00+01:00")
    contract = ev._CONTRACTS_BY_ID[GS1800V]
    card = contract.card("flanders")
    assert card is not None
    session: Any = None
    with idx.replayed_index([V2, "/sites/default/files/2026-11/Persbericht.pdf"]):
        assert await idx.index_files(session) == {1: V2}
        later = await idx.later_card(
            session, contract, card, date(2026, 12, 1), date(2026, 12, 18)
        )
        assert later == idx.SITE + V2
    with idx.replayed_index([V1]):
        assert (
            await idx.later_card(
                session, contract, card, date(2026, 12, 1), date(2026, 12, 18)
            )
            is None
        )
    asked.assert_not_awaited()


async def test_the_daily_script_read_walks_again_from_the_snapshot(
    site: _Site,
) -> None:
    """Read again, the script walks the documents after its snapshot again:
    an id walked before may name another file now, or none, and the
    snapshot's own files win over what a walk held for their ids."""
    await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    asked = len(site.documents)
    assert held.script_at is not None
    held.script_at -= idx._SCRIPT_TTL_S
    renamed = "/sites/default/files/2026-12/EV-1226-GS1800V-nl-2_0412_2.pdf"
    site.walk = {**WALK, 8562: renamed, 8510: None}
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert site.documents[asked : asked + 8] == list(range(8491, 8499))
    assert files[8562] == renamed
    assert 8510 not in files
    # A walked file under an id a rebuilt snapshot names gives way to it.
    held.walked[8188] = "/sites/default/files/2026-08/EV-0926-GS1800V-nl_9.pdf"
    assert (await idx.index_files(None))[8188].endswith("EV-0926-GS1800V-nl.pdf")  # type: ignore[arg-type]


def test_a_card_s_name_is_read_off_the_file_alone() -> None:
    import time

    assert idx.card_name("/sites/default/files/2026-12/EV-1226-GS1800V-nl.pdf")
    # A folder named as a card is no card.
    assert idx._card_path("/sites/default/files/EV-1226-GS1800V-nl.pdf/x.pdf") is None
    assert (
        idx._card_path("/sites/default/files/" + "a" * 600 + "/EV-1226-GS-nl.pdf")
        is None
    )
    hostile = "/sites/default/files/" + "/EV-1226-a" * 4_000
    started = time.perf_counter()
    assert idx._card_path(hostile) is None
    assert idx.card_name("/x/EV-1226-" + "-nl" * 160 + ".pdf.x") is None
    assert time.perf_counter() - started < 0.5


async def test_a_product_the_script_does_not_list_is_found_by_name(
    indexed: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Goedkope groene stroom is in neither the script's products nor its
    snapshot, so a version of it seen past the snapshot would be lost once
    the script is built again: it is not looked up in the index at all."""
    contract = ev._CONTRACTS_BY_ID["energyvision_goedkope_groene_stroom"]
    card = contract.card("flanders")
    assert card is not None
    assert idx.indexed_as(contract, card) == ("GGS", "nl")
    assert await idx.index_of(None, contract, card) is None  # type: ignore[arg-type]
    tiered = ev._CONTRACTS_BY_ID[GS1800V]
    tiered_card = tiered.card("flanders")
    assert tiered_card is not None
    assert await idx.index_of(None, tiered, tiered_card) is not None  # type: ignore[arg-type]


async def test_a_script_that_lists_no_product_is_not_read(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = SCRIPT.replace('code:"', 'kode:"')

    async def text(_session: Any, url: str, **_k: Any) -> str:
        return {idx.LISTING_URL: LISTING, SCRIPT_URL: bare}[url]

    monkeypatch.setattr(idx, "fetch_text", text)
    with pytest.raises(ExtractorError, match="lists no product"):
        await idx.index_files(None)  # type: ignore[arg-type]


async def test_a_walk_cut_off_keeps_its_failed_documents_for_the_next(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk cancelled by the card's time budget after December's second
    version failed once: kept with the index, that document is asked again
    by the next walk before it counts as complete, and found."""
    walk = site.document

    async def cut_off(session: Any, url: str) -> str | None:
        doc = int(url.rsplit("/", 1)[1])
        if doc == 8562:
            raise ExtractorError(f"network error fetching {url}: TimeoutError")
        if doc >= 8580:
            raise asyncio.CancelledError
        return await walk(session, url)

    monkeypatch.setattr(idx, "_document", cut_off)
    with pytest.raises(asyncio.CancelledError):
        await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    assert held.pending == {8562}
    assert not held.complete
    monkeypatch.setattr(idx, "_document", walk)
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert files[8562] == V2
    assert held.complete and not held.pending


async def test_a_document_passed_over_is_asked_again_by_the_next_walk(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(idx, "_document", DOCUMENT)
    monkeypatch.setattr(idx, "checked_request", _answering({8562: [503, 503]}))
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert 8562 not in files
    held = idx._HELD
    assert held.complete and held.pending == {8562}
    assert held.walked_at is not None
    held.walked_at -= idx._WALK_TTL_S
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert files[8562] == V2
    assert not held.pending


async def test_a_document_filed_off_the_site_is_no_card_but_no_failure(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redirect the site's hosts do not hold is refused, as every hop is:
    the id holds a document, which is no card, and the walk goes on."""

    def request(_session: Any, url: str, **_k: Any) -> Any:
        doc = int(url.rsplit("/", 1)[1])
        if doc == 8586:
            raise ExtractorError(
                f"refusing {url}: its redirect is off the supplier's site"
            )
        return _answering({})(_session, url)

    monkeypatch.setattr(idx, "_document", DOCUMENT)
    monkeypatch.setattr(idx, "checked_request", request)
    files = await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    assert held.complete
    assert 8586 not in files
    assert held.walked_to == 8586


async def test_a_slow_failure_stands_for_the_cards_waiting_on_it(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window a failure stands for opens when it fails: a timeout takes
    longer than the window, and every card of the tick waiting on the lock
    read the listing again, one after another."""
    monkeypatch.setattr(idx, "_UNREAD_RETRY_S", 0.2)
    reads: list[str] = []

    async def slow(_session: Any, url: str, **_k: Any) -> str:
        reads.append(url)
        await asyncio.sleep(0.3)
        raise ExtractorError(f"network error fetching {url}: TimeoutError")

    monkeypatch.setattr(idx, "fetch_text", slow)
    session: Any = None
    answers = await asyncio.gather(
        *(idx.index_files(session) for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(a, ExtractorError) for a in answers)
    assert reads == [idx.LISTING_URL]


async def test_a_held_index_is_served_for_the_hour_after_a_failed_walk(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    assert held.walked_at is not None
    held.walked_at -= idx._WALK_TTL_S
    failing = AsyncMock(side_effect=ExtractorError("HTTP 503 fetching"))
    monkeypatch.setattr(idx, "_document", failing)
    files = await idx.index_files(None)  # type: ignore[arg-type]
    asked = failing.await_count
    assert held.failed_at is not None
    held.failed_at -= 10 * idx._UNREAD_RETRY_S
    assert await idx.index_files(None) == files  # type: ignore[arg-type]
    assert failing.await_count == asked


async def test_a_document_the_walk_answers_is_asked_no_more(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An id left pending by a walk before is answered by this one, and so
    not asked again at its end, where a refusal would have failed it."""
    monkeypatch.setattr(idx, "_document", DOCUMENT)
    monkeypatch.setattr(idx, "checked_request", _answering({8590: [404, 429]}))
    idx._HELD.pending.add(8590)
    await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    assert held.complete and not held.pending


class _Redirecting:
    """A session answering a document with a redirect to ``location``, as
    ``checked_request`` asks it, hop by hop."""

    def __init__(self, location: str) -> None:
        self.location = location

    def head(self, url: Any, **_k: Any) -> _Request:
        answer = _Answer(302, URL(str(url)).path)
        answer.headers = {"Location": self.location}  # type: ignore[attr-defined]
        return _Request(answer)


async def test_only_a_redirect_off_the_site_is_no_card() -> None:
    """Refused by ``checked_request`` itself: a redirect off the site's hosts
    is a document that is no card. One refused for anything else, to http or
    to the LAN, says the site is wrong, and fails as before."""
    url = f"{idx.SITE}/nl-be/document/8586"
    session: Any = _Redirecting("https://elsewhere.example/file.pdf")
    assert await DOCUMENT(session, url) == ""
    for location in (
        "http://www.energyvision.be/sites/default/files/2026-12/EV-1226-GS-nl.pdf",
        "https://192.168.1.1/x.pdf",
    ):
        bad: Any = _Redirecting(location)
        with pytest.raises(ExtractorError, match="refusing"):
            await DOCUMENT(bad, url)


def test_the_script_lists_its_products_by_code_and_language() -> None:
    listed = idx.listed_products(SCRIPT)
    assert len(listed) == 29
    assert ("GS1800V", "nl") in listed and ("GS1800V-WAL", "fr") in listed
    assert ("GGS", "nl") not in listed


async def test_an_unlisted_product_is_not_failed_by_the_index(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Goedkope groene stroom is never looked up in the index, so an index
    whose walk fails, once the script told what it lists, fails it no more
    than it did before the index was read at all."""
    contract = ev._CONTRACTS_BY_ID["energyvision_goedkope_groene_stroom"]
    card = contract.card("flanders")
    tiered = ev._CONTRACTS_BY_ID[GS1800V]
    tiered_card = tiered.card("flanders")
    assert card is not None and tiered_card is not None

    async def failing(_session: Any, url: str) -> str | None:
        raise ExtractorError(f"HTTP 503 fetching {url}")

    monkeypatch.setattr(idx, "_document", failing)
    session: Any = None
    assert await idx.index_of(session, contract, card) is None
    assert idx._HELD.listed
    assert await idx.index_of(session, contract, card) is None
    with pytest.raises(ExtractorError, match="503"):
        await idx.index_of(session, tiered, tiered_card)
    # Known unlisted, it does not read the index at all.
    unread = AsyncMock(side_effect=AssertionError("the index was read"))
    monkeypatch.setattr(idx, "index_files", unread)
    assert await idx.index_of(session, contract, card) is None
    unread.assert_not_awaited()


async def test_an_unlisted_product_is_not_indexed_on_the_first_read(
    site: _Site,
) -> None:
    """Before any script was read the products are not known: the first read
    tells them, and an unlisted product is then left to its name."""
    contract = ev._CONTRACTS_BY_ID["energyvision_goedkope_groene_stroom"]
    card = contract.card("flanders")
    assert card is not None
    assert not idx._HELD.listed
    session: Any = None
    assert await idx.index_of(session, contract, card) is None
    assert site.pages == [idx.LISTING_URL, SCRIPT_URL]


async def test_an_unlisted_product_outlives_a_snapshot_that_no_longer_reads(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A script still listing its products but no longer holding a snapshot
    this reads fails every listed product, and none it does not list."""
    broken = SCRIPT.replace("docSnapshot:", "documentSnapshot:")
    assert broken != SCRIPT

    async def text(_session: Any, url: str, **_k: Any) -> str:
        return {idx.LISTING_URL: LISTING, SCRIPT_URL: broken}[url]

    monkeypatch.setattr(idx, "fetch_text", text)
    contract = ev._CONTRACTS_BY_ID["energyvision_goedkope_groene_stroom"]
    card = contract.card("flanders")
    tiered = ev._CONTRACTS_BY_ID[GS1800V]
    tiered_card = tiered.card("flanders")
    assert card is not None and tiered_card is not None
    session: Any = None
    assert await idx.index_of(session, contract, card) is None
    with pytest.raises(ExtractorError, match="no document snapshot"):
        await idx.index_of(session, tiered, tiered_card)


async def test_an_unlisted_product_reads_the_list_again_once_a_day(
    site: _Site,
) -> None:
    """An entry on Goedkope groene stroom alone reads the script again once
    a day, and so finds its product the day the script lists it."""
    contract = ev._CONTRACTS_BY_ID["energyvision_goedkope_groene_stroom"]
    card = contract.card("flanders")
    assert card is not None
    session: Any = None
    assert await idx.index_of(session, contract, card) is None
    read = len(site.pages)
    assert await idx.index_of(session, contract, card) is None
    assert len(site.pages) == read
    held = idx._HELD
    assert held.script_at is not None
    held.script_at -= idx._SCRIPT_TTL_S
    assert await idx.index_of(session, contract, card) is None
    assert site.pages[read:] == [idx.LISTING_URL, SCRIPT_URL]


async def test_a_rebuilt_snapshot_speaks_for_the_months_it_covers(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read again, a script whose snapshot reaches past what a walk held
    drops a walked card of a month the snapshot covers but does not name, and
    the ids still to be asked under it; it keeps December's second version,
    a month its window does not reach, which nothing would find again."""
    await idx.index_files(None)  # type: ignore[arg-type]
    held = idx._HELD
    assert held.walked[8562] == V2
    gone = "/sites/default/files/2026-10/EV-1126-GS3JV-nl-2_0511.pdf"
    held.walked[8500] = gone
    held.pending.update({8505, 8580})
    assert held.script_at is not None
    held.script_at -= idx._SCRIPT_TTL_S
    rebuilt = SCRIPT.replace("docSnapshot:{max:8490,", "docSnapshot:{max:8570,")
    assert rebuilt != SCRIPT

    async def text(_session: Any, url: str, **_k: Any) -> str:
        return {idx.LISTING_URL: LISTING, SCRIPT_URL: rebuilt}[url]

    monkeypatch.setattr(idx, "fetch_text", text)
    files = await idx.index_files(None)  # type: ignore[arg-type]
    assert files[8562] == V2
    assert 8500 not in files
    assert 8505 not in held.pending
