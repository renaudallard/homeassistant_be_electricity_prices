"""scripts/archive_cards.py: the daily writer behind the repository's card archive."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import types
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import ANY, AsyncMock, patch
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    energy_fund,
    excise_law,
    fluvius,
    network_archive,
)
from custom_components.be_electricity_prices.const import (
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
)
from custom_components.be_electricity_prices.providers import (
    _pdf,
    elegant,
    frank,
    wasewind,
)
from custom_components.be_electricity_prices.providers._parse import require_every_area
from custom_components.be_electricity_prices.providers._pdf import (
    fetch_text,
    memoise_text_fetches,
)
from custom_components.be_electricity_prices.providers._rates import (
    Contract,
    FixedRates,
    InjectionRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settle import (
    settled_energy,
    settled_injection,
)
from custom_components.be_electricity_prices.providers.base import (
    CardNotReadableError,
    ExtractorError,
    OtherRegionCardError,
    SupplierExtractor,
    SupplierSnapshot,
)
from tests import FIXTURES, FakeBody, fixture_text, fluvius_network, make_snapshot

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

# scripts/ is not a package, so it is added to sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import archive_cards as ac  # type: ignore[import-not-found]
import card_texts  # type: ignore[import-not-found]

NOW = datetime(2026, 9, 11, 6, 0, tzinfo=UTC)
CARD_URL = "https://acme.test/card"

Fetch = Callable[[Any, str, str], Awaitable[SupplierSnapshot]]


class _Response:
    status = 200
    content_length = None
    headers: ClassVar[dict[str, str]] = {}
    history = ()

    def __init__(self, body: str | bytes) -> None:
        self.content = FakeBody(body if isinstance(body, bytes) else body.encode())

    def raise_for_status(self) -> None:
        return None

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Session:
    """Just enough of aiohttp for fetch_text, and for a workbook read whole:
    one canned body per URL."""

    def __init__(self, pages: Mapping[str, str | bytes]) -> None:
        self.pages = dict(pages)
        self.hits = 0

    def get(self, url: str, **_kw: Any) -> _Response:
        self.hits += 1
        return _Response(self.pages[url])


def _extractor(
    fetch: Fetch,
    *,
    sid: str = "acme",
    contracts: tuple[str, ...] = ("acme_fix",),
    deprecated_until: date | None = None,
) -> SupplierExtractor:
    return SupplierExtractor(
        id=sid,
        label="Acme",
        contracts=tuple(
            Contract(id=c, label=c, kind="fixed", regions=frozenset({"wallonia"}))
            for c in contracts
        ),
        fetch=fetch,
        deprecated_until=deprecated_until,
    )


def _card_fetch(
    label: str, price: float = 0.2, session: _Session | None = None
) -> Fetch:
    """A fetch that reads its page through the memoised helper, as every
    real extractor does, then parses it into a snapshot."""
    page_session = session or _Session({CARD_URL: "card text"})

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await fetch_text(page_session, CARD_URL)  # type: ignore[arg-type]
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=price),
            publication_label=label,
            source_url=CARD_URL,
        )

    return fetch


# Article 419 as Justel served it on 2026-10-09.
_JUSTEL = (
    (Path(__file__).resolve().parent / "fixtures" / "justel_loi_programme_2004_fr.html")
    .read_bytes()
    .decode("iso-8859-1")
)


@pytest.fixture(autouse=True)
def law_read() -> Iterator[AsyncMock]:
    """The run reads article 419 off Justel; tests are served the article as
    it was published and reach no network."""
    with patch.object(ac, "fetch_text", AsyncMock(return_value=_JUSTEL)) as read:
        yield read


# The run's own reader, which the fixture below stands in for in every
# other test.
_NETWORK_MONTHS = ac._network_months


@pytest.fixture(autouse=True)
def fund_read() -> Iterator[AsyncMock]:
    """The run reads the Flemish energy fund off vlaanderen.be; tests read
    nothing unless they say what the page gives, and hold nothing after."""
    with patch.object(energy_fund, "read_rates", AsyncMock(return_value={})) as read:
        yield read
    energy_fund._HELD.clear()


@pytest.fixture(autouse=True)
def network_read() -> Iterator[AsyncMock]:
    """The run reads the regulators' network sheets; tests read none unless
    they say what the sheets give."""
    with patch.object(ac, "_network_months", AsyncMock(return_value={})) as read:
        yield read


class _Offline:
    """The run's own aiohttp session, with no network: a request a test does
    not serve from a canned session of its own fails at the socket, as an
    unreachable supplier does. The real one sent the requests for the test
    suppliers out through aiodns, which the socket guard does not stop."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def __aenter__(self) -> _Offline:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def get(self, *_args: Any, **_kwargs: Any) -> Any:
        raise aiohttp.ClientConnectionError("no network in the tests")

    head = post = request = get


@pytest.fixture(autouse=True)
def offline() -> Iterator[None]:
    with patch.object(ac.aiohttp, "ClientSession", _Offline):
        yield


async def _no_sleep(_seconds: float) -> None:
    return None


# Written out rather than read off card_texts' lists, which is what is being checked:
# the two text readers the extractors call, and the OCR engine the archiver
# reads Ecofix's page-image cards with (ocr_price_cards), with the page
# rasterizer and the array library it reads them through.
@pytest.mark.parametrize(
    "reader", ["pypdf", "pdfplumber", "ocr-price-cards", "pypdfium2", "numpy"]
)
def test_the_parser_digest_moves_with_the_reader_versions(
    monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """A stored text is served to every later replay and to the live check
    for as long as the card's bytes stand, so a pypdf or pdfplumber release
    that lays a card out differently reached neither until someone dispatched
    a re-render by hand: the digest hashed the parser sources only. A reader
    bump has to move it, the OCR engine's included, or an OCR release leaves
    every Ecofix reading as it was."""
    import importlib.metadata

    real = importlib.metadata.version
    before = ac._parser_digest()

    def _bumped(name: str) -> str:
        return "99.0.0" if name == reader else real(name)

    monkeypatch.setattr(importlib.metadata, "version", _bumped)
    assert ac._parser_digest() != before
    monkeypatch.setattr(importlib.metadata, "version", real)
    assert ac._parser_digest() == before


def test_the_parser_digest_covers_the_codec_the_rows_are_written_with() -> None:
    """The digest named snapshot_store.py, which held the codec until the
    module split moved it to snapshot_codec.py: a change to how rows are
    written, or a schema bump on its own, stopped starting the replay that
    rewrites them, and an edit to the runtime cache replayed every row for
    nothing. Held to the definitions rather than to a file name, so the next
    move is caught too, as the figure bounds' move to snapshot_figures.py
    was not."""
    from custom_components.be_electricity_prices import snapshot_codec

    package = Path(snapshot_codec.__file__).parent
    hashed = "".join(
        path.read_text(encoding="utf-8")
        for pattern in ac._PARSER_SOURCES
        for path in package.glob(pattern)
    )
    assert "_SNAPSHOT_SCHEMA_VERSION = " in hashed
    assert "def _snapshot_to_dict(" in hashed
    # The bounds _write_card holds a row to decide which rows are written, and
    # a card refused for one waits on unparsed.json for the replay's retry: a
    # ceiling raised on its own started neither once they left the codec.
    assert "def _check_figures(" in hashed
    assert "REGIONAL_LEVY_CEILINGS" in hashed


def test_the_parser_digest_covers_every_module_a_provider_imports() -> None:
    """A parse reads more of the package than providers/: the social tariff
    bakes into a closed month's row the protected excise excise_law.py
    types, and Wase Wind its network as fluvius.py reads Fluvius's sheets,
    so an edit there alone left the stored rows parsed the old way. Found
    from the imports, directly or through another module, so the next one
    is caught too."""
    import ast

    from custom_components.be_electricity_prices import const

    package = Path(const.__file__).parent
    hashed = {path for pattern in ac._PARSER_SOURCES for path in package.glob(pattern)}
    todo = sorted((package / "providers").glob("*.py"))
    seen: set[Path] = set()
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        here = path.parent.relative_to(package).parts
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            base = here[: len(here) - node.level + 1]
            names = [node.module] if node.module else [a.name for a in node.names]
            for name in names:
                target = package.joinpath(*base, *name.split(".")).with_suffix(".py")
                if target.exists():
                    todo.append(target)
    assert "excise_law.py" in {path.name for path in seen}
    assert sorted(path.name for path in seen - hashed) == []


def _readers(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    """Install text readers and render code that read ``line``."""
    monkeypatch.setattr(card_texts, "readers_line", lambda: line)
    monkeypatch.setattr(ac, "readers_line", lambda: line)


def _row_with(out: Path, *sources: dict[str, str]) -> None:
    row = out / "cards/acme/acme_fix/wallonia/2026-09.json"
    row.parent.mkdir(parents=True, exist_ok=True)
    row.write_text(json.dumps({"_sources": list(sources)}))


def test_a_text_other_readers_made_is_not_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live check reads the archive through the same cache, so after a
    reader upgrade or a render fix it renders the card rather than check
    the old reader's text. It installs no OCR engine and serves the
    archive's readings as they are."""
    card = {"url": PDF_URL, "variant": "plain", "text": "texts/a.txt", "pdf": "abc"}
    image = {"url": PDF_URL, "variant": "layout", "text": "texts/b.txt", "pdf": "def"}
    _row_with(
        tmp_path, {**card, "readers": "pypdf==1 render=a"}, {**image, "ocr": "0.4"}
    )
    _readers(monkeypatch, "pypdf==1 render=a")
    assert set(card_texts.StoredTexts(tmp_path).texts) == {
        ("plain", "abc"),
        ("layout", "def"),
    }
    _readers(monkeypatch, "pypdf==2 render=a")
    assert set(card_texts.StoredTexts(tmp_path).texts) == {("layout", "def")}
    assert card_texts._version("no-such-reader-installed") == "absent"


def test_only_a_text_reader_change_is_a_rerender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workflow sizes a run's budget on this answer. A card read off its
    pixels does not count: a new OCR engine reads only those again. Once the
    replay ran under these readers it is no longer due, whatever a row it
    could not replay still holds."""
    card = {"url": PDF_URL, "variant": "plain", "text": "texts/a.txt", "pdf": "abc"}
    _row_with(tmp_path, {**card, "readers": "pypdf==1 render=a"})
    (tmp_path / "parser.txt").write_text("an older parser\n")
    _readers(monkeypatch, "pypdf==1 render=a")
    assert not ac.rerender_due(tmp_path)
    _readers(monkeypatch, "pypdf==1 render=b")
    assert ac.rerender_due(tmp_path)
    (tmp_path / "parser.txt").write_text(f"{ac._parser_digest()}\n")
    assert not ac.rerender_due(tmp_path)
    (tmp_path / "parser.txt").write_text("an older parser\n")
    _row_with(tmp_path, {**card, "ocr": "0.4"})
    assert not ac.rerender_due(tmp_path)


async def test_a_stored_text_keeps_its_line_endings(tmp_path: Path) -> None:
    """Cociter's listing carries carriage returns; a text read back with
    newline translation would be two bytes shorter than what the parser
    saw, and every replay would rewrite the row for nothing."""
    text = "line one\r\nline two\rline three"
    rel = ac._write_text(tmp_path, "2026-09", text)
    assert ac.read_text(tmp_path / rel) == text
    assert hashlib.sha256(text.encode()).hexdigest() in rel


async def test_the_run_reads_the_law_and_writes_its_table(
    tmp_path: Path, law_read: AsyncMock
) -> None:
    """What the integration bills each month on from the law, from the first
    month it does, read as an installation reads it; a read that raised
    costs the run nothing."""
    extractors = [_extractor(_card_fetch("september 2026"))]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    law_read.assert_awaited_once()
    assert law_read.await_args is not None
    assert law_read.await_args.args[1] == excise_law.EXCISE_LAW_URL
    table = json.loads((tmp_path / "law.json").read_text())["residential"]
    assert (min(table), max(table)) == ("2022-10", "2026-09")
    law_read.side_effect = RuntimeError("a bug in the reader")
    summary = await ac.archive(
        tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep
    )
    assert summary.failed == []
    assert json.loads((tmp_path / "law.json").read_text())["residential"] == table


_ANTWERPEN = {
    "capacity_eur_per_kw_year": 49.046938,
    "data_management_per_year": 17.85,
    "distribution_exclusive_night": 0.048935,
    "distribution_offpeak": None,
    "distribution_peak": None,
    "distribution_single": 0.054269,
    "transport": 0.0,
}


async def test_the_run_keeps_every_year_of_the_energy_fund(
    tmp_path: Path, fund_read: AsyncMock
) -> None:
    """Every year the page gave is written, and a year it no longer gives
    is kept, as is the table when a read fails."""
    fund_read.return_value = {2023: 9.54, 2026: 10.07}
    extractors = [_extractor(_card_fetch("september 2026"))]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    fund_read.assert_awaited_once()
    table = json.loads((tmp_path / "law.json").read_text())
    assert table["energy_fund"] == {"2023": 9.54, "2026": 10.07}
    energy_fund._HELD.clear()
    fund_read.return_value = {2026: 10.07, 2027: 10.61}
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    table = json.loads((tmp_path / "law.json").read_text())
    assert table["energy_fund"] == {"2023": 9.54, "2026": 10.07, "2027": 10.61}
    energy_fund._HELD.clear()
    fund_read.side_effect = RuntimeError("a bug in the reader")
    summary = await ac.archive(
        tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep
    )
    assert summary.failed == []
    assert json.loads((tmp_path / "law.json").read_text()) == table


async def test_the_run_writes_the_network_sheets_table(
    tmp_path: Path, network_read: AsyncMock
) -> None:
    """What each regulator's sheet gives a custom entry, by month and DSO: a
    month read again is written again, one no longer read keeps what was
    written, and a month past the rows' retention goes with them."""
    network_read.return_value = {
        "2023-08": {"fluvius_antwerpen": _ANTWERPEN},
        "2026-09": {"fluvius_antwerpen": _ANTWERPEN},
    }
    extractors = [_extractor(_card_fetch("september 2026"))]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    assert network_read.await_args is not None
    assert network_read.await_args.args[1] == date(2026, 9, 11)
    table = json.loads((tmp_path / "network.json").read_text())["months"]
    assert table == {"2026-09": {"fluvius_antwerpen": _ANTWERPEN}}
    moved = {**_ANTWERPEN, "distribution_single": 0.055}
    network_read.return_value = {"2026-09": {"sibelga": {"transport": 0.0214403}}}
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    table = json.loads((tmp_path / "network.json").read_text())["months"]
    assert table == {
        "2026-09": {
            "fluvius_antwerpen": _ANTWERPEN,
            "sibelga": {"transport": 0.0214403},
        }
    }
    network_read.return_value = {"2026-09": {"fluvius_antwerpen": moved}}
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    table = json.loads((tmp_path / "network.json").read_text())["months"]
    assert table["2026-09"]["fluvius_antwerpen"] == moved


async def test_each_sheet_gives_the_months_of_its_own_year() -> None:
    """Last year's months and this year's up to this one, each off the sheet
    of its own year, through the integration's readers. A sheet that does not
    read gives none of its months, a dropped connection is tried again, and a
    CWaPE grid before 2026 is not asked for."""

    def _terms(**fields: float | None) -> SimpleNamespace:
        return SimpleNamespace(overlay_fields=lambda: dict(fields))

    tries: dict[str, int] = {}

    async def _area(_session: Any, year: int, area: str) -> Any:
        if area == "west":
            raise ValueError("no row")
        if area == "kempen" and year == 2026 and not tries.get(area):
            tries[area] = 1
            raise ExtractorError("network error fetching the listing: reset")
        return _terms(distribution_single=year / 1e5)

    async def _brugel(_session: Any, year: int) -> Any:
        return None if year == 2025 else _terms(transport=0.0214403)

    async def _listing(_session: Any) -> list[str]:
        return ["listed"]

    grid = SimpleNamespace(
        valid_from=date(2026, 1, 1),
        valid_to=date(2026, 12, 31),
        published=date.min,
        overlay_fields=lambda: {"distribution_medium": 0.102191},
    )
    transport = SimpleNamespace(
        valid_from=date(2026, 1, 1),
        valid_to=date(2026, 12, 31),
        published=date.min,
        overlay_fields=lambda: {"transport": 0.0258728},
    )
    asked: list[tuple[str, int]] = []

    async def _grids(_session: Any, _docs: Any, year: int, dso: str) -> list[Any]:
        asked.append((dso, year))
        return [grid] if dso == "ores" else []

    async def _transports(_session: Any, _docs: Any, year: int) -> list[Any]:
        asked.append(("transport", year))
        return [transport]

    with (
        patch.object(ac.fluvius, "read_area_terms", _area),
        patch.object(ac.brugel, "read_network_terms", _brugel),
        patch.object(ac.cwape, "read_listing", _listing),
        patch.object(ac.cwape, "read_grids", _grids),
        patch.object(ac.cwape, "read_transports", _transports),
    ):
        months = await _NETWORK_MONTHS(None, date(2026, 3, 9), _no_sleep)
    assert sorted(months) == [f"2025-{m:02d}" for m in range(1, 13)] + [
        "2026-01",
        "2026-02",
        "2026-03",
    ]
    assert months["2025-06"]["fluvius_antwerpen"] == {"distribution_single": 0.02025}
    assert months["2026-03"]["fluvius_iveka"] == {"distribution_single": 0.02026}
    assert "fluvius_west" not in months["2026-03"]
    assert "sibelga" not in months["2025-12"]
    assert months["2026-01"]["sibelga"] == {"transport": 0.0214403}
    assert months["2026-02"]["ores"] == {
        "distribution_medium": 0.102191,
        "transport": 0.0258728,
    }
    assert "resa" not in months["2026-02"], "half a Walloon month was written"
    assert all(year == 2026 for _dso, year in asked)


async def test_a_walloon_month_is_written_off_both_grids_or_kept(
    tmp_path: Path,
) -> None:
    """A Walloon operator's month comes off two grids, its own and the
    transport grid. A run that reads only one of them leaves the month as
    written: it was rewritten from that one alone, losing the other's
    figures, which an installation then read as the whole month."""
    grid = SimpleNamespace(
        valid_from=date(2026, 1, 1),
        valid_to=date(2026, 12, 31),
        published=date.min,
        overlay_fields=lambda: {
            "distribution_single": 0.1130255,
            "data_management_per_year": 13.3,
        },
    )
    transport = SimpleNamespace(
        valid_from=date(2026, 1, 1),
        valid_to=date(2026, 12, 31),
        published=date.min,
        overlay_fields=lambda: {"transport": 0.0258728},
    )
    reads = {"grids": True, "transports": True}

    async def _none(*_args: Any) -> None:
        return None

    async def _listing(_session: Any) -> list[str]:
        return ["listed"]

    async def _grids(_session: Any, _docs: Any, _year: int, _dso: str) -> list[Any]:
        return [grid] if reads["grids"] else []

    async def _transports(_session: Any, _docs: Any, _year: int) -> list[Any]:
        if not reads["transports"]:
            raise ExtractorError("network error fetching the transport grid: reset")
        return [transport]

    today = date(2026, 12, 2)
    whole = {
        "distribution_single": 0.1130255,
        "data_management_per_year": 13.3,
        "transport": 0.0258728,
    }
    with (
        patch.object(ac.fluvius, "read_area_terms", _none),
        patch.object(ac.brugel, "read_network_terms", _none),
        patch.object(ac.cwape, "read_listing", _listing),
        patch.object(ac.cwape, "read_grids", _grids),
        patch.object(ac.cwape, "read_transports", _transports),
    ):
        for grids, transports in ((True, True), (True, False), (False, True)):
            reads.update(grids=grids, transports=transports)
            months = await _NETWORK_MONTHS(None, today, _no_sleep)
            ac._write_network(tmp_path, months, today)
            table = json.loads((tmp_path / "network.json").read_text())
            assert table["months"]["2026-11"]["ores"] == whole, (grids, transports)
    network_archive.hold(table)
    assert network_archive.fields_for(date(2026, 11, 1), "ores") == whole


async def test_a_walloon_month_takes_last_year_s_transport_until_its_own() -> None:
    """In January 2027 the CWaPE lists ORES's 2027 grid but no 2027 transport
    grid: the month is written off the 2027 grid with the 2026 transport
    grid standing in, as an installation bills it, where it was left out
    and an entry without the CWaPE billed what it typed for both halves."""
    fixtures = Path(__file__).resolve().parent / "fixtures"
    grids_of = {
        year: ac.cwape.parse_grid((fixtures / f"cwape_ores_{year}.xlsx").read_bytes())
        for year in (2026, 2027)
    }
    transport = ac.cwape.parse_transport(
        (fixtures / "cwape_transport_2026.xlsx").read_bytes()
    )
    grid_2027 = grids_of[2027]
    assert transport is not None and grid_2027 is not None

    async def _none(*_args: Any) -> None:
        return None

    async def _listing(_session: Any) -> list[Any]:
        return [_transport_listed(2026)]

    async def _grids(_session: Any, _docs: Any, year: int, dso: str) -> list[Any]:
        return [grids_of[year]] if dso == "ores" else []

    async def _transports(_session: Any, _docs: Any, year: int) -> list[Any]:
        return [transport] if year == 2026 else []

    with (
        patch.object(ac.fluvius, "read_area_terms", _none),
        patch.object(ac.brugel, "read_network_terms", _none),
        patch.object(ac.cwape, "read_listing", _listing),
        patch.object(ac.cwape, "read_grids", _grids),
        patch.object(ac.cwape, "read_transports", _transports),
    ):
        months = await _NETWORK_MONTHS(None, date(2027, 1, 15), _no_sleep)
    january = months["2027-01"]["ores"]
    assert january["transport"] == 0.0258728
    assert january["distribution_single"] == round(grid_2027.single, 7)
    assert months["2026-12"]["ores"]["transport"] == 0.0258728


def _transport_listed(year: int) -> Any:
    """A transport grid of ``year`` as the CWaPE's listing gives it."""
    return ac.cwape._Document(
        ac.cwape._TRANSPORT_TYPE, "452", year, f"https://www.cwape.be/t{year}.xlsx"
    )


@pytest.mark.parametrize("failure", ["raises", "does not read"])
async def test_a_walloon_month_keeps_its_transport_when_the_year_s_fails(
    tmp_path: Path, failure: str
) -> None:
    """The 2027 transport grid is listed and was read once: a run where its
    read fails, or where it no longer reads, keeps the months written off
    it, rather than writing them again off the 2026 grid standing in, as
    it does for a year with no transport grid listed."""

    def _terms(year: int, **fields: float) -> Any:
        return SimpleNamespace(
            valid_from=date(year, 1, 1),
            valid_to=date(year, 12, 31),
            published=date.min,
            overlay_fields=lambda: dict(fields),
        )

    grids = {
        year: _terms(year, distribution_single=0.11, data_management_per_year=13.3)
        for year in (2026, 2027)
    }
    transports = {
        2026: _terms(2026, transport=0.0258728),
        2027: _terms(2027, transport=0.0301),
    }
    failing = {"on": False}

    async def _none(*_args: Any) -> None:
        return None

    async def _listing(_session: Any) -> list[Any]:
        return [_transport_listed(2026), _transport_listed(2027)]

    async def _grids(_session: Any, _docs: Any, year: int, dso: str) -> list[Any]:
        return [grids[year]] if dso == "ores" else []

    async def _transports(_session: Any, _docs: Any, year: int) -> list[Any]:
        if year == 2027 and failing["on"]:
            if failure == "raises":
                raise ExtractorError("network error fetching the transport grid: reset")
            return []
        return [transports[year]]

    today = date(2027, 3, 2)
    written = []
    with (
        patch.object(ac.fluvius, "read_area_terms", _none),
        patch.object(ac.brugel, "read_network_terms", _none),
        patch.object(ac.cwape, "read_listing", _listing),
        patch.object(ac.cwape, "read_grids", _grids),
        patch.object(ac.cwape, "read_transports", _transports),
    ):
        for on in (False, True):
            failing["on"] = on
            months = await _NETWORK_MONTHS(None, today, _no_sleep)
            ac._write_network(tmp_path, months, today)
            table = json.loads((tmp_path / "network.json").read_text())["months"]
            written.append(
                {m: table[m]["ores"]["transport"] for m in ("2027-01", "2027-03")}
            )
    assert written[0] == {"2027-01": 0.0301, "2027-03": 0.0301}
    assert written[1] == written[0]


async def test_a_dropped_connection_to_justel_is_tried_again(
    tmp_path: Path, law_read: AsyncMock
) -> None:
    """A reset connection on its one read cost the run of 2 November every
    month of the law in force: the article is fetched again after a pause,
    as a card is."""
    excise_law._HELD.clear()
    reset = ExtractorError(
        f"network error fetching {excise_law.EXCISE_LAW_URL}: "
        "[Errno 104] Connection reset by peer"
    )
    law_read.side_effect = [reset, _JUSTEL]
    extractors = [_extractor(_card_fetch("september 2026"))]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    assert law_read.await_count == 2
    table = json.loads((tmp_path / "law.json").read_text())["residential"]
    assert table["2026-09"] == {"standard": 0.046, "protected": 0.001}


async def test_a_card_is_filed_under_the_month_its_label_names(tmp_path: Path) -> None:
    """Seen in September, labelled August: filed under August, as a supplier
    publishing in arrears needs, while the text it read is kept under the
    month it was seen in and the card points at it. It has no end date, and
    is filed under September as well only at a supplier whose card stays in
    force past the month it names: Ecopower's, published after its month
    with that month's realised index, bills no month after it."""
    summary = await ac.archive(
        tmp_path,
        extractors=[_extractor(_card_fetch("augustus 2026"))],
        now=NOW,
        sleep=_no_sleep,
    )
    assert (summary.stored, summary.unchanged, summary.failed) == (1, 0, [])
    card = json.loads(
        (tmp_path / "cards/acme/acme_fix/wallonia/2026-08.json").read_text()
    )
    assert not (tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json").exists()
    assert card["publication_label"] == "augustus 2026"
    assert card["_seen_on"] == "2026-09-11"
    assert card["energy"]["single"] == 0.2
    [source] = card["_sources"]
    assert source == {"url": CARD_URL, "variant": "text", "text": ANY}
    assert source["text"].startswith("texts/2026-09/")
    assert (tmp_path / source["text"]).read_text() == "card text"


async def test_an_unreadable_label_files_under_the_month_seen(tmp_path: Path) -> None:
    await ac.archive(
        tmp_path,
        extractors=[_extractor(_card_fetch("carte tarifaire"))],
        now=NOW,
        sleep=_no_sleep,
    )
    assert (tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json").exists()


async def test_a_shared_page_is_read_once_and_credited_to_every_card(
    tmp_path: Path,
) -> None:
    """The memo spans the run, so the second product's parse is a memo hit;
    the hit still lands in that card's sources."""
    session = _Session({CARD_URL: "card text"})
    extractor = _extractor(
        _card_fetch("september 2026", session=session), contracts=("a", "b")
    )
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep
    )
    assert summary.stored == 2
    assert session.hits == 1
    texts = {
        json.loads((tmp_path / f"cards/acme/{c}/wallonia/2026-09.json").read_text())[
            "_sources"
        ][0]["text"]
        for c in ("a", "b")
    }
    assert len(texts) == 1


async def test_a_repeat_run_keeps_the_first_capture(tmp_path: Path) -> None:
    """The same parse a day later changes nothing on disk, so a quiet day
    has nothing to commit; a changed parse is a new capture."""
    extractors = [_extractor(_card_fetch("september 2026"))]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    path = tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json"
    first = path.read_text()
    later = NOW.replace(day=12)
    summary = await ac.archive(
        tmp_path, extractors=extractors, now=later, sleep=_no_sleep
    )
    assert (summary.stored, summary.unchanged) == (0, 1)
    assert path.read_text() == first
    summary = await ac.archive(
        tmp_path,
        extractors=[_extractor(_card_fetch("september 2026", price=0.25))],
        now=later,
        sleep=_no_sleep,
    )
    assert (summary.stored, summary.unchanged) == (1, 0)
    card = json.loads(path.read_text())
    assert card["energy"]["single"] == 0.25
    assert card["_seen_on"] == "2026-09-12"


async def test_transient_failures_are_retried_and_permanent_ones_are_not(
    tmp_path: Path,
) -> None:
    good = _card_fetch("september 2026")
    attempts = 0

    async def flaky(session: Any, contract: str, region: str) -> SupplierSnapshot:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ExtractorError(f"network error fetching {CARD_URL}: reset")
        return await good(session, contract, region)

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    summary = await ac.archive(
        tmp_path, extractors=[_extractor(flaky)], now=NOW, sleep=sleep
    )
    assert summary.stored == 1
    assert slept == [10, 30]

    async def gone(*_args: Any) -> SupplierSnapshot:
        raise ExtractorError(f"HTTP 404 fetching {CARD_URL}")

    slept.clear()
    summary = await ac.archive(
        tmp_path, extractors=[_extractor(gone, sid="beta")], now=NOW, sleep=sleep
    )
    assert summary.stored == 0
    assert slept == []
    assert summary.failed == [
        f"beta/acme_fix/wallonia: ExtractorError: HTTP 404 fetching {CARD_URL}"
    ]


async def test_a_live_card_short_of_an_area_is_kept(tmp_path: Path) -> None:
    """``fetch`` refuses a live card whose network table lacks an area, since
    the integration would price an entry on it with no network figures, yet
    it is the card of its month: the archive keeps it as read, where Ecofix's
    card would otherwise be lost, Ecofix keeping no archive of its own."""
    good = _card_fetch("september 2026")

    async def short(session: Any, contract: str, region: str) -> SupplierSnapshot:
        card = await good(session, contract, region)
        require_every_area("Acme", card, (*card.dsos, "resa"))
        return card

    summary = await ac.archive(
        tmp_path, extractors=[_extractor(short)], now=NOW, sleep=_no_sleep
    )
    assert summary.stored == 1
    assert summary.failed == []
    row = json.loads(
        (tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json").read_text()
    )
    assert "resa" not in row["dsos"] and row["dsos"]


async def test_backfill_mirrors_the_supplier_archive_for_months_not_held(
    tmp_path: Path,
) -> None:
    """A supplier with an archive is asked for each closed month the branch
    lacks; a month it answers None for or still flags provisional stays
    absent, a month already on disk is not asked again, and a supplier
    without an archive is not asked at all."""
    asked: list[date] = []
    settled = {(2026, 7): 0.21, (2026, 6): 0.22}

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        if (month.year, month.month) == (2026, 8):
            snap = make_snapshot(
                supplier="acme", contract=contract, publication_label="augustus 2026"
            )
            return replace(snap, provisional=True)
        price = settled.get((month.year, month.month))
        if price is None:
            return None
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=price),
            publication_label=f"{month:%Y-%m}",
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_card_fetch("september 2026"),
        fetch_for_month=fetch_for_month,
    )
    without = _extractor(_card_fetch("september 2026"), sid="beta")
    summary = await ac.archive(
        tmp_path,
        extractors=[extractor, without],
        backfill_months=4,
        now=NOW,
        sleep=_no_sleep,
    )
    assert (summary.stored, summary.backfilled, summary.absent) == (2, 2, 2)
    assert asked == [
        date(2026, 8, 1),
        date(2026, 7, 1),
        date(2026, 6, 1),
        date(2026, 5, 1),
    ]
    july = json.loads(
        (tmp_path / "cards/acme/acme_fix/wallonia/2026-07.json").read_text()
    )
    assert july["_via"] == "archive"
    assert july["energy"]["single"] == 0.21
    assert (tmp_path / "cards/acme/acme_fix/wallonia/2026-06.json").exists()
    assert not (tmp_path / "cards/acme/acme_fix/wallonia/2026-08.json").exists()
    assert not (tmp_path / "cards/acme/acme_fix/wallonia/2026-05.json").exists()
    assert not (tmp_path / "cards/beta/acme_fix/wallonia/2026-08.json").exists()
    live = json.loads(
        (tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json").read_text()
    )
    assert live["_via"] == "live"
    # A second run asks only for the months still missing.
    asked.clear()
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=4, now=NOW, sleep=_no_sleep
    )
    assert asked == [date(2026, 8, 1), date(2026, 5, 1)]
    assert (summary.backfilled, summary.absent) == (0, 2)


async def test_backfill_asks_a_supplier_archive_only_for_the_months_it_covers(
    tmp_path: Path,
) -> None:
    """A supplier archive covering a contract from some month on only
    (``archive_covers``: TotalEnergies keeps each product's cards from its
    own first month) is asked for those months alone, and a row it filed for
    a month it no longer covers is not replayed off it."""
    asked: list[date] = []
    covered = [date(2026, 7, 1)]

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.2),
            publication_label=f"{month:%Y-%m}",
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_card_fetch("september 2026"),
        fetch_for_month=fetch_for_month,
        archive_covers=lambda _contract, _region, month: month >= covered[0],
    )
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=4, now=NOW, sleep=_no_sleep
    )
    assert asked == [date(2026, 8, 1), date(2026, 7, 1)]
    assert (summary.backfilled, summary.absent) == (2, 0)

    covered[0] = date(2026, 8, 1)
    asked.clear()
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep, reparse=True
    )
    assert asked == [date(2026, 8, 1)]
    assert [line.split(": ")[:2] for line in summary.unreplayable] == [
        ["acme/acme_fix/wallonia/2026-07", "supplier has no archive now"]
    ]


