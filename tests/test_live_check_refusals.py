"""The live check's row on a site behind the cards that turns it away."""

from __future__ import annotations

import inspect
import re
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from yarl import URL

from custom_components.be_electricity_prices.providers._pdf import (
    ExtractorError,
    is_transient_fetch_error,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import live_check as lc  # type: ignore[import-not-found]

DAY = date(2026, 12, 23)
FLUVIUS = "https://www.fluvius.be/sheet.xlsx"
CWAPE = "https://www.cwape.be/grid"
JUSTEL = "https://www.ejustice.just.fgov.be/law"
ORES = "https://www.ores.be/hours"


@pytest.fixture(autouse=True)
def _script(monkeypatch: pytest.MonkeyPatch) -> None:
    """The script as it runs, its providers bound and no row recorded yet."""
    monkeypatch.setattr(lc, "CHECKS", [])
    monkeypatch.setattr(lc, "_EXTRACTOR_ERROR", (ExtractorError,))
    monkeypatch.setattr(lc, "_fetch_error_heals", is_transient_fetch_error)
    monkeypatch.setattr(lc, "_FLUVIUS_AREAS", ("fluvius_west",))
    monkeypatch.setattr(
        lc, "_DAY_NIGHT", SimpleNamespace(is_belgian_holiday=lambda _day: False)
    )
    monkeypatch.setattr(
        lc, "_schedule_watch", lambda _day: [("ORES", ORES, re.compile("x"), set())]
    )


def _answer(status: int) -> aiohttp.ClientResponseError:
    """What ``raise_for_status`` raises on the workbook download."""
    info = Mock(real_url=URL(FLUVIUS))
    return aiohttp.ClientResponseError(info, (), status=status)


async def _read_all(
    monkeypatch: pytest.MonkeyPatch, workbook: Exception, words: str
) -> None:
    """Run each reader behind the cards, all failing: the workbooks with
    ``workbook``, the pages with a fetch helper's text starting ``words``."""

    async def page(_session: object, url: str) -> str:
        raise ExtractorError(f"{words} fetching {url}")

    monkeypatch.setattr(lc, "_fetch_text", page)
    monkeypatch.setattr(lc, "_FETCH_TARIFF_SHEET", AsyncMock(side_effect=workbook))
    monkeypatch.setattr(lc, "_READ_ANALOG_SURCHARGE", AsyncMock(side_effect=workbook))
    lc._check_fluvius_sheet(*await lc._fluvius_sheets(None, DAY), DAY)
    lc._check_fluvius_analog(*await lc._fluvius_analog_surcharges(None, DAY), DAY)
    lc._check_network_sheets(
        {},
        {
            ("flanders", "fluvius_west"): lc._sheet_error(workbook),
            ("wallonia", "ores"): f"{words} fetching {CWAPE}",
        },
        None,
        DAY,
    )
    law = ExtractorError(f"{words} fetching {JUSTEL}")
    lc._record_law_failure("_federal: the excise law on Justel unreadable", law)
    await lc._check_dso_schedules(None, DAY)
    lc._check_refusals()


async def test_each_site_that_refuses_gets_one_row_the_loop_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403 passed as not fetched on every run. As a tax row it would file on
    one sighting, which the workflow does not retry, so it is an extractor
    row, one a site however many readers met it, and asked for once they
    have all read."""
    run = inspect.getsource(lc._run)
    assert run.index("_check_refusals()") > run.index("_check_network_sheets(")
    await _read_all(monkeypatch, _answer(403), "HTTP 403")
    failed = lc._extractor_regressions(lc.CHECKS)
    assert [(row.label, row.kind) for row in failed] == [
        ("_source/www.cwape.be: lets the check read it", "extractor"),
        ("_source/www.ejustice.just.fgov.be: lets the check read it", "extractor"),
        ("_source/www.fluvius.be: lets the check read it", "extractor"),
        ("_source/www.ores.be: lets the check read it", "extractor"),
    ]


@pytest.mark.parametrize(
    ("workbook", "words"),
    [
        (_answer(503), "HTTP 503"),
        (_answer(429), "HTTP 429"),
        (TimeoutError(), "network error"),
    ],
)
async def test_an_outage_still_passes(
    monkeypatch: pytest.MonkeyPatch, workbook: Exception, words: str
) -> None:
    """The workbook's own 503 or timeout failed the Fluvius rows, for want of
    the words the classifier reads."""
    await _read_all(monkeypatch, workbook, words)
    assert len(lc.CHECKS) == 6
    assert all(row.ok for row in lc.CHECKS)


async def test_a_page_that_is_gone_fails_its_own_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _read_all(monkeypatch, _answer(404), "HTTP 404")
    assert len(lc.CHECKS) == 6
    assert not any(row.ok for row in lc.CHECKS)
