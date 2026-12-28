"""The live check on Bolt's Online cards the days they move to January 2027."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests import FIXTURES, fixture_text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import live_check as lc  # type: ignore[import-not-found]

# Laying a card out takes minutes on a slow machine with no text cached.
pytestmark = pytest.mark.timeout(600)

_CDN = "https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists"
_CONTRACTS = ("bolt_online", "bolt_plenty_online", "bolt_pro_online")
_JANUARY = f"{_CDN}/2027/online_res_el_fr_vlg_20270101.pdf"


def _listing(*added: str) -> str:
    """The listing of 18 December 2026, which links December's cards, with
    links to January's Flemish Online cards and to ``added`` added to it: Bolt
    had not linked them when their files were read, on the 28th."""
    december = (FIXTURES / "discover" / "bolt.html").read_text(encoding="utf-8")
    january = (_JANUARY, _JANUARY.replace("_res_", "_pro_"), *added)
    return december + "".join(f'<a href="{url}">' for url in january)


def _cards() -> dict[str, str]:
    """The cards behind those links. The reissued cards of October stand in
    for December's, which print the same layout."""

    def text(name: str) -> str:
        return fixture_text(name, layout=True)

    plenty = text("bolt_plenty_online_oct_reissue.pdf")
    return {
        _JANUARY: text("bolt_online_jan_2027.pdf"),
        _JANUARY.replace("_res_", "_pro_"): text("bolt_pro_online_jan_2027.pdf"),
        f"{_CDN}/2026/online_res_el_fr_vlg_20261201.pdf": text(
            "bolt_online_oct_reissue.pdf"
        ),
        **{
            f"{_CDN}/2026/plenty_online_res_el_fr_{region}_20261201.pdf": plenty
            for region in ("vlg", "wal", "bru")
        },
    }


@pytest.fixture
def bolt(monkeypatch: pytest.MonkeyPatch, freezer: Any) -> ModuleType:
    """Bolt's reader as the script loads it, on 2 January 2027, no row yet."""
    freezer.move_to("2027-01-02 12:00:00+01:00")
    module: ModuleType = lc._load_providers()["bolt"]
    monkeypatch.setattr(lc, "CHECKS", [])
    monkeypatch.setattr(
        module, "_CONTRACTS", [module._CONTRACTS_BY_ID[cid] for cid in _CONTRACTS]
    )
    return module


async def _walk(
    monkeypatch: pytest.MonkeyPatch,
    bolt: ModuleType,
    cards: dict[str, str],
    *added: str,
) -> Counter[str]:
    """Run the Bolt rows over ``cards``; how often each was downloaded."""
    read: Counter[str] = Counter()

    async def download(_session: object, url: str, **_kw: object) -> str:
        read[url] += 1
        if url not in cards:
            raise bolt.ExtractorError(f"HTTP 404 fetching {url}")
        return cards[url]

    monkeypatch.setattr(bolt, "fetch_text", AsyncMock(return_value=_listing(*added)))
    monkeypatch.setattr(bolt, "fetch_pdf_text_layout", download)
    await lc._check_bolt(None, bolt)
    return read


def _unread(contract: str) -> dict[str, bool]:
    """The rows of ``contract`` saying a card did not fetch or parse, and
    whether each is an expected one."""
    return {
        row.label: row.expected
        for row in lc.CHECKS
        if row.label.startswith(f"bolt/{contract}/")
        and row.label.endswith((": fetch", ": parse"))
    }