def _indexed_card(contract: str, label: str, price: float) -> SupplierSnapshot:
    return make_snapshot(
        supplier="acme",
        contract=contract,
        energy=VariableRates(current=price, month_indexed=True),
        publication_label=label,
        source_url=CARD_URL,
    )


async def test_a_live_row_on_a_month_indexed_card_is_settled_once_closed(
    tmp_path: Path,
) -> None:
    """A card indexed on its own month prints last month's index while it
    runs, and the supplier settles the month on the card after it. The walk
    caught September 2026 live on every such card and the backfill never asked
    for a month it held, so the archive served every installation the printed
    estimate for good: Eneco Flex 0,1761 where it settled 0,2079. Such a row is
    re-asked until the supplier's own path answers settled, then replaced;
    a row on a card no month index moves is left alone, and so is every row of
    a supplier whose month does not settle on the next card: asking it again
    would only fetch the card the row already holds."""
    answers: dict[str, SupplierSnapshot | None] = {}
    asked: list[tuple[str, date]] = []

    async def fetch_for_month(
        _session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append((contract, month))
        return answers.get(contract)

    def live(contract: str, label: str, price: float) -> Fetch:
        async def fetch(_session: Any, c: str, _region: str) -> SupplierSnapshot:
            await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
            if c == "acme_fix":
                return make_snapshot(
                    supplier="acme",
                    contract=c,
                    energy=FixedRates(single=0.2),
                    publication_label=label,
                    source_url=CARD_URL,
                )
            return _indexed_card(c, label, price)

        return fetch

    def extractor(fetch: Fetch, settles: bool = True) -> SupplierExtractor:
        return SupplierExtractor(
            id="acme",
            label="Acme",
            contracts=tuple(
                Contract(
                    id=c, label=c, kind="variable", regions=frozenset({"wallonia"})
                )
                for c in ("acme_flex", "acme_fix")
            ),
            fetch=fetch,
            fetch_for_month=fetch_for_month,
            settles_on_next_card=settles,
        )

    row = tmp_path / "cards/acme/acme_flex/wallonia/2026-08.json"
    await ac.archive(
        tmp_path,
        extractors=[extractor(live("acme_flex", "augustus 2026", 0.1761))],
        now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    assert json.loads(row.read_text())["_via"] == "live"

    # A supplier whose cards do not settle on the next one is not asked.
    summary = await ac.archive(
        tmp_path,
        extractors=[extractor(live("acme_flex", "september 2026", 0.2079), False)],
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
    )
    assert asked == []
    assert json.loads(row.read_text())["energy"]["current"] == 0.1761

    # The next card is not out: the live row stays, and is not "absent".
    answers["acme_flex"] = replace(
        _indexed_card("acme_flex", "augustus 2026", 0.1761), provisional=True
    )
    september = extractor(live("acme_flex", "september 2026", 0.2079))
    summary = await ac.archive(
        tmp_path, extractors=[september], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert (summary.settled, summary.absent) == (0, 0)
    assert json.loads(row.read_text())["energy"]["current"] == 0.1761
    assert ("acme_flex", date(2026, 8, 1)) in asked
    assert ("acme_fix", date(2026, 8, 1)) not in asked

    answers["acme_flex"] = _indexed_card("acme_flex", "augustus 2026", 0.2079)
    summary = await ac.archive(
        tmp_path, extractors=[september], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert summary.settled == 1
    settled = json.loads(row.read_text())
    assert (settled["_via"], settled["energy"]["current"]) == ("archive", 0.2079)

    # Settled, it is not asked again, and a supplier still serving the card
    # it printed does not write the estimate back over it.
    asked.clear()
    still_august = extractor(live("acme_flex", "augustus 2026", 0.1761))
    summary = await ac.archive(
        tmp_path, extractors=[still_august], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert ("acme_flex", date(2026, 8, 1)) not in asked
    assert json.loads(row.read_text())["energy"]["current"] == 0.2079


@pytest.mark.parametrize("own_archive", [True, False])
async def test_a_supplier_settling_in_place_keeps_the_card_it_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_archive: bool
) -> None:
    """Luminus's own archive serves a month without its new-customer campaign
    and kept serving a first edition after the live card was corrected, so
    its answer must never replace a card caught live. Such a supplier settles
    the row it holds: only the month-indexed rates move, to the index the
    next card names, and the campaign, the sources and the capture day stay.
    A settled row is not asked again, and a replay after a parser change puts
    the index back on the re-parsed card. TotalEnergies settles the rows the
    walk caught the same way."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.providers._settle import (
        settled_energy,
    )

    asked: list[str] = []
    serving = ["august"]

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        # A replay runs on the day the row was caught.
        august = serving[0] == "august" or dt_util.now().month == 8
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=VariableRates(
                current=0.1761 if august else 0.25,
                formula_factor=1.0,
                formula_base=0.0,
                month_indexed=True,
            ),
            publication_label="augustus 2026" if august else "september 2026",
            source_url=CARD_URL,
            welcome_credit_kwh=675.0,
        )

    async def fetch_for_month(*_a: object) -> SupplierSnapshot | None:
        asked.append("archive")
        return None

    async def settle_month(
        _session: Any, _contract: str, _region: str, month: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        asked.append(f"settle {month:%Y-%m}")
        return replace(held, energy=settled_energy(held.energy, 0.2079))

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_flex",
                label="Flex",
                kind="variable",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        fetch_for_month=fetch_for_month if own_archive else None,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    row = tmp_path / "cards/acme/acme_flex/wallonia/2026-08.json"
    await ac.archive(
        tmp_path,
        extractors=[extractor],
        now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    caught = json.loads(row.read_text())
    serving[0] = "september"
    asked.clear()
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert asked == ["settle 2026-08"]
    assert summary.settled == 1
    settled = json.loads(row.read_text())
    assert settled["_via"] == "live"
    assert settled["energy"]["current"] == pytest.approx(0.2079)
    assert settled["energy"]["index_realised"] == pytest.approx(0.2079)
    assert settled["welcome_credit_kwh"] == 675.0
    assert settled["_sources"] == caught["_sources"]
    assert settled["_seen_on"] == caught["_seen_on"] == "2026-08-20"

    asked.clear()
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert asked == []

    # The address serving the closed month's card again must not write the
    # estimate it prints back over the settled row, which is still live.
    serving[0] = "august"
    await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert json.loads(row.read_text()) == settled
    serving[0] = "september"

    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep
    )
    assert summary.unreplayable == []
    replayed = json.loads(row.read_text())
    assert replayed["energy"]["current"] == pytest.approx(0.2079)
    assert replayed["energy"]["index_realised"] == pytest.approx(0.2079)
    assert replayed["publication_label"] == "augustus 2026"


async def test_a_row_settled_in_place_is_settled_on_the_current_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backfill settles a held row in place before the replay of the same
    run, and wrote it at the current schema on the parse an older parser had
    made: TotalEnergies' November rows, read under the old contribution rule,
    would settle on the old base, and a replay stopped at its deadline before
    them left that for good. Under a parser the archive has not replayed yet,
    the row is read again first and settled on that."""
    from freezegun import freeze_time
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.providers._settle import (
        settled_energy,
    )

    base = [0.0]
    serving = ["august"]

    def card(contract: str) -> SupplierSnapshot:
        # A replay runs on the day the row was caught.
        august = serving[0] == "august" or dt_util.now().month == 8
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=VariableRates(
                current=0.1761 if august else 0.25,
                formula_factor=1.0,
                formula_base=base[0],
                month_indexed=True,
            ),
            publication_label="augustus 2026" if august else "september 2026",
            source_url=CARD_URL,
        )

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        return card(contract)

    async def settle_month(
        _session: Any,
        _contract: str,
        _region: str,
        _month: date,
        held: SupplierSnapshot,
    ) -> SupplierSnapshot:
        return replace(held, energy=settled_energy(held.energy, 0.2079))

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_flex",
                label="Flex",
                kind="variable",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    row = tmp_path / "cards/acme/acme_flex/wallonia/2026-08.json"
    await ac.archive(
        tmp_path,
        extractors=[extractor],
        now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    assert json.loads(row.read_text())["energy"]["formula_base"] == 0.0
    # A parser that reads the August card's base otherwise, and a replay
    # stopped at its deadline before its first row.
    base[0] = 0.0125
    serving[0] = "september"
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        tmp_path,
        extractors=[extractor],
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
        replay_deadline=0.0,
        clock=lambda: 1.0,
    )
    assert summary.settled == 1
    assert summary.stopped == (0, 2)
    with freeze_time("2026-08-20T12:00:00+02:00"):
        current = card("acme_flex").energy
    expected = settled_energy(current, 0.2079)
    assert isinstance(expected, VariableRates)
    settled = json.loads(row.read_text())["energy"]
    assert settled["formula_base"] == expected.formula_base == 0.0125
    assert settled["current"] == pytest.approx(expected.current)
    assert settled["index_realised"] == pytest.approx(0.2079)
    assert (tmp_path / "parser.txt").read_text() == "digest-a\n"


async def test_a_held_row_that_no_longer_replays_is_left_unsettled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A held row the current parser no longer reads is not settled on the
    old parse, and the run says why: the replay that would report it may
    stop at its deadline before reaching it."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.providers._settle import (
        settled_energy,
    )

    broken = [False]
    asked: list[str] = []

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        august = not broken[0] or dt_util.now().month == 8
        if broken[0] and august:
            raise ExtractorError("the August layout no longer reads")
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=VariableRates(
                current=0.1761 if august else 0.25,
                formula_factor=1.0,
                formula_base=0.0,
                month_indexed=True,
            ),
            publication_label="augustus 2026" if august else "september 2026",
            source_url=CARD_URL,
        )

    async def settle_month(
        _session: Any,
        _contract: str,
        _region: str,
        _month: date,
        held: SupplierSnapshot,
    ) -> SupplierSnapshot:
        asked.append("settle")
        return replace(held, energy=settled_energy(held.energy, 0.2079))

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_flex",
                label="Flex",
                kind="variable",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    row = tmp_path / "cards/acme/acme_flex/wallonia/2026-08.json"
    await ac.archive(
        tmp_path,
        extractors=[extractor],
        now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    caught = row.read_text()
    broken[0] = True
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    capsys.readouterr()
    summary = await ac.archive(
        tmp_path,
        extractors=[extractor],
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
        replay_deadline=0.0,
        clock=lambda: 1.0,
    )
    log = capsys.readouterr().out
    assert asked == []
    assert (summary.settled, summary.absent, summary.failed) == (0, 0, [])
    assert row.read_text() == caught
    assert (
        "not settled in place, it does not replay: acme/acme_flex/wallonia/"
        "2026-08: ExtractorError: the August layout no longer reads"
    ) in log


async def test_a_row_settled_on_its_energy_alone_is_asked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bolt's September 2026 variable rows settled their energy on the third
    quarter's table while their feed-in figures stayed the second quarter's,
    and the backfill counted them settled: 3,40 c/kWh credited for good where
    6,21 settled. The figures per register are a leg of their own, asked
    again until they settle, and a replay keeps them once they have."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.providers._settle import (
        settled_registers,
        settled_spp_registers,
    )

    asked: list[str] = []
    feed_in: dict[str, float] = {}

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=VariableRates(
                current=0.1418,
                formula_factor=1.0,
                formula_base=0.0,
                quarter_indexed=True,
            ),
            injection=InjectionRates(
                current=0.0340,
                factor=0.94,
                base=-0.01133,
                slot_indexed=True,
                spp_redistributed=True,
            ),
            publication_label=(
                "augustus 2026" if dt_util.now().month == 8 else "september 2026"
            ),
            source_url=CARD_URL,
        )

    async def settle_month(
        _session: Any, _contract: str, _region: str, month: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        asked.append(f"settle {month:%Y-%m}")
        assert isinstance(held.energy, VariableRates) and held.injection is not None
        energy = settled_registers(held.energy, {"current": 0.19})
        assert energy is not None
        return replace(
            held,
            energy=energy,
            injection=settled_spp_registers(held.injection, feed_in),
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_flex",
                label="Flex",
                kind="variable",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    row = tmp_path / "cards/acme/acme_flex/wallonia/2026-08.json"
    with monkeypatch.context() as clock:
        clock.setattr(dt_util, "now", lambda *_a: datetime(2026, 8, 20, tzinfo=UTC))
        await ac.archive(
            tmp_path,
            extractors=[extractor],
            now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
            sleep=_no_sleep,
        )
    # The next card's feed-in rows do not read: the energy settles alone.
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    held = json.loads(row.read_text())
    assert held["energy"]["index_realised"] == pytest.approx(0.19)
    assert held["injection"]["current"] == pytest.approx(0.0340)

    asked.clear()
    feed_in["current"] = 0.07809
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert asked == ["settle 2026-08"]
    assert summary.settled == 1
    settled = json.loads(row.read_text())
    assert settled["injection"]["current"] == pytest.approx(0.94 * 0.07809 - 0.01133)
    assert settled["injection"]["spp_settled"] is True

    asked.clear()
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert asked == []

    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    replayed = json.loads(row.read_text())
    assert replayed["injection"]["current"] == pytest.approx(
        settled["injection"]["current"]
    )
    assert replayed["injection"]["spp_settled"] is True


async def test_a_quarter_indexed_row_settles_in_place_on_every_register(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bolt's variable cards bill the delivery quarter on an index per meter
    register and CWaPE band, which the next quarter's card prints, and its
    variable folder addresses no card by month: the row the walk caught is
    settled in place, every rate on its own index. Settled, it is not asked
    again, and a replay after a parser change rebuilds each rate, not the
    single meter's alone."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.providers._settle import (
        settled_registers,
    )

    asked: list[str] = []
    indices = {
        "current": 0.19,
        "peak": 0.2,
        "offpeak": 0.18,
        "exclusive_night": 0.18,
        "impact_eco": 0.14,
    }

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=VariableRates(
                current=0.1418,
                peak=0.1515,
                offpeak=0.134,
                exclusive_night=0.134,
                impact_eco=0.0991,
                formula_factor=1.0,
                formula_base=0.0,
                quarter_indexed=True,
            ),
            publication_label=(
                "augustus 2026" if dt_util.now().month == 8 else "september 2026"
            ),
            source_url=CARD_URL,
        )

    async def settle_month(
        _session: Any, _contract: str, _region: str, month: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        asked.append(f"settle {month:%Y-%m}")
        assert isinstance(held.energy, VariableRates)
        energy = settled_registers(held.energy, indices)
        assert energy is not None
        return replace(held, energy=energy)

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_flex",
                label="Flex",
                kind="variable",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    row = tmp_path / "cards/acme/acme_flex/wallonia/2026-08.json"
    with monkeypatch.context() as clock:
        clock.setattr(dt_util, "now", lambda *_a: datetime(2026, 8, 20, tzinfo=UTC))
        await ac.archive(
            tmp_path,
            extractors=[extractor],
            now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
            sleep=_no_sleep,
        )
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert asked == ["settle 2026-08"]
    assert summary.settled == 1
    settled = json.loads(row.read_text())
    assert {field: settled["energy"][field] for field in indices} == pytest.approx(
        indices
    )
    assert settled["energy"]["index_realised"] == pytest.approx(0.19)

    asked.clear()
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert asked == []

    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep
    )
    assert summary.unreplayable == []
    replayed = json.loads(row.read_text())
    assert replayed["publication_label"] == "augustus 2026"
    assert {field: replayed["energy"][field] for field in indices} == pytest.approx(
        indices
    )
    assert replayed["energy"]["index_realised"] == pytest.approx(0.19)


async def test_a_month_the_supplier_settles_nothing_for_is_not_counted_settled(
    tmp_path: Path,
) -> None:
    """Luminus hands a held row back as it is on a next card naming another
    month. The row still waits, so it is asked every day, and every day the
    run reported it settled."""
    asked: list[str] = []
    serving = ["augustus 2026"]

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        return _indexed_card(contract, serving[0], 0.1761)

    async def settle_month(
        _session: Any, _contract: str, _region: str, month: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        asked.append(f"settle {month:%Y-%m}")
        return held

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_flex",
                label="Flex",
                kind="variable",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    await ac.archive(
        tmp_path,
        extractors=[extractor],
        now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    row = tmp_path / "cards/acme/acme_flex/wallonia/2026-08.json"
    caught = row.read_bytes()
    serving[0] = "september 2026"
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert asked == ["settle 2026-08"]
    assert summary.settled == 0
    assert summary.unchanged == 1
    assert row.read_bytes() == caught


@pytest.mark.parametrize("own_archive", [False, True])
async def test_only_last_month_settles_on_a_live_next_card(
    tmp_path: Path, own_archive: bool
) -> None:
    """A supplier settling in place whose archive does not cover the month
    (TotalEnergies, before its kept cards were read) settles it on the live
    card alone, the next card of last month alone. Asked about an older row it
    handed it back and logged that it never would settle, which the daily run
    printed again every day. A supplier with an archive of its own (Luminus,
    TotalEnergies now) can still settle an older month and is still asked."""
    asked: list[str] = []
    serving = ["juli 2026"]

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        return _indexed_card(contract, serving[0], 0.1761)

    async def fetch_for_month(
        _session: Any, _contract: str, _region: str, _month: date
    ) -> SupplierSnapshot | None:
        return None

    async def settle_month(
        _session: Any, _contract: str, _region: str, month: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        asked.append(f"{month:%Y-%m}")
        return held

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_flex",
                label="Flex",
                kind="variable",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        fetch_for_month=fetch_for_month if own_archive else None,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    for month, label in ((7, "juli 2026"), (8, "augustus 2026")):
        serving[0] = label
        await ac.archive(
            tmp_path,
            extractors=[extractor],
            now=datetime(2026, month, 20, 6, 0, tzinfo=UTC),
            sleep=_no_sleep,
        )
    serving[0] = "september 2026"
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=2, now=NOW, sleep=_no_sleep
    )
    assert asked == (["2026-08", "2026-07"] if own_archive else ["2026-08"])


# What the job works out for a quarter no card prints, as the test below hands
# it over: the third quarter's, which its card does print.
_WORKED = ac.bolt_quarter.QuarterIndices(
    {
        "current": 0.13936,
        "peak": 0.14778,
        "offpeak": 0.13212,
        "exclusive_night": 0.13212,
        "impact_eco": 0.10242,
        "impact_medium": 0.15331,
        "impact_pic": 0.18089,
    },
    {
        "current": 0.07809,
        "peak": 0.09666,
        "offpeak": 0.03137,
        "impact_eco": 0.05897,
        "impact_medium": 0.10962,
        "impact_pic": 0.12838,
    },
)


class _BoltQuarter:
    """Bolt's Online card over a new year, archived day by day: October's card
    under each month's name, then whatever ``january`` is."""

    def __init__(
        self, out: Path, freezer: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.out, self.freezer = out, freezer
        self.october = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
        self.january = fixture_text("bolt_online_jan_2027.pdf", layout=True)
        self.january_from = date(2027, 1, 1)
        self.work_out = AsyncMock(return_value=_WORKED)
        monkeypatch.setattr(ac.bolt_quarter, "work_out", self.work_out)
        monkeypatch.setattr(ac.bolt_quarter.bolt, "_fetch_pdf_text", self._card)
        bolt = ac.bolt_quarter.bolt.EXTRACTOR
        online = [c for c in bolt.contracts if c.id == "bolt_online"]
        self.extractor = replace(bolt, contracts=tuple(online))

    async def _card(self, *_asked: Any) -> tuple[str, str]:
        today = date.today()
        if today >= self.january_from:
            return CARD_URL, self.january
        month = {10: "Octobre", 11: "Novembre", 12: "Décembre"}[today.month]
        return CARD_URL, self.october.replace("Octobre 2026", f"{month} 2026")

    async def run(self, day: str, sleep: Any = _no_sleep) -> Any:
        self.freezer.move_to(f"{day}T06:41:00+01:00")
        return await ac.archive(
            self.out,
            extractors=[self.extractor],
            backfill_months=12,
            now=datetime.now(UTC),
            sleep=sleep,
        )

    async def live(self) -> None:
        for day in ("2026-10-20", "2026-11-20", "2026-12-20", "2026-12-31"):
            await self.run(day)
        assert self.rows() == {
            f"{region}/2026-{month}"
            for region in ("brussels", "flanders", "wallonia")
            for month in (10, 11, 12)
        }

    def path(self, row: str) -> Path:
        return self.out / f"cards/bolt/bolt_online/{row}.json"

    def rows(self) -> set[str]:
        return {
            f"{path.parent.name}/{path.stem}"
            for path in (self.out / "cards/bolt/bolt_online").glob("*/2026-*.json")
        }

    def held(self) -> dict[str, bytes]:
        return {row: self.path(row).read_bytes() for row in self.rows()}

    def row(self, row: str) -> dict[str, Any]:
        held: dict[str, Any] = json.loads(self.path(row).read_text())
        return held


@pytest.fixture
def bolt_quarter(
    tmp_path: Path, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> _BoltQuarter:
    return _BoltQuarter(tmp_path, freezer, monkeypatch)


async def test_a_bolt_quarter_its_next_card_prints_no_indices_of_is_worked_out(
    bolt_quarter: _BoltQuarter,
) -> None:
    """The January 2027 card prints no index table, so nothing settled the
    fourth quarter of 2026 and a home with no day-ahead source was billed it
    at the third one's. Every month of it is settled on the first run that
    reads that card, not December alone, and each row says its figures were
    worked out. Before, no run works anything out, and after, none again."""
    await bolt_quarter.live()
    before = {row: bolt_quarter.row(row) for row in bolt_quarter.rows()}
    bolt_quarter.work_out.assert_not_called()

    summary = await bolt_quarter.run("2027-01-01")
    assert summary.settled == 9
    assert [call.args[1] for call in bolt_quarter.work_out.await_args_list] == [
        date(2026, 10, 1)
    ]
    for name, old in before.items():
        row = bolt_quarter.row(name)
        assert row["_worked_out"] == "Q4 2026"
        assert row["energy"]["index_realised"] == pytest.approx(0.13936)
        factor, base = (row["energy"][f"formula_{f}"] for f in ("factor", "base"))
        for register, index in _WORKED.energy.items():
            assert row["energy"][register] == pytest.approx(factor * index + base)
        assert row["injection"]["spp_settled"] is True
        # The rest of the row is the card as it was caught.
        kept = {k for k in old if k not in ("_cached_at", "energy", "injection")}
        assert {k: row[k] for k in kept} == {k: old[k] for k in kept}

    settled = bolt_quarter.held()
    for day in ("2027-01-01", "2027-01-02", "2027-03-31", "2027-04-01"):
        assert (await bolt_quarter.run(day)).settled == 0
    assert bolt_quarter.held() == settled
    assert bolt_quarter.work_out.await_count == 1


async def test_a_bolt_quarter_is_not_worked_out_while_it_runs(
    bolt_quarter: _BoltQuarter,
) -> None:
    """Bolt can link January's card before the new year, and the day-ahead of
    31 December is out the day before: October and November wait all the same,
    for the month that closes the quarter to settle with them."""
    await bolt_quarter.live()
    held = bolt_quarter.held()
    bolt_quarter.january_from = date(2026, 12, 31)
    assert (await bolt_quarter.run("2026-12-31")).settled == 0
    assert bolt_quarter.held() == held
    bolt_quarter.work_out.assert_not_called()
    assert (await bolt_quarter.run("2027-01-01")).settled == 9


async def test_a_quarter_that_cannot_be_worked_out_leaves_its_rows(
    bolt_quarter: _BoltQuarter, capsys: pytest.CaptureFixture[str]
) -> None:
    """A day-ahead or a profile that failed or is short costs the run nothing
    else, is asked once for every row of the quarter, and is asked again the
    day after."""
    await bolt_quarter.live()
    held = bolt_quarter.held()
    bolt_quarter.work_out.side_effect = ValueError("the day-ahead lacks 4")
    summary = await bolt_quarter.run("2027-01-01")
    assert bolt_quarter.held() == held
    assert (summary.settled, summary.given_up) == (0, [])
    assert not any("2026-" in line for line in summary.failed)
    assert "Q4 2026 could not be worked out" in capsys.readouterr().out
    assert bolt_quarter.work_out.await_count == 1

    bolt_quarter.work_out.side_effect = None
    assert (await bolt_quarter.run("2027-01-02")).settled == 9


@pytest.mark.parametrize("single", ["139,36", "139,37"])
async def test_indices_a_bolt_card_prints_go_over_the_ones_worked_out(
    bolt_quarter: _BoltQuarter, single: str
) -> None:
    """A card with the table coming out later in the quarter settles the rows
    on it, whether or not a figure moves, and they no longer say otherwise. A
    quarter's card with a table is never worked out."""
    await bolt_quarter.live()
    await bolt_quarter.run("2027-01-01")
    printed = bolt_quarter.october.replace("Octobre 2026", "Janvier 2027")
    printed = printed.replace("Belpex Q3 2026", "Belpex Q4 2026")
    bolt_quarter.january = printed.replace("139,36", single)
    summary = await bolt_quarter.run("2027-01-20")
    assert summary.settled == 9
    for name in bolt_quarter.rows():
        row = bolt_quarter.row(name)
        assert "_worked_out" not in row
        index = float(single.replace(",", ".")) / 1000.0
        assert row["energy"]["index_realised"] == pytest.approx(index)
    assert bolt_quarter.work_out.await_count == 1


async def test_a_replay_keeps_what_a_quarter_was_worked_out_at(
    bolt_quarter: _BoltQuarter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row is read again under a new parser before it is settled, and after:
    neither the indices nor the mark goes with the parse."""
    await bolt_quarter.live()
    await bolt_quarter.run("2027-01-01")
    settled = {row: bolt_quarter.row(row) for row in bolt_quarter.rows()}
    monkeypatch.setattr(ac, "_parser_digest", lambda: "another parser")
    summary = await bolt_quarter.run("2027-01-02")
    assert summary.unreplayable == []
    assert summary.replayed >= 9
    for name, old in settled.items():
        row = bolt_quarter.row(name)
        assert row["_worked_out"] == "Q4 2026"
        for leg in ("energy", "injection"):
            assert row[leg] == pytest.approx(old[leg])


async def test_a_new_parser_and_a_new_quarter_on_one_day_settle_the_rows(
    bolt_quarter: _BoltQuarter, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bolt_quarter.live()
    monkeypatch.setattr(ac, "_parser_digest", lambda: "another parser")
    await bolt_quarter.run("2027-01-01")
    assert {
        bolt_quarter.row(row).get("_worked_out") for row in bolt_quarter.rows()
    } == {"Q4 2026"}


async def test_a_month_settled_on_one_leg_keeps_that_leg(tmp_path: Path) -> None:
    """TotalEnergies' feed-in card can lag its tariff card, and the month then
    settles its energy alone and stays provisional. Dropped as provisional,
    that settle was lost for good once the next card stopped being the live
    one, when TotalEnergies hands the held row back as it is."""
    from custom_components.be_electricity_prices.providers._settle import (
        settled_energy,
    )

    serving = ["augustus 2026"]
    feed_in = ["lagging"]

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        return replace(
            _indexed_card(contract, serving[0], 0.1761),
            injection=InjectionRates(current=0.05, month_indexed=True),
        )

    async def settle_month(
        _session: Any, _contract: str, _region: str, month: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        if feed_in[0] == "gone":
            return held
        if feed_in[0] == "not out":
            return replace(held, provisional=True)
        return replace(
            held, energy=settled_energy(held.energy, 0.2079), provisional=True
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_flex",
                label="Flex",
                kind="variable",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    await ac.archive(
        tmp_path,
        extractors=[extractor],
        now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    row = tmp_path / "cards/acme/acme_flex/wallonia/2026-08.json"
    serving[0] = "september 2026"
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert summary.settled == 1
    partial = json.loads(row.read_text())
    assert partial["energy"]["index_realised"] == pytest.approx(0.2079)
    assert partial["injection"].get("index_realised") is None
    assert "_provisional" not in partial

    # The address serving the closed month's card again must not write the
    # estimate it prints back over the leg that settled.
    serving[0] = "augustus 2026"
    await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert json.loads(row.read_text()) == partial
    serving[0] = "september 2026"

    # Still waiting on its feed-in, the row is asked again; handed back as it
    # is, it keeps the leg that settled, and handed back provisional, its
    # next card not out, it is not counted at all.
    feed_in[0] = "gone"
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert summary.settled == 0
    assert summary.unchanged == 2
    assert json.loads(row.read_text()) == partial
    feed_in[0] = "not out"
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert summary.settled == 0
    assert summary.unchanged == 1
    assert json.loads(row.read_text()) == partial


async def test_a_month_settled_on_its_feed_in_alone_keeps_it(tmp_path: Path) -> None:
    """TotalEnergies' fixed cards carry a month-indexed feed-in on a fixed
    tariff, so the month settles its injection leg and nothing else. A row
    that settled only that leg has to count as settled too, or the address
    serving the closed month's card again writes its estimate back over it."""
    from custom_components.be_electricity_prices.providers._settle import (
        settled_injection,
    )

    serving = ["augustus 2026"]

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await fetch_text(_Session({CARD_URL: "card"}), CARD_URL)  # type: ignore[arg-type]
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.25),
            injection=InjectionRates(
                current=0.05, month_indexed=True, factor=0.9, base=-0.01
            ),
            publication_label=serving[0],
            source_url=CARD_URL,
        )

    async def settle_month(
        _session: Any, _contract: str, _region: str, month: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        assert held.injection is not None
        return replace(held, injection=settled_injection(held.injection, 0.1))

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        settles_on_next_card=True,
        settle_month=settle_month,
    )
    await ac.archive(
        tmp_path,
        extractors=[extractor],
        now=datetime(2026, 8, 20, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-08.json"
    serving[0] = "september 2026"
    summary = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    assert summary.settled == 1
    settled = json.loads(row.read_text())
    assert settled["injection"]["index_realised"] == pytest.approx(0.1)

    serving[0] = "augustus 2026"
    await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert json.loads(row.read_text()) == settled


async def test_a_backfill_stops_at_the_retention(tmp_path: Path) -> None:
    """A month past --keep-months would be stored only to be pruned at the
    end of the run, and its PDFs uploaded only for the workflow to delete
    their release: the backfill never asks for it."""
    asked: list[date] = []

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        return make_snapshot(
            supplier="acme", contract=contract, publication_label=f"{month:%Y-%m}"
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_card_fetch("september 2026"),
        fetch_for_month=fetch_for_month,
    )
    summary = await ac.archive(
        tmp_path,
        extractors=[extractor],
        keep_months=2,
        backfill_months=4,
        now=NOW,
        sleep=_no_sleep,
    )
    assert asked == [date(2026, 8, 1), date(2026, 7, 1)]
    assert summary.backfilled == 2
    assert (tmp_path / "cards/acme/acme_fix/wallonia/2026-07.json").exists()


class _PdfResponse:
    status = 200
    content_length = None
    history = ()

    def __init__(self, payload: bytes) -> None:
        self.content = FakeBody(payload)

    async def __aenter__(self) -> _PdfResponse:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _PdfSession:
    """Just enough of aiohttp for the PDF readers: one payload per URL."""

    def __init__(self, pdfs: dict[str, bytes]) -> None:
        self.pdfs = pdfs

    def get(self, url: str, **_kw: Any) -> _PdfResponse:
        return _PdfResponse(self.pdfs[url])


PDF_URL = "https://acme.test/card.pdf"


def _pdf_fetch(
    session: _PdfSession,
    renders: list[bytes],
    variant: list[str] | None = None,
    lead: str = "",
) -> Fetch:
    """A fetch that reads its card through the PDF reader seam, the way the
    real extractors do, with a renderer that counts what it rendered. The
    reader variant is ``variant[0]`` at call time, plain if none is given,
    and the text read starts with ``lead``."""

    def render(payload: bytes) -> str:
        renders.append(payload)
        return f"{lead}card text for {payload.decode()}"

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        # The canned session while it holds the card; once the test empties
        # it, or in a replay, the session handed in, which serves the kept copy.
        replaying = isinstance(_session, ac._ReplaySession)
        reader = session if PDF_URL in session.pdfs and not replaying else _session
        text = await _pdf._pdf_text(
            reader,  # type: ignore[arg-type]
            PDF_URL,
            variant=variant[0] if variant else "plain",
            timeout=5,
            render=render,
        )
        price = 0.2 if "v1" in text else 0.3
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=price),
            publication_label="september 2026",
            source_url=PDF_URL,
        )

    return fetch


async def test_an_unchanged_card_is_kept_once_and_never_rendered_again(
    tmp_path: Path,
) -> None:
    """The bytes' digest decides: the first run renders the card and writes
    it under the PDF directory for upload; a later run with the same bytes
    serves the stored text and renders nothing. The PDF is offered again
    until the manifest says it was uploaded, and a changed card is a new
    digest, rendered and kept afresh."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []
    extractor = _extractor(_pdf_fetch(session, renders))
    summary = await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    assert (summary.rendered, summary.unrendered, summary.pdfs_saved) == (1, 0, 1)
    digest = hashlib.sha256(b"%PDF v1").hexdigest()
    assert (pdfs / f"electricity-2026-09/{digest}.pdf").read_bytes() == b"%PDF v1"
    card = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    [source] = card["_sources"]
    assert source["pdf"] == digest
    assert source["variant"] == "plain"
    assert card["energy"]["single"] == 0.2

    # Same bytes the next day: nothing rendered, the text came from the
    # branch, the PDF is written again because nothing says it was uploaded.
    shutil.rmtree(pdfs)
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=NOW.replace(day=12),
        sleep=_no_sleep,
    )
    assert (summary.rendered, summary.unrendered, summary.pdfs_saved) == (0, 1, 1)
    assert (summary.stored, summary.unchanged) == (0, 1)
    assert renders == [b"%PDF v1"]

    # Once the manifest records the upload it is neither written nor rendered.
    (out / "pdfs.json").write_text(
        json.dumps({digest: f"electricity-2026-09/{digest}.pdf"})
    )
    shutil.rmtree(pdfs)
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=NOW.replace(day=13),
        sleep=_no_sleep,
    )
    assert (summary.rendered, summary.unrendered, summary.pdfs_saved) == (0, 1, 0)
    assert not pdfs.exists()

    # A corrected card is new bytes: rendered, kept, and the row rewritten.
    session.pdfs[PDF_URL] = b"%PDF v2"
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=NOW.replace(day=14),
        sleep=_no_sleep,
    )
    assert (summary.rendered, summary.pdfs_saved, summary.stored) == (1, 1, 1)
    digest2 = hashlib.sha256(b"%PDF v2").hexdigest()
    assert (pdfs / f"electricity-2026-09/{digest2}.pdf").exists()
    card = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert card["_sources"][0]["pdf"] == digest2
    assert card["energy"]["single"] == 0.3


# Half a surrogate pair, which pypdf reads off a font whose ToUnicode map
# names one and strict UTF-8 refuses.
_HALF_PAIR = "\ud83d"


async def test_a_card_reading_as_half_a_surrogate_pair_is_stored_as_read(
    tmp_path: Path,
) -> None:
    """Such a text raised out of the walk when it was stored: no row of any
    supplier and no stamp, every day the card was served. It is written and
    read back as it was read, so the next walk is served it and a replay
    parses the same string."""
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []
    extractor = _extractor(_pdf_fetch(session, renders, lead=_HALF_PAIR))
    first = await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert (first.stored, first.failed) == (1, [])
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json"
    [source] = json.loads(row.read_text())["_sources"]
    text = ac.read_text(tmp_path / source["text"])
    assert text == f"{_HALF_PAIR}card text for %PDF v1"
    assert (tmp_path / "parser.txt").exists()
    held = row.read_bytes()

    second = await ac.archive(
        tmp_path,
        extractors=[extractor],
        now=NOW.replace(day=12),
        sleep=_no_sleep,
        reparse=True,
    )
    assert (second.unchanged, second.failed) == (1, [])
    assert (second.replayed, second.reparsed, second.unreplayable) == (1, 0, [])
    assert renders == [b"%PDF v1"]
    assert row.read_bytes() == held


async def test_a_row_no_installation_can_read_fails_its_card_alone(
    tmp_path: Path,
) -> None:
    """A row is read as UTF-8 by every installation, so one quoting half a
    surrogate pair in a field is not written. That is its card's failure:
    the walk goes on to the next card, and the row held from before stays
    whole, in the walk and in a replay."""
    page = _Session({CARD_URL: "card text"})
    quoted: set[str] = set()
    price = [0.2]

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await fetch_text(page, CARD_URL)  # type: ignore[arg-type]
        label = "september 2026"
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=price[0]),
            publication_label=f"{label} {_HALF_PAIR}" if contract in quoted else label,
            source_url=CARD_URL,
        )

    extractor = _extractor(fetch, contracts=("acme_fix", "acme_var"))
    await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    fixed = tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json"
    held = fixed.read_bytes()

    quoted.add("acme_fix")
    price[0] = 0.3
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep, reparse=True
    )
    assert [line.split(": ")[:2] for line in summary.failed] == [
        ["acme/acme_fix/wallonia", "TypeError"]
    ]
    assert summary.stored == 1
    variable = tmp_path / "cards/acme/acme_var/wallonia/2026-09.json"
    assert json.loads(variable.read_text())["energy"]["single"] == 0.3
    assert [line.split(": ")[:2] for line in summary.unreplayable] == [
        ["acme/acme_fix/wallonia/2026-09", "TypeError"]
    ]
    assert summary.replayed == 1
    assert fixed.read_bytes() == held
    assert (tmp_path / "parser.txt").exists()


def test_a_row_that_cannot_be_encoded_leaves_the_held_file_whole(
    tmp_path: Path,
) -> None:
    """A source quoting half a surrogate pair passes Home Assistant's encoder
    and is refused by UTF-8 only. Encoded after the file was opened, it
    emptied the row held there."""
    snap = make_snapshot(supplier="acme", contract="acme_fix")
    args = ("acme", "acme_fix", "wallonia", "2026-09", snap)
    source = {"url": CARD_URL, "variant": "text", "text": "texts/a.txt"}
    assert ac._write_card(tmp_path, *args, [source], NOW, "live")
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json"
    held = row.read_bytes()
    quoting = {**source, "url": f"{CARD_URL}/{_HALF_PAIR}"}
    with pytest.raises(UnicodeEncodeError):
        ac._write_card(tmp_path, *args, [quoting], NOW, "live")
    assert row.read_bytes() == held


def test_a_row_holding_a_figure_out_of_its_bounds_is_not_written(
    tmp_path: Path,
) -> None:
    """A row an installation would refuse is refused here too, rather than
    archived: energie.be's December 2026 dynamic card was read with 8,17
    c€/kWh of Flemish levies, above their ceiling, and the row it made would
    have held them. The card is that walk's failure alone."""
    from custom_components.be_electricity_prices.providers.base import TaxOverlay

    taxes = TaxOverlay(
        federal_excise=0.05, energy_contribution=0.0, flanders_renewables=0.0156
    )
    snap = replace(make_snapshot(supplier="acme", contract="acme_fix"), taxes=taxes)
    args = ("acme", "acme_fix", "flanders", "2026-12")
    source = {"url": CARD_URL, "variant": "text", "text": "texts/a.txt"}
    assert ac._write_card(tmp_path, *args, snap, [source], NOW, "live")
    row = tmp_path / "cards/acme/acme_fix/flanders/2026-12.json"
    held = row.read_bytes()
    misread = replace(snap, taxes=replace(taxes, flanders_renewables=0.0817))
    failed: list[str] = []
    write = functools.partial(
        ac._write_card, tmp_path, *args, misread, [source], NOW, "live"
    )
    assert ac._stored(failed, "acme/acme_fix/flanders", write) is None
    assert failed and "flanders_renewables" in failed[0]
    assert row.read_bytes() == held


async def test_a_card_refused_for_a_figure_out_of_bounds_is_read_again(
    tmp_path: Path,
) -> None:
    """A card read with a figure out of its bounds is a misread, which is not
    archived. It is named on the sheet like one whose parse raised, under
    every product read off it, though a card two products share is
    downloaded for the first alone, with the page it was found on, so once
    the parser is fixed the retry makes their rows from the kept copy and
    that page's stored text, after the supplier has stopped serving both."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    listing = "https://acme.test/tarieven"
    pages = _Session({listing: PDF_URL})
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    levy = [0.0817]

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        replaying = isinstance(_session, ac._ReplaySession)
        url = await fetch_text(_session if replaying else pages, listing)  # type: ignore[arg-type]
        assert url == PDF_URL
        snap = await _pdf_fetch(session, [])(_session, contract, region)
        return replace(snap, taxes=replace(snap.taxes, wallonia_renewables=levy[0]))

    extractor = _extractor(fetch, contracts=("acme_fix", "acme_var"))
    first = await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    assert len(first.failed) == 2
    assert all("wallonia_renewables" in line for line in first.failed)
    rows = [
        out / f"cards/acme/{c}/wallonia/2026-09.json" for c in ("acme_fix", "acme_var")
    ]
    assert not any(row.exists() for row in rows)
    page = hashlib.sha256(PDF_URL.encode()).hexdigest()
    read = [
        {"url": PDF_URL, "pdf": hashlib.sha256(b"%PDF v1").hexdigest()},
        {"url": listing, "variant": "text", "text": f"texts/2026-09/{page}.txt"},
    ]
    assert json.loads((out / "unparsed.json").read_text()) == {
        "acme/acme_fix/wallonia/2026-09": read,
        "acme/acme_var/wallonia/2026-09": read,
    }
    assert (out / f"texts/2026-09/{page}.txt").exists()

    levy[0] = 0.0256
    pages.pages.clear()
    session.pdfs.clear()
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        reparse=True,
        now=NOW.replace(day=12),
        sleep=_no_sleep,
    )
    assert summary.reparsed == 2
    for row in rows:
        assert json.loads(row.read_text())["taxes"]["wallonia_renewables"] == 0.0256
    assert not (out / "unparsed.json").exists()


async def test_a_past_card_refused_for_a_figure_out_of_bounds_is_named(
    tmp_path: Path,
) -> None:
    """The backfill names a card it refuses under the month asked, marked as
    the supplier's archive's like a past card its reader refused: the
    backfill asks that archive again while the month has no row, and the
    retry, which reads the live card, leaves it alone."""
    out = tmp_path / "out"
    old_url = "https://acme.test/2026-08.pdf"
    session = _PdfSession({PDF_URL: b"%PDF v1", old_url: b"%PDF august"})

    def render(payload: bytes) -> str:
        return payload.decode()

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot:
        await _pdf._pdf_text(
            session,  # type: ignore[arg-type]
            old_url,
            variant="plain",
            timeout=5,
            render=render,
        )
        snap = make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.25),
            publication_label="augustus 2026",
            source_url=old_url,
        )
        return replace(snap, taxes=replace(snap.taxes, wallonia_renewables=0.0817))

    extractor = replace(
        _extractor(_pdf_fetch(session, [])), fetch_for_month=fetch_for_month
    )
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=tmp_path / "pdfs",
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
    )
    assert (summary.stored, summary.backfilled) == (1, 0)
    assert "wallonia_renewables" in summary.failed[0]
    digest = hashlib.sha256(b"%PDF august").hexdigest()
    named = {
        "acme/acme_fix/wallonia/2026-08": [
            {"url": old_url, "pdf": digest, "via": "archive"}
        ]
    }
    assert json.loads((out / "unparsed.json").read_text()) == named
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=tmp_path / "pdfs",
        reparse=True,
        now=NOW,
        sleep=_no_sleep,
    )
    assert summary.unreplayable == []
    assert json.loads((out / "unparsed.json").read_text()) == named


def _text_fetch(session: _Session, parser: dict[str, str], seen: list[date]) -> Fetch:
    """A fetch whose parse depends on a knob the test turns, reading its
    page through the memo like a real extractor and noting today's date.
    The page reads ``price=<eur> month=<label>``."""

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        text = await fetch_text(session, CARD_URL)  # type: ignore[arg-type]
        seen.append(date.today())
        fields = dict(part.split("=", 1) for part in text.split(" ", 1))
        price = float(fields["price"]) * (2 if parser["version"] == "doubling" else 1)
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=price),
            publication_label=fields["month"],
            source_url=CARD_URL,
        )

    return fetch


async def test_stored_rows_are_replayed_only_when_the_parser_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser change replays every stored row from its stored texts, with
    the clock pinned to the day the row was captured and no supplier asked;
    a run under the same parser replays nothing."""
    session = _Session({CARD_URL: "price=0.2 month=augustus 2026"})
    parser = {"version": "plain"}
    seen: list[date] = []
    extractor = _extractor(_text_fetch(session, parser, seen))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    assert (tmp_path / "parser.txt").read_text().splitlines()[0] == "digest-a"
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-08.json"
    assert json.loads(row.read_text())["energy"]["single"] == 0.2

    # September, same parser: the live walk stores this month's card on the
    # real clock, and nothing is replayed.
    session.pages[CARD_URL] = "price=0.2 month=september 2026"
    seen.clear()
    later = NOW.replace(day=18)
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=later, sleep=_no_sleep
    )
    assert (summary.replayed, summary.reparsed) == (0, 0)
    assert seen == [date.today()]
    assert (tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json").exists()

    # The parser changed: August is replayed from its stored text under
    # August's clock (the page itself is September's by now), and rewritten;
    # September's row was already written by today's live walk.
    parser["version"] = "doubling"
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    seen.clear()
    hits_before = session.hits
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=later, sleep=_no_sleep
    )
    assert (summary.replayed, summary.reparsed, summary.unreplayable) == (2, 1, [])
    assert session.hits == hits_before + 1  # the live walk only
    card = json.loads(row.read_text())
    assert card["energy"]["single"] == 0.4
    assert card["publication_label"] == "augustus 2026"
    assert card["_seen_on"] == "2026-08-05"
    assert (tmp_path / "parser.txt").read_text().splitlines()[0] == "digest-b"
    assert seen == [date.today(), date(2026, 8, 5), date(2026, 9, 18)]

    # And the forced flag replays even when the digest matches.
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=later, reparse=True, sleep=_no_sleep
    )
    assert (summary.replayed, summary.reparsed) == (2, 0)


@pytest.mark.parametrize(
    "added",
    [
        pytest.param(None, id="stamp-only"),
        # v71 wrote fixed_for_term: false into every row with a feed-in leg,
        # and the run counted 1427 rows reparsed and 0 restamped.
        pytest.param("welcome_credit_kind", id="a-field-added-at-its-default"),
    ],
)
async def test_a_schema_bump_restamps_rows_without_calling_them_reparsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, added: str | None
) -> None:
    """A bump rewrites every replayable row to stamp the running schema, and
    each of those counted as reparsed, so the one figure a parser change is
    judged by read the whole archive after every bump. A row whose parse is
    unchanged is now counted as restamped, including under a bump that adds
    a field, written at its default into a row that lacked the key."""
    session = _Session({CARD_URL: "price=0.2 month=augustus 2026"})
    extractor = _extractor(_text_fetch(session, {"version": "plain"}, []))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-08.json"
    stored = json.loads(row.read_text())
    stored["_schema_version"] -= 1
    if added is not None:
        del stored[added]
    row.write_text(json.dumps(stored), encoding="utf-8")

    # September: the live walk files September's card, so August is left to
    # the replay alone.
    session.pages[CARD_URL] = "price=0.2 month=september 2026"
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW.replace(day=18), sleep=_no_sleep
    )
    assert (summary.replayed, summary.reparsed, summary.restamped) == (2, 0, 1)
    assert (
        json.loads(row.read_text())["_schema_version"] == stored["_schema_version"] + 1
    )


