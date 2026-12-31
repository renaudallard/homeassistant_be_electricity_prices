"""The live check on Bolt's cards the days they move to January 2027."""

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
_PLENTY = f"{_CDN}/2027/plenty_online_res_el_fr_vlg_20270101.pdf"


def _listing(*added: str) -> str:
    """The listing of 18 December 2026, which links December's cards, with
    links to January's Flemish Online cards and to ``added`` added to it: Bolt
    had linked none of January's on the 31st, when their files were read."""
    december = (FIXTURES / "discover" / "bolt.html").read_text(encoding="utf-8")
    january = (_JANUARY, _JANUARY.replace("_res_", "_pro_"), *added)
    return december + "".join(f'<a href="{url}">' for url in january)


def _cards() -> dict[str, str]:
    """The cards behind those links, and January's filed beside them for the
    regions Bolt links none for. The reissued cards of October stand in for
    December's, which print the same layout."""

    def text(name: str) -> str:
        return fixture_text(name, layout=True)

    plenty = text("bolt_plenty_online_oct_reissue.pdf")
    return {
        _JANUARY: text("bolt_online_jan_2027.pdf"),
        _JANUARY.replace("_vlg_", "_wal_"): text("bolt_online_wallonia_2027-01.pdf"),
        _JANUARY.replace("_vlg_", "_bru_"): text("bolt_online_brussels_2027-01.pdf"),
        _PLENTY: text("bolt_plenty_online_2027-01.pdf"),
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
    monkeypatch.setattr(lc, "_RETRY_BACKOFF_S", (0.0, 0.0))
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
    """Run the Bolt rows over ``cards``; how often each was downloaded. The
    CDN answers a card it does not hold with a 403."""
    read: Counter[str] = Counter()

    async def download(_session: object, url: str, **_kw: object) -> str:
        read[url] += 1
        if url not in cards:
            raise bolt.ExtractorError(f"HTTP 403 fetching {url}")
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


async def test_plenty_online_is_checked_beside_the_online_card_of_its_day(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType
) -> None:
    """Plenty Online, still on December's card, was read beside the January
    Online card the listing had moved to, and refused in all three regions.
    The regions' own January Online cards are read though none is linked."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        lc,
        "_validate_snapshot",
        lambda prefix, _cid, snap, **_kw: seen.setdefault(prefix, snap),
    )
    monkeypatch.setattr(bolt, "_CONTRACTS", bolt._CONTRACTS[:2])
    cards = _cards()
    read = await _walk(monkeypatch, bolt, cards)
    assert _unread("bolt_plenty_online") == _unread("bolt_online") == {}
    december = cards[f"{_CDN}/2026/online_res_el_fr_vlg_20261201.pdf"]
    asked = {f"{_CDN}/2026/online_res_el_fr_vlg_20261201.pdf"}
    for region, code in (("flanders", "vlg"), ("wallonia", "wal"), ("brussels", "bru")):
        url = f"{_CDN}/2026/plenty_online_res_el_fr_{code}_20261201.pdf"
        assert seen[f"bolt/bolt_plenty_online/{region}"] == bolt.parse_snapshot(
            "bolt_plenty_online", cards[url], region, url, index_text=december
        )
        own = _JANUARY.replace("_vlg_", f"_{code}_")
        assert seen[f"bolt/bolt_online/{region}"].source_url == own
        asked |= {url, own}
    assert read == Counter(dict.fromkeys(asked, 1))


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
        (f"{region}: fetch", f"ExtractorError: HTTP 403 fetching {gone}", False)
        for region in ("flanders", "wallonia", "brussels")
    ]


async def test_a_region_bolt_files_no_card_for_is_said_and_files_nothing(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType, freezer: Any
) -> None:
    """January's Plenty Online card is for Flanders alone. Wallonia and
    Brussels are reported as having no card until February's are due, and
    every other row passes, the Online card's in the three regions included."""
    cards = _cards()
    monkeypatch.setattr(bolt, "_CONTRACTS", bolt._CONTRACTS[:2])
    await _walk(monkeypatch, bolt, cards, _PLENTY)
    assert _unread("bolt_online") == {}
    assert _unread("bolt_plenty_online") == {
        "bolt/bolt_plenty_online/wallonia: fetch": True,
        "bolt/bolt_plenty_online/brussels: fetch": True,
    }
    assert lc._extractor_regressions(lc.CHECKS) == []
    report = lc._render_report([r for r in lc.CHECKS if r.expected])
    assert "## Known card defects" in report and "## Failures" not in report
    assert "Bolt files no January 2027 Plenty Online card for this region" in report

    for day, known in (("2027-02-05", True), ("2027-02-06", False)):
        freezer.move_to(f"{day} 12:00:00+01:00")
        lc.CHECKS.clear()
        await _walk(monkeypatch, bolt, cards, _PLENTY)
        assert set(_unread("bolt_plenty_online").values()) == {known}


async def test_the_professional_card_passes_and_a_region_gone_missing_files(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType
) -> None:
    """Bolt files a professional Online card for each region, so one that is
    not there is news, unlike Plenty Online's."""
    await _walk(monkeypatch, bolt, _cards())
    assert _unread("bolt_pro_online") == {
        "bolt/bolt_pro_online/wallonia: fetch": False,
        "bolt/bolt_pro_online/brussels: fetch": False,
    }
    failed = [
        r
        for r in lc._extractor_regressions(lc.CHECKS)
        if r.label.startswith("bolt/bolt_pro_online/")
    ]
    assert len(failed) == 2
    assert all("Bolt files none for" in r.detail for r in failed)


@pytest.mark.parametrize("printed", ["", "28,10"], ids=["lost", "swapped"])
@pytest.mark.parametrize("region", ["flanders", "wallonia"])
async def test_a_misread_january_card_still_files(
    monkeypatch: pytest.MonkeyPatch, bolt: ModuleType, printed: str, region: str
) -> None:
    """A January card with its price lost, or read with two digits swapped,
    fails for its own region alone."""
    cards = _cards()
    price, code = {"flanders": ("24,74", "vlg"), "wallonia": ("28,01", "wal")}[region]
    url = _JANUARY.replace("_vlg_", f"_{code}_")
    assert cards[url].count(price) == 1
    cards[url] = cards[url].replace(price, printed)
    await _walk(monkeypatch, bolt, cards)
    assert _unread("bolt_online") == {f"bolt/bolt_online/{region}: parse": False}