@pytest.mark.parametrize("codes", [(), ("wal", "bru")], ids=["flanders", "each"])
async def test_plenty_online_is_checked_beside_the_online_card_of_its_day(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType, codes: tuple[str, ...]
) -> None:
    """Plenty Online, still on December's card, was read beside the January
    Online card the listing had moved to, and refused in all three regions.
    It is read beside December's too where January's is linked per region."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        lc,
        "_validate_snapshot",
        lambda prefix, _cid, snap, **_kw: seen.setdefault(prefix, snap),
    )
    cards = _cards()
    regional = [_JANUARY.replace("_vlg_", f"_{code}_") for code in codes]
    # What a card of the region's own says is another test's.
    cards.update(dict.fromkeys(regional, cards[_JANUARY]))
    read = await _walk(monkeypatch, bolt, cards, *regional)
    assert _unread("bolt_plenty_online") == {}
    december = cards[f"{_CDN}/2026/online_res_el_fr_vlg_20261201.pdf"]
    for region, code in (("flanders", "vlg"), ("wallonia", "wal"), ("brussels", "bru")):
        url = f"{_CDN}/2026/plenty_online_res_el_fr_{code}_20261201.pdf"
        assert seen[f"bolt/bolt_plenty_online/{region}"] == bolt.parse_snapshot(
            "bolt_plenty_online", cards[url], region, url, index_text=december
        )
    assert read == Counter(dict.fromkeys(cards, 1))


def test_an_index_worked_out_from_the_day_ahead_does_not_vouch_for_it(
    tmp_path: Path,
) -> None:
    """The scale check holds the day-ahead to what cards settled at. In the
    first days of January the only December rows with an index are Bolt's,
    worked out from that day-ahead: they are left out, so the check goes back
    to November's cards."""
    rows = {
        "bolt/bolt_online/flanders": {
            "energy": {"index_realised": 0.2},
            "_worked_out": "Q4 2026",
        },
        "eneco/flex/flanders": {"energy": {"index_realised": 0.21}},
    }
    for name, row in rows.items():
        path = tmp_path / "cards" / name / "2026-12.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(row), encoding="utf-8")
    assert lc._settled_indices(tmp_path, "2026-12") == [("eneco/flex/flanders", 0.21)]


async def test_an_index_card_that_does_not_fetch_is_no_misread(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType
) -> None:
    """December's Online card is linked nowhere once January's is, so the
    rows of the card priced on it are the only ones to say it is gone."""
    cards = _cards()
    gone = f"{_CDN}/2026/online_res_el_fr_vlg_20261201.pdf"
    del cards[gone]
    await _walk(monkeypatch, bolt, cards)
    rows = [r for r in lc.CHECKS if r.label.startswith("bolt/bolt_plenty_online/")]
    assert [(r.label.split("/")[2], r.detail, r.expected) for r in rows] == [
        (f"{region}: fetch", f"ExtractorError: HTTP 404 fetching {gone}", False)
        for region in ("flanders", "wallonia", "brussels")
    ]


async def test_a_region_bolt_lists_no_card_for_is_said_and_files_nothing(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType, freezer: Any
) -> None:
    """January's Online cards are for Flanders alone. Wallonia and Brussels
    are reported as listed no card until February's cards are due, and
    Flanders passes every row."""
    cards = _cards()
    await _walk(monkeypatch, bolt, cards)
    for contract in ("bolt_online", "bolt_pro_online"):
        assert _unread(contract) == {
            f"bolt/{contract}/wallonia: fetch": True,
            f"bolt/{contract}/brussels: fetch": True,
        }
    online = [r for r in lc.CHECKS if not r.label.startswith("bolt/bolt_plenty")]
    assert lc._extractor_regressions(online) == []
    report = lc._render_report([r for r in online if r.expected])
    assert "## Known card defects" in report and "## Failures" not in report
    assert "Bolt lists no January 2027 Online card for this region" in report

    for day, known in (("2027-02-05", True), ("2027-02-06", False)):
        freezer.move_to(f"{day} 12:00:00+01:00")
        lc.CHECKS.clear()
        await _walk(monkeypatch, bolt, cards)
        assert set(_unread("bolt_online").values()) == {known}


async def test_the_regions_own_card_files_until_it_is_read(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType
) -> None:
    """The Flemish January card under the Walloon heading stands in for the
    Walloon one, which Bolt had not published: no card on sheets has been
    read for another region, so its arrival is a failure of its own."""
    cards = _cards()
    walloon = _JANUARY.replace("_vlg_", "_wal_")
    cards[walloon] = cards[_JANUARY].replace(
        "Flandres Électricité", "Wallonie Électricité"
    )
    assert cards[walloon] != cards[_JANUARY]
    await _walk(monkeypatch, bolt, cards, walloon)
    assert _unread("bolt_online") == {
        "bolt/bolt_online/wallonia: parse": False,
        "bolt/bolt_online/brussels: fetch": True,
    }


@pytest.mark.parametrize("printed", ["", "27,44"], ids=["lost", "swapped"])
async def test_a_misread_flemish_card_still_files(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType, printed: str
) -> None:
    """The January card with its price lost, or read with two digits swapped,
    fails for Flanders, beside the rows of the two regions it is not for."""
    cards = _cards()
    assert cards[_JANUARY].count("24,74") == 1
    cards[_JANUARY] = cards[_JANUARY].replace("24,74", printed)
    await _walk(monkeypatch, bolt, cards)
    assert _unread("bolt_online") == {
        "bolt/bolt_online/flanders: parse": False,
        "bolt/bolt_online/wallonia: fetch": True,
        "bolt/bolt_online/brussels: fetch": True,
    }