async def test_a_row_that_cannot_be_reproduced_offline_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser that now wants a page the row never read is refused, and a
    row whose text file is gone is skipped; both are reported and neither
    is rewritten."""
    session = _Session({CARD_URL: "price=0.2 month=augustus 2026"})
    parser = {"version": "plain"}
    extractor = _extractor(_text_fetch(session, parser, []))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-08.json"
    before = row.read_text()

    async def wants_more(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        # The page the row read comes from the memo; the extra one goes to
        # the session handed in, which in a replay refuses it.
        await fetch_text(session, CARD_URL)  # type: ignore[arg-type]
        await fetch_text(_session, "https://acme.test/extra")
        return make_snapshot(supplier="acme", contract=contract)

    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        tmp_path, extractors=[_extractor(wants_more)], now=NOW, sleep=_no_sleep
    )
    assert summary.replayed == 0
    [reason] = summary.unreplayable
    assert reason.startswith(
        "acme/acme_fix/wallonia/2026-08: ExtractorError: network error"
    )
    assert row.read_text() == before

    # The text the row read is gone from the branch. The page has moved on
    # to September, so today's live walk files elsewhere and leaves this row.
    card = json.loads(before)
    card["_sources"][0]["text"] = "texts/2026-08/gone.txt"
    row.write_text(json.dumps(card))
    session.pages[CARD_URL] = "price=0.2 month=september 2026"
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-c")
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep
    )
    # September's fresh row replays fine; August is skipped and named.
    assert summary.replayed == 1
    assert summary.unreplayable == [
        "acme/acme_fix/wallonia/2026-08: texts/2026-08/gone.txt is missing"
    ]
    assert json.loads(row.read_text()) == card
    assert (tmp_path / "parser.txt").read_text().splitlines()[0] == "digest-c"


async def test_a_reader_that_changed_variant_gets_the_kept_pdf_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row has text for the plain reading only; a parser that now reads
    the card in layout mode finds no text and is handed the kept PDF from
    the PDF directory, which is rendered and the row rewritten."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session, renders))],
        pdf_dir=pdfs,
        now=NOW,
        sleep=_no_sleep,
    )
    assert renders == [b"%PDF v1"]
    session.pdfs.clear()  # the supplier is not there any more
    layout_renders: list[bytes] = []

    def render(payload: bytes) -> str:
        layout_renders.append(payload)
        return "layout text"

    async def layout_fetch(
        _session: Any, contract: str, region: str
    ) -> SupplierSnapshot:
        text = await _pdf._pdf_text(
            _session, PDF_URL, variant="layout", timeout=5, render=render
        )
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.5 if text == "layout text" else 0.0),
            publication_label="september 2026",
            source_url=PDF_URL,
        )

    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        out,
        extractors=[_extractor(layout_fetch)],
        pdf_dir=pdfs,
        now=NOW.replace(day=12),
        sleep=_no_sleep,
    )
    # Today's live walk fails (the session is empty) but the replay has the PDF.
    assert len(summary.failed) == 1
    assert (summary.replayed, summary.reparsed, summary.unreplayable) == (1, 1, [])
    assert layout_renders == [b"%PDF v1"]
    card = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert card["energy"]["single"] == 0.5
    assert card["_sources"][0]["variant"] == "layout"
    digest = hashlib.sha256(b"%PDF v1").hexdigest()
    assert card["_sources"][0]["pdf"] == digest


async def test_an_archive_row_replays_through_the_supplier_archive_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backfilled row is replayed with fetch_for_month for its own month,
    not with the live fetch."""
    calls: list[tuple[str, date | None]] = []

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        calls.append(("live", None))
        return make_snapshot(
            supplier="acme", contract=contract, publication_label="september 2026"
        )

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        calls.append(("archive", month))
        return (
            make_snapshot(
                supplier="acme", contract=contract, publication_label=f"{month:%Y-%m}"
            )
            if month.month == 8
            else None
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        fetch_for_month=fetch_for_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=1, now=NOW, sleep=_no_sleep
    )
    calls.clear()
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep
    )
    assert summary.replayed == 2
    assert calls == [("live", None), ("archive", date(2026, 8, 1)), ("live", None)]


async def test_a_rerender_reads_every_card_back_from_the_kept_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under --rerender a stored month's PDF text is not seeded: the card is
    fetched back from the kept copy and rendered again, which is how a reader
    upgrade reaches the branch; an unchanged parse is not rewritten."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session, renders))],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    assert renders == [b"%PDF v1"]
    row = out / "cards/acme/acme_fix/wallonia/2026-09.json"
    before = json.loads(row.read_text())
    session.pdfs.clear()  # the supplier is gone; only the kept copy is left
    summary = await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session, renders))],
        pdf_dir=pdfs,
        now=NOW.replace(day=6),
        rerender=True,
        sleep=_no_sleep,
    )
    assert (summary.replayed, summary.reparsed, summary.unreplayable) == (1, 0, [])
    assert renders == [b"%PDF v1", b"%PDF v1"]
    after = json.loads(row.read_text())
    assert after["energy"] == before["energy"]
    assert after["_seen_on"] == "2026-09-05"


async def test_a_reader_that_moved_renders_the_kept_cards_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader versions moved the digest, but a moved digest replayed the
    rows off the texts the OLD reader produced, so a pypdf or pdfplumber bump
    never ran the new reader on a card the archive held. Each PDF source
    names the readers and render code that made its text, and the replay
    renders afresh every card whose text others made; the workflow reads the
    same answer."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []
    _readers(monkeypatch, "pypdf==6.18.0 pdfplumber==0.11.9 render=a")
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session, renders))],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    assert renders == [b"%PDF v1"]
    assert not ac.rerender_due(out)
    _readers(monkeypatch, "pypdf==7.0.0 pdfplumber==0.11.9 render=a")
    assert ac.rerender_due(out)
    session.pdfs.clear()  # the supplier is gone; only the kept copy is left
    for day, replayed in ((6, 1), (7, 0)):
        summary = await ac.archive(
            out,
            extractors=[_extractor(_pdf_fetch(session, renders))],
            pdf_dir=pdfs,
            now=NOW.replace(day=day),
            sleep=_no_sleep,
        )
        assert (summary.replayed, summary.unreplayable) == (replayed, [])
        assert renders == [b"%PDF v1", b"%PDF v1"]
    assert not ac.rerender_due(out)
    row = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert [s["readers"] for s in row["_sources"] if "pdf" in s] == [
        "pypdf==7.0.0 pdfplumber==0.11.9 render=a"
    ]


async def test_a_replay_stopped_at_its_deadline_carries_on_the_next_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-render past the walk's six hours was stopped with nothing handed
    over and the stamp where it was, so the next day started it again on the
    same budget and it never ended. The replay stops before a row once its
    deadline is past, leaving the stamp; the rows it reached keep what they
    rendered, and the next run is served those texts and finishes."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []
    extractor = _extractor(
        _pdf_fetch(session, renders), contracts=("acme_fix", "acme_flex")
    )
    _readers(monkeypatch, "pypdf==6.18.0 pdfplumber==0.11.9 render=a")
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    assert renders == [b"%PDF v1"]
    new = "pypdf==7.0.0 pdfplumber==0.11.9 render=a"
    _readers(monkeypatch, new)
    session.pdfs.clear()  # the supplier is gone; only the kept copy is left
    stamp = (out / "parser.txt").read_text()
    ticks = iter(range(1, 100))
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=NOW.replace(day=6),
        sleep=_no_sleep,
        replay_deadline=1.5,
        clock=lambda: float(next(ticks)),
    )
    assert summary.stopped == (1, 2)
    assert summary.replayed == 1
    assert (out / "parser.txt").read_text() == stamp
    assert ac.rerender_due(out)
    assert renders == [b"%PDF v1", b"%PDF v1"]

    def readers(contract: str) -> list[str]:
        row = out / f"cards/acme/{contract}/wallonia/2026-09.json"
        return [s["readers"] for s in json.loads(row.read_text())["_sources"]]

    assert readers("acme_fix") == [new]
    assert readers("acme_flex") != [new]

    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=NOW.replace(day=7),
        sleep=_no_sleep,
    )
    # It resumes after the row done, and that card's text is served.
    assert summary.stopped is None
    assert summary.replayed == 1
    assert renders == [b"%PDF v1", b"%PDF v1"]
    assert readers("acme_flex") == [new]
    assert (out / "parser.txt").read_text() != stamp
    assert not (out / "replay.json").exists()
    assert not ac.rerender_due(out)


async def _two_rows_then_parser_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Awaitable[Any]]:
    """Two rows stored under parser-a, the parser now parser-b, and a run of
    the archive on a given day: with a deadline, its budget is one row."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    extractor = _extractor(_pdf_fetch(session, []), contracts=("acme_fix", "acme_flex"))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "parser-a")
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    session.pdfs.clear()
    monkeypatch.setattr(ac, "_parser_digest", lambda: "parser-b")

    async def run(day: int, deadline: float | None = 1.5, reparse: bool = False) -> Any:
        ticks = iter(range(1, 100))
        return await ac.archive(
            out,
            extractors=[extractor],
            pdf_dir=pdfs,
            now=NOW.replace(day=day),
            sleep=_no_sleep,
            reparse=reparse,
            replay_deadline=deadline,
            clock=lambda: float(next(ticks)),
        )

    return run


async def test_a_stop_that_missed_a_download_starts_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row whose kept card did not download counts as gone through, so a
    mark after it would have the next replay pass it over and stamp: the row
    would keep the old parser's figures. Such a stop keeps no mark and says
    the next replay starts over, and the failed download is logged too; the
    warning claimed a mark it had just removed, and the download line was
    never printed."""
    run = await _two_rows_then_parser_b(tmp_path, monkeypatch)
    out = tmp_path / "out"
    replay_all = ac._replay_all

    async def _missed(*args: Any, **kwargs: Any) -> Any:
        last = await replay_all(*args, **kwargs)
        args[3].download_failed = True
        return last

    monkeypatch.setattr(ac, "_replay_all", _missed)
    capsys.readouterr()
    summary = await run(6)
    log = capsys.readouterr().out
    assert summary.stopped == (1, 2)
    assert not (out / "replay.json").exists()
    assert "a kept card could not be downloaded" in log
    assert "the next replay starts from the first row" in log
    assert "replay.json says" not in log
    monkeypatch.setattr(ac, "_replay_all", replay_all)
    # From the first row again, so it stops where the last one did.
    summary = await run(7)
    assert (summary.stopped, summary.replayed) == ((1, 2), 1)
    assert (out / "parser.txt").read_text() == "parser-a\n"


async def test_a_run_that_replays_nothing_drops_the_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dispatched --reparse stopped while the stamp was current left its
    mark, the scheduled runs replayed nothing and kept it, and a later full
    --reparse under the same parser resumed after it, replaying half the
    rows and saying nothing. A run that replays nothing drops the mark, and
    a replay that resumes says so."""
    run = await _two_rows_then_parser_b(tmp_path, monkeypatch)
    out = tmp_path / "out"
    await run(6, deadline=None)
    assert (out / "parser.txt").read_text() == "parser-b\n"
    summary = await run(7, reparse=True)
    assert summary.stopped == (1, 2)
    assert (out / "replay.json").exists()
    capsys.readouterr()
    summary = await run(8, reparse=True)
    assert (summary.stopped, summary.replayed) == (None, 1)
    assert "the replay resumes after cards/acme/acme_fix" in capsys.readouterr().out
    summary = await run(9, reparse=True)
    assert summary.stopped == (1, 2)
    summary = await run(10, deadline=None)
    assert summary.replayed == 0
    assert not (out / "replay.json").exists()
    summary = await run(20, deadline=None, reparse=True)
    assert summary.replayed == 2


async def test_a_parser_only_replay_stopped_at_its_deadline_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser fix leaves every text current, so a replay stopped at its
    deadline carried nothing over and the next run started from the first
    row again, stopped at the same place and never moved the stamp. How far
    it got is kept, and the next replay under that parser resumes after it;
    one left by another parser is ignored."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []
    extractor = _extractor(
        _pdf_fetch(session, renders), contracts=("acme_fix", "acme_flex")
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "parser-a")
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    session.pdfs.clear()
    monkeypatch.setattr(ac, "_parser_digest", lambda: "parser-b")
    assert not ac.rerender_due(out)

    async def day(n: int) -> Any:
        ticks = iter(range(1, 100))  # the same budget every day: one row
        return await ac.archive(
            out,
            extractors=[extractor],
            pdf_dir=pdfs,
            now=NOW.replace(day=n),
            sleep=_no_sleep,
            replay_deadline=1.5,
            clock=lambda: float(next(ticks)),
        )

    summary = await day(6)
    assert (summary.stopped, summary.replayed) == ((1, 2), 1)
    assert (out / "parser.txt").read_text() == "parser-a\n"
    assert json.loads((out / "replay.json").read_text()) == {
        "parser": "parser-b",
        "rerender": False,
        "through": ["2026-09-05", "cards/acme/acme_fix/wallonia/2026-09.json"],
    }
    summary = await day(7)
    assert (summary.stopped, summary.replayed) == (None, 1)
    assert (out / "parser.txt").read_text() == "parser-b\n"
    assert not (out / "replay.json").exists()
    assert renders == [b"%PDF v1"]

    # Progress another parser left means starting over.
    monkeypatch.setattr(ac, "_parser_digest", lambda: "parser-c")
    (out / "replay.json").write_text(
        json.dumps({"parser": "parser-b", "rerender": False, "through": ["9", "x"]})
    )
    summary = await day(8)
    assert (summary.stopped, summary.replayed) == ((1, 2), 1)
    assert json.loads((out / "replay.json").read_text())["parser"] == "parser-c"


def test_the_replay_deadline_is_read_off_the_real_clock() -> None:
    """The replay pins the clock to each row's capture day, and a deadline
    read off that clock would never be past."""
    import time

    from freezegun import freeze_time

    clock = ac.archive.__kwdefaults__["clock"]
    with freeze_time("2001-01-01T12:00:00+02:00", tick=True):
        assert time.time() < 1e9
        # 2026, whatever the frozen clock says.
        assert clock() > 1.7e9


def test_a_probe_in_a_replay_finds_only_the_card_the_row_read(tmp_path: Path) -> None:
    """An extractor that HEADs candidate URLs before choosing one lands on
    the kept card and nowhere else."""
    from custom_components.be_electricity_prices.providers._pdf import (
        head_freshness_key,
        head_ok,
    )

    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    replay.pdfs = {"https://acme.test/2026-08.pdf": "abc"}
    assert asyncio.run(head_ok(replay, "https://acme.test/2026-08.pdf"))  # type: ignore[arg-type]
    assert not asyncio.run(head_ok(replay, "https://acme.test/2026-07.pdf"))  # type: ignore[arg-type]
    # A probe that wants a freshness header gets one for a kept card only:
    # Eneco's archive walk skips a candidate with neither ETag nor
    # Last-Modified, so a bare 200 would still read as a missing card.
    assert (
        asyncio.run(head_freshness_key(replay, "https://acme.test/2026-08.pdf"))  # type: ignore[arg-type]
        is not None
    )
    assert (
        asyncio.run(head_freshness_key(replay, "https://acme.test/2026-07.pdf")) is None
    )  # type: ignore[arg-type]


def test_a_replay_walks_up_to_the_reupload_the_row_read(tmp_path: Path) -> None:
    """EnergyVision's archive path HEADs a card's Drupal reissues from _0 up
    until one is missing, then reads them newest first and the plain name
    last. A row that read _4 got a 404 for _0 and was sent to the plain
    name, which it does not hold, so the replay refused it and six rows
    stayed at the schema they were read under. The uploads before the one
    the row read are still on the site, and answer as such."""
    from custom_components.be_electricity_prices.providers import energyvision

    base = "https://www.energyvision.be/sites/default/files/inline-files/"
    plain = f"{base}EV-0226-GS3JV-nl.pdf"
    read = f"{base}EV-0226-GS3JV-nl_4.pdf"
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    replay.pdfs = {read: "abc"}
    walked = asyncio.run(
        energyvision._uploads_newest_first(replay, plain, date(2026, 2, 1))  # type: ignore[arg-type]
    )
    assert walked[0] == read
    assert walked[-1] == plain
    assert len(walked) == 6
    # Another card's reissues, and a later one of this card, are not held.
    other = f"{base}EV-0226-GS1800V-nl_0.pdf"
    assert not asyncio.run(_pdf.head_ok(replay, other))  # type: ignore[arg-type]
    later = f"{base}EV-0226-GS3JV-nl_5.pdf"
    assert not asyncio.run(_pdf.head_ok(replay, later))  # type: ignore[arg-type]


def test_a_replay_finds_the_later_mega_card_the_row_read(tmp_path: Path) -> None:
    """Mega names a card by the day it came out, and a month's cards are
    looked for from the one of the 1st: a row that read the card of the 11th
    got a 404 for that one and could not be replayed."""
    from custom_components.be_electricity_prices.providers._mega_days import (
        issued_cards,
    )

    base = "https://my.mega.be/resources/tarif/Mega-FR-EL-B2C-WL-122026-"
    first = f"{base}Smart0112-Fixed.pdf"
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]

    def newest(read: str) -> str | None:
        replay.pdfs = {read: "abc"}
        issued = asyncio.run(
            issued_cards(replay, [first], date(2026, 12, 31))  # type: ignore[arg-type]
        )
        return issued[max(issued)] if issued else None

    for read in (first, f"{base}Smart1112-Fixed.pdf"):
        assert newest(read) == read
    # Another product's card, or another variant's, is not a later one.
    for read in (f"{base}Cosy1112-Fixed.pdf", f"{base}Smart1112.pdf"):
        assert newest(read) is None


def test_a_replay_keeps_the_reupload_a_december_2025_row_read(tmp_path: Path) -> None:
    """The walk leaves out an upload made after its month closed, by the
    Last-Modified the site gives it, and the replay gave every kept card
    1 January 2026, 01:00 in Brussels: the December 2025 row of EnergyVision's
    Walloon one-year card lost the upload it had read and was sent to the
    plain name, which it does not hold, and stayed at schema 96."""
    from custom_components.be_electricity_prices.providers import energyvision

    base = "https://www.energyvision.be/sites/default/files/inline-files/"
    plain = f"{base}EV-1225-GS1JV-WAL-fr.pdf"
    read = f"{base}EV-1225-GS1JV-WAL-fr_1.pdf"
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    replay.pdfs = {read: "abc"}
    walked = asyncio.run(
        energyvision._uploads_newest_first(replay, plain, date(2025, 12, 1))  # type: ignore[arg-type]
    )
    assert walked == [read, f"{base}EV-1225-GS1JV-WAL-fr_0.pdf", plain]


def test_a_text_that_changed_bytes_but_not_its_parse_is_not_a_new_card() -> None:
    """A listing page with a nonce, or a render that is not byte-stable, gives
    a new text file every day; the row is rewritten only when what a source
    was or what it parsed to changed."""
    source = {"url": "u", "variant": "text", "text": "texts/2026-09/a.txt"}
    card: dict[str, Any] = {
        "_cached_at": "x",
        "_seen_on": "2026-09-11",
        "energy": {"single": 0.2},
        "_sources": [source],
    }
    same_parse = {**card, "_sources": [{**source, "text": "texts/2026-09/b.txt"}]}
    assert ac._same_card(card, same_parse)
    other_variant = {**card, "_sources": [{**source, "variant": "layout"}]}
    assert not ac._same_card(card, other_variant)
    other_parse = {**card, "energy": {"single": 0.3}}
    assert not ac._same_card(card, other_parse)


async def test_a_nonce_leaves_no_text_that_no_row_names(tmp_path: Path) -> None:
    """A row is kept when only a nonce moved, but the day's copy of the page
    was stored all the same and named by nothing: 84 of the 1732 texts in the
    store were such copies. A run now removes every text no row names."""
    session = _Session({CARD_URL: "card text nonce=1"})
    extractor = _extractor(_card_fetch("september 2026", session=session))
    await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json"
    named = [s["text"] for s in json.loads(row.read_text())["_sources"]]

    session.pages[CARD_URL] = "card text nonce=2"
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW.replace(day=12), sleep=_no_sleep
    )
    assert summary.unchanged == 1
    assert [
        str(p.relative_to(tmp_path)) for p in tmp_path.glob("texts/*/*.txt")
    ] == named


def test_no_text_goes_while_a_row_cannot_be_read(tmp_path: Path) -> None:
    """A row that does not parse could be naming any text, so none goes."""
    text = tmp_path / "texts/2026-09/a.txt"
    text.parent.mkdir(parents=True)
    text.write_text("x")
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json"
    row.parent.mkdir(parents=True)
    row.write_text("{not json")
    assert ac._drop_unnamed_texts(tmp_path) == 0
    assert text.exists()
    row.write_text(json.dumps({"_sources": []}))
    assert ac._drop_unnamed_texts(tmp_path) == 1
    assert not (tmp_path / "texts/2026-09").exists()


async def test_a_retried_card_never_goes_over_a_row_its_month_has(
    tmp_path: Path,
) -> None:
    """The walk files a month from a card that parsed, then the retry reads
    the cards held as unreadable. On 1 October 2026 the morning's
    TotalEnergies template, unreadable until the parser changed, went over
    the afternoon card the walk had just filed, with its capture dated the
    15th. A month with a row is not retried; one without still is."""
    fetched: list[str] = []

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        fetched.append(contract)
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.9098),
            publication_label="octobre 2026",
        )

    live = make_snapshot(
        supplier="acme",
        contract="acme_fix",
        energy=FixedRates(single=0.2021),
        publication_label="octobre 2026",
    )
    ac._write_card(
        tmp_path, "acme", "acme_fix", "wallonia", "2026-10", live, [], NOW, "live"
    )
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-10.json"
    before = row.read_text()
    held = [{"url": CARD_URL, "pdf": "abc"}]
    (tmp_path / "unparsed.json").write_text(
        json.dumps(
            {
                "acme/acme_fix/wallonia/2026-10": held,
                "acme/acme_flex/wallonia/2026-10": held,
            }
        )
    )
    extractor = _extractor(fetch, contracts=("acme_fix", "acme_flex"))
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    await ac._retry_unparsed(
        tmp_path,
        {"acme": extractor},
        ac._Cards(tmp_path, None, "2026-10"),
        replay,
        NOW,
        ac._Summary(),
    )
    assert fetched == ["acme_flex"]
    assert row.read_text() == before


async def test_a_retried_card_is_filed_under_the_month_it_names(
    tmp_path: Path,
) -> None:
    """A card nobody could read is held under the month it was captured in,
    and a supplier still serving September's card on 1 October is captured
    in October. Read later, it was filed as October's row. It goes under
    the month it names, not over a row that month already has, and its
    entry leaves the unreadable list once a row reads its bytes."""

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.21),
            publication_label="septembre 2026",
        )

    held = [{"url": CARD_URL, "pdf": "abc"}]
    (tmp_path / "unparsed.json").write_text(
        json.dumps(
            {
                "acme/acme_fix/wallonia/2026-10": held,
                "acme/acme_flex/wallonia/2026-10": held,
            }
        )
    )
    flex_september = tmp_path / "cards/acme/acme_flex/wallonia/2026-09.json"
    ac._write_card(
        tmp_path,
        "acme",
        "acme_flex",
        "wallonia",
        "2026-09",
        make_snapshot(
            supplier="acme",
            contract="acme_flex",
            energy=FixedRates(single=0.25),
            publication_label="septembre 2026",
        ),
        [],
        NOW,
        "live",
    )
    before = flex_september.read_text()
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    await ac._retry_unparsed(
        tmp_path,
        {"acme": _extractor(fetch, contracts=("acme_fix", "acme_flex"))},
        ac._Cards(tmp_path, None, "2026-10"),
        replay,
        NOW,
        ac._Summary(),
    )
    rows = tmp_path / "cards/acme"
    assert not (rows / "acme_fix/wallonia/2026-10.json").exists()
    fix = json.loads((rows / "acme_fix/wallonia/2026-09.json").read_text())
    assert fix["energy"]["single"] == 0.21
    assert not (rows / "acme_flex/wallonia/2026-10.json").exists()
    assert flex_september.read_text() == before

    # The fixed contract's September row now reads the card; the flex
    # contract's does not, so only its entry stays.
    fix["_sources"] = held
    (rows / "acme_fix/wallonia/2026-09.json").write_text(json.dumps(fix))
    ac._write_unparsed(tmp_path, {}, 12, NOW.date())
    assert json.loads((tmp_path / "unparsed.json").read_text()) == {
        "acme/acme_flex/wallonia/2026-10": held
    }

    # A row the backfill settled off that card does not retire the entry:
    # Trevion reads only the index off the next card, and the card's own
    # month may still not parse.
    flex = json.loads(flex_september.read_text())
    flex["_sources"] = held
    flex["_via"] = "archive"
    flex_september.write_text(json.dumps(flex))
    ac._write_unparsed(tmp_path, {}, 12, NOW.date())
    assert json.loads((tmp_path / "unparsed.json").read_text()) == {
        "acme/acme_flex/wallonia/2026-10": held
    }


def _titled_fetch(
    session: _PdfSession,
    valid_until: date | None = None,
    supplier: str = "bolt",
    index_realised: float | None = None,
) -> Fetch:
    """A fetch reading its card through the PDF seam, titled with what the
    card's bytes say after "%PDF ", so a replay off the kept copy reads the
    same title; a card saying "unreadable" downloads and does not parse, and
    one saying "Flandres" is refused for the other regions before that."""

    def render(payload: bytes) -> str:
        return payload.decode()

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        replaying = isinstance(_session, ac._ReplaySession)
        reader = session if PDF_URL in session.pdfs and not replaying else _session
        text = await _pdf._pdf_text(
            reader,  # type: ignore[arg-type]
            PDF_URL,
            variant="plain",
            timeout=5,
            render=render,
        )
        if "Flandres" in text and region != "flanders":
            raise OtherRegionCardError(f"HTTP 404 fetching {CARD_URL}: none for it")
        if "unreadable" in text:
            raise ExtractorError("no rates on the card")
        energy = (
            FixedRates(single=0.2)
            if index_realised is None
            else VariableRates(
                current=0.2,
                formula_factor=0.5,
                formula_base=0.085,
                month_indexed=True,
                index_realised=index_realised,
            )
        )
        return make_snapshot(
            supplier=supplier,
            contract=contract,
            energy=energy,
            publication_label=text.removeprefix("%PDF "),
            source_url=PDF_URL,
            valid_until=valid_until,
        )

    return fetch


JULY = datetime(2026, 7, 15, 6, 0, tzinfo=UTC)
_BOLT_ROWS = "cards/bolt/acme_fix/wallonia"


def _bolt(fetch: Fetch, **kwargs: Any) -> SupplierExtractor:
    return _extractor(fetch, sid="bolt", **kwargs)


def _row_of(out: Path, month: str) -> dict[str, Any]:
    return dict(json.loads((out / _BOLT_ROWS / f"{month}.json").read_text()))


def _label(out: Path, month: str) -> str:
    return str(_row_of(out, month)["publication_label"])


async def test_bolt_s_card_is_filed_under_the_month_it_is_seen_in_force(
    tmp_path: Path,
) -> None:
    """Bolt's variable card of 22 June 2026, titled June, was current until
    1 August, and filed under June alone July would hold no row. A
    Bolt card with no end date naming an earlier month is filed under the
    month it is seen in as well. A card naming that month replaces it, and
    the earlier card seen again does not go back over that."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF juin 2026"})
    extractors = [_bolt(_titled_fetch(session))]
    summary = await ac.archive(
        out, extractors=extractors, pdf_dir=pdfs, now=JULY, sleep=_no_sleep
    )
    assert (summary.stored, summary.failed) == (2, [])
    assert (out / "coverage/bolt.md").read_text().count("(copy of 2026-06)") == 1
    june, copy = _row_of(out, "2026-06"), _row_of(out, "2026-07")
    assert copy == june
    assert june["_seen_on"] == "2026-07-15"

    session.pdfs[PDF_URL] = b"%PDF juillet 2026"
    await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        now=JULY.replace(day=20),
        sleep=_no_sleep,
    )
    assert (_label(out, "2026-06"), _label(out, "2026-07")) == (
        "juin 2026",
        "juillet 2026",
    )

    session.pdfs[PDF_URL] = b"%PDF juin 2026"
    await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        now=JULY.replace(day=25),
        sleep=_no_sleep,
    )
    assert _label(out, "2026-07") == "juillet 2026"


@pytest.mark.parametrize(
    ("extractor", "copied"),
    [
        pytest.param(lambda fetch: _bolt(fetch), True, id="bolt"),
        pytest.param(lambda fetch: _extractor(fetch), False, id="another supplier"),
    ],
)
async def test_only_bolt_s_open_ended_card_is_copied(
    tmp_path: Path, extractor: Callable[[Fetch], SupplierExtractor], copied: bool
) -> None:
    session = _PdfSession({PDF_URL: b"%PDF juin 2026"})
    ex = extractor(_titled_fetch(session))
    await ac.archive(tmp_path, extractors=[ex], now=JULY, sleep=_no_sleep)
    rows = tmp_path / f"cards/{ex.id}/acme_fix/wallonia"
    assert sorted(p.name for p in rows.iterdir()) == (
        ["2026-06.json", "2026-07.json"] if copied else ["2026-06.json"]
    )


async def test_a_bolt_card_with_an_end_date_or_withdrawn_is_filed_alone(
    tmp_path: Path,
) -> None:
    session = _PdfSession({PDF_URL: b"%PDF juin 2026"})
    ended = _bolt(_titled_fetch(session, valid_until=date(2026, 6, 30)))
    await ac.archive(tmp_path / "a", extractors=[ended], now=JULY, sleep=_no_sleep)
    assert sorted(p.name for p in (tmp_path / "a" / _BOLT_ROWS).iterdir()) == [
        "2026-06.json"
    ]
    # A product withdrawn by then bills every later month on its last card.
    withdrawn = _bolt(_titled_fetch(session))
    withdrawn = replace(
        withdrawn,
        contracts=tuple(
            replace(c, withdrawn=date(2026, 7, 1)) for c in withdrawn.contracts
        ),
    )
    await ac.archive(tmp_path / "b", extractors=[withdrawn], now=JULY, sleep=_no_sleep)
    assert sorted(p.name for p in (tmp_path / "b" / _BOLT_ROWS).iterdir()) == [
        "2026-06.json"
    ]


async def test_a_month_an_unreadable_card_was_current_in_is_not_filed_on_the_one_before(
    tmp_path: Path,
) -> None:
    """Bolt's version 12 of 22 June 2026 does not parse, its tax table
    printing two of the three regions, and a copy of version 11 would have
    billed July on the card before it. Whether
    the unreadable card was seen before the earlier card came back or after,
    the month is left without a row. A run that read no bytes keeps the
    copy."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    v12 = hashlib.sha256(b"%PDF unreadable").hexdigest()
    key = "bolt/acme_fix/wallonia/2026-07"
    session = _PdfSession({PDF_URL: b"%PDF juin 2026"})
    extractors = [_bolt(_titled_fetch(session))]

    # Seen first: named on the sheet by an earlier run.
    out.mkdir()
    (out / "unparsed.json").write_text(
        json.dumps({key: [{"url": PDF_URL, "pdf": v12}]})
    )
    await ac.archive(
        out, extractors=extractors, pdf_dir=pdfs, now=JULY, sleep=_no_sleep
    )
    assert (out / _BOLT_ROWS / "2026-06.json").exists()
    assert not (out / _BOLT_ROWS / "2026-07.json").exists()
    assert json.loads((out / "unparsed.json").read_text()) == {
        key: [{"url": PDF_URL, "pdf": v12}]
    }

    # Seen after: the copy goes, though nothing else does.
    (out / "unparsed.json").unlink()
    await ac.archive(
        out, extractors=extractors, pdf_dir=pdfs, now=JULY, sleep=_no_sleep
    )
    assert (out / _BOLT_ROWS / "2026-07.json").exists()
    session.pdfs.clear()
    await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        now=JULY.replace(day=16),
        sleep=_no_sleep,
    )
    assert (out / _BOLT_ROWS / "2026-07.json").exists()
    session.pdfs[PDF_URL] = b"%PDF unreadable"
    summary = await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        now=JULY.replace(day=20),
        sleep=_no_sleep,
    )
    assert summary.failed
    assert (out / _BOLT_ROWS / "2026-06.json").exists()
    assert not (out / _BOLT_ROWS / "2026-07.json").exists()


_REGIONS = ("brussels", "flanders", "wallonia")


async def _bolt_run(
    root: Path, session: _PdfSession, now: datetime, **kwargs: Any
) -> Any:
    """A walk over one Bolt product whose card the three regions share."""
    ex = _bolt(kwargs.pop("fetch", _titled_fetch(session)))
    (contract,) = ex.contracts
    shared = replace(contract, regions=frozenset(_REGIONS))
    return await ac.archive(
        root / "out",
        extractors=[replace(ex, contracts=(shared,))],
        pdf_dir=root / "pdfs",
        now=now,
        sleep=_no_sleep,
        **kwargs,
    )


def _held_in(root: Path, month: str) -> dict[str, str]:
    """The title of the card each region holds for ``month``."""
    rows = (root / "out/cards/bolt/acme_fix").glob(f"*/{month}.json")
    return {
        row.parent.name: json.loads(row.read_text())["publication_label"]
        for row in rows
    }


def _unparsed_in(root: Path) -> dict[str, Any]:
    path = root / "out/unparsed.json"
    return dict(json.loads(path.read_text())) if path.exists() else {}


NEW_YEAR = datetime(2027, 1, 1, 6, 0, tzinfo=UTC)
DECEMBER = "%PDF décembre 2026".encode()


@pytest.mark.parametrize("copied", [True, False], ids=["copied", "first-run"])
async def test_a_card_for_another_region_leaves_this_one_with_none(
    tmp_path: Path, copied: bool
) -> None:
    """Bolt's Plenty Online card of January 2027 is for Flanders alone, and it
    files no other. Brussels, walked first, was named on the unparsed sheet as
    holding it and lost its copy of December's card, which Wallonia kept. Both
    hold what a product with no card this month does: a copy where December's
    was seen in January, else nothing."""
    session = _PdfSession({PDF_URL: DECEMBER})
    await _bolt_run(tmp_path, session, NEW_YEAR - timedelta(days=1))
    if copied:
        await _bolt_run(tmp_path, session, NEW_YEAR)
    january = b"%PDF janvier 2027, Flandres"
    session.pdfs[PDF_URL] = january
    for reparse in (False, True):
        summary = await _bolt_run(
            tmp_path, session, NEW_YEAR + timedelta(days=1), reparse=reparse
        )
        assert [line.partition(":")[0] for line in summary.failed] == [
            "bolt/acme_fix/brussels",
            "bolt/acme_fix/wallonia",
        ]
        assert summary.unreplayable == []
        assert _unparsed_in(tmp_path) == {}
        copies = dict.fromkeys(("brussels", "wallonia"), "décembre 2026")
        assert _held_in(tmp_path, "2027-01") == {
            "flanders": "janvier 2027, Flandres",
            **(copies if copied else {}),
        }
    # Downloaded for Brussels, and kept under the month Flanders reads it as.
    digest = hashlib.sha256(january).hexdigest()
    assert (tmp_path / f"pdfs/electricity-2027-01/{digest}.pdf").exists()
    sheet = (tmp_path / "out/coverage/bolt.md").read_text()
    cell = "pdf json (copy of 2026-12)" if copied else ""
    for region in ("brussels", "wallonia"):
        assert f"| acme_fix | {region} | pdf json | {cell} |\n" in sheet


@pytest.mark.parametrize(
    ("card", "regions"),
    [
        (b"%PDF unreadable, Flandres", ("flanders",)),
        (b"%PDF unreadable", _REGIONS),
    ],
    ids=["one-region", "shared"],
)
async def test_an_unreadable_card_is_named_by_every_region_it_is_for(
    tmp_path: Path, card: bytes, regions: tuple[str, ...]
) -> None:
    """The walk downloads a shared card once, for the first region, which was
    the only one to name it and drop its copy. Where that region is refused
    the card as another's, no region would say it does not read."""
    session = _PdfSession({PDF_URL: DECEMBER})
    await _bolt_run(tmp_path, session, NEW_YEAR)
    assert set(_held_in(tmp_path, "2027-01")) == set(_REGIONS)
    session.pdfs[PDF_URL] = card
    await _bolt_run(tmp_path, session, NEW_YEAR + timedelta(days=1))
    named = [{"url": PDF_URL, "pdf": hashlib.sha256(card).hexdigest()}]
    assert _unparsed_in(tmp_path) == {
        f"bolt/acme_fix/{region}/2027-01": named for region in regions
    }
    assert set(_held_in(tmp_path, "2027-01")) == set(_REGIONS) - set(regions)


@pytest.mark.parametrize(
    "said",
    [
        "HTTP 404 fetching https://acme.test/index.pdf",
        "expected a PDF, got a web page, at https://acme.test/index.pdf",
        f"HTTP 404 fetching {CARD_URL}: Bolt: the listing advertises no online",
    ],
)
async def test_a_card_whose_second_card_is_missing_is_still_named(
    tmp_path: Path, said: str
) -> None:
    """Plenty Online is priced on the Online card beside it. With that one
    gone the error is a missing card's too, but Plenty Online's own card
    downloaded, is the one in force and went unread."""
    assert _pdf.is_missing_card_error(said)
    session = _PdfSession({PDF_URL: DECEMBER})
    read = _titled_fetch(session)

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        snap = await read(_session, contract, region)
        if "janvier" in snap.publication_label:
            raise ExtractorError(said)
        return snap

    await _bolt_run(tmp_path, session, NEW_YEAR, fetch=fetch)
    session.pdfs[PDF_URL] = b"%PDF janvier 2027"
    await _bolt_run(tmp_path, session, NEW_YEAR + timedelta(days=1), fetch=fetch)
    assert set(_unparsed_in(tmp_path)) == {
        f"bolt/acme_fix/{region}/2027-01" for region in _REGIONS
    }
    assert _held_in(tmp_path, "2027-01") == {}


async def test_a_failed_read_of_the_card_a_copy_holds_keeps_it(tmp_path: Path) -> None:
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF juin 2026"})
    await ac.archive(
        out,
        extractors=[_bolt(_titled_fetch(session))],
        pdf_dir=pdfs,
        now=JULY,
        sleep=_no_sleep,
    )

    async def fails(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await _titled_fetch(session)(_session, contract, region)
        raise ExtractorError("the index card did not read")

    summary = await ac.archive(
        out,
        extractors=[_bolt(fails)],
        pdf_dir=pdfs,
        now=JULY.replace(day=16),
        sleep=_no_sleep,
    )
    assert summary.failed
    assert (out / _BOLT_ROWS / "2026-07.json").exists()


async def test_a_settled_copy_gives_way_to_the_card_naming_its_month(
    tmp_path: Path,
) -> None:
    """A copy carries the index its month settled at once settled, as any
    row settled in place does, and that kept a row the walk must not write
    an estimate over. A copy is not the month's card, so the card naming the
    month replaces it whenever it is seen."""
    out = tmp_path / "out"
    session = _PdfSession({PDF_URL: b"%PDF octobre 2026"})
    await ac.archive(
        out,
        extractors=[_bolt(_titled_fetch(session, index_realised=0.17))],
        now=datetime(2026, 11, 20, 6, tzinfo=UTC),
        sleep=_no_sleep,
    )
    assert _label(out, "2026-11") == "octobre 2026"
    session.pdfs[PDF_URL] = b"%PDF novembre 2026"
    await ac.archive(
        out,
        extractors=[_bolt(_titled_fetch(session, index_realised=0.2378))],
        now=datetime(2026, 12, 1, 6, tzinfo=UTC),
        sleep=_no_sleep,
    )
    assert _label(out, "2026-11") == "novembre 2026"
    assert _label(out, "2026-12") == "novembre 2026"


async def test_the_replay_keeps_a_copy_on_the_card_it_was_copied_from(
    tmp_path: Path,
) -> None:
    """A copy replays under its month, and one whose card now reads as
    another month's than its row names is kept as it was, as a row filed
    under its title is."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF juin 2026"})
    extractors = [_bolt(_titled_fetch(session))]
    await ac.archive(
        out, extractors=extractors, pdf_dir=pdfs, now=JULY, sleep=_no_sleep
    )
    session.pdfs.clear()
    copy = out / _BOLT_ROWS / "2026-07.json"
    before = copy.read_text()
    summary = await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        reparse=True,
        now=JULY.replace(day=16),
        sleep=_no_sleep,
    )
    assert summary.unreplayable == []
    assert copy.read_text() == before

    row = json.loads(before)
    row["publication_label"] = "mai 2026"
    copy.write_text(json.dumps(row))
    summary = await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        reparse=True,
        now=JULY.replace(day=17),
        sleep=_no_sleep,
    )
    assert summary.unreplayable == [
        "bolt/acme_fix/wallonia/2026-07: reads 2026-06's card now, kept as it was"
    ]
    assert _label(out, "2026-07") == "mai 2026"


@pytest.mark.parametrize("answer", ["own", "next", "next after own", "other"])
async def test_the_replay_asks_a_row_s_own_month_when_it_reads_the_next_card(
    tmp_path: Path, answer: str
) -> None:
    """EBEM linked January's card beside December's on 31 December 2026, under
    a name that day's parser did not know, so the parser of the day after took
    January's for the December row. The supplier's archive finds the card the
    row was read on, and the row is replayed on it; an archive that answers
    with the next month's card, the row's own read or not, or with another
    product's of the same month leaves the row as it was."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    december, january, flex = (
        f"https://acme.test/{name}.pdf" for name in ("12", "2027-01", "flex")
    )
    cards = {
        december: b"%PDF 2026-12",
        january: b"%PDF 2027-01",
        flex: b"%PDF 2026-12",
    }
    session, price = _PdfSession(cards), 0.2

    async def read(
        _session: Any, contract: str, region: str, url: str
    ) -> SupplierSnapshot:
        replaying = isinstance(_session, ac._ReplaySession)
        text = await _pdf._pdf_text(
            _session if replaying else session,  # type: ignore[arg-type]
            url,
            variant="plain",
            timeout=5,
            render=lambda payload: payload.decode(),
        )
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=price),
            publication_label=text.removeprefix("%PDF "),
        )

    newest = december

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        url = flex if contract == "acme_flex" else newest
        return await read(_session, contract, region, url)

    async def by_month(
        _session: Any, contract: str, region: str, _month: date
    ) -> SupplierSnapshot | None:
        urls = {
            "own": [december],
            "next": [january],
            "next after own": [december, january],
            "other": [flex],
        }
        for url in urls[answer]:
            card = await read(_session, contract, region, url)
        return card

    extractor = replace(
        _extractor(fetch, contracts=("acme_fix", "acme_flex")),
        fetch_for_month=by_month,
    )

    async def run(now: datetime, **kwargs: Any) -> Any:
        return await ac.archive(
            out,
            extractors=[extractor],
            pdf_dir=pdfs,
            now=now,
            sleep=_no_sleep,
            **kwargs,
        )

    await run(datetime(2026, 12, 31, 12, tzinfo=UTC))
    row = out / "cards/acme/acme_fix/wallonia/2026-12.json"
    before = json.loads(row.read_text())
    newest = january
    await run(datetime(2027, 1, 1, 12, tzinfo=UTC))
    assert json.loads(row.read_text()) == before

    price = 0.3
    summary = await run(datetime(2027, 1, 2, 12, tzinfo=UTC), reparse=True)
    after = json.loads(row.read_text())
    if answer == "own":
        assert summary.unreplayable == []
        assert after["energy"]["single"] == 0.3
        assert (after["_via"], after["_seen_on"]) == ("live", "2026-12-31")
        assert after["_sources"] == before["_sources"]
    else:
        assert summary.unreplayable == [
            "acme/acme_fix/wallonia/2026-12: reads 2027-01's card now, kept as it was"
        ]
        assert after == before


async def _no_settlement(
    _session: Any, _contract: str, _region: str, _month: date, held: SupplierSnapshot
) -> SupplierSnapshot:
    return held


@pytest.mark.parametrize("answer", ["juillet 2026", None])
@pytest.mark.parametrize("settles_in_place", [False, True])
async def test_the_supplier_archive_is_asked_over_a_copy(
    tmp_path: Path, answer: str | None, settles_in_place: bool
) -> None:
    """A copy is the card before the month's, so the supplier's own archive
    is asked for the month over it, as for a month with no row, at a supplier
    that settles its months in place too; an archive with no card for it
    leaves the copy."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF juin 2026"})
    asked: list[date] = []

    async def fetch_for_month(
        _session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        if answer is None or month != date(2026, 7, 1):
            return None
        return make_snapshot(
            supplier="bolt",
            contract=contract,
            energy=FixedRates(single=0.24),
            publication_label=answer,
        )

    extractor = replace(
        _bolt(_titled_fetch(session)),
        fetch_for_month=fetch_for_month,
        settle_month=_no_settlement if settles_in_place else None,
        settles_on_next_card=settles_in_place,
    )
    await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=JULY, sleep=_no_sleep
    )
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        backfill_months=1,
        now=JULY.replace(month=8),
        sleep=_no_sleep,
    )
    assert date(2026, 7, 1) in asked
    july = _row_of(out, "2026-07")
    if answer is None:
        assert (july["publication_label"], july["_via"]) == ("juin 2026", "live")
    else:
        assert (july["publication_label"], july["_via"]) == (answer, "archive")
        assert summary.settled == 1


async def test_a_copy_settled_in_place_stays_a_copy(tmp_path: Path) -> None:
    """Bolt's variable months settle in place, a copy as any row held for
    its month: the index it settled at is written on it, and it stays the
    copy it is, the June card."""
    out = tmp_path / "out"

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        return make_snapshot(
            supplier="bolt",
            contract=contract,
            energy=VariableRates(
                current=0.2, formula_factor=0.5, formula_base=0.085, month_indexed=True
            ),
            publication_label="juin 2026",
        )

    async def settle(
        _session: Any, _contract: str, _region: str, month: date, held: SupplierSnapshot
    ) -> SupplierSnapshot:
        assert month == date(2026, 7, 1)
        assert isinstance(held.energy, VariableRates)
        return replace(held, energy=replace(held.energy, index_realised=0.21))

    extractor = replace(_bolt(fetch), settle_month=settle, settles_on_next_card=True)
    await ac.archive(out, extractors=[extractor], now=JULY, sleep=_no_sleep)
    summary = await ac.archive(
        out,
        extractors=[extractor],
        backfill_months=1,
        now=JULY.replace(month=8),
        sleep=_no_sleep,
    )
    assert summary.settled == 1
    july = _row_of(out, "2026-07")
    assert (july["energy"]["index_realised"], july["publication_label"]) == (
        0.21,
        "juin 2026",
    )
    assert ac.copied_row(july, "2026-07")


async def test_a_retried_open_ended_card_is_filed_under_the_month_it_was_seen_in(
    tmp_path: Path,
) -> None:
    """A Bolt card with no end date that no reader could read in October,
    titled September, was in force in October: once read it is filed under
    both, though not over a row either month already has."""

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        return make_snapshot(
            supplier="bolt",
            contract=contract,
            energy=FixedRates(single=0.21),
            publication_label="septembre 2026",
        )

    held = [{"url": CARD_URL, "pdf": "abc"}]
    (tmp_path / "unparsed.json").write_text(
        json.dumps(
            {
                "bolt/acme_fix/wallonia/2026-10": held,
                "bolt/acme_flex/wallonia/2026-10": held,
            }
        )
    )
    flex_september = tmp_path / "cards/bolt/acme_flex/wallonia/2026-09.json"
    ac._write_card(
        tmp_path,
        "bolt",
        "acme_flex",
        "wallonia",
        "2026-09",
        make_snapshot(
            supplier="bolt",
            contract="acme_flex",
            energy=FixedRates(single=0.25),
            publication_label="septembre 2026",
        ),
        [],
        NOW,
        "live",
    )
    before = flex_september.read_text()
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    summary = ac._Summary()
    await ac._retry_unparsed(
        tmp_path,
        {"bolt": _bolt(fetch, contracts=("acme_fix", "acme_flex"))},
        ac._Cards(tmp_path, None, "2026-10"),
        replay,
        NOW,
        summary,
    )
    rows = tmp_path / "cards/bolt"
    for month in ("2026-09", "2026-10"):
        fix = json.loads((rows / f"acme_fix/wallonia/{month}.json").read_text())
        assert fix["energy"]["single"] == 0.21
    flex = json.loads((rows / "acme_flex/wallonia/2026-10.json").read_text())
    assert flex["energy"]["single"] == 0.21
    assert flex_september.read_text() == before
    assert summary.replayed == 3


def test_a_misread_card_another_month_s_row_reads_leaves_the_sheet(
    tmp_path: Path,
) -> None:
    """A misread card is named with the page it was found on, which holds no
    PDF. Judged by every source, the page counted as a card no row reads,
    and an entry whose card the walk filed under the month it names stayed
    on the sheet as not parsed. It is judged by its cards."""
    digest = hashlib.sha256(b"%PDF v1").hexdigest()
    page = {
        "url": "https://acme.test/tarieven",
        "variant": "text",
        "text": "texts/a.txt",
    }
    ac._write_card(
        tmp_path,
        "acme",
        "acme_fix",
        "wallonia",
        "2026-09",
        make_snapshot(supplier="acme", contract="acme_fix"),
        [{"url": PDF_URL, "variant": "plain", "text": "texts/b.txt", "pdf": digest}],
        NOW,
        "live",
    )
    misread = {
        "acme/acme_fix/wallonia/2026-10": [{"url": PDF_URL, "pdf": digest}, page]
    }
    ac._write_unparsed(tmp_path, misread, 12, NOW.date())
    assert not (tmp_path / "unparsed.json").exists()
    # A card no row reads keeps its entry, page and all.
    misread = {
        "acme/acme_fix/wallonia/2026-10": [{"url": PDF_URL, "pdf": "0" * 64}, page]
    }
    ac._write_unparsed(tmp_path, misread, 12, NOW.date())
    assert json.loads((tmp_path / "unparsed.json").read_text()) == misread


def test_replay_session_refuses_what_it_does_not_hold(tmp_path: Path) -> None:
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]

    async def run() -> bytes:
        async with replay.get("https://acme.test/card.pdf") as resp:
            return await _pdf.read_capped(resp, "https://acme.test/card.pdf")

    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(run())
    # A kept copy is found by digest under any release directory.
    (tmp_path / "electricity-2026-09-2").mkdir()
    (tmp_path / "electricity-2026-09-2/abc.pdf").write_bytes(b"%PDF kept")
    replay.pdfs = {"https://acme.test/card.pdf": "abc"}
    assert asyncio.run(run()) == b"%PDF kept"
    # Without a local copy and without a manifest entry there is nowhere to go.
    replay = ac._ReplaySession(None, None, "https://cards.test/download", {})  # type: ignore[arg-type]
    replay.pdfs = {"https://acme.test/card.pdf": "abc"}
    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(run())


def test_replay_answers_404_for_a_read_card_asked_under_another_folder(
    tmp_path: Path,
) -> None:
    """Brusol files each card under the month it uploaded it, so the
    extractor asks the folder of the month before delivery first. The site
    answered 404 there and the walk moved on to the card the row records;
    refused as a network error in a replay, the month could never be
    replayed. The same file under another folder gets the 404 the site gave,
    and any other URL the row never read is still refused."""
    (tmp_path / "electricity-2026-02-1").mkdir()
    (tmp_path / "electricity-2026-02-1/abc.pdf").write_bytes(b"%PDF kept")
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    card = "EV-0226-GRS-BXL-nl.pdf"
    replay.pdfs = {f"https://www.brusol.be/sites/default/files/2026-02/{card}": "abc"}

    async def status(url: str) -> int:
        async with replay.get(url) as resp:
            return int(resp.status)

    assert (
        asyncio.run(status(f"https://www.brusol.be/sites/default/files/2026-01/{card}"))
        == 404
    )
    assert (
        asyncio.run(status(f"https://www.brusol.be/sites/default/files/2026-02/{card}"))
        == 200
    )
    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(
            status("https://www.brusol.be/sites/default/files/2026-01/other.pdf")
        )


@pytest.mark.parametrize(
    ("read", "asked", "other"),
    [
        (
            "2026-10/EV-1126-GGS-nl_0.pdf",
            "2026-11/EV-1126-GGS-nl.pdf",
            "2026-11/EV-1226-GGS-nl.pdf",
        ),
        (
            "inline-files/EV-0126-GSVI3-nl%20PDF_1.pdf",
            "inline-files/EV-0126-GSVI3-nl.pdf",
            "inline-files/EV-0126-GS3JV-nl.pdf",
        ),
        (
            "2026-11/EV-1126-GS3JV-nl.pdf",
            "2026-10/EV-1126-GS3JV-nl_0.pdf",
            "2026-10/EV-1126-GS3JV-nl-2_0512.pdf",
        ),
        (
            "2026-11/EV-1126-GS3JV-nl-2_0512.pdf",
            "2026-10/EV-1126-GS3JV-nl-2_0512_0.pdf",
            "2026-11/EV-1126-GS3JV-nl-2_0612.pdf",
        ),
        (
            "2026-11/acme_2026_11.pdf",
            "2026-10/acme_2026_11.pdf",
            "2026-11/acme_2026_12.pdf",
        ),
    ],
)
def test_replay_answers_404_for_another_upload_of_a_read_card(
    tmp_path: Path, read: str, asked: str, other: str
) -> None:
    """EnergyVision corrects a card by uploading it again, which adds to its
    name, and the walk asks the plain name in each folder first. The site has
    none there, so a row read on the corrected upload was refused as a network
    error and never replayed. Another month's card, another product's or a
    later version is still refused, and so is a file whose name ends in a
    number of its own."""
    (tmp_path / "electricity-2026-11-1").mkdir()
    (tmp_path / "electricity-2026-11-1/abc.pdf").write_bytes(b"%PDF kept")
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    files = "https://www.energyvision.be/sites/default/files/"
    replay.pdfs = {files + read: "abc"}

    async def status(url: str) -> int:
        async with replay.get(files + url) as resp:
            return int(resp.status)

    assert asyncio.run(status(asked)) == 404
    assert asyncio.run(status(read)) == 200
    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(status(other))


def test_replay_answers_404_for_a_read_card_asked_under_its_other_spelling(
    tmp_path: Path,
) -> None:
    """Mega's October 2026 professional fixed cards are named "-Fix.pdf"
    where every earlier one said "-Fixed.pdf", and the walk asks the old
    spelling first. The site answers 404 there; refused as a network error in
    a replay, the walk never reached the card the row read, and the three Zen
    Fixed rows could never be replayed. A spelling the row never read and
    whose other spelling it did not read either is still refused."""
    (tmp_path / "electricity-2026-10-1").mkdir()
    (tmp_path / "electricity-2026-10-1/abc.pdf").write_bytes(b"%PDF kept")
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    base = "https://my.mega.be/resources/tarif/Mega-FR-EL-B2B-WL-102026-Zen0110"
    replay.pdfs = {f"{base}-Fix.pdf": "abc"}

    async def status(url: str) -> int:
        async with replay.get(url) as resp:
            return int(resp.status)

    assert asyncio.run(status(f"{base}-Fixed.pdf")) == 404
    assert asyncio.run(status(f"{base}-Fix.pdf")) == 200
    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(status(f"{base.replace('Zen', 'Cosy')}-Fixed.pdf"))


def test_replay_answers_404_for_the_dutch_edition_a_row_never_read(
    tmp_path: Path,
) -> None:
    """A Bolt professional card's offer is read off its Dutch edition. A row
    captured before that read only the French card, and refusing the Dutch
    one as a network error would leave it unreplayable: it answers 404, and
    the parse falls back to the French reading the row was made on. A row
    that did read the Dutch card is served it."""
    (tmp_path / "electricity-2026-10-1").mkdir()
    (tmp_path / "electricity-2026-10-1/abc.pdf").write_bytes(b"%PDF french")
    (tmp_path / "electricity-2026-10-1/def.pdf").write_bytes(b"%PDF dutch")
    replay = ac._ReplaySession(None, tmp_path, None)  # type: ignore[arg-type]
    french = (
        "https://files.boltenergie.be/pricelists/fix/plenty_fix_pro_el_fr_202610.pdf"
    )
    dutch = french.replace("_el_fr_", "_el_nl_")
    replay.pdfs = {french: "abc"}

    async def status(url: str) -> int:
        async with replay.get(url) as resp:
            return int(resp.status)

    assert asyncio.run(status(dutch)) == 404
    replay.pdfs = {french: "abc", dutch: "def"}
    assert asyncio.run(status(dutch)) == 200


@pytest.mark.parametrize(
    ("status", "error", "failed"),
    [
        (404, None, False),
        (503, None, True),
        (429, None, True),
        (None, TimeoutError(), True),
    ],
)
def test_a_kept_card_that_did_not_download_marks_the_replay(
    monkeypatch: pytest.MonkeyPatch,
    status: int | None,
    error: BaseException | None,
    failed: bool,
) -> None:
    """A kept card that does not come back for a reason unrelated to the card
    marks the replay, so the parser stamp is not moved over the rows it
    missed. A 404 says the card is not kept: retrying tomorrow finds nothing
    more, so it does not hold the stamp."""
    import live_check  # type: ignore[import-not-found]

    monkeypatch.setattr(live_check, "_RETRY_BACKOFF_S", (0.0,))
    answered = status

    class _Response:
        async def __aenter__(self) -> _Response:
            if error is not None:
                raise error
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        @property
        def status(self) -> int:
            assert answered is not None
            return answered

        async def read(self) -> bytes:
            return b"%PDF kept"

    class _Session:
        def get(self, _url: str, **_kw: object) -> _Response:
            return _Response()

    replay = ac._ReplaySession(
        _Session(),  # type: ignore[arg-type]
        None,
        "https://cards.test/download",
        {"abc": "electricity-2026-09/abc.pdf"},
    )
    replay.pdfs = {"https://acme.test/card.pdf": "abc"}

    async def run() -> bytes:
        async with replay.get("https://acme.test/card.pdf") as resp:
            return await _pdf.read_capped(resp, "https://acme.test/card.pdf")

    with pytest.raises((aiohttp.ClientConnectionError, TimeoutError)):
        asyncio.run(run())
    assert replay.download_failed is failed


def test_a_kept_card_download_is_retried_before_it_holds_the_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-render downloads every kept card, about 1500, and one blip among
    them held the stamp and repeated the whole re-render the next day. The
    download is retried like a live fetch, so a 503 that clears on the
    second try costs nothing."""
    import live_check  # type: ignore[import-not-found]

    monkeypatch.setattr(live_check, "_RETRY_BACKOFF_S", (0.0,))
    answers = [503, 200]

    class _Content:
        async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
            yield b"%PDF kept"

    class _Response:
        content_length = None
        content = _Content()

        def __init__(self) -> None:
            self.status = answers.pop(0)

        async def __aenter__(self) -> _Response:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    class _Session:
        def get(self, _url: str, **_kw: object) -> _Response:
            return _Response()

    replay = ac._ReplaySession(
        _Session(),  # type: ignore[arg-type]
        None,
        "https://cards.test/download",
        {"abc": "electricity-2026-09/abc.pdf"},
    )
    replay.pdfs = {"https://acme.test/card.pdf": "abc"}

    async def run() -> bytes:
        async with replay.get("https://acme.test/card.pdf") as resp:
            return await _pdf.read_capped(resp, "https://acme.test/card.pdf")

    assert asyncio.run(run()) == b"%PDF kept"
    assert not answers
    assert replay.download_failed is False


async def test_the_parser_stamp_waits_for_a_replay_that_could_not_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every OCTA+ row stores its card folded to a reference, so replaying it
    downloads the kept copy. When that download failed the row was reported
    and left as it was, the new digest was stamped anyway, and the next run
    replayed nothing: the rows a parser fix existed to heal stayed wrong
    behind a green run, and the integration reads a closed month from here
    first. The stamp now moves only once a replay has had its cards."""
    session = _Session({CARD_URL: "price=0.2 month=augustus 2026"})
    extractor = _extractor(_text_fetch(session, {"version": "plain"}, []))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    assert (tmp_path / "parser.txt").read_text().splitlines()[0] == "digest-a"

    replay_all = ac._replay_all

    async def _failing(*args: Any, **kwargs: Any) -> None:
        await replay_all(*args, **kwargs)
        args[3].download_failed = True

    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    monkeypatch.setattr(ac, "_replay_all", _failing)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    assert (tmp_path / "parser.txt").read_text().splitlines()[0] == "digest-a"

    # The next run gets its cards, and only then is the parser recorded.
    monkeypatch.setattr(ac, "_replay_all", replay_all)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    assert (tmp_path / "parser.txt").read_text().splitlines()[0] == "digest-b"


async def test_a_replay_leaves_no_download_folder_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every replay made a folder for the kept cards it downloads and never
    removed it, a re-render's every card included: 19 028 of them on one
    machine. The folder goes with the replay."""
    import tempfile

    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    out = tmp_path / "out"
    session = _Session({CARD_URL: "price=0.2 month=augustus 2026"})
    extractor = _extractor(_text_fetch(session, {"version": "plain"}, []))
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(out, extractors=[extractor], now=august, sleep=_no_sleep)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(out, extractors=[extractor], now=august, sleep=_no_sleep)
    assert summary.replayed
    assert list(temp.iterdir()) == []


async def test_a_pdf_is_filed_under_the_month_of_the_card_not_the_day_taken(
    tmp_path: Path,
) -> None:
    """A card labelled August and captured in September goes to August's
    release directory, a mirrored month to its own month, and bytes no row
    names (a card whose parse failed) to the month they were captured in."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession(
        {
            PDF_URL: b"%PDF august",
            "https://acme.test/july.pdf": b"%PDF july",
            "https://acme.test/broken.pdf": b"%PDF broken",
        }
    )

    def render(payload: bytes) -> str:
        return payload.decode()

    async def read(url: str) -> str:
        return await _pdf._pdf_text(
            session,  # type: ignore[arg-type]
            url,
            variant="plain",
            timeout=5,
            render=render,
        )

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await read(PDF_URL)
        return make_snapshot(
            supplier="acme", contract=contract, publication_label="augustus 2026"
        )

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        if month.month != 7:
            return None
        await read("https://acme.test/july.pdf")
        return make_snapshot(
            supplier="acme", contract=contract, publication_label="2026-07"
        )

    async def broken(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await read("https://acme.test/broken.pdf")
        raise ExtractorError("could not parse the card")

    acme = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        fetch_for_month=fetch_for_month,
    )
    summary = await ac.archive(
        out,
        extractors=[acme, _extractor(broken, sid="beta")],
        pdf_dir=pdfs,
        backfill_months=2,
        now=NOW,
        sleep=_no_sleep,
    )
    assert summary.pdfs_saved == 3
    august = hashlib.sha256(b"%PDF august").hexdigest()
    july = hashlib.sha256(b"%PDF july").hexdigest()
    broken_digest = hashlib.sha256(b"%PDF broken").hexdigest()
    assert (pdfs / f"electricity-2026-08/{august}.pdf").exists()
    assert (pdfs / f"electricity-2026-07/{july}.pdf").exists()
    assert (pdfs / f"electricity-2026-09/{broken_digest}.pdf").exists()
    assert sorted(p.name for p in pdfs.iterdir()) == [
        "electricity-2026-07",
        "electricity-2026-08",
        "electricity-2026-09",
    ]


async def test_a_backfilled_pdf_whose_upload_failed_is_offered_again(
    tmp_path: Path,
) -> None:
    """The rows go out even when the upload of their PDFs fails, so a held
    month whose PDF never reached the manifest is asked for again, for its
    bytes alone: the row is left as it was, and once the manifest records
    the PDF the month is not asked for any more."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession(
        {PDF_URL: b"%PDF sep", "https://acme.test/aug.pdf": b"%PDF aug"}
    )
    asked: list[date] = []

    async def read(url: str) -> str:
        return await _pdf._pdf_text(
            session,  # type: ignore[arg-type]
            url,
            variant="plain",
            timeout=5,
            render=lambda payload: payload.decode(),
        )

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await read(PDF_URL)
        return make_snapshot(
            supplier="acme", contract=contract, publication_label="september 2026"
        )

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        if month.month != 8:
            return None
        await read("https://acme.test/aug.pdf")
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.21),
            publication_label="2026-08",
        )

    acme = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
        fetch_for_month=fetch_for_month,
    )
    august = hashlib.sha256(b"%PDF aug").hexdigest()
    september = hashlib.sha256(b"%PDF sep").hexdigest()
    row = out / "cards/acme/acme_fix/wallonia/2026-08.json"
    await ac.archive(
        out,
        extractors=[acme],
        pdf_dir=pdfs,
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
    )
    assert (pdfs / f"electricity-2026-08/{august}.pdf").exists()
    written = row.read_bytes()

    # The upload failed: the rows were pushed, pdfs.json never heard of them.
    shutil.rmtree(pdfs)
    asked.clear()
    summary = await ac.archive(
        out,
        extractors=[acme],
        pdf_dir=pdfs,
        backfill_months=1,
        now=NOW.replace(day=12),
        sleep=_no_sleep,
    )
    assert asked == [date(2026, 8, 1)]
    assert (summary.reoffered, summary.backfilled) == (1, 0)
    assert (pdfs / f"electricity-2026-08/{august}.pdf").read_bytes() == b"%PDF aug"
    assert row.read_bytes() == written

    # Uploaded at last: the month is held and nothing is asked again.
    (out / "pdfs.json").write_text(
        json.dumps(
            {
                august: f"electricity-2026-08/{august}.pdf",
                september: f"electricity-2026-09/{september}.pdf",
            }
        )
    )
    shutil.rmtree(pdfs)
    asked.clear()
    summary = await ac.archive(
        out,
        extractors=[acme],
        pdf_dir=pdfs,
        backfill_months=1,
        now=NOW.replace(day=13),
        sleep=_no_sleep,
    )
    assert (asked, summary.reoffered) == ([], 0)
    assert not pdfs.exists()


@contextmanager
def _ocr_engine(read_pdf: object) -> Iterator[None]:
    """Stand a fake ``ocr_price_cards`` in front of the archiver's import.

    The real engine needs Python 3.14 and is installed by the card-archive
    workflow alone; what these tests are about is what the archiver does
    with its answer.
    """
    module = types.ModuleType("ocr_price_cards")
    module.read_pdf = read_pdf  # type: ignore[attr-defined]
    sys.modules["ocr_price_cards"] = module
    try:
        yield
    finally:
        del sys.modules["ocr_price_cards"]


def _page_image_fetch(session: _PdfSession, min_chars: int | None = None) -> Fetch:
    """A supplier whose card carries no text layer, the way Ecofix's does,
    held to ``min_chars`` where its reader sets a floor of its own."""

    def render(_payload: bytes) -> str:
        raise CardNotReadableError(
            "card has no text layer: 172 characters", min_chars=min_chars
        )

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        # The canned session while it holds the card; once the test empties
        # it, the session handed in, which in a retry is the kept copy.
        reader = session if PDF_URL in session.pdfs else _session
        text = await _pdf._pdf_text(
            reader,  # type: ignore[arg-type]
            PDF_URL,
            variant="plain",
            timeout=5,
            render=render,
        )
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.2 if "11,81" in text else 0.0),
            publication_label="september 2026",
            source_url=PDF_URL,
        )

    return fetch


async def test_a_page_image_card_is_read_by_ocr_and_the_row_says_so(
    tmp_path: Path,
) -> None:
    """The last resort. The card downloaded, carries no text layer and no
    parser can read it; the engine reads one off its pixels, the supplier's
    own extractor parses that, and the row records that it was read that
    way so an installation reading the row can tell its user."""
    out = tmp_path / "out"
    session = _PdfSession({PDF_URL: b"%PDF page images"})
    read = "Maandprijs: 11,81 11,81 11,81 11,81\n" * 40
    with _ocr_engine(lambda payload, strict: SimpleNamespace(trusted_text=read)):
        summary = await ac.archive(
            out,
            extractors=[_extractor(_page_image_fetch(session))],
            now=NOW,
            sleep=_no_sleep,
        )
    assert summary.stored == 1
    assert summary.failed == []
    row = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert any(source.get("ocr") for source in row["_sources"])
    assert row["energy"]["single"] == 0.2
    # Nothing is left owing an explanation: the card parsed.
    assert not (out / "unparsed.json").exists()


@pytest.mark.parametrize(("floor", "stored"), [(None, 0), (300, 1)])
async def test_an_ocr_reading_is_held_to_the_floor_the_card_missed(
    tmp_path: Path, floor: int | None, stored: int
) -> None:
    """A reading of 396 characters is too little of a card under the
    readers' default floor, and enough for a supplier whose reader holds
    its cards to 300: the reading is held to the floor the card missed."""
    out = tmp_path / "out"
    session = _PdfSession({PDF_URL: b"%PDF page images"})
    read = "Maandprijs: 11,81 11,81 11,81 11,81\n" * 11
    assert 300 < len(read.strip()) < 600
    with _ocr_engine(lambda payload, strict: SimpleNamespace(trusted_text=read)):
        summary = await ac.archive(
            out,
            extractors=[_extractor(_page_image_fetch(session, floor))],
            now=NOW,
            sleep=_no_sleep,
        )
    assert summary.stored == stored


async def test_the_ocr_mark_survives_a_text_served_from_the_archive(
    tmp_path: Path,
) -> None:
    """A card whose bytes have not changed is served its stored text without
    the reader running at all, and the reader is what discovers that the card
    has no text layer. So the fact lasted exactly one day: every row written
    after the first said the card had been read normally, and an installation
    reading those rows never told its user the prices came off pixels.

    Measured on the live archive before this: not one of 1.686 rows carried the
    mark, including four Ecofix months that are read off page images.
    """
    out = tmp_path / "out"
    session = _PdfSession({PDF_URL: b"%PDF page images"})
    read = "Maandprijs: 11,81 11,81 11,81 11,81\n" * 40

    # Day one: the reader refuses, the engine reads the pixels, the row says so.
    with _ocr_engine(lambda payload, strict: SimpleNamespace(trusted_text=read)):
        await ac.archive(
            out,
            extractors=[_extractor(_page_image_fetch(session))],
            now=NOW,
            sleep=_no_sleep,
        )
    row = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert any(source.get("ocr") for source in row["_sources"]), (
        "the fact belongs beside the text, or the next run cannot learn it"
    )

    # Day two: same bytes, so the stored text is served and no OCR runs. The
    # engine is not even installed, which is what proves it was not asked.
    await ac.archive(
        out,
        extractors=[_extractor(_page_image_fetch(session))],
        now=NOW,
        sleep=_no_sleep,
    )
    row = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert any(source.get("ocr") for source in row["_sources"]), (
        "a served text must not lose what the card is"
    )


async def test_a_row_read_from_the_card_itself_carries_no_ocr_mark(
    tmp_path: Path,
) -> None:
    """The key is written only when true, so every row already on the branch
    stays byte-identical and a day that changed nothing still commits
    nothing."""
    out = tmp_path / "out"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session, []))],
        now=NOW,
        sleep=_no_sleep,
    )
    row = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert not any(source.get("ocr") for source in row["_sources"])


async def test_an_ocr_engine_move_reads_only_the_page_image_cards_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine is installed from a pinned commit, so moving the pin moves
    its version, and a moved reader rendered every kept card afresh: about
    1500 downloads and half an hour, where only the cards read off their
    pixels can come out differently. Those are read again; a card with a text
    layer keeps its stored text, and the workflow keeps its ordinary budget."""
    read = "Maandprijs: 11,81 11,81 11,81 11,81\n" * 40
    engine: list[bytes] = []

    def read_pdf(payload: bytes, strict: bool) -> SimpleNamespace:
        engine.append(payload)
        return SimpleNamespace(trusted_text=read)

    def readers(ocr: str) -> None:
        monkeypatch.setattr(ac, "engine_version", lambda: f"0.4.0+{ocr}")

    readers("aaa")
    text_out, image_out = tmp_path / "text", tmp_path / "image"
    renders: list[bytes] = []
    text_session = _PdfSession({PDF_URL: b"%PDF v1"})
    image_session = _PdfSession({PDF_URL: b"%PDF page images"})
    with _ocr_engine(read_pdf):
        await ac.archive(
            text_out,
            extractors=[_extractor(_pdf_fetch(text_session, renders))],
            pdf_dir=tmp_path / "text-pdfs",
            now=NOW.replace(day=5),
            sleep=_no_sleep,
        )
        await ac.archive(
            image_out,
            extractors=[_extractor(_page_image_fetch(image_session))],
            pdf_dir=tmp_path / "image-pdfs",
            now=NOW.replace(day=5),
            sleep=_no_sleep,
        )
        assert (len(renders), len(engine)) == (1, 1)

        readers("bbb")
        assert not ac.rerender_due(text_out)
        await ac.archive(
            text_out,
            extractors=[_extractor(_pdf_fetch(text_session, renders))],
            pdf_dir=tmp_path / "text-pdfs",
            now=NOW.replace(day=6),
            sleep=_no_sleep,
        )
        # Only the kept copy is left, so the second reading is the replay's.
        image_session.pdfs.clear()
        summary = await ac.archive(
            image_out,
            extractors=[_extractor(_page_image_fetch(image_session))],
            pdf_dir=tmp_path / "image-pdfs",
            now=NOW.replace(day=6),
            sleep=_no_sleep,
        )
    assert summary.replayed == 1
    assert len(renders) == 1
    assert len(engine) == 2
    row = json.loads(
        (image_out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text()
    )
    assert any(source.get("ocr") for source in row["_sources"])


async def test_without_the_engine_a_page_image_card_is_refused_as_before(
    tmp_path: Path,
) -> None:
    """The engine is installed by one workflow and nowhere else. Without it
    the card fails exactly as it did, and is named on the sheet instead."""
    out = tmp_path / "out"
    session = _PdfSession({PDF_URL: b"%PDF page images"})
    assert "ocr_price_cards" not in sys.modules
    summary = await ac.archive(
        out,
        extractors=[_extractor(_page_image_fetch(session))],
        pdf_dir=tmp_path / "pdfs",
        now=NOW,
        sleep=_no_sleep,
    )
    assert summary.stored == 0
    assert len(summary.failed) == 1
    assert not (out / "cards/acme/acme_fix/wallonia/2026-09.json").exists()
    assert "acme/acme_fix/wallonia/2026-09" in json.loads(
        (out / "unparsed.json").read_text()
    )


async def test_a_reading_too_thin_to_price_on_is_refused(tmp_path: Path) -> None:
    """``trusted_text`` drops every line carrying a mark the engine refused,
    so a bad reading comes back short rather than wrong. Too short to price
    on is held to the same floor a text layer is, and the card is named on
    the sheet rather than written as a row of silent misses."""
    out = tmp_path / "out"
    session = _PdfSession({PDF_URL: b"%PDF page images"})
    with _ocr_engine(
        lambda payload, strict: SimpleNamespace(trusted_text="Maandprijs:")
    ):
        summary = await ac.archive(
            out,
            extractors=[_extractor(_page_image_fetch(session))],
            pdf_dir=tmp_path / "pdfs",
            now=NOW,
            sleep=_no_sleep,
        )
    assert summary.stored == 0
    assert "too little of a card to price on" in summary.failed[0]
    assert "acme/acme_fix/wallonia/2026-09" in json.loads(
        (out / "unparsed.json").read_text()
    )


async def test_a_card_nobody_could_read_is_tried_again_when_the_reader_changes(
    tmp_path: Path,
) -> None:
    """A card no reader could read cannot be fetched again: the supplier
    serves one url and overwrites it next month, so the kept bytes are the
    only copy there will ever be. The one thing that can change the answer
    is the reader, which is what parser.txt already tracks, so the retry
    runs on the same trigger the row replay does."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    base = "https://cards.test/releases/download"
    session = _PdfSession({PDF_URL: b"%PDF page images"})
    digest = hashlib.sha256(b"%PDF page images").hexdigest()

    # Day one: no engine, so the card is kept and named, and there is no row.
    await ac.archive(
        out,
        extractors=[_extractor(_page_image_fetch(session))],
        pdf_dir=pdfs,
        pdf_base_url=base,
        now=NOW,
        sleep=_no_sleep,
    )
    assert not (out / "cards/acme/acme_fix/wallonia/2026-09.json").exists()
    assert "acme/acme_fix/wallonia/2026-09" in json.loads(
        (out / "unparsed.json").read_text()
    )
    # The upload step records where the bytes landed; that is what a retry
    # fetches them back from.
    (out / "pdfs.json").write_text(
        json.dumps({digest: f"electricity-2026-09/{digest}.pdf"})
    )

    # Day two: the reader learnt to read it. The card is not re-fetched
    # (the session is empty); it is read back from the kept copy.
    read = "Maandprijs: 11,81 11,81 11,81 11,81\n" * 40
    with _ocr_engine(lambda payload, strict: SimpleNamespace(trusted_text=read)):
        summary = await ac.archive(
            out,
            extractors=[_extractor(_page_image_fetch(_PdfSession({})))],
            pdf_dir=pdfs,
            pdf_base_url=base,
            reparse=True,
            now=NOW,
            sleep=_no_sleep,
        )
    assert summary.reparsed == 1
    row = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert any(source.get("ocr") for source in row["_sources"])
    # Nothing left owing an explanation: the month has a row now.
    assert not (out / "unparsed.json").exists()


async def test_a_card_that_would_not_parse_is_still_named_on_the_sheet(
    tmp_path: Path,
) -> None:
    """Ecofix publishes page images some months and no reader can read them.
    The bytes are kept and uploaded like any other card, so the sheet has to
    say which card they are: a cell with the PDF and no JSON. The entry
    leaves by itself once a month parses."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    base = "https://cards.test/releases/download"
    session = _PdfSession({PDF_URL: b"%PDF page images"})

    def render(payload: bytes) -> str:
        return payload.decode()

    async def unreadable(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await _pdf._pdf_text(
            session,  # type: ignore[arg-type]
            PDF_URL,
            variant="plain",
            timeout=5,
            render=render,
        )
        raise ExtractorError("the card is a page image")

    await ac.archive(
        out,
        extractors=[_extractor(unreadable)],
        pdf_dir=pdfs,
        pdf_base_url=base,
        now=NOW,
        sleep=_no_sleep,
    )
    digest = hashlib.sha256(b"%PDF page images").hexdigest()
    assert json.loads((out / "unparsed.json").read_text()) == {
        "acme/acme_fix/wallonia/2026-09": [{"url": PDF_URL, "pdf": digest}]
    }
    # The upload step records where it landed; the sheet then links to it.
    (out / "pdfs.json").write_text(
        json.dumps({digest: f"electricity-2026-09/{digest}.pdf"})
    )
    ac._write_listings(out, base, None)
    url = f"{base}/electricity-2026-09/{digest}.pdf"
    coverage = (out / "coverage/acme.md").read_text()
    assert f"| acme_fix | wallonia | [pdf]({url}) (not parsed) |" in coverage
    assert (
        "- [acme](coverage/acme.md): 1 rows, 2026-09 to 2026-09"
        in (out / "coverage.md").read_text()
    )

    # A later run whose card parses leaves nothing behind to explain.
    session.pdfs[PDF_URL] = b"%PDF v1"
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session, []))],
        pdf_dir=pdfs,
        pdf_base_url=base,
        now=NOW,
        sleep=_no_sleep,
    )
    assert not (out / "unparsed.json").exists()
    # The legend still explains the mark; no cell carries it any more.
    assert "(not parsed) |" not in (out / "coverage/acme.md").read_text()


async def test_a_past_card_its_reader_refused_is_named_under_its_month(
    tmp_path: Path,
) -> None:
    """A reader answers None for a past month whose card it downloaded and
    would not read, so no error reaches the walk. Belvus's cards up to
    August 2026 were kept that way under the month of the run, with no row
    and no cell. Such a card is named under the month asked and filed there;
    a card of another month read on the way is not, its own row names it."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    base = "https://cards.test/releases/download"
    old_url = "https://acme.test/2026-08.pdf"
    session = _PdfSession({PDF_URL: b"%PDF v1", old_url: b"%PDF old layout"})
    digest = hashlib.sha256(b"%PDF old layout").hexdigest()
    reads: list[str] = []

    def render(payload: bytes) -> str:
        return payload.decode()

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        # July reads the live card on its way to None, August its own card.
        url = old_url if month == date(2026, 8, 1) else PDF_URL
        text = await _pdf._pdf_text(
            _session if isinstance(_session, ac._ReplaySession) else session,  # type: ignore[arg-type]
            url,
            variant="plain",
            timeout=5,
            render=render,
        )
        reads.append(url)
        if "parsed" not in text:
            return None
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.25),
            publication_label="augustus 2026",
            source_url=url,
        )

    extractor = replace(
        _extractor(_pdf_fetch(session, [])), fetch_for_month=fetch_for_month
    )
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        pdf_base_url=base,
        backfill_months=2,
        now=NOW,
        sleep=_no_sleep,
    )
    assert (summary.stored, summary.backfilled, summary.absent) == (1, 0, 2)
    assert json.loads((out / "unparsed.json").read_text()) == {
        "acme/acme_fix/wallonia/2026-08": [
            {"url": old_url, "pdf": digest, "via": "archive"}
        ]
    }
    assert (pdfs / f"electricity-2026-08/{digest}.pdf").exists()
    assert not (pdfs / f"electricity-2026-09/{digest}.pdf").exists()
    (out / "pdfs.json").write_text(
        json.dumps({digest: f"electricity-2026-08/{digest}.pdf"})
    )
    ac._write_listings(out, base, None)
    url = f"{base}/electricity-2026-08/{digest}.pdf"
    assert f"[pdf]({url}) (not parsed)" in (out / "coverage/acme.md").read_text()

    # A changed parser does not hand it to the live reader: the backfill
    # asks the supplier's archive for it again on every run.
    reads.clear()
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        pdf_base_url=base,
        backfill_months=2,
        reparse=True,
        now=NOW,
        sleep=_no_sleep,
    )
    assert summary.unreplayable == []
    assert reads.count(old_url) == 1
    assert "acme/acme_fix/wallonia/2026-08" in json.loads(
        (out / "unparsed.json").read_text()
    )

    # The day the reader reads it, the month has a row and the entry goes.
    session.pdfs[old_url] = b"%PDF old layout, parsed"
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        pdf_base_url=base,
        backfill_months=2,
        now=NOW,
        sleep=_no_sleep,
    )
    assert (out / "cards/acme/acme_fix/wallonia/2026-08.json").exists()
    assert not (out / "unparsed.json").exists()


async def test_a_card_inside_a_document_is_stored_once_not_twice(
    tmp_path: Path,
) -> None:
    """OCTA+'s archive answers with the card base64'd inside JSON. The bytes
    are kept as a release asset like any other card, so storing the base64 as
    well is the same PDF a second time, a third larger for the encoding: 150
    such texts held 80,9 MB of the branch's 111,5. The envelope is stored, the
    payload is a reference, and a replay puts the kept copy back."""
    import base64

    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    card = b"%PDF inside json" + b"\0padding" * 200
    envelope = (
        '{"Response":{"Ok":"True","TariffSheet":"data:application/pdf;base64,'
        + base64.b64encode(card).decode("ascii")
        + '"}}'
    )
    api = "https://acme.test/api/card"
    session = _Session({api: envelope})

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        body = await fetch_text(session, api)  # type: ignore[arg-type]
        payload = base64.b64decode(body.split("base64,")[1].rstrip('"}'))
        text = await _pdf.render_pdf(
            "plain", api, payload, lambda b: b.decode("latin-1")
        )
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.2 if "%PDF" in text else 0.0),
            publication_label="september 2026",
        )

    await ac.archive(
        out, extractors=[_extractor(fetch)], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    digest = hashlib.sha256(card).hexdigest()
    # Two texts are stored for this row: the render of the card, and the
    # envelope it arrived in. The envelope is the one under test.
    body = next(
        t.read_text()
        for t in (out / "texts").rglob("*.txt")
        if "TariffSheet" in t.read_text()
    )
    assert f"{{{{card:{digest}}}}}" in body, "the payload should be a reference"
    assert base64.b64encode(card).decode("ascii") not in body
    assert len(body) < len(envelope), "the stored text must be the smaller one"
    # The card itself is kept, which is what makes the reference resolvable.
    assert (pdfs / f"electricity-2026-09/{digest}.pdf").read_bytes() == card


async def test_a_folded_card_is_put_back_when_the_row_is_replayed(
    tmp_path: Path,
) -> None:
    """Folding is only safe because the unfolding works: a replay reads the
    envelope back, puts the kept card into it, and the parse sees exactly
    what it saw the first time -- without the supplier being reachable."""
    import base64

    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    card = b"%PDF inside json" + b"\0padding" * 200
    envelope = (
        '{"TariffSheet":"data:application/pdf;base64,'
        + base64.b64encode(card).decode("ascii")
        + '"}'
    )
    api = "https://acme.test/api/card"
    session = _Session({api: envelope})
    seen: list[str] = []

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        body = await fetch_text(session, api)  # type: ignore[arg-type]
        seen.append(body)
        payload = base64.b64decode(body.split("base64,")[1].rstrip('"}'))
        await _pdf.render_pdf("plain", api, payload, lambda b: b.decode("latin-1"))
        return make_snapshot(
            supplier="acme", contract=contract, publication_label="september 2026"
        )

    await ac.archive(
        out, extractors=[_extractor(fetch)], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    first = seen[-1]
    # The upload step records where the card landed, which is where a replay
    # fetches it back from.
    digest = hashlib.sha256(card).hexdigest()
    (out / "pdfs.json").write_text(
        json.dumps({digest: f"electricity-2026-09/{digest}.pdf"})
    )

    session.pages.clear()  # the supplier is gone; only the kept copy remains
    summary = await ac.archive(
        out,
        extractors=[_extractor(fetch)],
        pdf_dir=pdfs,
        reparse=True,
        now=NOW,
        sleep=_no_sleep,
    )
    assert summary.unreplayable == []
    assert summary.replayed == 1
    assert seen[-1] == first, "the replayed parse must read the same bytes"


async def test_a_card_handed_over_inside_json_is_still_kept_and_named(
    tmp_path: Path,
) -> None:
    """A provider that gets its card some other way than through a reader
    renders it through render_pdf; the archiver sees it there, keeps the
    bytes under the row's month and names the card in the row's sources,
    text and digest alike, so the row links to it and a replay finds it."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({CARD_URL: '{"sheet": "base64-ish"}'})

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await fetch_text(session, CARD_URL)  # type: ignore[arg-type]
        text = await _pdf.render_pdf(
            "aligned",
            "https://acme.test/sheet?name=x",
            b"%PDF from json",
            lambda p: "sheet text",
        )
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.2 if text == "sheet text" else 0.0),
            publication_label="september 2026",
        )

    summary = await ac.archive(
        out, extractors=[_extractor(fetch)], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    assert (summary.stored, summary.pdfs_saved, summary.rendered) == (1, 1, 1)
    digest = hashlib.sha256(b"%PDF from json").hexdigest()
    assert (
        pdfs / f"electricity-2026-09/{digest}.pdf"
    ).read_bytes() == b"%PDF from json"
    card = json.loads((out / "cards/acme/acme_fix/wallonia/2026-09.json").read_text())
    assert card["energy"]["single"] == 0.2
    kinds = {(s["variant"], s["url"]): s for s in card["_sources"]}
    sheet = kinds[("aligned", "https://acme.test/sheet?name=x")]
    assert sheet["pdf"] == digest
    assert (out / sheet["text"]).read_text() == "sheet text"
    assert ("text", CARD_URL) in kinds
    coverage = (out / "coverage/acme.md").read_text()
    assert "| acme_fix | wallonia | pdf json |" in coverage


async def test_a_row_that_read_no_pdf_links_its_page_and_its_json(
    tmp_path: Path,
) -> None:
    """A card parsed from a page links the text of that page on the branch
    where a PDF row links its card, and every month links what the parse
    produced; without a branch URL the cells still say which is which."""
    branch = "https://github.test/repo/blob/archive"
    summary = await ac.archive(
        tmp_path,
        extractors=[_extractor(_card_fetch("september 2026"))],
        archive_base_url=branch,
        now=NOW,
        sleep=_no_sleep,
    )
    assert summary.stored == 1
    row = json.loads(
        (tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json").read_text()
    )
    text = row["_sources"][0]["text"]
    assert (
        f"| acme_fix | wallonia | [page]({branch}/{text})"
        f" [json]({branch}/cards/acme/acme_fix/wallonia/2026-09.json) |"
    ) in (tmp_path / "coverage/acme.md").read_text()
    ac._write_coverage(tmp_path)
    assert (
        "| acme_fix | wallonia | page json |"
        in (tmp_path / "coverage/acme.md").read_text()
    )


async def test_a_replay_names_and_keeps_a_card_the_row_never_had(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirrored row written before a provider's card went through the
    seam names no PDF. When the parser changes and the row is replayed, the
    card the hook is handed is added to the row's sources and its bytes are
    filed under the row's month, so the row gets its link."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({"https://acme.test/sheet": '{"sheet": "base64-ish"}'})
    renders: list[bytes] = []

    def render_july(payload: bytes) -> str:
        renders.append(payload)
        return "july text"

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        if month.month != 7:
            return None
        await fetch_text(session, "https://acme.test/sheet")  # type: ignore[arg-type]
        text = await _pdf.render_pdf(
            "aligned", "https://acme.test/sheet?name=july", b"%PDF july", render_july
        )
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.2 if text == "july text" else 0.0),
            publication_label="2026-07",
        )

    acme = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_card_fetch("september 2026"),
        fetch_for_month=fetch_for_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(
        out,
        extractors=[acme],
        pdf_dir=pdfs,
        backfill_months=2,
        now=NOW,
        sleep=_no_sleep,
    )
    row = out / "cards/acme/acme_fix/wallonia/2026-07.json"
    card = json.loads(row.read_text())
    assert any("pdf" in s for s in card["_sources"])
    # Make it a row from before the seam: no card named, no bytes kept.
    card["_sources"] = [s for s in card["_sources"] if "pdf" not in s]
    row.write_text(json.dumps(card))
    shutil.rmtree(pdfs)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        out, extractors=[acme], pdf_dir=pdfs, now=NOW.replace(day=13), sleep=_no_sleep
    )
    assert (summary.replayed, summary.reparsed, summary.unreplayable) == (2, 1, [])
    card = json.loads(row.read_text())
    [sheet] = [s for s in card["_sources"] if "pdf" in s]
    digest = hashlib.sha256(b"%PDF july").hexdigest()
    assert sheet["pdf"] == digest
    assert sheet["variant"] == "aligned"
    assert (pdfs / f"electricity-2026-07/{digest}.pdf").read_bytes() == b"%PDF july"


def test_prune_drops_manifest_entries_older_than_the_retention(tmp_path: Path) -> None:
    (tmp_path / "pdfs.json").write_text(
        json.dumps(
            {
                "old": "electricity-2023-08/old.pdf",
                "kept": "electricity-2023-09-2/kept.pdf",
            }
        )
    )
    assert ac._prune(tmp_path, 36, date(2026, 9, 11)) == 1
    assert json.loads((tmp_path / "pdfs.json").read_text()) == {
        "kept": "electricity-2023-09-2/kept.pdf"
    }


def test_prune_keeps_a_pdf_a_kept_row_still_names(tmp_path: Path) -> None:
    """An unchanged card is uploaded once, under the month it was first
    captured in, and every later month's row names that copy: the manifest
    entry, and with it the release, stays while any kept row or card on the
    unparsed sheet names it. Pruned on its release month, a February row
    kept a year later linked a PDF the workflow had just deleted."""
    rows = tmp_path / "cards/acme/acme_fix/wallonia"
    rows.mkdir(parents=True)
    (rows / "2026-01.json").write_text(json.dumps({"_sources": [{"pdf": "jan"}]}))
    (rows / "2026-02.json").write_text(json.dumps({"_sources": [{"pdf": "jan"}]}))
    (tmp_path / "unparsed.json").write_text(
        json.dumps({"beta/beta_fix/wallonia/2026-03": [{"url": "u", "pdf": "img"}]})
    )
    (tmp_path / "pdfs.json").write_text(
        json.dumps(
            {
                "jan": "electricity-2026-01/jan.pdf",
                "img": "electricity-2026-01/img.pdf",
                "gone": "electricity-2026-01/gone.pdf",
            }
        )
    )
    assert ac._prune(tmp_path, 12, date(2027, 2, 10)) == 2
    assert not (rows / "2026-01.json").exists()
    assert json.loads((tmp_path / "pdfs.json").read_text()) == {
        "jan": "electricity-2026-01/jan.pdf",
        "img": "electricity-2026-01/img.pdf",
    }


async def test_a_supplier_not_answering_is_given_up_on_for_the_day(
    tmp_path: Path,
) -> None:
    """Three network failures in a row and the rest of that supplier's cards
    are skipped, live and backfill alike; a parse failure does not count,
    and another supplier is unaffected."""
    asked: list[str] = []

    async def blocked(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        asked.append(contract)
        raise ExtractorError(f"network error fetching {contract}: timeout")

    async def blocked_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(f"{contract}/{month:%Y-%m}")
        raise ExtractorError("network error fetching x: timeout")

    mega = SupplierExtractor(
        id="mega",
        label="Mega",
        contracts=tuple(
            Contract(id=c, label=c, kind="fixed", regions=frozenset({"wallonia"}))
            for c in ("a", "b", "c", "d", "e")
        ),
        fetch=blocked,
        fetch_for_month=blocked_month,
    )
    fine = _extractor(_card_fetch("september 2026"))
    summary = await ac.archive(
        tmp_path, extractors=[mega, fine], backfill_months=2, now=NOW, sleep=_no_sleep
    )
    # Each card is retried, so count the cards asked, not the attempts.
    assert list(dict.fromkeys(asked)) == ["a", "b", "c"]
    assert summary.given_up == ["mega"]
    assert len(summary.failed) == 3
    assert summary.stored == 1

    # A parse failure is not the network: it resets the count.
    asked.clear()
    calls = 0

    async def flaky(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        nonlocal calls
        calls += 1
        asked.append(contract)
        if calls % 3 == 0:
            raise ExtractorError("could not parse the card")
        raise ExtractorError("network error fetching x: timeout")

    mixed = SupplierExtractor(
        id="mixed",
        label="Mixed",
        contracts=tuple(
            Contract(id=c, label=c, kind="fixed", regions=frozenset({"wallonia"}))
            for c in ("a", "b", "c", "d", "e")
        ),
        fetch=flaky,
    )
    summary = await ac.archive(tmp_path, extractors=[mixed], now=NOW, sleep=_no_sleep)
    assert list(dict.fromkeys(asked)) == ["a", "b", "c", "d", "e"]
    assert summary.given_up == []


async def test_the_coverage_table_says_what_the_branch_holds(tmp_path: Path) -> None:
    """One table per supplier, one column per month on the branch, and each
    cell says how the month was captured; rewritten to the same bytes when
    nothing changed."""
    settled = {(2026, 8): 0.21}

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        price = settled.get((month.year, month.month))
        if price is None:
            return None
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=price),
            publication_label=f"{month:%Y-%m}",
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_card_fetch("september 2026"),
        fetch_for_month=fetch_for_month,
    )
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=2, now=NOW, sleep=_no_sleep
    )
    coverage = (tmp_path / "coverage/acme.md").read_text()
    assert "# acme" in coverage
    assert "| contract | region | 2026-08 | 2026-09 |" in coverage
    index = (tmp_path / "coverage.md").read_text()
    assert "- [acme](coverage/acme.md): 1 rows, 2026-08 to 2026-09" in index
    # August came from the supplier archive without reading a page.
    assert "| acme_fix | wallonia | json (mirror) | page json |" in coverage
    again = await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=2, now=NOW, sleep=_no_sleep
    )
    assert again.unchanged == 1
    assert (tmp_path / "coverage/acme.md").read_text() == coverage


async def test_a_person_can_get_from_a_month_to_its_pdf_and_its_json(
    tmp_path: Path,
) -> None:
    """Once the manifest says where a card's PDF landed, the coverage cell
    links to it beside the row's JSON; --index-only rewrites the table
    without fetching anything and drops the PDF index earlier versions
    wrote."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    extractor = _extractor(_pdf_fetch(session, []), contracts=("a", "b"))
    base = "https://cards.test/releases/download"
    branch = "https://github.test/repo/blob/archive"
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        pdf_base_url=base,
        archive_base_url=branch,
        now=NOW,
        sleep=_no_sleep,
    )
    digest = hashlib.sha256(b"%PDF v1").hexdigest()
    # Not uploaded yet: the PDF is named without a link, the JSON is linked.
    coverage = (out / "coverage/acme.md").read_text()
    assert (
        f"| a | wallonia | pdf [json]({branch}/cards/acme/a/wallonia/2026-09.json) |"
        in coverage
    )
    # The upload step recorded it; the index-only pass links everything up.
    (out / "pdfs.json").write_text(
        json.dumps({digest: f"electricity-2026-09/{digest}.pdf"})
    )
    (out / "pdfs.md").write_text("stale index")
    ac._write_listings(out, base, branch)
    url = f"{base}/electricity-2026-09/{digest}.pdf"
    coverage = (out / "coverage/acme.md").read_text()
    assert (
        f"| a | wallonia | [pdf]({url}) [json]({branch}/cards/acme/a/wallonia/2026-09.json) |"
        in coverage
    )
    assert (
        f"| b | wallonia | [pdf]({url}) [json]({branch}/cards/acme/b/wallonia/2026-09.json) |"
        in coverage
    )
    assert not (out / "pdfs.md").exists()


def test_a_month_links_to_its_own_card(tmp_path: Path) -> None:
    """A row settled on the next month's card names both, in the order of
    their urls, and Mega's January card sorts before December's: the cell
    links to the card the row is for, and to none while that one is not
    uploaded yet."""
    row = tmp_path / "cards/acme/acme_flex/wallonia/2025-12.json"
    row.parent.mkdir(parents=True)
    row.write_text(
        json.dumps(
            {
                "source_url": "https://acme.test/122025.pdf",
                "_sources": [
                    {
                        "url": "https://acme.test/012026.pdf",
                        "variant": "plain",
                        "text": "texts/2026-01/jan.txt",
                        "pdf": "1" * 64,
                    },
                    {
                        "url": "https://acme.test/122025.pdf",
                        "variant": "plain",
                        "text": "texts/2025-12/dec.txt",
                        "pdf": "2" * 64,
                    },
                ],
            }
        )
    )

    def cell(*uploaded: str) -> str:
        kept = {d: f"electricity-2025-12/{d}.pdf" for d in uploaded}
        (tmp_path / "pdfs.json").write_text(json.dumps(kept))
        ac._write_coverage(tmp_path, "https://cards.test")
        return (tmp_path / "coverage/acme.md").read_text().splitlines()[-1]

    own = f"[pdf](https://cards.test/electricity-2025-12/{'2' * 64}.pdf)"
    assert cell("1" * 64, "2" * 64) == f"| acme_flex | wallonia | {own} json |"
    assert cell("1" * 64) == "| acme_flex | wallonia | pdf json |"


def test_index_only_touches_nothing_but_the_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["archive_cards.py", "--out", str(tmp_path), "--index-only"]
    )
    monkeypatch.setattr(
        ac, "all_extractors", lambda: (_ for _ in ()).throw(AssertionError("fetched"))
    )
    (tmp_path / "pdfs.md").write_text("stale index")
    assert ac.main() == 0
    assert (tmp_path / "coverage.md").exists()
    assert not (tmp_path / "pdfs.md").exists()


def test_main_reads_the_clock_in_brussels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The providers read the running month through dt_util.now(), whose zone
    is UTC in a script until it is set: from 22:00 UTC on a month's last day a
    month closed in Brussels would still run."""
    dt_util.set_default_time_zone(UTC)
    monkeypatch.setattr(
        sys, "argv", ["archive_cards.py", "--out", str(tmp_path), "--index-only"]
    )
    assert ac.main() == 0
    assert dt_util.get_default_time_zone() == ZoneInfo("Europe/Brussels")


def test_a_supplier_that_left_the_branch_loses_its_sheet(tmp_path: Path) -> None:
    (tmp_path / "coverage").mkdir()
    (tmp_path / "coverage/gone.md").write_text("stale sheet")
    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-09.json"
    row.parent.mkdir(parents=True)
    row.write_text(json.dumps({"_sources": []}))
    ac._write_coverage(tmp_path)
    assert sorted(p.name for p in (tmp_path / "coverage").iterdir()) == ["acme.md"]
    assert (
        "| acme_fix | wallonia | json |" in (tmp_path / "coverage/acme.md").read_text()
    )


def test_targets_skip_the_custom_and_withdrawn_suppliers() -> None:
    live = _extractor(_card_fetch("x"))
    gone = _extractor(
        _card_fetch("x"), sid="dats24", deprecated_until=date(2026, 8, 31)
    )
    custom = _extractor(_card_fetch("x"), sid=SUPPLIER_CUSTOM)
    # The social tariff is a card like any other here: its rows leave the
    # protected customer's excise to the integration.
    social = _extractor(_card_fetch("x"), sid=SUPPLIER_SOCIAL)
    today = date(2026, 9, 11)
    assert [
        (e.id, c, r)
        for e, c, r in ac._targets([live, gone, custom, social], set(), today)
    ] == [("acme", "acme_fix", "wallonia"), ("social", "acme_fix", "wallonia")]
    # On the withdrawal day itself the supplier is still trading.
    assert len(ac._targets([gone], set(), date(2026, 8, 31))) == 1
    assert ac._targets([live], {"beta"}, today) == []
    assert len(ac._targets([live], {"acme"}, today)) == 1


def test_dats24_is_walked_again_once_its_product_is_withdrawn() -> None:
    """DATS 24 was dropped from the walk past its supplier withdrawal date,
    so the archive held none of the cards its households are billed on.
    Withdrawn at product level since issue #169, it is walked in both
    regions."""
    from custom_components.be_electricity_prices.providers import all_extractors

    assert [
        (e.id, c, r)
        for e, c, r in ac._targets(all_extractors(), {"dats24"}, date(2026, 11, 7))
    ] == [
        ("dats24", "dats24_groen_variabel", "flanders"),
        ("dats24", "dats24_groen_variabel", "wallonia"),
    ]


async def test_a_withdrawn_product_is_backfilled_to_its_first_signing_card(
    tmp_path: Path,
) -> None:
    """A household on a withdrawn product is billed on the card it signed for
    as long as it stays, and the supplier can drop those cards at any time.
    The backfill reaches back to the first one the product prices a signing
    on, further than the run's months, and never past the retention; a
    product still sold is asked for the run's months only."""
    asked: dict[str, list[str]] = {}

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.setdefault(contract, []).append(f"{month:%Y-%m}")
        return None

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_gone",
                label="Gone",
                kind="variable",
                regions=frozenset({"wallonia"}),
                withdrawn=date(2026, 8, 1),
                signing_cards_from=date(2025, 11, 1),
            ),
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_card_fetch("september 2026"),
        fetch_for_month=fetch_for_month,
    )
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=2, now=NOW, sleep=_no_sleep
    )
    assert asked["acme_fix"] == ["2026-08", "2026-07"]
    assert asked["acme_gone"][0] == "2026-08"
    assert asked["acme_gone"][-1] == "2025-11"
    assert len(asked["acme_gone"]) == 10
    asked.clear()
    await ac.archive(
        tmp_path,
        extractors=[extractor],
        backfill_months=2,
        keep_months=6,
        now=NOW,
        sleep=_no_sleep,
    )
    assert asked["acme_gone"][-1] == "2026-03"
    # A run asking no backfill, a capture alone, asks no month of it either.
    asked.clear()
    await ac.archive(
        tmp_path, extractors=[extractor], backfill_months=0, now=NOW, sleep=_no_sleep
    )
    assert asked == {}


def test_prune_removes_months_older_than_the_retention(tmp_path: Path) -> None:
    for month in ("2023-08", "2023-09", "2026-09"):
        card = tmp_path / "cards/acme/acme_fix/wallonia" / f"{month}.json"
        card.parent.mkdir(parents=True, exist_ok=True)
        card.write_text(json.dumps({"_sources": [{"text": f"texts/{month}/abc.txt"}]}))
        text = tmp_path / "texts" / month / "abc.txt"
        text.parent.mkdir(parents=True, exist_ok=True)
        text.write_text("x")
    assert ac._prune(tmp_path, 36, date(2026, 9, 11)) == 1
    assert not (tmp_path / "cards/acme/acme_fix/wallonia/2023-08.json").exists()
    assert (tmp_path / "cards/acme/acme_fix/wallonia/2023-09.json").exists()
    # The removed row's text goes with the texts no row names.
    assert ac._drop_unnamed_texts(tmp_path) == 1
    assert not (tmp_path / "texts/2023-08").exists()
    assert (tmp_path / "texts/2023-09/abc.txt").exists()


def test_prune_keeps_a_withdrawn_products_last_card(tmp_path: Path) -> None:
    """A withdrawn product's households are still billed on its last card,
    and Goedkope stroom has only its September 2025 row: pruned by its month,
    it went in October 2028 and left them with no card at all. A product's
    newest row stays, with the PDF it names; its older rows go as before."""
    rows = tmp_path / "cards/energyvision/energyvision_goedkope_stroom/flanders"
    rows.mkdir(parents=True)
    (rows / "2025-08.json").write_text(json.dumps({"_sources": [{"pdf": "aug"}]}))
    (rows / "2025-09.json").write_text(json.dumps({"_sources": [{"pdf": "sep"}]}))
    (tmp_path / "pdfs.json").write_text(
        json.dumps(
            {"aug": "electricity-2025-08/aug.pdf", "sep": "electricity-2025-09/sep.pdf"}
        )
    )
    assert ac._prune(tmp_path, 36, date(2028, 10, 3)) == 2
    assert not (rows / "2025-08.json").exists()
    assert (rows / "2025-09.json").exists()
    assert json.loads((tmp_path / "pdfs.json").read_text()) == {
        "sep": "electricity-2025-09/sep.pdf"
    }


def test_prune_keeps_a_text_a_kept_row_reads_from_an_older_month(
    tmp_path: Path,
) -> None:
    """A card published ahead of its month is stored in the month before:
    EBEM's October 2026 rows read texts kept under September. Pruned by the
    month it was stored in, that text went while its row stayed, and the row
    could not be replayed after the next parser change."""
    row = tmp_path / "cards/ebem/ebem_variable/flanders/2026-10.json"
    row.parent.mkdir(parents=True)
    row.write_text(json.dumps({"_sources": [{"text": "texts/2026-09/abc.txt"}]}))
    text = tmp_path / "texts/2026-09/abc.txt"
    text.parent.mkdir(parents=True)
    text.write_text("x")
    # The run whose cutoff is October 2026, a year later.
    ac._prune(tmp_path, 12, date(2027, 10, 5))
    ac._drop_unnamed_texts(tmp_path)
    assert row.exists()
    assert text.exists()


def test_months_before() -> None:
    assert ac._months_before(date(2026, 9, 11), 36) == "2023-09"
    assert ac._months_before(date(2026, 1, 1), 1) == "2025-12"
    assert ac._months_before(date(2026, 1, 1), 0) == "2026-01"


def test_main_writes_the_rows_the_replay_could_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the replay could not read again is kept as it was, and the walk
    printed it in its log alone. ``--unreplayable`` writes the list, one row
    a line with the reason, for the workflow to file; empty when every row
    replayed."""
    covered = [date(2026, 7, 1)]

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.2),
            publication_label=f"{month:%Y-%m}",
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_card_fetch("september 2026"),
        fetch_for_month=fetch_for_month,
        archive_covers=lambda _contract, _region, month: month >= covered[0],
    )
    archive = functools.partial(
        ac.archive, extractors=[extractor], now=NOW, sleep=_no_sleep
    )
    monkeypatch.setattr(ac, "archive", archive)
    listed = tmp_path / "unreplayable.txt"
    argv = ["archive_cards.py", "--out", str(tmp_path / "out")]
    argv += ["--unreplayable", str(listed)]
    monkeypatch.setattr(sys, "argv", [*argv, "--backfill", "4"])
    assert ac.main() == 0
    assert listed.read_text(encoding="utf-8") == ""
    # The supplier's archive no longer covers July: its row cannot be read
    # again and stays as it was.
    covered[0] = date(2026, 8, 1)
    monkeypatch.setattr(sys, "argv", [*argv, "--reparse"])
    assert ac.main() == 0
    assert listed.read_text(encoding="utf-8") == (
        "acme/acme_fix/wallonia/2026-07: supplier has no archive now\n"
    )


def test_main_fails_the_run_only_when_nothing_was_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def gone(*_args: Any) -> SupplierSnapshot:
        raise ExtractorError("HTTP 404 fetching x")

    monkeypatch.setattr(sys, "argv", ["archive_cards.py", "--out", str(tmp_path)])
    monkeypatch.setattr(ac, "all_extractors", lambda: (_extractor(gone),))
    assert ac.main() == 1
    monkeypatch.setattr(
        ac, "all_extractors", lambda: (_extractor(_card_fetch("september 2026")),)
    )
    assert ac.main() == 0


def test_a_failure_quoting_half_a_surrogate_pair_is_printed_and_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure can quote its card. Printed to a strict stream, or written
    to the workflow's list, it raised once the rows were written and failed
    a walk that had succeeded. It is shown as an escape."""

    def refuse(_payload: bytes, strict: bool) -> object:
        raise RuntimeError(f"no glyph for {_HALF_PAIR}")

    session = _PdfSession({PDF_URL: b"%PDF page images"})
    extractor = _extractor(_page_image_fetch(session))
    monkeypatch.setattr(ac, "all_extractors", lambda: (extractor,))
    printed = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(printed, encoding="utf-8"))
    report = tmp_path / "ocr_failed.txt"
    argv = ["archive_cards.py", "--out", str(tmp_path / "out")]
    monkeypatch.setattr(sys, "argv", [*argv, "--ocr-failures", str(report)])
    with _ocr_engine(refuse):
        assert ac.main() == 1
    sys.stdout.flush()
    line = (
        "acme/acme_fix/wallonia: CardNotReadableError: "
        "OCR could not read the card: no glyph for \\ud83d"
    )
    assert f"  failed {line}\n" in printed.getvalue().decode("utf-8")
    assert report.read_text(encoding="utf-8") == f"{line}\n"


async def test_a_card_read_after_its_month_replays_as_of_its_month(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Mega's card is asked at the running month's address, then at the one
    before. December's, read again on 2 January with January's not out, was
    never replayable again: the replay cannot tell that January's address had
    nothing, and once January's row holds a card there it answers for it."""
    address = "https://acme.test/{:%Y-%m}".format
    december, january = date(2026, 12, 1), date(2027, 1, 1)
    live = _Session({address(december): "month=december 2026"})
    parser = {"price": 0.1}

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        session = _session if isinstance(_session, ac._ReplaySession) else live
        month = datetime.now(UTC).date().replace(day=1)
        if session is live and address(month) not in live.pages:
            month = december
        text = await fetch_text(session, address(month))  # type: ignore[arg-type]
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=parser["price"]),
            publication_label=text.split("month=")[1],
            source_url=address(month),
        )

    async def walk(day: datetime, digest: str) -> Any:
        freezer.move_to(day)
        monkeypatch.setattr(ac, "_parser_digest", lambda: digest)
        return await ac.archive(
            tmp_path, extractors=[_extractor(fetch)], now=day, sleep=_no_sleep
        )

    row = tmp_path / "cards/acme/acme_fix/wallonia/2026-12.json"
    await walk(datetime(2027, 1, 2, 9, tzinfo=UTC), "digest-a")
    assert json.loads(row.read_text())["_seen_on"] == "2027-01-02"

    # A parser change before January's card is out, then one after it.
    for day, digest, price in ((3, "digest-b", 0.2), (12, "digest-c", 0.3)):
        parser["price"] = price
        if day == 12:
            live.pages[address(january)] = "month=januari 2027"
            row.write_text(row.read_text().replace('"single": 0.2', '"single": 0.1'))
        summary = await walk(datetime(2027, 1, day, 9, tzinfo=UTC), digest)
        assert summary.unreplayable == []
        card = json.loads(row.read_text())
        assert card["energy"]["single"] == price
        assert card["publication_label"] == "december 2026"
        assert [s["url"] for s in card["_sources"]] == [address(december)]


async def test_a_row_priced_on_a_sibling_card_replays_from_the_siblings_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bolt Plenty Online came to be priced at the index the Online card
    implies, and its rows, captured before, named only its own card. The
    replay asked for the Online card, which the offline session refuses, and
    every month of the contract stayed on the old price for good. The
    supplier's other rows of the same month hold that card."""
    base_url, plus_url = "https://acme.test/base", "https://acme.test/plus"
    session = _Session(
        {base_url: "price=0.2 month=augustus 2026", plus_url: "month=augustus 2026"}
    )
    parser = {"reads_base": ""}

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        url = plus_url if contract == "acme_plus" else base_url
        own = await fetch_text(session, url)  # type: ignore[arg-type]
        price = 0.1
        if contract == "acme_base" or parser["reads_base"]:
            base = await fetch_text(session, base_url)  # type: ignore[arg-type]
            price = float(base.split(" ")[0].split("=")[1])
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=price),
            publication_label=own.split("month=")[1],
            source_url=plus_url,
        )

    extractor = _extractor(fetch, contracts=("acme_base", "acme_plus"))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    row = tmp_path / "cards/acme/acme_plus/wallonia/2026-08.json"
    assert json.loads(row.read_text())["energy"]["single"] == 0.1

    session.pages[base_url] = "price=0.3 month=september 2026"
    session.pages[plus_url] = "month=september 2026"
    parser["reads_base"] = "yes"
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    hits_before = session.hits
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW.replace(day=18), sleep=_no_sleep
    )
    assert summary.unreplayable == []
    card = json.loads(row.read_text())
    # August's own base card, not September's live one.
    assert card["energy"]["single"] == 0.2
    assert card["publication_label"] == "augustus 2026"
    # The row now names the card it read, so the next replay needs no help.
    assert len(card["_sources"]) == 2
    assert session.hits == hits_before + 2  # the live walk, one read a card


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Current{}/agilisonline/nl", "Current{}/par/agilisonline/offtake/nl"),
        ("Current{}/par/agilisonline/nl", "Current{}/par/agilisonline/offtake/nl"),
        (
            "Historical{}/par/2025-10/dynamic15/nl",
            "Historical{}/par/2025-10/dynamic15/offtake/nl",
        ),
    ],
)
async def test_a_card_whose_address_moved_replays_from_the_row_that_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str, after: str
) -> None:
    """Energy Knights put every card under "par" in October 2026, and under
    "offtake" in December. Its rows name the old address, the replayed parse
    asks for the new one, and the offline session refused it: in October all
    72 rows became unreplayable although each held its card's text."""
    old, new = (
        "https://www.energyknights.be/website/get" + path.format("Tariffchart")
        for path in (before, after)
    )
    session = _Session({old: "price=0.2 month=augustus 2026"})
    where = {"url": old}

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        text = await fetch_text(session, where["url"])  # type: ignore[arg-type]
        fields = dict(part.split("=", 1) for part in text.split(" ", 1))
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=float(fields["price"])),
            publication_label=fields["month"],
            source_url=where["url"],
        )

    extractor = _extractor(fetch)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)

    where["url"] = new
    session.pages = {new: "price=0.3 month=september 2026"}
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW.replace(day=18), sleep=_no_sleep
    )
    assert summary.unreplayable == []
    card = json.loads(
        (tmp_path / "cards/acme/acme_fix/wallonia/2026-08.json").read_text()
    )
    assert card["publication_label"] == "augustus 2026"
    assert [s["url"] for s in card["_sources"]] == [new]
    assert ac._moved_url(new) is None


async def test_the_next_months_text_never_shadows_a_rows_own_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay seeds the FOLLOWING month's sources so a settlement that
    reads that card can resolve offline (EBEM's index, Trevion's two). It must
    seed them behind the row's own, never over them.

    The memo is keyed by URL, and several suppliers publish every month at one
    unchanging "current" address. Seeding the follower first replayed Ecofix's
    six August 2026 rows as September cards, label, validity and price alike.
    Here both months are served from one URL with different content, and
    August must come back as August.
    """
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        if month.month != 8:
            return None
        return await _pdf_fetch(session, renders)(_session, contract, region)

    live = _pdf_fetch(session, renders)
    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=live,
        fetch_for_month=fetch_for_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    # August is captured off the "v1" card, then September replaces it at the
    # same URL, which is what a "current" address does.
    await ac.archive(
        tmp_path / "out",
        extractors=[extractor],
        pdf_dir=pdfs,
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
    )
    august = out / "cards/acme/acme_fix/wallonia/2026-08.json"
    before = json.loads(august.read_text())
    session.pdfs[PDF_URL] = b"%PDF v2"
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    after = json.loads(august.read_text())
    assert after["energy"] == before["energy"], "August replayed as another month"
    assert after["publication_label"] == before["publication_label"]


async def test_a_fixed_resolver_never_files_the_next_card_over_a_closed_month(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Elegant renamed its files for November 2026, so the walk of 1
    November still read October's card under the old name and filed it under
    October. Once the resolver was fixed, the replay of that row asked the new
    name, which the row never held, and the November row answered it: three
    October rows came out as November's cards, prices and all (issue #156).
    A replay that reads another month's card keeps the row as it was."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    old_url, new_url = (
        "https://acme.test/FlexCard.pdf",
        "https://acme.test/Flex%20Card.pdf",
    )
    session = _PdfSession({old_url: b"%PDF oktober"})
    renders: list[bytes] = []
    address = [old_url]

    def render(payload: bytes) -> str:
        renders.append(payload)
        return f"card text for {payload.decode()}"

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        replaying = isinstance(_session, ac._ReplaySession)
        text = await _pdf._pdf_text(
            _session if replaying else session,  # type: ignore[arg-type]
            address[0],
            variant="plain",
            timeout=5,
            render=render,
        )
        october = "oktober" in text
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.1987 if october else 0.219),
            publication_label="oktober 2026" if october else "november 2026",
            source_url=address[0],
        )

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=fetch,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    october = out / "cards/acme/acme_fix/wallonia/2026-10.json"
    before = json.loads(october.read_text())
    assert before["publication_label"] == "oktober 2026"
    # The supplier serves November under its new name and the resolver now
    # asks that name, which is also a parser change: every row is replayed.
    session.pdfs = {new_url: b"%PDF november"}
    address[0] = new_url
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        now=datetime(2026, 11, 3, 12, 0, tzinfo=UTC),
        sleep=_no_sleep,
    )
    november = json.loads(
        (out / "cards/acme/acme_fix/wallonia/2026-11.json").read_text()
    )
    assert november["publication_label"] == "november 2026"
    after = json.loads(october.read_text())
    assert after == before, "October was filed over with November's card"
    assert any(
        line.startswith("acme/acme_fix/wallonia/2026-10: reads 2026-11's card")
        for line in summary.unreplayable
    )


async def test_a_reader_upgrade_reads_a_rows_own_card_not_the_next_months(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a reader upgrade a row's own text is not seeded, so its card is
    read afresh from the kept copy. The next month's text at the same URL
    must not stand in for it: the replay of 9 October 2026 filed October's
    TotalEnergies cards into the September rows, prices and all, while the
    rows still named September's PDF.
    """
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        if month.month != 8:
            return None
        return await _pdf_fetch(session, renders)(_session, contract, region)

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_pdf_fetch(session, renders),
        fetch_for_month=fetch_for_month,
    )
    _readers(monkeypatch, "pypdf==1 render=a")
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
    )
    august = out / "cards/acme/acme_fix/wallonia/2026-08.json"
    before = json.loads(august.read_text())
    session.pdfs[PDF_URL] = b"%PDF v2"
    _readers(monkeypatch, "pypdf==2 render=a")
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    after = json.loads(august.read_text())
    assert after["energy"] == before["energy"], "August replayed as another month"
    assert ac.read_text(out / after["_sources"][0]["text"]) == "card text for %PDF v1"


async def test_a_parser_reading_another_variant_reads_a_rows_own_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser change that reads a card with another reader variant asks
    a key the row's own text is not seeded under. At one unchanging address
    the next month's row holds that key, and its text must not answer it:
    the closed month would replay on the next card while still naming its
    own PDF. The kept copy answers it, read afresh.
    """
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    renders: list[bytes] = []
    variant = ["plain"]

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        if month.month != 8:
            return None
        return await _pdf_fetch(session, renders, variant)(_session, contract, region)

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_fix",
                label="Fix",
                kind="fixed",
                regions=frozenset({"wallonia"}),
            ),
        ),
        fetch=_pdf_fetch(session, renders, variant),
        fetch_for_month=fetch_for_month,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
    )
    august = out / "cards/acme/acme_fix/wallonia/2026-08.json"
    before = json.loads(august.read_text())
    session.pdfs[PDF_URL] = b"%PDF v2"
    variant[0] = "layout"
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    after = json.loads(august.read_text())
    assert after["energy"] == before["energy"], "August replayed as another month"
    assert after["_sources"][0]["variant"] == "layout"
    assert ac.read_text(out / after["_sources"][0]["text"]) == "card text for %PDF v1"


async def test_a_next_months_card_other_readers_made_still_settles_a_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that settles on the next month's card reads that card's text off
    the next month's row, whose kept copy the replay does not hold. After a
    reader upgrade that text is seeded all the same, and the next month's
    row renders its own card afresh; left out, the row was not replayable."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    august, september = "https://acme.test/aug.pdf", "https://acme.test/sep.pdf"
    session = _PdfSession({august: b"%PDF aug", september: b"%PDF sep"})
    settles = False

    async def read(_session: Any, url: str) -> str:
        reader = session if url in session.pdfs else _session
        return await _pdf._pdf_text(
            reader,  # type: ignore[arg-type]
            url,
            variant="plain",
            timeout=5,
            render=lambda payload: f"card text for {payload.decode()}",
        )

    def snapshot(contract: str, label: str, url: str) -> SupplierSnapshot:
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.2),
            publication_label=label,
            source_url=url,
        )

    async def fetch(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        await read(_session, september)
        return snapshot(contract, "september 2026", september)

    async def fetch_for_month(
        _session: Any, contract: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        if month.month != 8:
            return None
        await read(_session, august)
        if settles:
            await read(_session, september)
        return snapshot(contract, "augustus 2026", august)

    extractor = replace(_extractor(fetch), fetch_for_month=fetch_for_month)
    _readers(monkeypatch, "pypdf==1 render=a")
    await ac.archive(
        out,
        extractors=[extractor],
        pdf_dir=pdfs,
        backfill_months=1,
        now=NOW,
        sleep=_no_sleep,
    )
    assert (out / "cards/acme/acme_fix/wallonia/2026-08.json").exists()
    session.pdfs.clear()
    settles = True
    _readers(monkeypatch, "pypdf==2 render=a")
    summary = await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW, sleep=_no_sleep
    )
    assert (summary.replayed, summary.unreplayable) == (2, [])
    assert not ac.rerender_due(out)


def _settling_rows(
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    august: list[tuple[str, str, str]],
    september: list[tuple[str, str, str]],
) -> Path:
    """An August row the supplier's archive answered, waiting on the card
    after it, and the September row holding that card. Each source is
    (url, variant, text); a PDF source names a kept card read by the
    installed readers."""
    _readers(monkeypatch, "pypdf==1 render=a")

    def sources(read: list[tuple[str, str, str]]) -> list[dict[str, str]]:
        out_sources = []
        for url, variant, text in read:
            source = {
                "url": url,
                "variant": variant,
                "text": ac._write_text(out, "2026-10", text),
            }
            if variant != "text":
                source["pdf"] = hashlib.sha256(url.encode()).hexdigest()
                source["readers"] = "pypdf==1 render=a"
            out_sources.append(source)
        return out_sources

    for month, read in (("2026-08", august), ("2026-09", september)):
        ac._write_card(
            out,
            "acme",
            "acme_fix",
            "wallonia",
            month,
            make_snapshot(
                supplier="acme",
                contract="acme_fix",
                energy=FixedRates(single=0.1),
                publication_label=month,
            ),
            sources(read),
            NOW,
            "archive",
            date(2026, 10, 2),
        )
    return out / "cards/acme/acme_fix/wallonia/2026-08.json"


async def _replay_one(
    out: Path,
    path: Path,
    fetch_for_month: Callable[..., Awaitable[SupplierSnapshot | None]],
) -> Any:
    extractor = replace(
        _extractor(_card_fetch("unused")), fetch_for_month=fetch_for_month
    )
    summary = ac._Summary()
    replay = ac._ReplaySession(None, None, None)  # type: ignore[arg-type]
    await ac._replay_row(
        path,
        {"acme": extractor},
        ac._Cards(out, None, "2026-10"),
        replay,
        NOW,
        summary,
    )
    return summary


def _settled(text: str) -> SupplierSnapshot:
    return make_snapshot(
        supplier="acme",
        contract="acme_fix",
        energy=FixedRates(single=float(text.split("index=")[1])),
        publication_label="2026-08",
    )


def _elegant_source(out: Path, url: str, text: str, pdf: bool) -> dict[str, str]:
    """A source of an Elegant row: a tRPC answer, or a card read by the
    installed readers."""
    if not pdf:
        return {
            "url": url,
            "variant": "text",
            "text": ac._write_text(out, "2026-10", text),
        }
    return {
        "url": url,
        "variant": "layout",
        "text": ac._write_text(out, "2026-10", text),
        "pdf": hashlib.sha256(url.encode()).hexdigest(),
        "readers": "pypdf==1 render=a",
    }


def _trpc_url(url: str, query: dict[str, Any]) -> str:
    """The memo's key for one tRPC call, as a row's source names it."""
    params = {"batch": "1", "input": json.dumps({"0": query})}
    return f"{url}?{sorted(params.items())}"


@pytest.mark.parametrize("settled_on", ["next card", "series"])
async def test_an_elegant_month_settled_before_replays_without_the_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settled_on: str
) -> None:
    """Elegant settles a month on its published index series. Rows filed
    before 2 December 2026 settled on the next card instead, and hold its
    search and card beside their own. Offline, the replay puts back what
    the row settled at rather than ask either again, and the row stays as it
    was, the sources it settled on kept though the replay does not read
    them: dropped, the archive held no copy of what a month settled at."""
    out = tmp_path / "out"
    _readers(monkeypatch, "pypdf==1 render=a")
    search = "https://www.elegant.be/api/trpc/tariefArchief.search"
    query = {
        "date": "2026-09-01",
        "energyType": "Electricity",
        "customerType": "Residential",
    }
    path = "/api/v1/tariff-charts?productOfferKey=FlexElectricity_20260901"
    offers = [{"productOfferKey": "FlexElectricity_20260901", "tariffChartUrl": path}]
    chart = (
        "https://www.elegant.be/api/tarief-archief/tariff-chart?tariffChartPath="
        + quote(path, safe="")
    )
    card = fixture_text("elegant_flex_2026-09.pdf", layout=True)
    printed = elegant.parse_snapshot("elegant_flex", card, chart)
    assert printed.injection is not None
    # Settled on the 15,641 and 10,053 c€/kWh the October card names.
    stored = replace(
        printed,
        energy=settled_energy(printed.energy, 0.15641),
        injection=settled_injection(printed.injection, 0.10053),
    )
    listing = json.dumps([{"result": {"data": {"productOffers": offers}}}])
    sources = [
        _elegant_source(out, _trpc_url(search, query), listing, pdf=False),
        _elegant_source(out, chart, card, pdf=True),
    ]
    if settled_on == "next card":
        october = path.replace("20260901", "20261001")
        next_offers = [
            {"productOfferKey": "FlexElectricity_20261001", "tariffChartUrl": october}
        ]
        sources += [
            _elegant_source(
                out,
                _trpc_url(search, {**query, "date": "2026-10-01"}),
                json.dumps([{"result": {"data": {"productOffers": next_offers}}}]),
                pdf=False,
            ),
            _elegant_source(
                out,
                chart.replace("20260901", "20261001"),
                fixture_text("elegant_flex_2026-10.pdf", layout=True),
                pdf=True,
            ),
        ]
    else:
        fixtures = Path(__file__).resolve().parent / "fixtures"
        rates = elegant._INDEX_RATES_URL
        sources += [
            _elegant_source(
                out,
                _trpc_url(elegant._INDEX_LIST_URL, {"energyType": "Electricity"}),
                (fixtures / "elegant_index_list_2026-12-02.json").read_text(),
                pdf=False,
            ),
            _elegant_source(
                out,
                _trpc_url(rates, {"exchangeId": 7}),
                (
                    fixtures / "elegant_index_rates_epexdamrek_2026-12-02.json"
                ).read_text(),
                pdf=False,
            ),
            _elegant_source(
                out,
                _trpc_url(rates, {"exchangeId": 13}),
                (
                    fixtures / "elegant_index_rates_epexdamspp_2026-12-02.json"
                ).read_text(),
                pdf=False,
            ),
        ]
    sources.sort(key=lambda s: (s["variant"] != "text", s["variant"], s["url"]))
    ac._write_card(
        out,
        "elegant",
        "elegant_flex",
        "flanders",
        "2026-09",
        stored,
        sources,
        NOW,
        "archive",
        date(2026, 10, 16),
    )
    row = out / "cards/elegant/elegant_flex/flanders/2026-09.json"
    before = json.loads(row.read_text())
    summary = ac._Summary()
    await ac._replay_row(
        row,
        {"elegant": elegant.EXTRACTOR},
        ac._Cards(out, None, "2026-10"),
        ac._ReplaySession(None, None, None),  # type: ignore[arg-type]
        NOW,
        summary,
    )
    assert summary.unreplayable == []
    assert (summary.replayed, summary.reparsed, summary.restamped) == (1, 0, 0)
    after = json.loads(row.read_text())
    assert after == before
    assert after["energy"]["index_realised"] == pytest.approx(0.15641)
    assert after["injection"]["index_realised"] == pytest.approx(0.10053)


_FRANK_JN = Path(__file__).parent / "fixtures" / "archive_replay" / "frank_jn"
_FRANK_JN_ROW = Path("cards/frank/frank_variable_jn/flanders/2026-11.json")


async def test_a_replay_names_the_card_a_waiver_takes_its_fee_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Frank's JN card of November 2026 waives its subscription and bills the
    fee of October's card, which its row names with October's query among
    its four sources. Frank keeps that fee in a cache, which the live walk
    had filled by the time the rows were replayed in the same run: every
    replay rewrote the row with two sources, and the next walk put the four
    back."""
    from freezegun import freeze_time

    out = tmp_path / "out"
    shutil.copytree(_FRANK_JN, out)
    path = out / _FRANK_JN_ROW
    before = json.loads(path.read_text())
    _readers(
        monkeypatch, next(s["readers"] for s in before["_sources"] if "readers" in s)
    )
    monkeypatch.setattr(
        frank, "_NAMED_FEES", {("frank_variable_jn", date(2026, 10, 1)): 27.96}
    )
    summary = ac._Summary()
    # The clock pinned to the row's capture day, as the replay pins it.
    with freeze_time("2026-11-29T12:00:00+01:00", tick=True):
        await ac._replay_row(
            path,
            {"frank": frank.EXTRACTOR},
            ac._Cards(out, None, "2026-11"),
            ac._ReplaySession(None, None, None),  # type: ignore[arg-type]
            NOW,
            summary,
        )
    assert summary.unreplayable == []
    after = json.loads(path.read_text())
    assert [s["url"] for s in after["_sources"]] == [
        s["url"] for s in before["_sources"]
    ]
    assert after["energy"]["yearly_fixed_fee"] == pytest.approx(27.96)


# Vol dynamisch's row of November 2026 as the run of 29 November wrote it,
# with the eleven texts it names: Wase Wind's listing and card, and Fluvius's
# listing and eight area pages, which the network is read off.
_WASEWIND = FIXTURES / "archive_replay" / "wasewind_vol_dynamisch"
_WASEWIND_ROW = Path("cards/wasewind/wasewind_vol_dynamisch/flanders/2026-11.json")
_AREA_PAGE_RE = re.compile(r"/fluvius-([a-z-]+)-distributienettarief-")


def _fluvius_sheets(out: Path, sources: list[dict[str, str]]) -> dict[str, bytes]:
    """The workbook each Fluvius area page among ``sources`` links, by its
    address, as ``tests/fixtures/fluvius_<area>_2026.xlsx`` keeps it."""
    sheets: dict[str, bytes] = {}
    for source in sources:
        area = _AREA_PAGE_RE.search(source["url"])
        if area is None:
            continue
        link = fluvius._SHEET_RE.search(ac.read_text(out / source["text"]))
        assert link is not None
        name = f"fluvius_{area.group(1).replace('-', '_')}_2026.xlsx"
        sheets[fluvius._SITE + link.group(1)] = (FIXTURES / name).read_bytes()
    return sheets


async def test_a_workbook_past_its_cap_is_not_kept_in_the_memo() -> None:
    """A text memo keeps each workbook it reads, whether or not it parses,
    so the download is held to what a sheet may inflate to: a server
    answering a sheet's link with 8 MiB is refused before it is kept."""
    held = json.loads((_WASEWIND / _WASEWIND_ROW).read_text())["_sources"]
    pages = {
        s["url"]: ac.read_text(_WASEWIND / s["text"])
        for s in held
        if s["url"].startswith(fluvius._SITE)
    }
    sheets = _fluvius_sheets(_WASEWIND, held)
    big = b"PK" + b"\0" * (8 * 1024 * 1024)
    site = _Session({**pages, **{url: big for url in sheets}})
    memo: dict[str, str] = {}
    with memoise_text_fetches(memo):
        got = await fluvius.ensure_area_terms(site, 2026, "fluvius_west")  # type: ignore[arg-type]
    assert got is None
    assert not [url for url in memo if url.endswith(".xlsx")]


async def test_every_card_of_a_run_names_the_network_sheets_it_read(
    tmp_path: Path,
) -> None:
    """Wase Wind's network is read off Fluvius's area sheets, which
    fluvius.py keeps once read. The first of its cards in a run named the
    listing and the area pages, every card after it was served what the
    first read and named none, and none named the workbooks the figures come
    off. Each card now reads them all again, from the run's memo."""
    held = json.loads((_WASEWIND / _WASEWIND_ROW).read_text())["_sources"]
    pages = {
        s["url"]: ac.read_text(_WASEWIND / s["text"])
        for s in held
        if s["url"].startswith(fluvius._SITE)
    }
    sheets = _fluvius_sheets(_WASEWIND, held)
    assert (len(pages), len(sheets)) == (9, 8)
    site = _Session({**pages, **sheets})

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        network, _year = await wasewind._network(site, 2026)  # type: ignore[arg-type]
        assert network == fluvius_network(2026)
        return make_snapshot(
            supplier="acme",
            contract=contract,
            energy=FixedRates(single=0.2),
            publication_label="september 2026",
            source_url=CARD_URL,
        )

    contracts = ("acme_fix", "acme_var")
    summary = await ac.archive(
        tmp_path,
        extractors=[_extractor(fetch, contracts=contracts)],
        now=NOW,
        sleep=_no_sleep,
    )
    assert (summary.stored, summary.failed) == (2, [])
    for contract in contracts:
        row = tmp_path / f"cards/acme/{contract}/wallonia/2026-09.json"
        named = {s["url"] for s in json.loads(row.read_text())["_sources"]}
        assert named == {*pages, *sheets}, contract
    # The sheets were downloaded once, and served from the memo after.
    assert site.hits == len(pages) + len(sheets)


@pytest.mark.parametrize("read_earlier", [True, False])
async def test_a_replay_reads_the_network_sheets_its_row_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_earlier: bool
) -> None:
    """Vol dynamisch's row of November 2026 went from eleven sources to two
    and back on alternate runs: replayed after the walk of the same run had
    read Fluvius's sheets, it read none of their pages and was rewritten
    without them, and the next walk put them back. With nothing read before
    it, the replay could not read the network at all, since the row kept
    the pages and not the workbooks they link. The row keeps the workbooks
    now, as the walk names them, so it replays offline on its own sheets
    and names the same sources, whatever the run read before it."""
    from freezegun import freeze_time

    out = tmp_path / "out"
    shutil.copytree(_WASEWIND, out)
    path = out / _WASEWIND_ROW
    row = json.loads(path.read_text())
    sheets = _fluvius_sheets(out, row["_sources"])
    kept = (
        {
            "url": url,
            "variant": "text",
            "text": ac._write_text(
                out, "2026-11", base64.b64encode(payload).decode("ascii")
            ),
        }
        for url, payload in sheets.items()
    )
    row["_sources"] = sorted([*row["_sources"], *kept], key=ac._source_order)
    path.write_text(json.dumps(row, indent=1, sort_keys=True) + "\n")
    _readers(monkeypatch, next(s["readers"] for s in row["_sources"] if "readers" in s))
    if read_earlier:
        # What the walk left: every area's sheet of the year and the listing,
        # read an instant ago.
        for dso, terms in fluvius_network(2026).items():
            fluvius._area[(2026, dso)] = terms
        listing = next(s for s in row["_sources"] if "netkosten" in s["url"])
        fluvius._listing = (dt_util.utcnow(), ac.read_text(out / listing["text"]))
    summary = ac._Summary()
    with freeze_time("2026-11-29T12:00:00+01:00", tick=True):
        await ac._replay_row(
            path,
            {"wasewind": wasewind.EXTRACTOR},
            ac._Cards(out, None, "2026-11"),
            ac._ReplaySession(None, None, None),  # type: ignore[arg-type]
            NOW,
            summary,
        )
    assert summary.unreplayable == []
    assert (summary.replayed, summary.reparsed) == (1, 0)
    after = json.loads(path.read_text())
    assert [s["url"] for s in after["_sources"]] == [s["url"] for s in row["_sources"]]
    assert after["dsos"] == row["dsos"]


async def test_a_replay_settles_on_the_next_card_it_probes_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eneco's archive path HEADs a card before reading it, the next month's
    included, and the replay answered 404 for every card but the row's own.
    Its Fix feed-in months, mirrored before the credit settled, could never
    be settled by the replay and stayed at the schema they were read under,
    billed at the printed estimate. The next month's row holds that card."""
    aug, sep = "https://acme.test/2608.pdf", "https://acme.test/2609.pdf"
    path = _settling_rows(
        tmp_path,
        monkeypatch,
        [(aug, "plain", "august card")],
        [(sep, "plain", "september card index=0.13")],
    )

    async def fetch_for_month(
        session: Any, _contract: str, _region: str, _month: date
    ) -> SupplierSnapshot | None:
        await _pdf.head_or_raise(session, aug)
        await _pdf.fetch_pdf_text(session, aug)
        try:
            await _pdf.head_or_raise(session, sep)
        except ExtractorError:
            return replace(_settled("index=0.1"), provisional=True)
        return _settled(await _pdf.fetch_pdf_text(session, sep))

    summary = await _replay_one(tmp_path, path, fetch_for_month)
    assert (summary.reparsed, summary.unreplayable) == (1, [])
    row = json.loads(path.read_text())
    assert row["energy"]["single"] == 0.13
    # The next card is named with the PDF the September row kept for it.
    pdfs = {s["url"]: s.get("pdf") for s in row["_sources"]}
    assert pdfs[sep] == hashlib.sha256(sep.encode()).hexdigest()


async def test_a_replay_settles_on_a_next_card_the_listing_links_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cociter links each card under the folder of the month it was uploaded.
    The listing the August 2026 row read links September's card under
    uploads/2026/09/, the September row read later holds the re-upload under
    uploads/, and the replay refused the address the listing gives, so the
    month never settled. The September row's reading of that card stands in
    for it."""
    listing = "https://acme.test/tarifs/"
    aug = "https://acme.test/uploads/2026/09/card-2608.pdf"
    linked = "https://acme.test/uploads/2026/09/card-2609.pdf"
    held = "https://acme.test/uploads/card-2609.pdf"
    path = _settling_rows(
        tmp_path,
        monkeypatch,
        [
            (listing, "text", f'<a href="{aug}"></a><a href="{linked}"></a>'),
            (aug, "plain", "august card"),
        ],
        [
            (listing, "text", f'<a href="{held}"></a>'),
            (held, "plain", "september card index=0.15"),
        ],
    )

    async def fetch_for_month(
        session: Any, _contract: str, _region: str, _month: date
    ) -> SupplierSnapshot | None:
        page = await fetch_text(session, listing)
        cards = [part.split('"')[0] for part in page.split('href="')[1:]]
        await _pdf.fetch_pdf_text(session, cards[0])
        return _settled(await _pdf.fetch_pdf_text(session, cards[1]))

    summary = await _replay_one(tmp_path, path, fetch_for_month)
    assert (summary.reparsed, summary.unreplayable) == (1, [])
    assert json.loads(path.read_text())["energy"]["single"] == 0.15


async def test_a_replay_settles_on_the_next_card_of_another_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mega's professional Smart Flex of Flanders settles on the index the
    next Walloon card states, its own printing none. Its rows, mirrored
    before that card was read, name their own two cards alone, and the replay
    refused the third: they could not be read again. The other region's row
    of that month holds it, and stands behind the row's own region where both
    hold one address."""
    aug, sep = "https://acme.test/2608.pdf", "https://acme.test/2609.pdf"
    elsewhere = "https://acme.test/2609-brussels.pdf"
    path = _settling_rows(
        tmp_path, monkeypatch, [(aug, "plain", "august")], [(sep, "plain", "index=0.1")]
    )
    row = json.loads(path.with_name("2026-09.json").read_text())
    [own] = row["_sources"]
    row["_sources"] = [
        {**own, "url": url, "text": ac._write_text(tmp_path, "2026-10", text)}
        for url, text in ((elsewhere, "index=0.16"), (sep, "index=0.9"))
    ]
    other = tmp_path / "cards/acme/acme_fix/brussels/2026-09.json"
    other.parent.mkdir()
    other.write_text(json.dumps(row))

    async def fetch_for_month(
        session: Any, _contract: str, _region: str, _month: date
    ) -> SupplierSnapshot | None:
        await _pdf.fetch_pdf_text(session, aug)
        assert await _pdf.fetch_pdf_text(session, sep) == "index=0.1"
        return _settled(await _pdf.fetch_pdf_text(session, elsewhere))

    summary = await _replay_one(tmp_path, path, fetch_for_month)
    assert (summary.reparsed, summary.unreplayable) == (1, [])
    row = json.loads(path.read_text())
    assert row["energy"]["single"] == 0.16
    assert elsewhere in {s["url"] for s in row["_sources"]}


def test_a_card_in_one_month_folder_is_not_relisted_under_another() -> None:
    """Aspiravi files its January and July cards under one file name in two
    month folders. Those are two cards, so the July address must not stand
    in for January's bytes. Cociter moves one card between a month folder
    and none, in either direction, and that is still followed."""
    page = (
        '<a href="https://acme.test/uploads/2026/07/card.pdf"></a>'
        '<a href="https://acme.test/uploads/2026/09/other.pdf"></a>'
    )
    january = {
        "url": "https://acme.test/uploads/2026/01/card.pdf",
        "variant": "plain",
        "text": "t",
    }
    reupload = {
        "url": "https://acme.test/uploads/other.pdf",
        "variant": "plain",
        "text": "t",
    }
    foldered = {
        "url": "https://acme.test/uploads/2026/01/third.pdf",
        "variant": "plain",
        "text": "t",
    }
    page += '<a href="https://acme.test/uploads/third.pdf"></a>'
    assert ac._relisted([page], [january, reupload, foldered]) == [
        {**reupload, "url": "https://acme.test/uploads/2026/09/other.pdf"},
        {**foldered, "url": "https://acme.test/uploads/third.pdf"},
    ]


@pytest.mark.parametrize("flaky", [None, "fetch", "push"])
def test_the_archive_push_survives_the_water_archives_push(
    tmp_path: Path, flaky: str | None
) -> None:
    """be_water_prices pushes to the same main of the cards repository, and
    the concurrency group only queues runs of this repository, so a water
    push landing between this job's shallow clone and its push rejected the
    push and lost everything the run had written. The step's own shell, run
    against a local repository that moved under it, must rebase and land.

    The step runs under bash -e, so a pull that failed once, a network blip,
    ended the step there instead of leaving it to the next attempt. A fetch
    or a push failing once is left to the next attempt."""
    import shutil

    import yaml  # type: ignore[import-untyped]

    def git(*args: str, cwd: Path) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "-b", "main", cwd=seed)
    (seed / "README.md").write_text("cards\n")
    git("add", "README.md", cwd=seed)
    git("commit", "-q", "-m", "start", cwd=seed)
    git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)

    work = tmp_path / "work"
    (work / "tmp").mkdir(parents=True)
    git("clone", "-q", "--depth=1", f"file://{origin}", "tmp/cards", cwd=work)
    # The commit the walk cloned, which the job hands the push.
    base = git("rev-parse", "HEAD", cwd=work / "tmp" / "cards").strip()
    water = tmp_path / "water"
    git("clone", "-q", "--depth=1", f"file://{origin}", str(water), cwd=tmp_path)
    (water / "water").mkdir()
    (water / "water" / "listing.json").write_text("{}\n")
    git("add", "-A", cwd=water)
    git("commit", "-q", "-m", "Water listings", cwd=water)
    git("push", "-q", "origin", "HEAD:main", cwd=water)

    (work / "tmp" / "cards" / "electricity").mkdir()
    (work / "tmp" / "cards" / "electricity" / "row.json").write_text("{}\n")

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml"
        ).read_text()
    )
    steps = workflow["jobs"]["push"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "push")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (stubs / "sleep").chmod(0o755)
    if flaky:
        # The first fetch or push fails before touching anything; every
        # other git call is the real one.
        (stubs / "git").write_text(
            "#!/bin/sh\n"
            f'case " $* " in *" {flaky} "*)\n'
            f'  if [ ! -e "{tmp_path}/failed" ]; then : > "{tmp_path}/failed"; exit 1; fi;;\n'
            "esac\n"
            f'exec {shutil.which("git")} "$@"\n'
        )
        (stubs / "git").chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "BASE": base}
    # The step names its commit by its own clock, after this was read: on a
    # run across 00:00 UTC that is the day after.
    day = datetime.now(UTC).date()
    done = subprocess.run(
        ["bash", "-e", "-c", script], cwd=work, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "failed").exists() == bool(flaky)
    log = git("log", "--format=%s", "main", cwd=origin).splitlines()
    days = (day, day + timedelta(days=1))
    assert log[0] in [f"Cards seen on {seen.isoformat()}" for seen in days]
    assert log[1] == "Water listings"


@pytest.mark.parametrize("rewritten", [False, True])
def test_a_hand_repair_pushed_while_the_walk_ran_is_not_undone(
    tmp_path: Path, rewritten: bool
) -> None:
    """The push laid the walk's tree, built from a clone taken when the walk
    started, over a fresh clone of main and committed the difference, so a
    row the owner dropped meanwhile for the backfill to refetch came back
    without a word. The tree is committed on the commit the walk cloned and
    rebased onto main: the row stays dropped, and a walk that wrote that row
    again stops the push rather than putting it back. The job's own steps,
    the GitHub URL standing for a local repository."""
    import yaml  # type: ignore[import-untyped]

    def git(*args: str, cwd: Path) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    row = Path("electricity/cards/s/c/flanders")
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    (seed / row).mkdir(parents=True)
    (seed / row / "2026-11.json").write_text('{"fee": 1089.0}\n')
    (seed / "README.md").write_text("cards\n")
    git("init", "-q", "-b", "main", cwd=seed)
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "Cards seen on 2026-12-01", cwd=seed)
    git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)
    # As GitHub serves it: a commit main reaches can be fetched by its id.
    git("config", "uploadpack.allowReachableSHA1InWant", "true", cwd=origin)
    walk = tmp_path / "walk"
    git("clone", "-q", "--depth=1", f"file://{origin}", str(walk), cwd=tmp_path)
    base = git("rev-parse", "HEAD", cwd=walk).strip()
    owner = tmp_path / "owner"
    git("clone", "-q", str(origin), str(owner), cwd=tmp_path)
    git("rm", "-q", str(row / "2026-11.json"), cwd=owner)
    git("commit", "-q", "-m", "Drop the misread row", cwd=owner)
    git("push", "-q", "origin", "HEAD:main", cwd=owner)

    (walk / row / "2026-12.json").write_text('{"fee": 84.0}\n')
    if rewritten:
        (walk / row / "2026-11.json").write_text('{"fee": 89.0}\n')
    work = tmp_path / "work"
    shutil.copytree(walk / "electricity", work / "tmp" / "indexed" / "electricity")
    (work / "tmp" / "indexed" / "README.md").write_text("cards\n")

    steps = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml"
        ).read_text()
    )["jobs"]["push"]["steps"]
    env = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{origin}.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/renaudallard/be_price_cards.git",
        "GIT_ALLOW_PROTOCOL": "file",
        "CARDS_REPO": "renaudallard/be_price_cards",
        "GH_TOKEN": "",
    }

    def run(
        name: str, cwd: Path = work, handed: str = base
    ) -> subprocess.CompletedProcess[str]:
        script = next(s["run"] for s in steps if name in (s.get("id"), s.get("name")))
        return subprocess.run(
            ["bash", "-e", "-c", script],
            cwd=cwd,
            env={**env, "BASE": handed},
            capture_output=True,
            text=True,
        )

    def subjects() -> list[str]:
        return git("log", "--format=%s", "main", cwd=origin).splitlines()

    assert run("Check out the cards repository").returncode == 0
    assert run("Lay the indexed files over the clone").returncode == 0
    pushed = run("push")
    held = git("ls-tree", "-r", "--name-only", "main", cwd=origin).split()
    if rewritten:
        assert pushed.returncode == 1
        assert f"{row}/2026-11.json" in pushed.stderr
        assert subjects() == ["Drop the misread row", "Cards seen on 2026-12-01"]
        assert held == ["README.md"]
    else:
        assert pushed.returncode == 0, pushed.stderr
        assert subjects()[1:] == ["Drop the misread row", "Cards seen on 2026-12-01"]
        assert held == ["README.md", f"{row}/2026-12.json"]
    # What the walk hands over is held to the shape of a commit id.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    refused = run("Check out the cards repository", elsewhere, "main")
    assert refused.returncode == 1 and not (elsewhere / "tmp" / "cards").exists()


def _archive_jobs() -> dict[str, Any]:
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml"
        ).read_text()
    )
    jobs: dict[str, Any] = workflow["jobs"]
    return jobs


def test_the_walk_stops_its_replay_short_of_its_own_limit(tmp_path: Path) -> None:
    """A re-render longer than the store step's limit was killed with nothing
    handed over. The step's limit is the budget's minutes, and the script is
    told to stop its replay 20 minutes before it, for what follows the
    replay in the script."""
    import time

    steps = {s.get("id"): s for s in _archive_jobs()["walk"]["steps"]}
    store, budget = steps["store"], steps["budget"]
    assert store["timeout-minutes"] == "${{ fromJSON(steps.budget.outputs.minutes) }}"
    assert store["env"]["MINUTES"] == "${{ steps.budget.outputs.minutes }}"
    assert '--replay-deadline "$deadline"' in store["run"]
    first = store["run"].split(" &&")[0]
    assert first.startswith("deadline=")
    before = time.time()
    done = subprocess.run(
        ["bash", "-e", "-c", f'{first}; echo "$deadline"'],
        env={**os.environ, "MINUTES": "60"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert before + 40 * 60 - 1 <= float(done.stdout) <= time.time() + 40 * 60 + 1

    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "python").write_text('#!/bin/sh\necho "$DUE"\n')
    (stubs / "python").chmod(0o755)
    for due, rerender, backfill, minutes in (
        ("false", "", "", "60"),
        ("false", "", "0", "60"),
        ("true", "", "", "360"),
        ("false", "true", "", "360"),
        ("false", "", "3", "360"),
    ):
        output = tmp_path / "output"
        output.write_text("")
        env = {
            **os.environ,
            "PATH": f"{stubs}:{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "DUE": due,
            "RERENDER": rerender,
            "BACKFILL": backfill,
        }
        subprocess.run(["bash", "-e", "-c", budget["run"]], env=env, check=True)
        assert output.read_text() == f"minutes={minutes}\n", (due, rerender, backfill)


def _run_keep_step(
    tmp_path: Path, gh: str, token: str = "x"
) -> subprocess.CompletedProcess[str]:
    """The keep step's own shell in ``tmp_path``, with ``gh`` the body of a
    stub gh, ``token`` the cards token and git answering that the cards
    repository has a branch."""
    script = next(
        s["run"] for s in _archive_jobs()["keep"]["steps"] if s.get("id") == "keep"
    )
    (tmp_path / "tmp" / "cards" / "electricity").mkdir(parents=True, exist_ok=True)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "gh").write_text(f"#!/bin/sh\n{gh}")
    (stubs / "git").write_text("#!/bin/sh\necho 'abc refs/heads/main'\n")
    (stubs / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "GH_TOKEN": token,
        "CARDS_REPO": "o/r",
    }
    return subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )


def _releases_gh(
    state: Path, flaky: tuple[str, ...] = (), broken: tuple[str, ...] = ()
) -> str:
    """A stub gh body holding the cards repository's releases as JSON files
    under ``state``, one per tag. ``list`` names them; ``view`` answers as
    gh does, running a ``--jq`` program through the real jq, which reads the
    environment as gh's own does; ``create`` makes an empty release;
    ``upload`` and every call are logged. A command in ``flaky`` ("view",
    "upload"...) fails its first call, one in ``broken`` every call."""
    (state / "releases").mkdir(parents=True, exist_ok=True)
    return (
        f'echo "$*" >> "{state}/calls.log"\n'
        f'case " {" ".join(broken)} " in *" $2 "*) exit 1 ;; esac\n'
        f'case " {" ".join(flaky)} " in *" $2 "*)\n'
        f'  [ -e "{state}/failed-$2" ] || {{ : > "{state}/failed-$2"; exit 1; }} ;;\n'
        "esac\n"
        'case "$1 $2" in\n'
        f'  "release list") ls "{state}/releases" ;;\n'
        '  "release view")\n'
        f'    rel="{state}/releases/$3"\n'
        '    [ -f "$rel" ] || exit 1\n'
        "    shift 3\n"
        '    while [ $# -gt 0 ] && [ "$1" != --jq ]; do shift; done\n'
        '    if [ $# -gt 1 ]; then jq -r "$2" "$rel"; else cat "$rel"; fi ;;\n'
        f'  "release create") echo \'{{"assets": []}}\' > "{state}/releases/$3" ;;\n'
        f'  "release upload") echo "$3 $4 $7" >> "{state}/uploaded.txt" ;;\n'
        "esac\n"
        "exit 0\n"
    )


def _release(state: Path, tag: str, *names: str, unfinished: str = "") -> None:
    """A release holding ``names``, finished uploads but for ``unfinished``."""
    releases = state / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    assets = [
        {"name": n, "state": "starter" if n == unfinished else "uploaded"}
        for n in (*names, *((unfinished,) if unfinished else ()))
    ]
    (releases / tag).write_text(json.dumps({"assets": assets}))


def test_only_the_cards_the_walk_names_are_uploaded(tmp_path: Path) -> None:
    """The keep job holds the cards token and takes the walk's files from an
    artifact. The month's tag went into gh's jq program, so a folder named
    to close its quote, ``electricity-x"+env.GH_TOKEN+"``, had the token
    written into pdfs.json once its release existed, and the push sent it to
    be_price_cards. Only a month folder and a card named as the walk names
    them are uploaded, and nothing else that came with them."""
    token = "FAKE-CARDS-TOKEN-0123"
    state = tmp_path / "gh"
    crafted = 'electricity-x"+env.GH_TOKEN+"'
    # Its release is there, as on the run after the one that created it,
    # and lists its card, so the card is looked up rather than uploaded.
    _release(state, crafted, f"{'d' * 64}.pdf")
    cards = {
        f"{crafted}/{'d' * 64}.pdf": b"%PDF d",
        f"electricity-2026-1/{'c' * 64}.pdf": b"%PDF c",
        f"electricity-2026-10/{'e' * 64}.pdf": b"%PDF e",
        "electricity-2026-10/notes.pdf": b"%PDF n",
    }
    for rel, payload in cards.items():
        path = tmp_path / "tmp" / "pdfs" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    done = _run_keep_step(tmp_path, _releases_gh(state), token)
    assert done.returncode == 0, done.stderr
    manifest = (tmp_path / "tmp" / "cards" / "electricity" / "pdfs.json").read_text()
    assert token not in manifest
    assert json.loads(manifest) == {"e" * 64: f"electricity-2026-10/{'e' * 64}.pdf"}
    assert (state / "uploaded.txt").read_text().splitlines() == [
        f"electricity-2026-10 tmp/pdfs/electricity-2026-10/{'e' * 64}.pdf --clobber"
    ]
    calls = (state / "calls.log").read_text()
    assert "env.GH_TOKEN" not in calls and "electricity-2026-1 " not in calls


def test_a_card_a_release_of_its_month_holds_is_recorded_not_uploaded(
    tmp_path: Path,
) -> None:
    """Every release of the month is read for the files it holds: a card
    in any of them is recorded where it is, and a new one goes into the
    last, which still has room."""
    state = tmp_path / "gh"
    a, b, c = (f"{x * 64}.pdf" for x in "abc")
    _release(state, "electricity-2026-10", a)
    _release(state, "electricity-2026-10-2", b)
    month = tmp_path / "tmp" / "pdfs" / "electricity-2026-10"
    month.mkdir(parents=True)
    for name in (a, b, c):
        (month / name).write_bytes(b"%PDF")
    done = _run_keep_step(tmp_path, _releases_gh(state))
    assert done.returncode == 0, done.stderr
    assert (state / "uploaded.txt").read_text().splitlines() == [
        f"electricity-2026-10-2 tmp/pdfs/electricity-2026-10/{c} --clobber"
    ]
    manifest = json.loads(
        (tmp_path / "tmp" / "cards" / "electricity" / "pdfs.json").read_text()
    )
    assert manifest == {
        "a" * 64: f"electricity-2026-10/{a}",
        "b" * 64: f"electricity-2026-10-2/{b}",
        "c" * 64: f"electricity-2026-10-2/{c}",
    }


def _keep_month(tmp_path: Path, *names: str) -> Path:
    month = tmp_path / "tmp" / "pdfs" / "electricity-2026-10"
    month.mkdir(parents=True)
    for name in names:
        (month / name).write_bytes(b"%PDF")
    return month


def _kept(tmp_path: Path) -> dict[str, str]:
    path = tmp_path / "tmp" / "cards" / "electricity" / "pdfs.json"
    kept: dict[str, str] = json.loads(path.read_text())
    return kept


def test_a_call_the_api_fails_once_is_tried_again(tmp_path: Path) -> None:
    """The API answered "release not found" for a release that exists, and
    the call made once ended the step: an upload stopped the uploads, and a
    listing of the month's assets that failed read as no asset, so every
    card held looked new. The release listing, the asset listing and each
    upload are tried again, a finished asset is recorded, not sent again,
    and one left unfinished by a broken upload is sent again over itself."""
    state = tmp_path / "gh"
    a, b, c = (f"{x * 64}.pdf" for x in "abc")
    _release(state, "electricity-2026-10", a, unfinished=b)
    _keep_month(tmp_path, a, b, c)
    done = _run_keep_step(
        tmp_path, _releases_gh(state, flaky=("list", "view", "upload"))
    )
    assert done.returncode == 0, done.stderr
    assert (state / "uploaded.txt").read_text().splitlines() == [
        f"electricity-2026-10 tmp/pdfs/electricity-2026-10/{n} --clobber"
        for n in (b, c)
    ]
    assert "release create" not in (state / "calls.log").read_text()
    assert _kept(tmp_path) == {
        n.removesuffix(".pdf"): f"electricity-2026-10/{n}" for n in (a, b, c)
    }


def test_a_release_the_create_call_missed_is_taken_as_there(tmp_path: Path) -> None:
    """A release created by a call the API reported failed, or one a stale
    listing missed, is there all the same: the uploads go into it."""
    state = tmp_path / "gh"
    a = f"{'a' * 64}.pdf"
    _keep_month(tmp_path, a)
    gh = _releases_gh(state, broken=("create",)).replace(
        'case "$1 $2" in\n',
        'case "$1 $2" in\n'
        '  "release view") [ "$3" = electricity-2026-10 ] && exit 0 ;;\n',
        1,
    )
    done = _run_keep_step(tmp_path, gh)
    assert done.returncode == 0, done.stderr
    assert _kept(tmp_path) == {"a" * 64: f"electricity-2026-10/{a}"}


@pytest.mark.parametrize("broken", ["list", "view"])
def test_a_listing_that_keeps_failing_fails_the_step(
    tmp_path: Path, broken: str
) -> None:
    """A listing that failed read as a month with no release, so the step
    made one again and uploaded every card it held as new. One that fails
    three times uploads nothing and fails the step."""
    state = tmp_path / "gh"
    a = f"{'a' * 64}.pdf"
    _release(state, "electricity-2026-10", a)
    _keep_month(tmp_path, a, f"{'b' * 64}.pdf")
    done = _run_keep_step(tmp_path, _releases_gh(state, broken=(broken,)))
    assert done.returncode != 0
    calls = (state / "calls.log").read_text()
    assert "release upload" not in calls and "release create" not in calls
    assert calls.count(f"release {broken}") == 3
    assert _kept(tmp_path) == {}


@pytest.mark.parametrize(
    ("step", "listed"),
    [
        ("Report cards the OCR could not read", "ocr_failed.txt"),
        ("Report glyphs the OCR library has not learnt", "unlearnt.txt"),
        ("Report rows the replay could not read again", "unreplayable.txt"),
    ],
)
def test_the_walk_s_lists_stay_in_their_code_block(
    tmp_path: Path, step: str, listed: str
) -> None:
    """The ocr job files the lists the walk hands over, and the walk runs
    third-party code on what the suppliers serve. Pasted into a code block
    as they came, a line of three backticks, or a CR before one, closed the
    block, and what followed rendered: a mention, a link, a remote image.
    No line of a list can close its block."""
    work = tmp_path / "work"
    (work / "tmp" / "ocr").mkdir(parents=True)
    (work / "tmp" / "ocr" / listed).write_bytes(
        b"ecofix/a/flanders: x\r```\n```\n"
        b"@renaudallard [x](https://evil.example) ![](https://evil.example/p.png)\n"
    )
    (work / "scripts").mkdir()
    (work / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in --body) cp "$2" filed_body.md ;; esac; '
        "shift; done\n"
    )
    script = next(
        s["run"] for s in _archive_jobs()["ocr"]["steps"] if s.get("name") == step
    )
    subprocess.run(["bash", "-e", "-c", script], cwd=work, check=True)
    # Read as bytes: text mode would turn a CR into a line ending.
    lines = (work / "filed_body.md").read_bytes().decode("utf-8").split("\n")
    assert not any("\r" in line for line in lines)
    fences = [i for i, line in enumerate(lines) if line.startswith("```")]
    assert len(fences) == 2
    assert lines[fences[0] + 1 : fences[1]] == [
        "- ecofix/a/flanders: x ```",
        "- ```",
        "- @renaudallard [x](https://evil.example) ![](https://evil.example/p.png)",
    ]


# Three of the 21 lines the replay of 7 December 2026 printed, as the walk
# writes them for the workflow.
_UNREPLAYABLE = (
    "bolt/bolt_fix/brussels/2026-03: ExtractorError: network error fetching "
    "https://files.boltenergie.be/pricelists/fix/fix_res_el_fr_202603_2.pdf: offline "
    "replay has nothing for "
    "https://files.boltenergie.be/pricelists/fix/fix_res_el_fr_202603_2.pdf\n"
    "energyvision/energyvision_fixed_3y/flanders/2026-10: reads 2026-11's card now, "
    "kept as it was\n"
    "mega/mega_pro_offpeak_fixed/wallonia/2026-10: ExtractorError: network error "
    "fetching https://my.mega.be/resources/tarif/"
    "Mega-FR-EL-B2B-WL-112026-Offpeak-Bi0111-Fix.pdf: offline replay has nothing for "
    "https://my.mega.be/resources/tarif/Mega-FR-EL-B2B-WL-112026-Offpeak-Bi0111-Fix.pdf\n"
)


def _run_unreplayable_step(work: Path, listed: str) -> dict[str, str]:
    """The ocr job's step for the rows the replay could not read, run on
    ``listed`` as the walk handed it over; what it gave the issue script,
    which is empty when it filed nothing."""
    (work / "tmp" / "ocr").mkdir(parents=True, exist_ok=True)
    (work / "tmp" / "ocr" / "unreplayable.txt").write_text(listed)
    (work / "scripts").mkdir(exist_ok=True)
    (work / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '  --label) echo "$2" > filed_label.txt ;;\n'
        '  --title) echo "$2" > filed_title.txt ;;\n'
        '  --body) cp "$2" filed_body.md ;;\n'
        '  --fingerprint) cp "$2" filed_fingerprint.txt ;;\n'
        "esac; shift; done\n"
    )
    filed = ("label", "title", "body", "fingerprint")
    names = {k: f"filed_{k}.{'md' if k == 'body' else 'txt'}" for k in filed}
    for name in names.values():
        (work / name).unlink(missing_ok=True)
    report = next(
        s["run"]
        for s in _archive_jobs()["ocr"]["steps"]
        if s.get("name") == "Report rows the replay could not read again"
    )
    subprocess.run(["bash", "-e", "-c", report], cwd=work, check=True)
    return {
        k: (work / name).read_text(encoding="utf-8")
        for k, name in names.items()
        if (work / name).exists()
    }


def test_the_rows_the_replay_could_not_read_are_filed(tmp_path: Path) -> None:
    """A row the replay cannot read again is kept as an older parser wrote
    it, and the walk said so in its log alone: the 21 rows of 7 December
    2026 sat there unnoticed. The walk hands the list over and the ocr job
    files it under a label of its own, fingerprinted on the rows, so the
    same rows again add nothing and a row fixed or newly listed is posted."""
    jobs = _archive_jobs()
    store = next(s for s in jobs["walk"]["steps"] if s.get("id") == "store")
    assert "--unreplayable tmp/ocr/unreplayable.txt" in store["run"]
    handed = next(
        s for s in jobs["walk"]["steps"] if s.get("with", {}).get("name") == "walk-ocr"
    )
    assert "tmp/ocr/unreplayable.txt" in handed["with"]["path"].split()
    work = tmp_path / "work"
    filed = _run_unreplayable_step(work, _UNREPLAYABLE)
    assert filed["label"] == "archive-cards-unreplayable\n"
    assert filed["title"] == "[archive-cards] the replay could not read rows again\n"
    assert filed["fingerprint"] == (
        "bolt/bolt_fix/brussels/2026-03\n"
        "energyvision/energyvision_fixed_3y/flanders/2026-10\n"
        "mega/mega_pro_offpeak_fixed/wallonia/2026-10\n"
    )
    listed = "\n".join(f"- {line}" for line in _UNREPLAYABLE.splitlines())
    assert listed in filed["body"]
    assert "more are in the walk's log" not in filed["body"]
    # The same rows for another reason, in another order: the same issue.
    again = "".join(
        f"{line.split(': ')[0]}: the archive path no longer settles it\n"
        for line in reversed(_UNREPLAYABLE.splitlines())
    )
    assert _run_unreplayable_step(work, again)["fingerprint"] == filed["fingerprint"]
    # A row fixed: posted at once.
    fixed = _run_unreplayable_step(work, _UNREPLAYABLE.split("\n", 1)[1])
    assert fixed["fingerprint"] != filed["fingerprint"]
    # Nothing the replay could not read, nothing filed.
    assert _run_unreplayable_step(work, "") == {}


@pytest.mark.parametrize(("width", "count"), [(300, 5686), (70_000, 3)])
def test_the_rows_the_replay_could_not_read_fit_one_issue(
    tmp_path: Path, width: int, count: int
) -> None:
    """A replay that reads no row lists every one of them, 5686 on 7
    December 2026, and GitHub refuses an issue body over 65,536 characters.
    The body lists whole lines while they fit and counts the rest; the
    fingerprint still names every row."""
    rows = [f"acme/acme_fix/wallonia/{n:04d}-01" for n in range(count)]
    listed = "".join(f"{row}: {'é' * width}\n" for row in rows)
    filed = _run_unreplayable_step(tmp_path / "work", listed)
    body = filed["body"]
    # Room for the marker file_ci_issue.sh appends.
    assert len(body.encode("utf-8")) < 65_536 - 100
    lines = body.split("\n")
    fences = [i for i, line in enumerate(lines) if line.startswith("```")]
    assert len(fences) == 2
    shown = lines[fences[0] + 1 : fences[1]]
    # A line longer than the room is not cut: counted with the rest.
    assert bool(shown) == (width == 300)
    assert shown == [f"- {row}: {'é' * width}" for row in rows[: len(shown)]]
    assert f"{len(rows) - len(shown)} more are in the walk's log." in lines[fences[1] :]
    assert filed["fingerprint"] == "".join(f"{row}\n" for row in rows)


def test_the_glyph_check_cannot_hold_the_hand_over() -> None:
    """The check runs the OCR tool on the cards before the uploads that hand
    the walk over. With no limit of its own, a card the tool never returned
    on held the job to its limit: nothing was uploaded and a walk that had
    succeeded was lost. Stopped at its limit the step fails, which
    continue-on-error lets pass, and the longest walk still leaves it room."""
    walk = _archive_jobs()["walk"]
    names = [step.get("name") or step.get("uses", "") for step in walk["steps"]]
    find = next(n for n, name in enumerate(names) if name.startswith("Find glyphs"))
    uploads = [
        n for n, name in enumerate(names) if name.startswith("actions/upload-artifact")
    ]
    assert len(uploads) == 3 and find < min(uploads)
    step = walk["steps"][find]
    assert step["continue-on-error"] is True
    budget = next(s for s in walk["steps"] if s.get("id") == "budget")
    longest = max(int(n) for n in re.findall(r"\bminutes=(\d+)", budget["run"]))
    assert 0 < step["timeout-minutes"] < walk["timeout-minutes"] - longest


def test_a_failed_upload_still_records_what_landed(tmp_path: Path) -> None:
    """The upload step ran under bash -e, so one failed upload ended it
    before the month's landed files reached pdfs.json, and the push step,
    skipped after a failure, threw away the day's rows and texts. The step's
    own shell, with gh failing the second of two uploads, must record the
    first and fail; the jobs that index and push must not need the uploads."""
    jobs = _archive_jobs()
    keep = jobs["keep"]["steps"]
    month = tmp_path / "tmp" / "pdfs" / "electricity-2026-10"
    month.mkdir(parents=True)
    a, b = "a" * 64, "b" * 64
    (month / f"{a}.pdf").write_bytes(b"%PDF a")
    (month / f"{b}.pdf").write_bytes(b"%PDF b")
    # No release of the month yet; creating one works, uploading b fails.
    done = _run_keep_step(
        tmp_path,
        'case "$1 $2" in\n'
        '  "release view") exit 1 ;;\n'
        f'  "release upload") case "$4" in *{b}.pdf) exit 1 ;; esac ;;\n'
        "esac\n"
        "exit 0\n",
    )
    assert done.returncode != 0
    manifest = json.loads(
        (tmp_path / "tmp" / "cards" / "electricity" / "pdfs.json").read_text()
    )
    assert manifest == {a: f"electricity-2026-10/{a}.pdf"}

    # What landed is handed over even though the step failed, and the index
    # and the push run on the walk's success alone.
    handover = next(s for s in keep if s.get("name") == "Hand the manifest over")
    assert "!cancelled()" in handover["if"]
    assert "needs.walk.result == 'success'" in jobs["index"]["if"]
    assert "needs.index.result == 'success'" in jobs["push"]["if"]
    for job in ("index", "push"):
        assert "!cancelled()" in jobs[job]["if"], job


def _keep_releases(tmp_path: Path, manifest: dict[str, Any]) -> tuple[int, str]:
    """The keep step run on ``manifest`` with nothing to upload, three old
    releases listed: its exit code and the releases it deleted."""
    (tmp_path / "tmp" / "cards" / "electricity").mkdir(parents=True)
    (tmp_path / "tmp" / "cards" / "electricity" / "pdfs.json").write_text(
        json.dumps(manifest)
    )
    done = _run_keep_step(
        tmp_path,
        'case "$1 $2" in\n'
        '  "release list") printf "electricity-2020-01\\nelectricity-2020-02\\n'
        'gas-2020-01\\n" ;;\n'
        '  "release delete") echo "$3" >> deleted.txt ;;\n'
        "esac\n"
        "exit 0\n",
    )
    deleted = tmp_path / "deleted.txt"
    return done.returncode, deleted.read_text() if deleted.exists() else ""


def test_a_release_the_manifest_still_lists_is_not_deleted(tmp_path: Path) -> None:
    """Retention deletes the releases past the cutoff, except one pdfs.json
    still lists: the walk keeps the entry of an old card a kept row names,
    and deleting its release broke that row's link and its replay."""
    manifest = {"aaa": "electricity-2020-01/aaa.pdf"}
    assert _keep_releases(tmp_path, manifest) == (0, "electricity-2020-02\n")


@pytest.mark.parametrize(
    "manifest",
    [
        {"000": 1, "aaa": "electricity-2020-01/aaa.pdf"},
        {"aaa": "electricity-2020-01/aaa.pdf", "zzz": 1},
    ],
)
def test_a_manifest_that_does_not_read_deletes_no_release(
    tmp_path: Path, manifest: dict[str, Any]
) -> None:
    """The step runs under bash -e without pipefail, and read the releases
    pdfs.json lists through a pipe into sort: jq stopping at a value that is
    no path left the list short and the step went on, deleting a release the
    manifest still named. The step fails before it deletes anything."""
    code, deleted = _keep_releases(tmp_path, manifest)
    assert code != 0
    assert deleted == ""


def test_the_cards_token_is_on_no_command_line(tmp_path: Path) -> None:
    """The keep job seeded an empty cards repository through a URL carrying
    the token, and the push job handed it to every push and pull as an
    extraheader argument, base64 hiding nothing: either way it sat in git's
    command line for as long as git ran. The two steps, run with a git that
    logs its arguments, leave it to gh's credential helper, which reads
    GH_TOKEN, and keep it out of the clone's config."""
    import base64

    token = "t0ken"
    hidden = (token, base64.b64encode(f"x-access-token:{token}".encode()).decode())
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True
    )
    log = tmp_path / "argv.log"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "git").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec "{shutil.which("git")}" "$@"\n'
    )
    (stubs / "gh").write_text(
        '#!/bin/sh\ncase "$1 $2" in "release view") exit 1 ;; esac\nexit 0\n'
    )
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        # The GitHub URL is the local repository here, and git reaches
        # nothing else.
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{origin}.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/renaudallard/be_price_cards.git",
        "GIT_ALLOW_PROTOCOL": "file",
    }

    def run(job: str, step_id: str, cwd: Path, **handed: str) -> None:
        step = next(s for s in _archive_jobs()[job]["steps"] if s.get("id") == step_id)
        # The step's own env, the cards secret standing in as the token, and
        # what the jobs before it hand over.
        given = {
            name: token if "secrets." in str(value) else str(value)
            for name, value in step.get("env", {}).items()
        }
        done = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=cwd,
            env={**env, **given, **handed},
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr

    def subjects() -> list[str]:
        return subprocess.run(
            ["git", "log", "--format=%s", "main"],
            cwd=origin,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()

    keep = tmp_path / "keep"
    (keep / "tmp" / "cards" / "electricity").mkdir(parents=True)
    run("keep", "keep", keep)
    assert subjects() == ["Start the card store"]

    work = tmp_path / "push"
    (work / "tmp").mkdir(parents=True)
    cards_url = "https://github.com/renaudallard/be_price_cards.git"
    subprocess.run(
        ["git", "clone", "-q", cards_url, "tmp/cards"], cwd=work, env=env, check=True
    )
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=work / "tmp" / "cards",
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (work / "tmp" / "cards" / "electricity").mkdir()
    (work / "tmp" / "cards" / "electricity" / "row.json").write_text("{}\n")
    run("push", "push", work, BASE=base)
    assert subjects()[0].startswith("Cards seen on ")

    argv = log.read_text()
    assert "push -q" in argv
    for secret in hidden:
        assert secret not in argv
    config = (work / "tmp" / "cards" / ".git" / "config").read_text()
    assert token not in config
    assert "helper = !gh auth git-credential" in config


@pytest.mark.parametrize("token", ["secrets.BE_ELECTRICITY_CARDS", "github.token"])
def test_a_token_never_shares_a_job_with_third_party_code(token: str) -> None:
    """The walk runs the integration, its PDF readers and the OCR package,
    and the token that writes be_price_cards was withheld from its step
    only: later steps on the same runner held it, where a git hook, a git
    config entry or a GITHUB_ENV line the walk left would have run with it.
    The issue token had the same exposure in the walk's own glyph step,
    beside the OCR engine. A job that
    installs or runs Python must not see either token, in its env or in a
    checkout credential; a job that sees one runs only gh, git and jq on
    files handed over as artifacts."""
    import re

    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml"
        ).read_text()
    )
    assert token not in json.dumps(workflow.get("env", {}))
    holders = set()
    for name, job in workflow["jobs"].items():
        assert token not in json.dumps(job.get("env", {})), name
        steps = job["steps"]
        holds = any(
            token in json.dumps(s.get("env", {}))
            or token in json.dumps(s.get("with", {}))
            for s in steps
        )
        runs_python = any(
            "setup-python" in s.get("uses", "")
            or re.search(
                r"\b(python|pip)\b|^\s*ocr-price-cards\b", s.get("run", ""), re.M
            )
            for s in steps
        )
        assert not (holds and runs_python), name
        for step in steps:
            if step.get("uses", "").startswith("actions/checkout"):
                assert token not in json.dumps(step.get("with", {})), name
                assert step["with"]["persist-credentials"] is False, name
        if holds:
            holders.add(name)
    if token == "github.token":
        assert {"ocr", "token", "report"} <= holders
    else:
        assert {"keep", "push"} <= holders
    # The walk's output reaches the token jobs only as artifacts.
    assert any(
        s.get("uses", "").startswith("actions/upload-artifact")
        for s in workflow["jobs"]["walk"]["steps"]
    )


def test_only_the_jobs_that_file_issues_may_write_them() -> None:
    """The workflow gave every job a github.token that writes issues, the
    walk's and the index's included. Neither files one and no step of theirs
    is handed it, but their runner holds it while the PDF readers and the OCR
    engine run on what the suppliers serve. Only a job that files an issue
    may write one, and no job writes this repository."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml"
        ).read_text()
    )
    assert workflow["permissions"] == {"contents": "read"}
    filers = {
        name
        for name, job in workflow["jobs"].items()
        if any("github.token" in json.dumps(s.get("env", {})) for s in job["steps"])
    }
    assert filers == {"ocr", "token", "report"}
    for name, job in workflow["jobs"].items():
        wanted = {"contents": "read", "issues": "write"} if name in filers else None
        assert job.get("permissions") == wanted, name


def test_a_render_that_never_returns_does_not_hold_the_exit() -> None:
    """The per-card timeout abandons the render; its thread must not keep
    the event loop, or the process, from ending. Under asyncio.to_thread
    the loop's executor shutdown waited for the hung render."""
    import threading
    import time

    hang = threading.Event()

    async def main() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                card_texts.in_daemon_thread(lambda _: hang.wait(), b""), 0.1
            )

    started = time.monotonic()
    asyncio.run(main())
    assert time.monotonic() - started < 5.0
    hang.set()


def test_a_render_hands_back_its_text_and_its_error() -> None:
    def boom(_payload: bytes) -> str:
        raise CardNotReadableError("card has no text layer")

    assert asyncio.run(card_texts.in_daemon_thread(bytes.decode, b"text")) == "text"
    with pytest.raises(CardNotReadableError):
        asyncio.run(card_texts.in_daemon_thread(boom, b""))


async def test_a_card_the_ocr_cannot_read_is_named_for_its_own_issue(
    tmp_path: Path,
) -> None:
    """A card published as page images is read here and nowhere else, so the
    run says which of its failures were the engine's: the live check cannot
    read those cards and only notes them."""

    def refuse(_payload: bytes, strict: bool) -> object:
        raise RuntimeError("no glyph matched")

    session = _PdfSession({PDF_URL: b"%PDF page images"})
    with _ocr_engine(refuse):
        summary = await ac.archive(
            tmp_path / "out",
            extractors=[_extractor(_page_image_fetch(session))],
            now=NOW,
            sleep=_no_sleep,
        )
    assert len(summary.failed) == 1
    assert summary.ocr_failed == summary.failed
    assert "OCR could not read the card" in summary.ocr_failed[0]


async def test_a_reading_that_fails_the_parse_is_the_ocr_s_too(
    tmp_path: Path,
) -> None:
    """The engine leaves out a line it refused a mark on, so a figure it could
    not read is missing and the parse fails on it: that card is the engine's
    to read better, not a layout change."""
    session = _PdfSession({PDF_URL: b"%PDF page images"})
    page_image = _page_image_fetch(session)

    async def fetch(s: Any, contract: str, region: str) -> SupplierSnapshot:
        await page_image(s, contract, region)
        raise ExtractorError("Acme: single rate not found")

    read = "Verbruik\n" * 80
    with _ocr_engine(lambda payload, strict: SimpleNamespace(trusted_text=read)):
        summary = await ac.archive(
            tmp_path / "out",
            extractors=[_extractor(fetch)],
            now=NOW,
            sleep=_no_sleep,
        )
    assert summary.ocr_failed == summary.failed
    assert len(summary.failed) == 1


async def test_a_card_with_a_text_layer_that_fails_is_not_the_ocr_s(
    tmp_path: Path,
) -> None:
    session = _PdfSession({PDF_URL: b"%PDF v1"})
    readable = _pdf_fetch(session, [])

    async def fetch(s: Any, contract: str, region: str) -> SupplierSnapshot:
        await readable(s, contract, region)
        raise ExtractorError("Acme: single rate not found")

    summary = await ac.archive(
        tmp_path / "out",
        extractors=[_extractor(fetch)],
        now=NOW,
        sleep=_no_sleep,
    )
    assert len(summary.failed) == 1
    assert summary.ocr_failed == []


def test_an_energyvision_replay_reads_its_row_s_cards_as_the_index() -> None:
    """Only an EnergyVision row's replay gets an index, from the cards of
    its own sources on the site; another supplier's replay reads none."""
    from custom_components.be_electricity_prices.providers import (
        _energyvision_index as idx,
    )

    own = [
        {
            "url": "https://www.energyvision.be/sites/default/files/2026-12/EV-1226-GS1800V-nl-2_0412_1.pdf"
        },
        {"url": "https://www.energyvision.be/nl-be/tariefkaart"},
        {
            "url": "https://elsewhere.test/sites/default/files/2026-12/EV-1226-GS1800V-nl.pdf"
        },
    ]
    with ac._row_index("energyvision", own):
        assert idx._REPLAYED.get() == {
            1: "/sites/default/files/2026-12/EV-1226-GS1800V-nl-2_0412_1.pdf"
        }
    assert idx._REPLAYED.get() is None
    with ac._row_index("acme", own):
        assert idx._REPLAYED.get() is None


async def test_the_replay_enters_the_row_s_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_replay_row`` reads the row inside ``_row_index``, with the row's
    supplier and its own sources."""
    aug = "https://acme.test/2608.pdf"
    path = _settling_rows(tmp_path, monkeypatch, [(aug, "plain", "august card")], [])
    entered: list[tuple[str, list[str]]] = []
    real = ac._row_index

    def row_index(supplier: str, own: list[dict[str, Any]]) -> Any:
        entered.append((supplier, [s["url"] for s in own]))
        return real(supplier, own)

    monkeypatch.setattr(ac, "_row_index", row_index)

    async def fetch_for_month(
        session: Any, _contract: str, _region: str, _month: date
    ) -> SupplierSnapshot | None:
        return _settled("index=0.1")

    await _replay_one(tmp_path, path, fetch_for_month)
    assert entered == [("acme", [aug])]
