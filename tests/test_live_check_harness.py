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

"""Failure containment in the live-check harness itself.

The harness runs every supplier concurrently under a per-supplier
wallclock cap. What it must guarantee is that ONE supplier going wrong
costs exactly one supplier's rows: the report still prints, and the other
suppliers still get checked. On 2026-08-03 that guarantee broke and the
whole run died with no output, so the auto-filed issue carried an empty
body and the actual failures were only visible in the run log.
"""

from __future__ import annotations

import asyncio
import functools
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.providers._pdf import (
    is_transient_fetch_error,
)
from custom_components.be_electricity_prices.providers._rates import SpotMonthlyRates
from tests import FLUVIUS_CEILINGS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

# scripts/ is not a package, so it is added to sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import live_check as lc  # type: ignore[import-not-found]

# Lays out real cards, Bolt's among them, which ran past 60 s with no
# text cached on a loaded Raspberry Pi 4.
pytestmark = pytest.mark.timeout(300)


@pytest.fixture(autouse=True)
def _clean_checks() -> None:
    lc.CHECKS.clear()


def _rows(prefix: str) -> list[lc.Check]:
    return [c for c in lc.CHECKS if c.label.startswith(prefix)]


async def test_escaping_cancellederror_is_contained() -> None:
    """The exact shape of the 2026-08-03 crash.

    wait_for cancels the inner coroutine when the cap expires and normally
    converts that to TimeoutError. It only does so when its own cancel was
    the sole one outstanding; when the coroutine is parked on something
    uncancellable (the PDF parse runs under asyncio.to_thread, and a
    thread cannot be interrupted) a bare CancelledError can surface
    instead. CancelledError is a BaseException, so an `except Exception`
    clause never sees it: it escaped the gather and killed the run before
    the report was printed, and the auto-filed issue carried an empty body.

    Asserted at the contract level rather than by racing a real thread,
    because whether wait_for converts depends on cancellation bookkeeping
    that is not reliably reproducible in a unit test.
    """

    async def _cancelled_supplier() -> None:
        raise asyncio.CancelledError

    async def _healthy_supplier() -> None:
        lc._record("healthy: fine", True)

    # Must not raise: the whole point is that the run survives.
    await asyncio.gather(
        lc._attributed_check("slow", _cancelled_supplier),
        lc._attributed_check("healthy", _healthy_supplier),
    )

    timed_out = _rows("slow:")
    assert timed_out, "the overrunning supplier recorded no row at all"
    assert all(not c.ok for c in timed_out)
    assert "hard timeout" in timed_out[0].label
    # The healthy supplier still ran and still reported.
    assert [c.ok for c in _rows("healthy:")] == [True]


async def test_uncancellable_overrun_records_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supplier overrunning the cap inside an uncancellable parse costs
    exactly one row, however the cancellation surfaces."""
    monkeypatch.setattr(lc, "_SUPPLIER_HARD_TIMEOUT_S", 0.05)

    def _blocking_parse() -> None:
        # Stands in for extract_pdf_text_layout: a real thread, which
        # cancellation cannot interrupt.
        import time

        time.sleep(0.3)

    async def _slow_supplier() -> None:
        await asyncio.to_thread(_blocking_parse)

    await asyncio.gather(lc._attributed_check("slow", _slow_supplier))
    rows = _rows("slow:")
    assert rows and not rows[0].ok
    assert "hard timeout" in rows[0].label


async def test_ordinary_exception_is_still_contained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _broken() -> None:
        raise RuntimeError("card layout changed")

    async def _healthy() -> None:
        lc._record("healthy: fine", True)

    await asyncio.gather(
        lc._attributed_check("broken", _broken),
        lc._attributed_check("healthy", _healthy),
    )
    rows = _rows("broken:")
    assert rows and not rows[0].ok
    assert "card layout changed" in rows[0].detail
    assert [c.ok for c in _rows("healthy:")] == [True]


async def test_external_cancellation_still_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swallowing our own timeout must not swallow a real teardown.

    If the run is being cancelled from outside, the CancelledError has to
    keep travelling or the harness would ignore a shutdown.
    """
    monkeypatch.setattr(lc, "_SUPPLIER_HARD_TIMEOUT_S", 30.0)
    started = asyncio.Event()

    async def _long_supplier() -> None:
        started.set()
        await asyncio.sleep(30)

    task = asyncio.create_task(lc._attributed_check("outer", _long_supplier))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_every_latency_budget_stays_under_the_hard_cap() -> None:
    """A budget at or above the cap can never fire: the supplier is killed
    before it can report the drift the budget exists to catch."""
    cap = lc._SUPPLIER_HARD_TIMEOUT_S
    over = {
        supplier: budget
        for supplier, budget in lc._LATENCY_BUDGET_OVERRIDES.items()
        if budget >= cap
    }
    assert not over, f"latency budgets at/above the {cap}s hard cap: {over}"
    assert cap > lc.LATENCY_WARN_THRESHOLD_S


@pytest.mark.parametrize(
    ("requests", "waited"),
    [
        pytest.param([(0, 2), (3, 4)], 3, id="one after the other"),
        pytest.param([(0, 2), (2, 4)], 4, id="back to back"),
        pytest.param([(0, 3), (0, 3), (0, 3)], 3, id="together"),
        pytest.param([(0, 2), (1, 5), (4, 6)], 6, id="in a chain"),
        pytest.param([(0, 1), (5, 6), (2, 9)], 8, id="over a pause of the others"),
        pytest.param([(0, 1), (3, 4), (6, 9), (3, 9)], 7, id="over some of them"),
    ],
)
async def test_requests_open_at_once_count_once_in_the_fetch_time(
    monkeypatch: pytest.MonkeyPatch, requests: list[tuple[int, int]], waited: int
) -> None:
    """The fetch time is how long a supplier was waited for. Summed over its
    requests, EnergyVision's index walk, eight documents at a time, read
    319.5 s for a check that took 113 and filed issue #225."""
    clock = 0.0
    monkeypatch.setattr(lc, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(lc, "METRICS", {})
    monkeypatch.setattr(lc, "_SPANS", {})
    contexts = [SimpleNamespace() for _ in requests]
    events = sorted(
        (at, hook, n) for n, span in enumerate(requests) for hook, at in enumerate(span)
    )
    for supplier in ("bolt", "energyvision"):
        with lc._attributed(supplier):
            for at, hook, n in events:
                clock = float(at)
                call = (lc._on_request_start, lc._on_request_end)[hook]
                await call(None, contexts[n], None)
    assert {s: m["elapsed_s"] for s, m in lc.METRICS.items()} == {
        "bolt": waited,
        "energyvision": waited,
    }
    assert lc.METRICS["bolt"]["fetches"] == len(requests)


def _blown(supplier: str) -> dict[str, dict[str, float]]:
    """Metrics that blow both budgets for one supplier."""
    return {
        supplier: {
            "fetches": 6.0,
            "elapsed_s": lc._latency_budget(supplier) + 10.0,
            "bytes": float(lc._bytes_budget(supplier) + 1_000_000),
            "failed": 0.0,
            "failed_s": 0.0,
        }
    }


def test_drift_reports_a_blown_budget_when_the_extractor_passed() -> None:
    warnings = lc._drift_warnings(_blown("ecofix"), frozenset())
    assert len(warnings) == 2
    assert any("fetch time" in w for w in warnings)
    assert any("bytes" in w for w in warnings)


def test_drift_is_skipped_for_a_supplier_whose_extractor_failed() -> None:
    """The extractor failure is the louder signal and the likely cause of
    the numbers, so drift must not split it into a second issue."""
    assert lc._drift_warnings(_blown("ecofix"), frozenset({"ecofix"})) == []


def test_drift_still_fires_for_a_supplier_that_passed() -> None:
    """A failure at one supplier must not silence drift at another."""
    warnings = lc._drift_warnings(_blown("eneco"), frozenset({"ecofix"}))
    assert len(warnings) == 2


def test_an_unreadable_card_is_recorded_as_expected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A card with no text layer is a real failure but not a regression, so
    _record must mark it expected.

    Classification comes from the exception type the fetch sites already
    write into the detail, not from a per-supplier list: the previous
    attempt at this was a `cards_unreadable` registry flag, which froze one
    month of observation into source and kept claiming a supplier was
    unreadable after it went back to publishing text.

    No product is withdrawn here: _load_providers fills the registry for the
    whole process, and Eneco's power_fix, withdrawn since 30 October 2026,
    then read as expected after any test that had loaded the providers.
    """
    monkeypatch.setattr(lc, "_WITHDRAWN_CONTRACTS", {})
    lc.CHECKS.clear()
    lc._record(
        "ecofix/ecofix_motion/flanders: fetch",
        False,
        "CardNotReadableError: card has no text layer: 172 characters "
        "across 5 page(s), so it is published as page images",
    )
    lc._record(
        "eneco/power_fix/wallonia: fetch",
        False,
        "ExtractorError: could not parse Eneco fixed energy block",
    )
    unreadable, regression = lc.CHECKS
    assert unreadable.expected is True
    assert regression.expected is False
    # Both still count as failures; only the gating differs.
    assert unreadable.ok is False
    lc.CHECKS.clear()


def test_an_unreadable_card_alone_does_not_fail_the_run() -> None:
    """The whole point: Ecofix alone must not set the extractor bit.

    Before this, one permanently-unreadable supplier failed every run,
    exhausted the workflow's 7-attempt retry loop, and refiled a fresh issue
    each time the previous one was closed (#53, #56, #58 all carried the
    same six Ecofix rows).
    """
    expected_only = [
        lc.Check(label="ecofix/a/flanders: fetch", ok=False, expected=True),
        lc.Check(label="eneco/b/wallonia: fetch", ok=True),
    ]
    assert lc._extractor_regressions(expected_only) == []

    # A genuine failure alongside it must still gate.
    genuine = lc.Check(label="bolt/c/flanders: fetch", ok=False)
    assert lc._extractor_regressions([*expected_only, genuine]) == [genuine]


def test_the_report_separates_expected_failures_from_regressions() -> None:
    """A run reading "0 fail" while the table lists failing rows looks like
    a harness bug, so the headline and the tables have to distinguish."""
    report = lc._render_report(
        [
            lc.Check(
                label="ecofix/a/flanders: fetch",
                ok=False,
                expected=True,
                detail="CardNotReadableError: card has no text layer",
            ),
            lc.Check(
                label="eneco/b/wallonia: fetch",
                ok=False,
                detail="ExtractorError: regex miss",
            ),
            lc.Check(label="bolt/c/flanders: energy", ok=True),
        ]
    )
    assert "1 pass, 1 fail, 1 unreadable (expected)" in report
    assert "## Failures" in report
    assert "## Unreadable cards (expected, not a regression)" in report
    # The regression must not be filed under the expected table.
    failures_block = report.split("## Failures")[1].split("##")[0]
    assert "eneco/b/wallonia" in failures_block
    assert "ecofix/a/flanders" not in failures_block


def test_failed_suppliers_reads_the_supplier_off_the_label() -> None:
    checks = [
        lc.Check("ecofix/ecofix_motion/flanders: fetch", False, "boom"),
        lc.Check("eneco/power_fix: publication label", True),
        lc.Check("totalenergies: hard timeout", False, "exceeded 600s"),
    ]
    assert lc._failed_suppliers(checks) == frozenset({"ecofix", "totalenergies"})


def test_an_allowed_failure_leaves_the_suppliers_drift_budgets_on() -> None:
    """An expected row is never filed, so it is not the louder signal the
    drift skip defers to. Counting it switched off Mega's budgets until its
    card defect allowance ran out, and TotalEnergies' until 2027."""
    checks = [
        lc.Check(
            "mega/mega_smart_flex/wallonia: fetch",
            False,
            f"{lc._ALLOWED_CARD_MARKER}: the URL serves another card",
            expected=True,
        ),
        lc.Check("totalenergies/te_variable/flanders: fetch", False, "boom"),
    ]
    failed = lc._failed_suppliers(checks)
    assert failed == frozenset({"totalenergies"})
    metrics = {**_blown("mega"), **_blown("totalenergies")}
    assert [key for key, _ in lc._drift_alerts(metrics, failed)] == [
        "mega latency",
        "mega bytes",
    ]


def test_failure_labels_carry_only_the_regressions(tmp_path: Path) -> None:
    """The workflow intersects this file across its retry attempts, so an
    unreadable card in it would intersect with itself and refile an issue
    every day - the noise the expected flag exists to drop."""
    checks = [
        lc.Check(
            label="ecofix/ecofix_motion/flanders: fetch",
            ok=False,
            detail="CardNotReadableError: card has no text layer",
            expected=True,
        ),
        lc.Check(
            label="eneco/power_flex: fetch",
            ok=False,
            detail="ExtractorError: network error fetching: TimeoutError",
        ),
        lc.Check(label="bolt/bolt_online/flanders: energy", ok=True),
    ]
    path = tmp_path / "extractor_failures.txt"
    lc._write_failure_labels(path, lc._extractor_regressions(checks))
    assert path.read_text() == "eneco/power_flex: fetch\n"


def test_failure_labels_are_sorted_like_the_workflow_sorts_them(tmp_path: Path) -> None:
    """The workflow re-sorts this list under LC_ALL=C and keeps the
    persistent failures in that order; emit the same order here so the two
    agree."""
    checks = [
        lc.Check(label="mega/mega_smart_fixed: fetch", ok=False, detail="boom"),
        lc.Check(label="bolt/bolt_online: fetch", ok=False, detail="boom"),
        lc.Check(label="engie/engie_dynamic: fetch", ok=False, detail="boom"),
    ]
    path = tmp_path / "extractor_failures.txt"
    lc._write_failure_labels(path, checks)
    assert path.read_text().splitlines() == [
        "bolt/bolt_online: fetch",
        "engie/engie_dynamic: fetch",
        "mega/mega_smart_fixed: fetch",
    ]


def test_no_failures_writes_an_empty_file(tmp_path: Path) -> None:
    """An empty intersection is how the loop decides not to file, so a
    green attempt must leave an empty file rather than no file at all."""
    path = tmp_path / "extractor_failures.txt"
    lc._write_failure_labels(path, [])
    assert path.exists()
    assert path.read_text() == ""


_GBS_PAGE = """
<a href="https://cdn.example/202607_gbs_tariefkaart.pdf?x=1">July</a>
<a href="https://cdn.example/202608_gbs_inschatting_tariefkaart_ecopower.pdf?x=1">Aug preview</a>
"""

_DAYED_PAGE = """
<a href="https://f.example/pricelists/2026/bolt_res_el_fr_vlg_20261101.pdf">old</a>
<a href="https://f.example/pricelists/2026/bolt_res_el_fr_vlg_20261201.pdf">current</a>
"""

_DAY_RE = r"pricelists/[0-9]{4}/bolt_res_el_fr_vlg_(\w+)\.pdf"
_GBS_RE = r"/(\d{4,8})[a-z]?_gbs_[a-z_]*\.pdf"


_day_key = functools.partial(lc._day_key, today=date(2026, 12, 18))


def _date_key(stamp: str) -> int:
    return int(stamp.ljust(8, "0"))


def test_freshness_flags_a_superseded_card() -> None:
    """The Bolt shape: the superseded card still exists and still parses,
    so only the listing says it has been superseded."""
    lc._expect_newest_card(
        "bolt/freshness", _DAYED_PAGE, _DAY_RE, "20261101", key=_day_key
    )
    (row,) = _rows("bolt/freshness")
    assert row.ok is False
    assert "advertises 20261201" in row.detail


def test_freshness_passes_the_card_in_force() -> None:
    """The newest card in force passes, and so it does while Bolt links the
    next one before its first day: that card does not bill yet."""
    page = _DAYED_PAGE + '<a href="/pricelists/2027/bolt_res_el_fr_vlg_20270101.pdf">'
    lc._expect_newest_card("bolt/freshness", page, _DAY_RE, "20261201", key=_day_key)
    assert _rows("bolt/freshness")[0].ok is True


def test_freshness_ignores_the_inschatting_preview() -> None:
    """Ecopower publishes next month's estimate alongside the definitive
    cards. It is advertised but not billable, so serving July while an
    August preview is up is correct, not stale."""
    lc._expect_newest_card(
        "ecopower/freshness",
        _GBS_PAGE,
        _GBS_RE,
        "202607",
        key=_date_key,
        exclude="inschatting",
    )
    assert _rows("ecopower/freshness")[0].ok is True


def test_freshness_spans_stamp_widths() -> None:
    """The Ecopower shape: a renamed card the extractor's stricter pattern
    cannot see, so it keeps resolving the older one."""
    page = """
    <a href="https://cdn.example/202601_dbs_tariefkaart.pdf">Jan</a>
    <a href="https://cdn.example/20260801_dbs_tariefkaart.pdf">Aug</a>
    """
    pattern = r"/(\d{4,8})[a-z]?_dbs_[a-z_]*\.pdf"
    lc._expect_newest_card("ecopower/dbs", page, pattern, "202601", key=_date_key)
    (row,) = _rows("ecopower/dbs")
    assert row.ok is False
    assert "advertises 20260801" in row.detail


# Ecopower's two pages trimmed to their card links: the dynamic one on
# 8 December 2026, the November card relinked under its first and last day,
# and the price page on 2 December 2026.
_ECOPOWER_DBS_PAGE = """
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/3sc3hbx/files/1796053242756/20261101-1231_dbs_tariefkaart.pdf?71qudjr=&dl=1" target="_blank" class="btn-sm btn-secundary btn-download">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/1slcny6/files/1785767305340/20260801_dbs_tariefkaart.pdf?q127ge0=&dl=1" target="_blank" class="btn-sm btn-secundary btn-download">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/kj1so6k/files/176734829989/202601_dbs_tariefkaart.pdf?74tduqb=&dl=1" target="_blank" class="btn-sm btn-secundary btn-download">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/vjybw50/files/1753861944456/202510_dbs_tariefkaart.pdf?lmuahla=&dl=1" target="_blank" class="btn-sm btn-secundary btn-download">Download</a>
"""
_ECOPOWER_GBS_PAGE = """
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/a/files/1/202608_gbs_tariefkaart.pdf?w01uqtn=&dl=1">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/b/files/2/202609_gbs_tariefkaart.pdf?12th9o4=&dl=1">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/0lj1326/files/1793373861408/202610_gbs_tariefkaart.pdf?0a5mo0s=&dl=1">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/3qv06m1/files/1796051124643/202611_gbs_tariefkaart.pdf?psa7o4f=&dl=1">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/c/files/3/202612_gbs_inschatting_tariefkaart_ecopower.pdf?z26jfv8=&dl=1">Download</a>
"""


def test_the_ecopower_rows_read_the_card_named_with_its_last_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ecopower relinked its November dynamic card as
    20261101-1231_dbs_tariefkaart.pdf. The extractor went back to the August
    card, and both rows here passed: their patterns were as blind as its."""
    from custom_components.be_electricity_prices.providers import ecopower

    pages = {
        ecopower._DBS_PAGE: _ECOPOWER_DBS_PAGE,
        ecopower._PRICE_PAGE: _ECOPOWER_GBS_PAGE,
    }

    async def _page(_session: object, url: str, **_kw: object) -> str:
        return pages[url]

    monkeypatch.setattr(lc, "_fetch_text", _page)
    monkeypatch.setattr(ecopower, "fetch_text", _page)
    asyncio.run(lc._check_card_freshness(None, {"ecopower": ecopower}))
    assert [(c.label, c.ok) for c in _rows("ecopower/freshness")] == [
        ("ecopower/freshness: serving the newest advertised dynamic card", True),
        ("ecopower/freshness: serving the newest advertised definitive card", True),
    ]
    for label in ("2026-08", "2026-11"):
        snap = SimpleNamespace(publication_label=label)
        asyncio.run(lc._expect_newest_listed_card(None, ecopower, snap, label))
    (stale,) = _rows("2026-08")
    assert stale.ok is False
    assert "listing newest 202611, resolved 202608" in stale.detail
    (current,) = _rows("2026-11")
    assert current.ok is True


def test_freshness_fails_when_the_day_stops_being_a_day() -> None:
    """The shape change this gate exists to catch. The extractor reads an
    eight digit day and cannot resolve `_2026_12_01` at all, so it would keep
    serving an older card while every other check passes. Scoring such a
    stamp LOW ranked it below the stale one and let exactly that case
    through green."""
    page = '<a href="/pricelists/2026/bolt_res_el_fr_vlg_2026_12_01.pdf">renamed</a>'
    lc._expect_newest_card("bolt/freshness", page, _DAY_RE, "20261101", key=_day_key)
    (row,) = _rows("bolt/freshness")
    assert row.ok is False
    assert "2026_12_01" in row.detail


def test_freshness_only_forgives_a_page_that_will_not_load() -> None:
    """The gate caught bare Exception and recorded a pass, so a renamed
    provider symbol would have read as green for exactly as long as nobody
    looked. Only the provider fetch error is forgiven; anything else has to
    reach the caller and be recorded as a failure."""
    assert lc._EXTRACTOR_ERROR is not Exception
    assert not issubclass(AttributeError, lc._EXTRACTOR_ERROR)
    assert not issubclass(TypeError, lc._EXTRACTOR_ERROR)


def test_freshness_stays_quiet_when_the_page_shape_is_unrecognised() -> None:
    """A redesigned Ecopower page must not read as staleness: there is
    nothing to compare against, and its resolver RAISES when it cannot find
    a card, so the extractor check already covers a real break."""
    lc._expect_newest_card(
        "ecopower/freshness", "<p>no cards here</p>", _GBS_RE, "202607", key=_date_key
    )
    assert _rows("ecopower/freshness")[0].ok is True


def test_freshness_fails_when_a_fallback_supplier_advertises_nothing() -> None:
    """Bolt is the other case. Its resolver swallows the failure and returns
    a hardcoded version, so the card still downloads, still parses, and this
    row is the only thing that can report that a pin is being served."""
    lc._expect_newest_card(
        "bolt/freshness",
        "<p>redesigned</p>",
        _DAY_RE,
        "20261201",
        key=_day_key,
        empty_is_ok=False,
    )
    (row,) = _rows("bolt/freshness")
    assert row.ok is False
    assert "fallback" in row.detail


# --- ordering keys ------------------------------------------------------------
#
# None of the eight supplier stamp formats sorts naively, and each breaks at a
# different boundary. Every case below is one a naive max() gets WRONG.


@pytest.mark.parametrize(
    ("key", "older", "newer", "what"),
    [
        pytest.param(
            lc._mega_month_key,
            "122026",
            "012027",
            "MMYYYY month-major",
            id="mega-year-end",
        ),
        pytest.param(
            lc._eneco_issue_key,
            "032_022604",
            "032_012605",
            "volume-major issue",
            id="eneco-reissue",
        ),
        pytest.param(
            lc._month_year_key, "12-2025", "08-2026", "MM-YYYY", id="ebem-numeric"
        ),
        pytest.param(
            lc._month_year_key,
            "december-2025",
            "augustus-2026",
            "month name",
            id="ebem-named",
        ),
        pytest.param(
            lc._frank_month_key,
            "December 2026",
            "April 2027",
            "month word",
            id="frank-year-end",
        ),
        pytest.param(
            lc._mmyy_key, "1226", "0127", "MMYY month-major", id="energyvision-year-end"
        ),
    ],
)
def test_stamp_keys_order_where_a_naive_max_does_not(
    key: Callable[[str], int], older: str, newer: str, what: str
) -> None:
    assert max(older, newer) == older, f"{what}: pick a case naive max gets wrong"
    assert max([older, newer], key=key) == newer


@pytest.mark.parametrize(
    ("key", "stamp", "real"),
    [
        pytest.param(lc._mega_month_key, "2026-09", "012027", id="mega-dashed"),
        pytest.param(
            lc._eneco_issue_key, "032_2026-09", "032_012605", id="eneco-dashed"
        ),
        pytest.param(lc._month_year_key, "2026Q3", "08-2026", id="ebem-quarter"),
        pytest.param(lc._frank_month_key, "Q3 2026", "April 2027", id="frank-quarter"),
        pytest.param(lc._mmyy_key, "0826b", "0127", id="energyvision-letter"),
        pytest.param(lc._day_key, "2026_12_01", "20261201", id="bolt-reshaped"),
        pytest.param(
            lc._ecopower_date_key, "2026-09", "20260801", id="ecopower-dashed"
        ),
    ],
)
def test_an_unreadable_stamp_sorts_above_every_real_one(
    key: Callable[[str], int], stamp: str, real: str
) -> None:
    """A shape the extractor cannot resolve must become the NEWEST advertised
    so the comparison fails. Scoring it low is what let Bolt's filename-shape
    change pass green. ``real`` is a stamp this key genuinely understands."""
    assert key(real) != lc._UNREADABLE_STAMP, "pick a stamp this key can read"
    assert key(stamp) == lc._UNREADABLE_STAMP
    assert key(stamp) > key(real)


def test_cociter_key_ignores_the_reupload_counter() -> None:
    """The captured stamp carries the language token and a WordPress duplicate
    counter, which must not join the comparison."""
    assert lc._yymm_key("2608-fr") == lc._yymm_key("2608-fr-1")
    assert lc._yymm_key("2601-fr") > lc._yymm_key("2512-fr-1")


# --- the two sides of an unknown stamp ----------------------------------------


def test_a_served_url_the_pattern_cannot_read_fails() -> None:
    """The unreadable sentinel sorts ABOVE every real stamp, which is right for
    the advertised side and exactly backwards for the served side: reused there
    it reads as "newer than anything advertised" and passes. Caught by
    sabotaging a resolver, which is the only reason it did not ship."""
    assert lc._stamps_from(_GBS_RE, "https://cdn.example/not-a-card.pdf") == [None]
    assert lc._stamps_from(_GBS_RE, "https://cdn.example/202607_gbs_x.pdf") == [
        "202607"
    ]


def test_freshness_matching_is_case_insensitive() -> None:
    """Every provider module compiles its card patterns with re.IGNORECASE, so a
    case-sensitive gate is stricter than the extractor it audits and goes blind
    exactly where the extractor still sees."""
    lc._expect_newest_card(
        "ecopower/freshness",
        '<a href="https://cdn.example/202608_GBS_Tariefkaart.pdf">Aug</a>',
        _GBS_RE,
        "202607",
        key=_date_key,
    )
    (row,) = _rows("ecopower/freshness")
    assert row.ok is False
    assert "202608" in row.detail


_MEGA_RE = r"/tarif/Mega-\w+-EL-\w+-(?:BX|VL|WL)-(\w+)-[^\"'\s]*\.pdf"
_MEGA_PAGE = (
    '<a href="https://x/tarif/Mega-FR-EL-B2C-VL-092026-A-Fixed.pdf">rolled</a>'
    '<a href="https://x/tarif/Mega-FR-EL-B2C-WL-082026-A-Fixed.pdf">not yet</a>'
)


def test_a_supplier_publication_stagger_is_not_staleness() -> None:
    """Comparing the OLDEST resolved card looks stricter and is wrong: a
    supplier that rolls one region's card before another's then gets named
    broken for its own schedule. Mega's listing is demonstrably not atomic."""
    lc._expect_newest_card(
        "mega/freshness", _MEGA_PAGE, _MEGA_RE, "092026", key=lc._mega_month_key
    )
    assert _rows("mega/freshness")[0].ok is True


def test_a_family_wide_stale_resolution_still_fails() -> None:
    """What the row exists for: a resolver blind to the new filename shape
    takes out every card at once, so the newest resolved is still behind."""
    lc._expect_newest_card(
        "mega/freshness", _MEGA_PAGE, _MEGA_RE, "072026", key=lc._mega_month_key
    )
    (row,) = _rows("mega/freshness")
    assert row.ok is False
    assert "092026" in row.detail


_EBEM_RE = (
    r"tariefkaart[-_](?:[a-z@]{1,20}[-_]){0,4}"
    r"(?:\d{2}[-_]\d{2}[-_](?!kz[-_])[a-z]+[-_])?"
    r"([a-z]{3,10}[-_]\d{4}|\d{2}[-_]\d{4}|\d{4}[-_]\d{2})"
    r"[^\"'/]*\.pdf"
)
_EBEM_PAGE = (
    '<a href="/media/a/ebem_tariefkaart-elek-08-2026.pdf">elek</a>'
    '<a href="/media/b/ebem_tariefkaart-gas-09-2026.pdf">gas, published early</a>'
)


def test_ebem_gas_cards_are_not_advertised_electricity_cards() -> None:
    """The kind token is matched loosely so a renamed electricity card still
    registers, and that looseness swallows "gas". EBEM has twice rolled its
    gas card days ahead of the electricity one, which would fail this row for
    a card the integration does not parse."""
    lc._expect_newest_card(
        "ebem/freshness",
        _EBEM_PAGE,
        _EBEM_RE,
        "2026-08",
        key=lc._month_year_key,
        exclude="gas",
    )
    assert _rows("ebem/freshness")[0].ok is True


def test_ebem_still_fails_on_a_stale_electricity_card() -> None:
    lc._expect_newest_card(
        "ebem/freshness",
        _EBEM_PAGE,
        _EBEM_RE,
        "2026-07",
        key=lc._month_year_key,
        exclude="gas",
    )
    (row,) = _rows("ebem/freshness")
    assert row.ok is False
    assert "08-2026" in row.detail


@pytest.mark.parametrize(
    ("kind", "stale"),
    [
        ("groen-variabel-27_01-hh", True),
        ("groen-variabel-27_01-kz", False),
        ("aardgas-variabel-27_01-hh", False),
    ],
)
def test_ebem_names_of_january_2027_are_read(kind: str, stale: bool) -> None:
    """An edition and a customer stand between the kind and the month since."""
    lc._expect_newest_card(
        "ebem/freshness",
        f'{_EBEM_PAGE}<a href="/media/c/ebem_tariefkaart-{kind}-2027-01.pdf">x</a>',
        _EBEM_RE,
        "2026-12",
        key=lc._month_year_key,
        exclude="gas",
    )
    (row,) = _rows("ebem/freshness")
    assert row.ok is not stale
    assert ("2027-01" in row.detail) is stale


# --- Mega professional cards --------------------------------------------------
#
# These have no advertised set: Mega links none of them but the SME pair, so
# the CDN's own answer is the signal (application/pdf = published,
# text/html stub = not). What makes it worth checking is that fetch() rolls
# back a month when the card is missing, and on the professional contracts
# that are variable or dynamic, last month's card carries last month's index.


class _FakeHead:
    def __init__(self, ctype: str) -> None:
        self.status = 200
        self.headers = {"Content-Type": ctype}

    async def __aenter__(self) -> _FakeHead:
        return self

    async def __aexit__(self, *a: object) -> None:
        return None


class _FakeSession:
    def __init__(self, ctype: str) -> None:
        self._ctype = ctype
        self.calls = 0

    def head(self, _url: str, **_kw: object) -> _FakeHead:
        self.calls += 1
        return _FakeHead(self._ctype)


class _FakeClock:
    """Stands in for homeassistant.util.dt, whose now() returns a datetime."""

    def __init__(self, when: date) -> None:
        self._when = datetime(when.year, when.month, when.day, 12, 0)

    def now(self) -> datetime:
        return self._when


def _mega_module() -> object:
    from custom_components.be_electricity_prices.providers import mega

    return mega


@pytest.fixture
def _checked_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check HEADs through the integration's checked_request, which
    _load_providers binds; these tests call it without loading the providers."""
    from custom_components.be_electricity_prices.providers._pdf import (
        checked_request,
    )

    monkeypatch.setattr(lc, "_checked_request", checked_request)


@pytest.mark.usefixtures("_checked_heads")
@pytest.mark.parametrize(
    ("ctype", "day", "ok", "needle"),
    [
        pytest.param("application/pdf", 20, True, "", id="published"),
        pytest.param(
            "text/html; charset=utf-8", 2, True, "grace", id="missing-in-grace"
        ),
        pytest.param(
            "text/html; charset=utf-8",
            20,
            False,
            "past publication",
            id="missing-past-grace",
        ),
    ],
)
def test_mega_professional_publication_check(
    ctype: str, day: int, ok: bool, needle: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    mega = _mega_module()
    monkeypatch.setattr(mega, "dt_util", _FakeClock(date(2026, 9, day)), raising=False)
    session = _FakeSession(ctype)
    asyncio.run(lc._check_mega_professional(session, mega))  # type: ignore[arg-type]
    (row,) = _rows("mega/freshness: professional")
    assert row.ok is ok
    if needle:
        assert needle in row.detail


@pytest.mark.usefixtures("_checked_heads")
def test_mega_professional_check_covers_every_contract_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One HEAD per (professional contract, region). A per-contract check
    would miss Mega publishing one region and not another, which its
    residential listing has already done once (the Wallonia Dynamic block)."""
    mega = _mega_module()
    monkeypatch.setattr(mega, "dt_util", _FakeClock(date(2026, 9, 20)), raising=False)
    session = _FakeSession("application/pdf")
    asyncio.run(lc._check_mega_professional(session, mega))  # type: ignore[arg-type]
    expected = len(
        [
            1
            for c in mega._CONTRACTS  # type: ignore[attr-defined]
            if c.professional
            for r in mega._REGION_TO_CODE  # type: ignore[attr-defined]
            if r in c.regions
        ]
    )
    assert session.calls == expected == 30


@pytest.mark.usefixtures("_checked_heads")
def test_mega_professional_check_finds_a_card_under_its_other_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The October 2026 pro Zen Fixed card is "-Fix" where every month before
    was "-Fixed", which answers the stub. Looking under one spelling reported
    a published card missing."""

    class _RenamedSession(_FakeSession):
        def head(self, _url: str, **_kw: object) -> _FakeHead:
            self.calls += 1
            renamed = "Zen0110-Fixed" in _url
            return _FakeHead("text/html" if renamed else "application/pdf")

    mega = _mega_module()
    monkeypatch.setattr(mega, "dt_util", _FakeClock(date(2026, 10, 20)), raising=False)
    session = _RenamedSession("")
    asyncio.run(lc._check_mega_professional(session, mega))  # type: ignore[arg-type]
    (row,) = _rows("mega/freshness: professional")
    assert row.ok is True
    # The three Zen regions took a second look each.
    assert session.calls == 33


@pytest.mark.usefixtures("_checked_heads")
def test_mega_professional_check_skips_an_edition_from_its_withdrawal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pro Off-peak Fixed had no November 2026 card in any region and is
    withdrawn from 1 November, so its missing card is no longer reported."""

    class _NoOffpeakSession(_FakeSession):
        def head(self, _url: str, **_kw: object) -> _FakeHead:
            self.calls += 1
            return _FakeHead("text/html" if "Offpeak" in _url else "application/pdf")

    mega = _mega_module()
    monkeypatch.setattr(mega, "dt_util", _FakeClock(date(2026, 11, 20)), raising=False)
    session = _NoOffpeakSession("")
    asyncio.run(lc._check_mega_professional(session, mega))  # type: ignore[arg-type]
    (row,) = _rows("mega/freshness: professional")
    assert row.ok is True
    # Nine editions left in three regions.
    assert session.calls == 27


def test_catalog_baseline_ignores_editions_the_listing_never_shows() -> None:
    """A professional edition must not vouch for a residential product.

    Bolt advertises only its residential cards, and so does Mega apart from
    the SME pair, while a B2B edition reuses the residential product name
    (Mega) or folder/slug (Bolt). Counting every professional contract in the
    baseline is what kept the catalog diff quiet when Mega dropped Zen Fixed
    from the listing for the August 2026 card and put it back in September:
    mega_pro_zen_fixed carried the name throughout, so neither the loss nor
    the return was ever a new product. Counting none of them is wrong in the
    other direction, which the SME row below is.

    Stubbed rather than run against the real registry, because the shapes that
    matter -- a product sold only to businesses and only advertised there, and
    one sold to both -- are one contract apart in the registry and identical in
    the baseline until the day they are not.
    """
    mega = SimpleNamespace(
        _CONTRACTS=(
            SimpleNamespace(
                product_name="Smart Fixed", advertised=True, withdrawn=None
            ),
            # The B2B edition of the same product, and one whose residential
            # edition has left the listing: neither is advertised.
            SimpleNamespace(
                product_name="Smart Fixed", advertised=False, withdrawn=None
            ),
            SimpleNamespace(product_name="Zen Fixed", advertised=False, withdrawn=None),
            # A professional card Mega DOES link from the listing: leaving it
            # out reports it as a new product every day.
            SimpleNamespace(product_name="SME Flex", advertised=True, withdrawn=None),
            # A withdrawn product is left out, so its return reads as new.
            SimpleNamespace(
                product_name="Off-peak Flex",
                advertised=True,
                withdrawn=date(2026, 10, 30),
            ),
        )
    )
    assert lc._CATALOG_BASELINES["mega"](mega) == {  # type: ignore[arg-type]
        "Smart Fixed",
        "SME Flex",
    }

    bolt = SimpleNamespace(
        _CONTRACTS=(
            SimpleNamespace(slug="fix", professional=False),
            SimpleNamespace(slug="fix", professional=True),
            SimpleNamespace(slug="only", professional=True),
        )
    )
    assert lc._CATALOG_BASELINES["bolt"](bolt) == {"fix"}  # type: ignore[arg-type]


def test_the_totalenergies_catalog_baseline_leaves_withdrawn_products_out() -> None:
    """The listing of 15 December 2026 (issue #204) no longer linked myDrive
    and Impact, withdrawn from December, and linked myComfort Smart and Smart
    Fixe, registered since (#220): nothing is reported."""
    from custom_components.be_electricity_prices.providers import totalenergies

    listed = {
        "ELECTRICITE-FIXE",
        "ELECTRICITE-VARIABLE",
        "MYCOMFORT",
        "MYCOMFORT-FIXED",
        "MYCOMFORT-SMART",
        "MYCOMFORT-SMART-FIXED",
        "MYDYNAMIC",
        "MYESSENTIAL",
        "MYESSENTIAL-FIXED",
        "PROCOMFORT",
        "PROCOMFORT-FIXED",
        "PRODRIVE",
        "PROESSENTIAL",
        "PROESSENTIAL-FIXED",
    }
    baseline = lc._CATALOG_BASELINES["totalenergies"](totalenergies)  # type: ignore[arg-type]
    assert baseline == listed


def test_the_aspiravi_catalog_baseline_is_its_registered_contracts() -> None:
    """Aspiravi shipped with no baseline, so the catalog check reported the
    one product it already sells as new at the supplier (issue #110). Every
    product code discover() maps to a contract has to be in it."""
    from custom_components.be_electricity_prices.providers import aspiravi

    baseline = lc._CATALOG_BASELINES["aspiravi"](aspiravi)  # type: ignore[arg-type]
    assert baseline == {"aspiravi_eco_plus_flex"}
    assert set(aspiravi._PRODUCT_CODES.values()) <= baseline


async def test_the_elegant_catalog_baseline_is_what_its_listing_shows() -> None:
    """The baseline and discover() are two readings of one registry; held
    against the saved listing, a product one of them drops is caught here
    rather than filed as new or gone every night."""
    from custom_components.be_electricity_prices.providers import elegant
    from tests import FIXTURES, make_text_session

    baseline = lc._CATALOG_BASELINES["elegant"](elegant)  # type: ignore[arg-type]
    html = (FIXTURES / "discover" / "elegant_2027-01.html").read_text(encoding="utf-8")
    assert await elegant.discover(make_text_session(html)) == baseline
    assert baseline == {
        c.id for c in elegant.EXTRACTOR.contracts if c.withdrawn is None
    }


async def test_the_dots_catalog_baseline_is_what_its_home_page_shows() -> None:
    from custom_components.be_electricity_prices.providers import dots
    from tests import FIXTURES, make_text_session

    baseline = lc._CATALOG_BASELINES["dots"](dots)  # type: ignore[arg-type]
    html = (FIXTURES / "discover" / "dots.html").read_text(encoding="utf-8")
    assert await dots.discover(make_text_session(html)) == baseline
    assert baseline == {c.id for c in dots.EXTRACTOR.contracts}


async def test_the_belvus_catalog_baseline_is_what_its_cards_page_shows() -> None:
    from custom_components.be_electricity_prices.providers import belvus
    from tests import FIXTURES, make_text_session

    baseline = lc._CATALOG_BASELINES["belvus"](belvus)  # type: ignore[arg-type]
    html = (FIXTURES / "discover" / "belvus.html").read_text(encoding="utf-8")
    assert await belvus.discover(make_text_session(html)) == baseline
    assert baseline == {c.id for c in belvus.EXTRACTOR.contracts}


def test_every_supplier_that_discovers_has_a_catalog_baseline() -> None:
    """A discover() with no baseline reports every product found as new, so a
    supplier added with one and no baseline files an issue for its own
    registered products the first night (issue #110). Caught here instead."""
    import importlib

    discovering = {
        name
        for name in lc._SUPPLIERS
        if hasattr(
            importlib.import_module(
                f"custom_components.be_electricity_prices.providers.{name}"
            ),
            "discover",
        )
    }
    assert discovering - set(lc._CATALOG_BASELINES) == set()


@pytest.mark.usefixtures("_checked_heads")
@pytest.mark.parametrize(
    "err",
    [
        pytest.param(aiohttp.ClientError("connection reset"), id="client-error"),
        # aiohttp's total timeout is a bare TimeoutError, not a ClientError.
        # Escaping, it took every freshness row after Mega down with it.
        pytest.param(TimeoutError(), id="total-timeout"),
    ],
)
def test_mega_professional_transport_failure_is_not_a_publication_signal(
    err: Exception,
) -> None:
    """A dead network is not Mega failing to publish, and the extractor rows
    already report a real break."""

    class _Boom:
        def head(self, _url: str, **_kw: object) -> _FakeHead:
            raise err

    mega = _mega_module()
    asyncio.run(lc._check_mega_professional(_Boom(), mega))  # type: ignore[arg-type]
    (row,) = _rows("mega/freshness: professional")
    assert row.ok is True
    assert "HEAD failed" in row.detail


# --- card period --------------------------------------------------------------
#
# The third freshness mechanism. The rows above ask whether a NEWER card exists
# somewhere; this asks the card itself whether it is current, which is the only
# question available for a supplier that overwrites one fixed URL in place
# (OCTA+, TotalEnergies, Engie, Luminus).


def _snap(label: str, valid_until: date | None = None) -> SimpleNamespace:
    return SimpleNamespace(publication_label=label, valid_until=valid_until)


@pytest.mark.parametrize(
    ("label", "expect"),
    [
        pytest.param("08/2026", (2026, 8), id="numeric-slash"),
        pytest.param("2026-08", (2026, 8), id="iso"),
        pytest.param("août 2026", (2026, 8), id="fr-accented"),
        pytest.param("Août 2026", (2026, 8), id="fr-titlecase"),
        pytest.param("Aôut 2026", (2026, 8), id="fr-supplier-typo"),
        pytest.param("augustus 2026", (2026, 8), id="nl"),
        pytest.param("décembre 2026", (2026, 12), id="fr-december"),
        pytest.param("Q3 2026", None, id="unknown-shape"),
        pytest.param("", None, id="empty"),
    ],
)
def test_label_month_reads_every_shape_the_cards_print(
    label: str, expect: tuple[int, int] | None
) -> None:
    """A character class that forgets the u in "aout" fails to read 104 of the
    236 live labels, and an unreadable label is skipped -- so the check would
    have quietly covered almost nothing."""
    assert lc.label_month(label) == expect


def test_the_texts_option_names_the_archive_checkout() -> None:
    """--texts is the only option; without it every card is rendered."""
    assert lc._parse_args([]).texts is None
    assert lc._parse_args(["--texts", "tmp/archive"]).texts == Path("tmp/archive")


def test_the_run_reads_the_clock_in_brussels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Standalone, dt_util's default zone is UTC, and the providers read the
    running month through dt_util.now(): late on a month's last day a month
    closed in Brussels would still run. main() sets Brussels first."""
    seen: list[Any] = []

    async def run(_texts: Path | None) -> int:
        seen.append(dt_util.get_default_time_zone())
        return 0

    dt_util.set_default_time_zone(UTC)
    monkeypatch.setattr(sys, "argv", ["live_check.py"])
    monkeypatch.setattr(lc, "_run", run)
    assert lc.main() == 0
    assert seen == [ZoneInfo("Europe/Brussels")]


def test_a_card_from_a_past_month_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    lc._expect_card_period(
        "octaplus/octaplus_fixed", "octaplus_fixed", _snap("Juin 2026")
    )
    rows = [c for c in lc.CHECKS if not c.ok]
    assert rows and "Juin 2026" in rows[0].detail


def test_a_card_published_early_is_not_stale() -> None:
    """A label NEWER than the current month means the supplier published
    ahead, which is not staleness."""
    lc._expect_card_period("engie/x", "engie_easy_fixed", _snap("december 2099"))
    assert all(c.ok for c in lc.CHECKS)


def test_an_expired_valid_until_fails() -> None:
    lc._expect_card_period(
        "luminus/x", "luminus_comfy", _snap("december 2099", date(2020, 1, 31))
    )
    rows = [c for c in lc.CHECKS if not c.ok]
    assert rows and "valid_until" in rows[0].detail


def test_an_unknown_label_shape_is_reported_but_does_not_fail() -> None:
    """Unknown is not evidence of staleness -- but it is recorded, so a new
    label shape is visible rather than silently uncovered."""
    lc._expect_card_period("engie/x", "engie_easy_fixed", _snap("carte tarifaire"))
    (row,) = lc.CHECKS
    assert row.ok is True
    assert "unparsed" in row.detail


@pytest.mark.parametrize(
    ("label", "today", "ok", "note"),
    [
        pytest.param(
            "2026-07", date(2026, 8, 20), True, "normal arrears", id="one-month"
        ),
        pytest.param(
            "2026-06", date(2026, 8, 20), False, "not arrears", id="two-months"
        ),
        pytest.param(
            "2026-01", date(2026, 8, 20), False, "stopped publishing", id="seven-months"
        ),
        pytest.param(
            "2026-06",
            date(2026, 8, 2),
            True,
            "grace, publishing late",
            id="two-in-grace",
        ),
    ],
)
def test_the_arrears_allowance_has_a_ceiling(
    label: str, today: date, ok: bool, note: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ecopower's definitive card publishes in arrears, so ONE month behind is
    expected every month. Two is not arrears, it is Ecopower having stopped -
    an unbounded skip would have hidden that forever."""
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(today))
    lc._expect_card_period("ecopower/x", "ecopower_burgerstroom", _snap(label))
    rows = [c for c in lc.CHECKS if "recent enough" in c.label]
    assert rows and rows[0].ok is ok, note


def test_a_supplier_with_no_allowance_must_be_on_the_current_month(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 8, 20)))
    lc._expect_card_period("engie/x", "engie_easy_fixed", _snap("juli 2026"))
    rows = [c for c in lc.CHECKS if "recent enough" in c.label]
    assert rows and rows[0].ok is False


def test_the_arrears_allowance_carries_a_review_date() -> None:
    """It rests on a publishing convention, not on a date the supplier
    declares, so nothing can expire it automatically. The review date is
    enforced by the test below instead of at runtime, because a runtime
    expiry would fail on perfectly normal arrears."""
    assert date(2026, 8, 13) < lc._PERIOD_LAG_REVIEW_BY


def test_the_arrears_allowance_is_still_believed() -> None:
    """Fails once the review date passes. Re-verify that Ecopower still
    publishes its definitive card at month end -- the page should carry
    contiguous YYYYMM cards ending one month back - then move the date."""
    today = datetime.now().date()
    assert today < lc._PERIOD_LAG_REVIEW_BY, (
        f"_PERIOD_MAX_LAG_MONTHS is due for review ({lc._PERIOD_LAG_REVIEW_BY}): "
        "confirm each allowance still reflects how that supplier publishes, "
        "then move the date"
    )


class _FrozenDatetime:
    def __init__(self, when: date) -> None:
        self._when = datetime(when.year, when.month, when.day, 12, 0)

    def now(self, _tz: object = None) -> datetime:
        return self._when


@pytest.mark.parametrize(
    ("today", "rows", "note"),
    [
        pytest.param(date(2026, 8, 13), 0, "still selling", id="before"),
        pytest.param(date(2026, 8, 31), 0, "last day", id="on-the-date"),
        pytest.param(date(2026, 9, 15), 2, "gone", id="after"),
    ],
)
def test_a_withdrawing_supplier_allowance_expires_by_itself(
    today: date, rows: int, note: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The allowance is derived from the supplier's own deprecated_until, not
    from a name listed here, so it ends when the withdrawal does and there is
    nothing to remember to remove."""
    monkeypatch.setitem(lc._DEPRECATED_UNTIL, "dats24", date(2026, 8, 31))
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(today))
    lc._expect_card_period(
        "dats24/dats24_groen_variabel",
        "dats24_groen_variabel",
        _snap("juli 2026", date(2026, 7, 31)),
    )
    assert len(lc.CHECKS) == rows, note


def test_a_withdrawn_supplier_reports_but_does_not_gate_ci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its final card stays up and stays stale forever. Real and worth
    showing, but no change here can fix it, so it must not set the extractor
    bit and refile an issue every night -- the same treatment an unreadable
    card already gets."""
    monkeypatch.setitem(lc._DEPRECATED_UNTIL, "dats24", date(2026, 8, 31))
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 11, 1)))
    lc._expect_card_period(
        "dats24/dats24_groen_variabel",
        "dats24_groen_variabel",
        _snap("juli 2026", date(2026, 7, 31)),
    )
    failures = [c for c in lc.CHECKS if not c.ok]
    assert failures
    assert all(c.expected for c in failures)
    assert lc._extractor_regressions(lc.CHECKS) == []


def test_a_withdrawn_product_reports_but_does_not_gate_ci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A product its supplier stopped selling keeps its last card up, stale,
    until the file goes away. From its withdrawal date on, every failure on
    it is reported and expected, and the rest of the supplier still gates."""
    monkeypatch.setitem(lc._WITHDRAWN_CONTRACTS, "octaplus_flux", date(2026, 10, 1))
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 11, 3)))
    lc._expect_card_period(
        "octaplus/octaplus_flux/wallonia",
        "octaplus_flux",
        _snap("09/2026", date(2026, 9, 30)),
    )
    failures = [c for c in lc.CHECKS if not c.ok]
    assert failures
    assert all(c.expected for c in failures)
    lc.CHECKS.clear()
    lc._expect_card_period(
        "octaplus/octaplus_smartvariable/wallonia",
        "octaplus_smartvariable",
        _snap("09/2026", date(2026, 9, 30)),
    )
    assert [c for c in lc.CHECKS if not c.ok and not c.expected]


def test_a_withdrawn_product_is_reported_apart_from_a_supplier_that_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A withdrawn OCTA+ product was listed under "Withdrawn suppliers", with
    text saying the supplier is past its deprecated_until and its entries
    raise the supplier-deprecated card naming a successor. OCTA+ is still
    trading and a withdrawn product has no successor.

    The registries hold only this test's entries: _load_providers fills them
    for the whole process, and DATS 24's groen variabel, withdrawn with the
    supplier, then read as a withdrawn product after any test that had
    loaded the providers."""
    monkeypatch.setattr(
        lc, "_WITHDRAWN_CONTRACTS", {"octaplus_fixed": date(2026, 10, 1)}
    )
    monkeypatch.setattr(lc, "_DEPRECATED_UNTIL", {"dats24": date(2026, 8, 31)})
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 11, 3)))
    lc._record("octaplus/octaplus_fixed/flanders: card is recent enough", False, "old")
    lc._record("dats24/dats24_groen_variabel: card fetched", False, "404")
    report = lc._render_report(list(lc.CHECKS))
    suppliers, products = report.split("## Withdrawn products")
    assert (
        "dats24/dats24_groen_variabel" in suppliers.split("## Withdrawn suppliers")[1]
    )
    assert "octaplus/octaplus_fixed" not in suppliers
    assert "octaplus/octaplus_fixed" in products.split("## All checks")[0]
    assert "contract-withdrawn" in products


def test_bytes_are_counted_from_the_providers_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The providers stream every body through read_capped, which aiohttp's
    chunk trace never sees: 0.36.0 printed "-" bytes for every supplier and
    the bytes budget could not trip."""
    from tests import make_text_session

    monkeypatch.setattr(lc, "METRICS", {})
    lc._load_providers()

    async def _read() -> str:
        with lc._attributed("ecofix"):
            return str(await lc._fetch_text(make_text_session("hello"), "https://x/"))

    assert asyncio.run(_read()) == "hello"
    assert lc.METRICS["ecofix"]["bytes"] == 5.0


def test_every_registered_supplier_is_checked() -> None:
    """_SUPPLIERS is written by hand; a supplier added to the registry and
    not here would never be fetched by the live check. The custom formula
    has no card to fetch."""
    from custom_components.be_electricity_prices.providers import all_extractors

    registered = {e.id for e in all_extractors()} - {"custom"}
    assert set(lc._SUPPLIERS) == registered


@pytest.mark.parametrize(
    ("supplier", "region"), [("cociter", "wallonia"), ("energiebe", "flanders")]
)
def test_the_contract_walk_follows_the_registry(
    monkeypatch: pytest.MonkeyPatch, supplier: str, region: str
) -> None:
    """Both checks named their contracts in a literal tuple, so a product
    added to the extractor was never fetched."""
    mod = lc._load_providers()[supplier]
    extra = replace(mod.EXTRACTOR.contracts[0], id=f"{supplier}_new")
    monkeypatch.setattr(
        mod,
        "EXTRACTOR",
        replace(mod.EXTRACTOR, contracts=(*mod.EXTRACTOR.contracts, extra)),
    )
    fetched: list[tuple[str, str]] = []

    async def _fetch(_session: object, cid: str, where: str) -> None:
        fetched.append((cid, where))
        raise mod.ExtractorError("stop here")

    monkeypatch.setattr(mod, "fetch", _fetch)
    asyncio.run(lc._CHECKS_BY_SUPPLIER[supplier](None, mod))
    assert fetched == [(c.id, region) for c in mod.EXTRACTOR.contracts]


def test_withdrawn_products_are_read_from_the_registry() -> None:
    from custom_components.be_electricity_prices.providers import octaplus

    lc._load_providers()
    gone = {c.id for c in octaplus.EXTRACTOR.contracts if c.withdrawn is not None}
    assert gone == {
        "octaplus_fixed",
        "octaplus_fixed_impact",
        "octaplus_ecofixed",
        "octaplus_flux",
        "octaplus_ecoflux",
        "octaplus_ecodynamic",
        "octaplus_ecoboostfix",
        "octaplus_ecoboostfix_impact",
        "octaplus_ecoboostflex",
    }
    assert gone <= set(lc._WITHDRAWN_CONTRACTS)


def test_the_withdrawal_date_is_read_from_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Declared on the registry, so it lives in one place. DATS 24's is its
    product's since issue #169: its rows are expected from 1 August 2026, the
    month after its last card, and it has no listing left to diff."""
    lc._load_providers()
    assert "dats24" not in lc._DEPRECATED_UNTIL
    assert lc._WITHDRAWN_CONTRACTS["dats24_groen_variabel"] == date(2026, 8, 1)
    assert "dats24" not in lc._CATALOG_BASELINES
    assert "dats24" not in lc._PERIOD_MAX_LAG_MONTHS
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 11, 7)))
    lc._expect_card_period(
        "dats24/dats24_groen_variabel/flanders",
        "dats24_groen_variabel",
        _snap("juli 2026", date(2026, 7, 31)),
    )
    failures = [c for c in lc.CHECKS if not c.ok]
    assert failures
    assert all(c.expected for c in failures)
    assert lc._extractor_regressions(lc.CHECKS) == []


def test_every_allowance_is_a_ceiling_not_a_skip() -> None:
    """A zero or negative entry would be pointless and a huge one would be a
    skip wearing a number."""
    assert all(1 <= n <= 2 for n in lc._PERIOD_MAX_LAG_MONTHS.values())


def test_the_ecopower_dynamic_card_is_not_exempt() -> None:
    """The supplier is never exempt wholesale, and the dynamic card never gets
    a lag ceiling: it is republished on rate changes, not monthly, so a
    calendar allowance either false-alarms or becomes a skip wearing a number.

    Its freshness is asserted against the listing instead, which is strictly
    stronger than the calendar was. That is what keeps the 0.12.5 bug caught:
    the extractor's pattern stopped matching a new filename shape and the
    resolver fell back to a January card that downloaded and parsed clean, so
    the only signal was the page carrying something newer than what we
    resolved.
    """
    assert "ecopower" not in lc._PERIOD_MAX_LAG_MONTHS
    assert "ecopower_dynamische_burgerstroom" not in lc._PERIOD_MAX_LAG_MONTHS
    assert "ecopower_dynamische_burgerstroom" in lc._PERIOD_NO_ROTATION
    assert "ecopower" not in lc._PERIOD_NO_ROTATION
    # The two sets must not overlap: a contract cannot be both bounded by a
    # ceiling and told the ceiling does not apply to it.
    assert not (set(lc._PERIOD_MAX_LAG_MONTHS) & lc._PERIOD_NO_ROTATION)


def test_a_no_rotation_card_is_checked_against_the_listing() -> None:
    """Every contract excused from the calendar has to be covered by the
    listing assertion instead, or the exemption is just a skip."""
    import inspect

    src = inspect.getsource(lc._check_ecopower)
    assert "_PERIOD_NO_ROTATION" in src
    assert "_expect_newest_listed_card" in src
    # and the listing pattern must not be the extractor's own, or a regex
    # regression would hide from the check written to catch it
    helper = inspect.getsource(lc._expect_newest_listed_card)
    assert "_DBS_CARD_RE" not in helper


def test_injection_shape_is_asserted_even_when_the_card_prints_an_indicative() -> None:
    """Several dynamic cards publish BOTH a formula and an indicative, and the
    shape assertion used to hang off the else of the indicative's range check.
    So the formula was only ever tested while the indicative happened to be
    absent, and a card redesign that dropped the formula and kept the
    indicative passed green while the credit silently went flat."""
    inj = SimpleNamespace(
        current=0.09136,
        factor=None,
        base=None,
        spp_indexed=False,
        peak=None,
        transition=None,
        offpeak=None,
    )
    lc._validate_injection("x", SimpleNamespace(injection=inj), "present")
    shape_rows = [c for c in lc.CHECKS if "factor + base present" in c.label]
    assert shape_rows and not shape_rows[0].ok

    lc.CHECKS.clear()
    inj.factor, inj.base = 1.0, -0.0131
    lc._validate_injection("x", SimpleNamespace(injection=inj), "present")
    shape_rows = [c for c in lc.CHECKS if "factor + base present" in c.label]
    assert shape_rows and shape_rows[0].ok


def test_a_dropped_standing_charge_fails_the_check() -> None:
    """The floor is the half of the fee bound that pays.

    ``yearly_fixed_fee`` defaults to 0,0, so an abonnement anchor that stops
    matching after a card re-render drops the whole standing charge in
    silence. A contract off the allowlist reading 0,00 therefore has to fail,
    and one on it has to pass, or the bound is decoration.
    """
    assert "energyknights_essentia" not in lc._NO_STANDING_CHARGE
    failures = _energy_failures(SpotMonthlyRates(factor=1.19, base=0.009))
    assert [f for f in failures if "standing charge" in f], failures

    lc.CHECKS.clear()
    lc._validate_energy(
        "x", "engie_empty_house", SpotMonthlyRates(factor=1.19, base=0.009)
    )
    assert not [c for c in lc.CHECKS if not c.ok and "standing charge" in c.label]


def test_no_standing_charge_matches_the_cards() -> None:
    """Only a card that prints no standing charge may sit on the allowlist.

    The bound in ``_validate_energy`` refuses a 0,00 EUR/yr abonnement,
    because that is what a fee anchor looks like once it stops matching.
    Engie's Empty House and Ecopower's Groene Burgerstroom genuinely print
    none, so they are listed rather than inferred. Held against the fixtures
    here so the list cannot outlive the fact, the way _PRO_INJECTION_VAT_EXEMPT
    did before it got its own test.
    """
    from custom_components.be_electricity_prices.const import REGION_FLANDERS
    from custom_components.be_electricity_prices.providers import ecopower, engie
    from tests import fixture_text

    cards = {
        "engie_empty_house": lambda: engie.parse_snapshot(
            "engie_empty_house",
            {REGION_FLANDERS: fixture_text("engie_empty_house_v.pdf")},
        ),
        "ecopower_burgerstroom": lambda: ecopower.parse_snapshot(
            fixture_text("ecopower_burgerstroom_jul.pdf", layout=True),
            "test://gbs",
            "juli 2026",
        ),
    }
    for contract_id, parse in cards.items():
        assert contract_id in lc._NO_STANDING_CHARGE, contract_id
        assert parse().energy.yearly_fixed_fee == 0.0, contract_id
    # No pro Empty House fixture exists and the residential one cannot stand in
    # for it: the two editions take different branches. Everything else on the
    # allowlist has to be one of these cards.
    assert lc._NO_STANDING_CHARGE - set(cards) == {"engie_pro_empty_house"}


def test_the_abonnement_floor_is_dropped_per_region_not_per_contract() -> None:
    """EnergyVision's 1.800 kWh card charges 50 EUR/yr in Flanders and
    Brussels and nothing in Wallonia, so it cannot go on the allowlist: that
    is keyed by contract and would drop the floor for all three. The
    ``no_standing_charge`` override exists for exactly this, and these are
    the figures it is sized on."""
    from custom_components.be_electricity_prices.providers import energyvision
    from tests import fixture_text

    fees = {
        region: energyvision.parse_snapshot(
            "energyvision_tiered_1800",
            fixture_text(fixture, layout=True),
            "test://x",
            region=region,
        ).energy.yearly_fixed_fee
        for region, fixture in (
            ("flanders", "energyvision_tiered_1800_sep.pdf"),
            ("wallonia", "energyvision_tiered_1800_wal_sep.pdf"),
            ("brussels", "energyvision_tiered_1800_bxl_sep.pdf"),
        )
    }
    assert fees == {"flanders": 50.0, "wallonia": 0.0, "brussels": 50.0}
    assert "energyvision_tiered_1800" not in lc._NO_STANDING_CHARGE


def test_pro_injection_vat_expectation_matches_the_cards() -> None:
    """The live check's expectation and the extractor must agree.

    Whether a professional card taxes injection is printed on the card, not
    implied by the edition, and Mega splits: its pro fixed and smart cards say
    "a majorer de la TVA", its pro DYNAMIC card says "exemptes de TVA". The
    extractor reads that sentence; the live check cannot, because it is handed
    a parsed snapshot rather than the text, so it carries an expectation set
    instead. This holds the two together against the real fixtures, which is
    the check that was missing when the extractor was corrected and the live
    run started failing three rows a day (issue #71).
    """
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _injection_vat_applies,
    )
    from tests import fixture_text

    cards = {
        "mega_pro_dynamic": "mega_pro_dynamic_w.pdf",
        "mega_pro_smart_fixed": "mega_pro_smart_fixed_w.pdf",
        "mega_pro_offpeak_fixed": "mega_pro_offpeak_fixed_v.pdf",
    }
    for cid, fixture in cards.items():
        # professional=True is what the live check keys on; the point is that
        # the CARD's own sentence overrides the edition.
        taxed = _injection_vat_applies(fixture_text(fixture, layout=True), True)
        expected_exempt = cid in lc._PRO_INJECTION_VAT_EXEMPT
        assert taxed is not expected_exempt, cid
    # Every TotalEnergies professional product reads the one feed-in offer.
    te = lc._load_providers()["totalenergies"]
    text = fixture_text(
        "totalenergies_injection_pro_procomfort_v_2026-11.pdf", layout=True
    )
    for contract in te._CONTRACTS:
        if contract.professional:
            leg, _month = te.parse_injection_card(
                contract.contract_id, text, "flanders"
            )
            expected_exempt = contract.contract_id in lc._PRO_INJECTION_VAT_EXEMPT
            assert leg.vat_applies is not expected_exempt, contract.contract_id


def test_the_vat_check_reads_the_contract_shape_it_is_actually_given() -> None:
    """Two contract shapes reach _expect_professional_basis: the registry
    Contract, which names the field "id", and a provider's internal
    _ContractDef, which names it "contract_id". The Mega call site iterates
    the latter.

    Reading only "id" yielded "" for it, which matches no exemption, so the
    check failed three rows on every live run against a card being parsed
    correctly - and the first version of this test passed anyway, because it
    built the registry shape by hand. It now drives the object the caller
    really passes.
    """
    from custom_components.be_electricity_prices.providers import mega
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _injection_vat_applies,
    )
    from custom_components.be_electricity_prices.providers._rates import InjectionRates
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import fixture_text

    text = fixture_text("mega_pro_dynamic_w.pdf", layout=True)
    snap = SimpleNamespace(
        taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.0, vat_rate=0.21),
        injection=InjectionRates(
            current=0.06, vat_applies=_injection_vat_applies(text, True)
        ),
    )
    internal = next(c for c in mega._CONTRACTS if c.contract_id == "mega_pro_dynamic")
    assert not hasattr(internal, "id")

    for contract in (
        internal,
        SimpleNamespace(id="mega_pro_dynamic", professional=True),
    ):
        lc.CHECKS.clear()
        lc._expect_professional_basis("x", contract, snap)
        row = next(c for c in lc.CHECKS if "injection VAT" in c.label)
        assert row.ok, f"{contract}: {row.detail}"


def test_every_month_indexed_card_can_collect_a_key() -> None:
    """The two flags that have to agree, and the test that makes them.

    A parser sets ``InjectionRates.spp_indexed`` / ``month_indexed`` on the
    snapshot; the config flow decides whether to offer the optional ENTSO-E key
    from ``Contract.spot_indexed_injection`` on the registry. The first is
    known only after a card is fetched, the second has to be known before.
    When they disagree the parser wins on paper and loses in practice: no key
    step, no spots, no monthly mean, and every path falls back to the card's
    printed figure. Nine contracts across five suppliers shipped that way.

    ``_INJECTION_SHAPE`` is the live check's own record of which cards carry a
    formula their energy leg does not fetch spots for, month or per-slot, so
    it is what the registry is held against here. A contract
    whose KIND already collects the key for its energy leg (dynamic,
    spot_monthly) is exempt and must leave the flag False: energie.be Variabel
    is spot_monthly and would otherwise be asked for a key it already has.
    """
    from custom_components.be_electricity_prices.const import (
        SPOT_PRICED_CONTRACT_KINDS,
    )
    from custom_components.be_electricity_prices.providers import EXTRACTORS

    by_id = {c.id: c for ex in EXTRACTORS.values() for c in ex.contracts}
    shapes = [*lc._INJECTION_SHAPE.items()] + [
        (cid, shape)
        for cid, years in lc._INJECTION_SHAPE_FROM_YEAR.items()
        for _year, shape in years
    ]
    # A month-indexed energy leg is offered the key on every solar regime too.
    missing = sorted(
        {
            cid
            for cid, shape in shapes
            if shape in ("spp", "month", "spot", "triplet")
            and cid in by_id
            and by_id[cid].kind not in SPOT_PRICED_CONTRACT_KINDS
            and not by_id[cid].spot_indexed_injection
            and not by_id[cid].month_indexed_energy
        }
    )
    assert missing == [], (
        "these contracts index injection on a monthly mean but no flow step "
        f"offers them an ENTSO-E key, so the formula can never resolve: {missing}"
    )
    redundant = sorted(
        f"{extractor.id}/{contract.id}"
        for extractor in EXTRACTORS.values()
        for contract in extractor.contracts
        if contract.kind in SPOT_PRICED_CONTRACT_KINDS
        and contract.spot_indexed_injection
    )
    assert redundant == [], (
        "these contracts already collect an ENTSO-E key through their energy "
        f"kind and must not advertise a second injection-key path: {redundant}"
    )


@pytest.mark.parametrize(
    ("contract_id", "fixture"),
    [
        ("energyvision_tiered_1800", "energyvision_tiered_1800_sep.pdf"),
        ("energyvision_laadpunt", "energyvision_laadpunt_sep.pdf"),
        (
            "energyvision_goedkope_groene_stroom",
            "energyvision_goedkope_groene_stroom_nov.pdf",
        ),
        ("energyvision_goedkope_stroom", "energyvision_goedkope_stroom_sep2025.pdf"),
    ],
)
def test_the_energyvision_cards_crediting_the_spp_mean_are_held_to_it(
    contract_id: str, fixture: str
) -> None:
    """A spot_monthly card derives "present", which asserts only that a
    feed-in leg exists, so each EnergyVision card whose feed-in reads the
    month's Belpex-SPP-M is pinned "spp": unpinned, a card losing its
    formula or the flag would pass the live check."""
    from custom_components.be_electricity_prices.providers import energyvision
    from tests import fixture_text

    snap = energyvision.parse_snapshot(
        contract_id,
        fixture_text(fixture, layout=True),
        f"test://{contract_id}",
        region="flanders",
    )
    assert snap.injection is not None and snap.injection.spp_indexed
    assert lc._expected_injection_shape(contract_id) == "spp"


@pytest.mark.parametrize(
    ("contract_id", "shapes"),
    [
        ("wasewind_vast_dynamisch", ("monthly", "spot")),
        ("wasewind_vast_variabel", ("monthly", "month")),
    ],
)
def test_a_wasewind_feed_in_is_held_to_the_shape_of_its_card_year(
    contract_id: str, shapes: tuple[str, str]
) -> None:
    """Vast-dynamisch and Vast-variabel fix their feed-in on the 2026 cards
    and price it on a formula on the 2027 ones, so the expected shape follows
    the card read: each card passes its own year's shape and fails the other
    year's, and the switch on 1 January needs no edit."""
    from custom_components.be_electricity_prices.providers import wasewind
    from tests import fixture_text, fluvius_network

    for card, shape, other in (
        ("2026-11", shapes[0], shapes[1]),
        ("2027-00", shapes[1], shapes[0]),
    ):
        snap = wasewind.parse_snapshot(
            contract_id,
            fixture_text(f"{contract_id}_{card}.pdf", layout=True),
            fluvius_network(2026),
            "t://",
        )
        assert snap.valid_until is not None
        assert lc._expected_injection_shape(contract_id, snap.valid_until.year) == shape
        lc.CHECKS.clear()
        lc._validate_injection("x", snap, shape)
        assert all(c.ok for c in lc.CHECKS), [c for c in lc.CHECKS if not c.ok]
        lc.CHECKS.clear()
        lc._validate_injection("x", snap, other)
        assert not all(c.ok for c in lc.CHECKS), (card, other)
    lc.CHECKS.clear()


def test_a_mega_card_of_2027_is_held_to_no_feed_in() -> None:
    """Mega's cards leave the feed-in to a card of its own from January 2027."""
    from custom_components.be_electricity_prices.providers import mega
    from tests import fixture_text

    contract_id = "mega_smart_flex"
    snap = mega.parse_snapshot(
        contract_id, fixture_text("mega_smart_flex_w_2027-01.pdf"), "wallonia"
    )
    assert snap.valid_until is not None
    shape = lc._expected_injection_shape(contract_id, snap.valid_until.year)
    assert (shape, lc._expected_injection_shape(contract_id, 2026)) == ("none", "spp")
    lc.CHECKS.clear()
    lc._validate_injection("x", snap, shape)
    assert all(c.ok for c in lc.CHECKS), [c for c in lc.CHECKS if not c.ok]
    lc.CHECKS.clear()


@pytest.mark.parametrize(
    ("slots", "ok"),
    [
        ("{slot}\n  <!-- Cartes tarifaires B2C GAZ -->" * 2, True),
        ("{slot}\n  <!-- x -->{slot}\n <div><a href='x.pdf'>", False),
        # A page without the place says nothing about it.
        ("<div></div>", False),
    ],
)
async def test_mega_listing_its_feed_in_cards_is_reported(slots: str, ok: bool) -> None:
    listing = slots.format(slot="<!-- Cartes tarifaires INJECTION -->")
    mega = SimpleNamespace(_fetch_listing_html=AsyncMock(return_value=listing))
    lc.CHECKS.clear()
    await lc._check_mega_feed_in_card(None, mega)
    assert [c.ok for c in lc.CHECKS] == [ok]
    lc.CHECKS.clear()


def test_an_essentia_feed_in_is_held_to_the_shape_of_its_card_year() -> None:
    """Energy Knights credits Essentia on the solar-weighted mean up to
    December 2026 and on the plain one since."""
    from custom_components.be_electricity_prices.providers import energyknights
    from tests import fixture_text

    contract_id = "energyknights_essentia"
    for card, beside, shape, other in (
        ("aug", None, "spp", "month"),
        ("2027-01", "injection_2027-01", "month", "spp"),
    ):
        text, feed_in = (
            name and fixture_text(f"{contract_id}_{name}.pdf", layout=True)
            for name in (card, beside)
        )
        assert text is not None
        snap = energyknights.parse_snapshot(contract_id, text, "t://", None, feed_in)
        assert snap.valid_until is not None
        assert lc._expected_injection_shape(contract_id, snap.valid_until.year) == shape
        lc.CHECKS.clear()
        lc._validate_injection("x", snap, shape)
        assert all(c.ok for c in lc.CHECKS), [c for c in lc.CHECKS if not c.ok]
        lc.CHECKS.clear()
        lc._validate_injection("x", snap, other)
        assert not all(c.ok for c in lc.CHECKS), (card, other)
    lc.CHECKS.clear()


def test_a_month_indexed_card_losing_its_flag_fails() -> None:
    """The five cards that credit a monthly index carry coefficients AND the
    flag that names which mean they resolve against. Dropping the flag leaves
    the coefficients looking like a per-hour formula, so the credit would
    follow the current slot's spot without any check going red."""
    assert lc._expected_injection_shape("power_fix") == "month"
    assert lc._expected_injection_shape("ebem_variable") == "spp"

    inj = SimpleNamespace(
        current=0.0476,
        factor=0.8,
        base=-0.0265,
        spp_indexed=False,
        month_indexed=False,
        peak=None,
        transition=None,
        offpeak=None,
    )
    lc._validate_injection("x", SimpleNamespace(injection=inj), "month")
    rows = [c for c in lc.CHECKS if "month-indexed injection" in c.label]
    assert rows and not rows[0].ok

    lc.CHECKS.clear()
    inj.month_indexed = True
    lc._validate_injection("x", SimpleNamespace(injection=inj), "month")
    rows = [c for c in lc.CHECKS if "month-indexed injection" in c.label]
    assert rows and rows[0].ok


def test_an_easy_variable_card_losing_its_forward_flag_fails() -> None:
    """Easy Variable's credit is a formula on ENDEX101 beside the month's own
    printed figure, flagged ``forward_indexed``. Without the flag the pair
    looks like any month formula, so the card read on the fixture has to pass
    with it and fail without it."""
    from custom_components.be_electricity_prices.const import REGION_FLANDERS
    from custom_components.be_electricity_prices.providers.engie import parse_snapshot
    from tests import fixture_text

    assert lc._expected_injection_shape("engie_easy_variable") == "forward"
    snap = parse_snapshot(
        "engie_easy_variable",
        {REGION_FLANDERS: fixture_text("engie_easy_indexed_v.pdf")},
    )
    lc.CHECKS.clear()
    lc._validate_injection("x", snap, "forward")
    assert all(c.ok for c in lc.CHECKS), [c for c in lc.CHECKS if not c.ok]
    assert snap.injection is not None
    lc.CHECKS.clear()
    lc._validate_injection(
        "x",
        SimpleNamespace(injection=replace(snap.injection, forward_indexed=False)),
        "forward",
    )
    rows = [c for c in lc.CHECKS if "forward-indexed injection" in c.label]
    assert rows and not rows[0].ok


def test_every_month_indexed_eneco_card_is_pinned_in_the_shape_map() -> None:
    """An unpinned Eneco card derives the WRONG shape, not a weaker one.

    Fix, Flex and Flex One all carry ``spot_indexed_injection`` so the flow
    offers them a key, and that flag is the first thing
    ``_expected_injection_shape`` derives from. In a live run, where
    ``_CONTRACTS_BY_ID`` is populated, an unpinned card resolves to "spot",
    which asserts a factor and a base and never looks at ``month_indexed`` at
    all, so a card that dropped the flag would ship green and credit the
    current slot's spot. Derived from the fixtures rather than listed, so a
    fourth Eneco product cannot be added without landing in the map, which is
    exactly how Flex One arrived.
    """
    from custom_components.be_electricity_prices.const import REGION_FLANDERS
    from custom_components.be_electricity_prices.providers.eneco import parse_snapshot
    from tests import fixture_text

    for fixture, cid in (
        ("eneco_fix.pdf", "power_fix"),
        ("eneco_fix_one.pdf", "power_fix_one"),
        ("eneco_flex.pdf", "power_flex"),
        ("eneco_flex_one.pdf", "power_flex_one"),
        ("eneco_dyn.pdf", "power_dynamic"),
    ):
        snap = parse_snapshot(
            fixture_text(fixture), cid, f"test://{fixture}", REGION_FLANDERS
        )
        assert snap.injection is not None, fixture
        if snap.injection.month_indexed:
            assert lc._expected_injection_shape(cid) == "month", cid


def test_a_month_indexed_card_losing_its_coefficients_fails() -> None:
    """The printed indicative alone is the PREVIOUS month's rate, so a card
    that keeps it and loses the formula must not pass. That is exactly what
    the old "monthly" pin asserted, in reverse."""
    inj = SimpleNamespace(
        current=0.013354,
        factor=None,
        base=None,
        spp_indexed=True,
        month_indexed=False,
        peak=None,
        transition=None,
        offpeak=None,
    )
    lc._validate_injection("x", SimpleNamespace(injection=inj), "spp")
    rows = [c for c in lc.CHECKS if "SPP-indexed injection" in c.label]
    assert rows and not rows[0].ok


def test_a_tou_card_losing_its_injection_triplet_fails() -> None:
    """Empower Flextime is the one card whose feed-in tariff varies by slot.
    Its kind is neither fixed nor variable, so the shape derived to "present",
    which asserts a factor/base it does not have and never looks at the
    triplet at all."""
    assert lc._expected_injection_shape("engie_empower_flextime") == "triplet"

    inj = SimpleNamespace(
        current=0.04918,
        factor=None,
        base=None,
        spp_indexed=False,
        month_indexed=False,
        peak=None,
        transition=None,
        offpeak=None,
        factor_peak=None,
        base_peak=None,
        factor_transition=None,
        base_transition=None,
        factor_offpeak=None,
        base_offpeak=None,
    )
    lc._validate_injection("x", SimpleNamespace(injection=inj), "triplet")
    rows = [c for c in lc.CHECKS if "triplet present" in c.label]
    assert rows and not rows[0].ok

    lc.CHECKS.clear()
    inj.peak, inj.transition, inj.offpeak = 0.08417, 0.04834, 0.01465
    lc._validate_injection("x", SimpleNamespace(injection=inj), "triplet")
    rows = [c for c in lc.CHECKS if "triplet present" in c.label]
    assert rows and rows[0].ok
    # The printed triplet alone is last month's figure. The three pairs and
    # the flag are what bill the delivery month, so their loss fails too.
    rows = [c for c in lc.CHECKS if "three pairs + flag" in c.label]
    assert rows and not rows[0].ok

    lc.CHECKS.clear()
    inj.factor_peak, inj.base_peak = 0.906, 0.0003
    inj.factor_transition, inj.base_transition = 0.519, 0.0003
    inj.factor_offpeak, inj.base_offpeak = 0.155, 0.0003
    inj.month_indexed = True
    lc._validate_injection("x", SimpleNamespace(injection=inj), "triplet")
    assert all(c.ok for c in lc.CHECKS), [c.label for c in lc.CHECKS if not c.ok]


def test_a_card_paying_back_the_whole_index_passes_a_unit_slip_does_not() -> None:
    """The factor ceiling is a unit check, not an economic one.

    Cards state their injection coefficient in c/kWh per EUR/MWh, so the
    parser owes a x10 to reach EUR/kWh per EUR/kWh and a miss lands an order
    of magnitude out. How MUCH of the index a supplier hands back is its own
    call: Engie's September 2026 Flextime card credits 0,1001 x EPEXDAM on
    the peak slot, which is 100,1% of the index, and the old ceiling of 1.0
    read that real card as a break (issue #87).
    """
    inj = SimpleNamespace(
        current=0.05836,
        factor=None,
        base=None,
        spp_indexed=False,
        month_indexed=True,
        peak=0.12975,
        transition=0.05836,
        offpeak=0.00043,
        factor_peak=1.001,
        base_peak=0.0003,
        factor_transition=0.449,
        base_transition=0.0003,
        factor_offpeak=0.001,
        base_offpeak=0.0003,
    )
    lc._validate_injection("x", SimpleNamespace(injection=inj), "triplet")
    assert all(c.ok for c in lc.CHECKS), [c.label for c in lc.CHECKS if not c.ok]

    # The x10 the parser owes, dropped: still caught.
    lc.CHECKS.clear()
    inj.factor_peak = 10.01
    lc._validate_injection("x", SimpleNamespace(injection=inj), "triplet")
    rows = [c for c in lc.CHECKS if "peak injection factor" in c.label]
    assert rows and not rows[0].ok

    # Same story on the scalar shape, which shares the bound.
    lc.CHECKS.clear()
    scalar = SimpleNamespace(
        current=0.0476,
        factor=1.001,
        base=-0.0265,
        spp_indexed=False,
        month_indexed=True,
        peak=None,
        transition=None,
        offpeak=None,
    )
    lc._validate_injection("x", SimpleNamespace(injection=scalar), "month")
    assert all(c.ok for c in lc.CHECKS), [c.label for c in lc.CHECKS if not c.ok]

    lc.CHECKS.clear()
    scalar.factor = 10.01
    lc._validate_injection("x", SimpleNamespace(injection=scalar), "month")
    rows = [c for c in lc.CHECKS if "month injection factor" in c.label]
    assert rows and not rows[0].ok


def test_a_feed_in_factor_missing_its_x10_fails() -> None:
    """The parser owes a x10 to turn the card's c/kWh per EUR/MWh into a
    factor; missing it puts the factor ten times LOW. The month-shaped bound
    had no floor and the per-slot one was inclusive at 0,1, the slip of a
    1,0 factor, so a card crediting a tenth of its feed-in passed green.
    Flextime's off-peak slot is real at 0,001 and keeps no floor."""
    scalar = SimpleNamespace(
        current=0.0476,
        factor=0.0481,
        base=-0.006392,
        spp_indexed=False,
        month_indexed=True,
        peak=None,
        transition=None,
        offpeak=None,
    )
    lc._validate_injection("x", SimpleNamespace(injection=scalar), "month")
    assert [c.label for c in lc.CHECKS if not c.ok] == [
        "x: month injection factor in [0.15, 2]"
    ]

    lc.CHECKS.clear()
    spot = SimpleNamespace(
        current=None,
        factor=0.1,
        base=-0.0115,
        spp_indexed=False,
        month_indexed=False,
        peak=None,
        transition=None,
        offpeak=None,
    )
    lc._validate_injection("x", SimpleNamespace(injection=spot), "present")
    assert [c.label for c in lc.CHECKS if not c.ok] == [
        "x: injection factor in [0.15, 2]"
    ]

    lc.CHECKS.clear()
    triplet = SimpleNamespace(
        current=0.05836,
        factor=None,
        base=None,
        spp_indexed=False,
        month_indexed=True,
        peak=0.12975,
        transition=0.05836,
        offpeak=0.00043,
        factor_peak=0.1001,
        base_peak=0.0003,
        factor_transition=0.449,
        base_transition=0.0003,
        factor_offpeak=0.001,
        base_offpeak=0.0003,
    )
    lc._validate_injection("x", SimpleNamespace(injection=triplet), "triplet")
    assert [c.label for c in lc.CHECKS if not c.ok] == [
        "x: peak injection factor in [0.15, 2]"
    ]


@pytest.fixture
def _bound_rate_types() -> Iterator[None]:
    """Bind the rate classes _validate_energy dispatches on.

    live_check leaves them as ``object`` until _load_providers() has run, and
    ``isinstance(anything, object)`` is True, so an unbound harness sends every
    leg down the FIRST branch and reports a fixed-rate failure for a card that
    has no such field. Bind the real classes instead of loading the whole
    provider set: identity is all the dispatch needs.
    """
    from custom_components.be_electricity_prices.providers import _rates

    saved = (
        lc._RATE_FIXED,
        lc._RATE_VARIABLE,
        lc._RATE_DYNAMIC,
        lc._RATE_SPOT_MONTHLY,
        lc._RATE_TOU,
        lc._RATE_IMPACT,
    )
    lc._RATE_FIXED = _rates.FixedRates
    lc._RATE_VARIABLE = _rates.VariableRates
    lc._RATE_DYNAMIC = _rates.DynamicRates
    lc._RATE_SPOT_MONTHLY = _rates.SpotMonthlyRates
    lc._RATE_TOU = _rates.TimeOfUseRates
    lc._RATE_IMPACT = _rates.ImpactRates
    yield
    (
        lc._RATE_FIXED,
        lc._RATE_VARIABLE,
        lc._RATE_DYNAMIC,
        lc._RATE_SPOT_MONTHLY,
        lc._RATE_TOU,
        lc._RATE_IMPACT,
    ) = saved


def test_the_loader_binds_what_the_providers_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first call of every nightly run, made for real.

    The fixture above binds the rate classes by hand, which is why nothing
    here noticed when the 0.27.5 split moved them into providers/_rates.py and
    the VREG reader into providers/_parse.py: _load_providers still read both
    off their old modules, raised on the first one, and every run died with
    rc=8 before it checked a single card.
    """
    # Everything the loader rebinds or fills goes back afterwards, so no other
    # test sees the providers it loaded.
    for name, value in list(vars(lc).items()):
        if not name.startswith("__"):
            monkeypatch.setattr(lc, name, dict(value) if type(value) is dict else value)
    before = set(sys.modules)
    # The wait bound's default is the value the loader binds, so asserting
    # the two equal proved nothing; a sentinel the loader has to overwrite does.
    monkeypatch.setattr(lc, "_MAX_WELCOME_CREDIT_MONTHS", -1)
    try:
        loaded = lc._load_providers()
        assert set(loaded) == set(lc._SUPPLIERS)
        rates = sys.modules["be_pkg.providers._rates"]
        bound = {
            "FixedRates": lc._RATE_FIXED,
            "VariableRates": lc._RATE_VARIABLE,
            "DynamicRates": lc._RATE_DYNAMIC,
            "TimeOfUseRates": lc._RATE_TOU,
            "ImpactRates": lc._RATE_IMPACT,
            "SpotMonthlyRates": lc._RATE_SPOT_MONTHLY,
        }
        for name, cls in bound.items():
            assert cls is getattr(rates, name), name
            # isinstance() in _validate_energy only works if every provider
            # built its cards with the class bound here, not with a second
            # copy of the module.
            for mod_name, mod in list(sys.modules.items()):
                if mod_name.startswith("be_pkg.") and name in vars(mod):
                    assert vars(mod)[name] is cls, (mod_name, name)
        parse = sys.modules["be_pkg.providers._parse"]
        assert lc._parse_vreg_ceiling is parse.parse_vreg_network_ceiling
        assert lc._strip_tags is sys.modules["be_pkg.providers._markup"].strip_tags
        const = sys.modules["be_pkg.const"]
        assert lc._MAX_WELCOME_CREDIT_MONTHS == const.MAX_QUOTED_WELCOME_WAIT_MONTHS
        fluvius = sys.modules["be_pkg.fluvius"]
        assert lc._READ_ANALOG_SURCHARGE is fluvius.read_analog_surcharge
        assert len(lc._FLUVIUS_AREAS) == 8
        # A pull request touching any package module the loader pulled in,
        # its own or one a provider imports, runs the check on real cards.
        import yaml  # type: ignore[import-untyped]

        workflow = yaml.safe_load(
            (
                Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
            ).read_text()
        )
        # YAML 1.1 reads the key "on" as true.
        paths = set(workflow[True]["pull_request"]["paths"])
        pulled = {
            f"custom_components/be_electricity_prices/{name.removeprefix('be_pkg.')}.py"
            for name in sys.modules
            if name.startswith("be_pkg.") and not name.startswith("be_pkg.providers")
        }
        assert "custom_components/be_electricity_prices/const.py" in pulled
        assert pulled - paths == set()
    finally:
        for name in set(sys.modules) - before:
            if name == "be_pkg" or name.startswith("be_pkg."):
                del sys.modules[name]


def _essentia_leg() -> SpotMonthlyRates:
    """Energy Knights Essentia Online, August 2026, as the extractor parses it."""
    return SpotMonthlyRates(
        factor=1.0918,
        base=0.00742,
        factor_peak=1.1077,
        base_peak=0.00848,
        factor_offpeak=1.05682,
        base_offpeak=0.00848,
        factor_exclusive_night=1.05682,
        base_exclusive_night=0.00848,
        yearly_fixed_fee=10.0,
    )


def _energy_failures(energy: object) -> list[str]:
    lc.CHECKS.clear()
    lc._validate_energy("x", "energyknights_essentia", energy)
    return [c.label.removeprefix("x: ") for c in lc.CHECKS if not c.ok]


def test_a_spot_monthly_card_with_per_meter_bands_is_fully_bounded(
    _bound_rate_types: None,
) -> None:
    """Until Essentia, no card populated these pairs at parse time.

    energie.be Variabel and the custom supplier both print one formula for
    every meter, so this branch only ever bounded the mono pair and a card
    that prints them per register could drift a band without failing
    anything.
    """
    assert _energy_failures(_essentia_leg()) == []

    # The two rows swapped. Both coefficients stay inside every range, so only
    # the ordering catches it.
    card = _essentia_leg()
    swapped = replace(
        card, factor_peak=card.factor_offpeak, factor_offpeak=card.factor_peak
    )
    assert _energy_failures(swapped) == ["spot-monthly peak factor not below offpeak"]

    # A card that flattens the two bands is normal publishing, not a swap:
    # this supplier's predecessor printed one formula in all four registers
    # for nineteen consecutive months.
    flat = replace(card, factor_peak=card.factor_offpeak, base_peak=card.base_offpeak)
    assert _energy_failures(flat) == []

    # Half a bi-hourly pair silently sends both bands back to the mono
    # formula, because pricing routes onto them only when both are set.
    half = replace(card, factor_offpeak=None, base_offpeak=None)
    assert _energy_failures(half) == [
        "spot-monthly bi-hourly pair is complete or absent"
    ]

    # Each band's own bounds, including the night circuit.
    assert _energy_failures(replace(card, factor_peak=11.0)) == [
        "spot-monthly peak factor in [0.5, 3.0]"
    ]
    assert _energy_failures(replace(card, base_peak=1.5)) == [
        "spot-monthly peak base in [0, 0.10] EUR/kWh"
    ]
    assert _energy_failures(replace(card, factor_exclusive_night=0.1)) == [
        "spot-monthly exclusive_night factor in [0.5, 3.0]"
    ]


def test_the_drift_issue_is_fingerprinted_on_the_budget_not_the_measurement() -> None:
    """The drift issue was fingerprinted on the report, and the report carries
    the measured seconds and bytes, so a supplier over its budget for weeks
    read as a new failure every morning and got a comment a day, the noise
    the seven-day cooldown exists to stop. The fingerprint names the supplier
    and the budget kind, so the same situation hashes the same and a supplier
    joining or leaving the list is what moves it."""
    import yaml  # type: ignore[import-untyped]

    day1 = _blown("ecofix")
    day2 = _blown("ecofix")
    day2["ecofix"]["elapsed_s"] += 0.7
    day2["ecofix"]["bytes"] += 4096
    assert lc._drift_warnings(day1, frozenset()) != lc._drift_warnings(
        day2, frozenset()
    )
    assert lc._drift_fingerprint(day1, frozenset()) == lc._drift_fingerprint(
        day2, frozenset()
    )
    assert "ecofix" in lc._drift_fingerprint(day1, frozenset())
    assert "." not in lc._drift_fingerprint(day1, frozenset())
    # A second supplier over budget is a different situation.
    both = {**day1, **_blown("eneco")}
    assert lc._drift_fingerprint(both, frozenset()) != lc._drift_fingerprint(
        day1, frozenset()
    )
    assert lc._drift_fingerprint({}, frozenset()) == ""
    # And the workflow files the issue on that, not on the report.
    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    drift = next(
        s["run"]
        for s in workflow["jobs"]["file"]["steps"]
        if "drift" in s.get("name", "").lower() and "issue" in s.get("name", "").lower()
    )
    assert "--fingerprint tmp/report/drift_fingerprint.txt" in drift


def _sync_no_op(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _async_no_op(*_args: Any) -> None:
    return None


async def _async_no_law(*_args: Any) -> bool:
    return False


async def _async_no_sheets(*_args: Any) -> tuple[dict[Any, Any], dict[Any, Any]]:
    return {}, {}


def _drive_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **stubs: Callable[..., Any]
) -> int:
    """The real _run with no supplier and its network phases stubbed, so
    what it records, and the side files it writes under ``tmp_path``, come
    from the stubs passed in."""
    _stub_run(monkeypatch, tmp_path, **stubs)
    return asyncio.run(lc._run())


def _stub_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **stubs: Callable[..., Any]
) -> None:
    """Stub what _drive_run stubs, for a test that runs main() itself."""
    monkeypatch.setattr(lc, "ROOT", tmp_path)
    monkeypatch.setattr(lc, "METRICS", {})
    monkeypatch.setattr(lc, "_load_providers", dict)
    monkeypatch.setattr(lc, "_SUPPLIERS", ())
    phases: dict[str, Callable[..., Any]] = {
        "_check_catalogs": _async_no_op,
        "_fluvius_sheets": _async_no_sheets,
        "_check_fluvius_sheet": _sync_no_op,
        "_fluvius_analog_surcharges": _async_no_sheets,
        "_check_fluvius_analog": _sync_no_op,
        "_check_dso_schedules": _async_no_op,
        "_check_vreg_ceiling_consensus": _sync_no_op,
        "_check_excise_law": _async_no_law,
        "_check_federal_tax_consensus": _sync_no_op,
        "_check_vat_consensus": _sync_no_op,
        "_check_network_consensus": _sync_no_op,
        "_check_month_jumps": _sync_no_op,
        "_network_sheets": _async_no_sheets,
        "_check_network_sheets": _sync_no_op,
        "_check_card_freshness": _async_no_op,
        "_check_spot_fallback": _async_no_op,
    }
    for name, stub in {**phases, **stubs}.items():
        monkeypatch.setattr(lc, name, stub)
    lc.CHECKS.clear()


def test_main_reports_a_failure_quoting_half_a_surrogate_pair(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """pypdf reads a font map naming half a surrogate pair as just that, and
    a failure can quote its card. Strict UTF-8 refuses it: the report or a
    file handed to the workflow raised, the run exited as crashed and
    nothing was filed while the card was served. Both show it as an escape,
    the same bytes on every attempt, which the workflow posts and hashes."""
    label = "acme: acme_fix flanders card for 2026-1\ud83d"

    async def catalogs(*_args: Any) -> None:
        lc._record(label, False, "prints 0 EUR/year on \ud83d")

    monkeypatch.setattr(sys, "argv", ["live_check.py"])
    failing = []
    for _attempt in range(2):
        _stub_run(monkeypatch, tmp_path, _check_catalogs=catalogs)
        printed = io.BytesIO()
        monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(printed, encoding="utf-8"))
        assert lc.main() == 1
        sys.stdout.flush()
        failing.append((tmp_path / "extractor_failures.txt").read_bytes())
    report = printed.getvalue().decode("utf-8")
    escaped = "acme: acme_fix flanders card for 2026-1\\ud83d"
    assert failing == [f"{escaped}\n".encode()] * 2
    assert escaped in report
    assert "prints 0 EUR/year on \\ud83d" in report


def test_the_products_and_tax_issues_are_fingerprinted_on_what_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Both issues were fingerprinted on their whole report, which lists
    every passing row under its pass count, so the same open failure got a
    fresh comment on any day an unrelated row changed: Luminus's discovery
    coming back empty for a day was enough, and so was one more supplier
    publishing its month, which moves the count in a tax row's detail."""
    import yaml  # type: ignore[import-untyped]

    def _day(luminus: str, others: int, tax: str = "ecofix") -> tuple[str, str]:
        async def _catalogs(*_args: Any) -> None:
            lc._record(
                "bolt/catalog: no new products at supplier",
                False,
                "bolt_brand_new",
                kind="catalog",
            )
            lc._record(f"luminus/catalog: {luminus}", True, kind="catalog")

        def _consensus(*_args: Any, **_kwargs: Any) -> None:
            lc._record(
                f"{tax}/federal tax block disagrees for 2026-09",
                False,
                f"flanders: excise 0.0503288 against 0.04876 on {others} other "
                "suppliers",
                kind="tax",
            )

        _drive_run(
            monkeypatch,
            tmp_path,
            _check_catalogs=_catalogs,
            _check_federal_tax_consensus=_consensus,
        )
        return (
            (tmp_path / "catalog_report.md").read_text()
            + (tmp_path / "tax_report.md").read_text(),
            (tmp_path / "catalog_failures.txt").read_text()
            + (tmp_path / "tax_failures.txt").read_text(),
        )

    report1, failed1 = _day("no new products at supplier", 12)
    report2, failed2 = _day("discover() returned no ids", 13)
    assert report1 != report2
    assert (
        failed1
        == failed2
        == (
            "bolt/catalog: no new products at supplier\n"
            "ecofix/federal tax block disagrees for 2026-09\n"
        )
    )
    # A failure that changes is still news.
    _report, failed3 = _day("no new products at supplier", 12, tax="cociter")
    assert failed3 != failed1

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    runs = {
        s.get("name", ""): s.get("run", "") for s in workflow["jobs"]["file"]["steps"]
    }
    assert (
        "--fingerprint tmp/report/catalog_failures.txt"
        in runs["Open or update new-products issue"]
    )
    assert (
        "--fingerprint tmp/report/tax_failures.txt"
        in runs["Open or update tax-block issue"]
    )


def _crash(*_args: Any, **_kwargs: Any) -> None:
    raise AttributeError("renamed by a refactor")


async def _async_crash(*_args: Any, **_kwargs: Any) -> None:
    _crash()


@pytest.mark.parametrize(
    ("phase", "stub", "label"),
    [
        ("_check_catalogs", _async_crash, "_catalog: probe crashed"),
        ("_fluvius_sheets", _async_crash, "_federal: Fluvius sheet check crashed"),
        (
            "_fluvius_analog_surcharges",
            _async_crash,
            "_federal: Fluvius analog rate check crashed",
        ),
        ("_check_dso_schedules", _async_crash, "_schedule: watch crashed"),
        (
            "_check_vreg_ceiling_consensus",
            _crash,
            "_federal: VREG ceiling consensus check crashed",
        ),
        ("_check_excise_law", _async_crash, "_federal: excise law check crashed"),
        ("_check_federal_tax_consensus", _crash, "_federal: consensus check crashed"),
        ("_check_network_consensus", _crash, "_network: consensus check crashed"),
        ("_check_card_freshness", _async_crash, "_freshness: probe crashed"),
        ("_check_spot_fallback", _async_crash, "spot/fallback: check crashed"),
    ],
)
def test_a_crashed_phase_is_filed_as_a_bug_here(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    phase: str,
    stub: Callable[..., Any],
    label: str,
) -> None:
    """Every crash was a catalog row, so a crashed tax consensus, or the spot
    check's import error on its first night (#79), was filed on the first
    run as "new supplier products detected". A crash is a bug in this
    repository: it sets the extractor bit, which the retry loop confirms
    and a pull request fails on, and stays out of both news reports."""
    rc = _drive_run(monkeypatch, tmp_path, **{phase: stub})
    assert rc & 1 and not rc & 2
    assert (tmp_path / "extractor_failures.txt").read_text() == f"{label}\n"
    assert (tmp_path / "catalog_failures.txt").read_text() == ""
    assert (tmp_path / "tax_failures.txt").read_text() == ""


@pytest.mark.parametrize(
    ("down", "label"),
    [
        (
            "_ENERGY_CHARTS_CLIENT",
            "spot/fallback: energy-charts serves the Belgian day-ahead",
        ),
        ("_SMARD_CLIENT", "spot/fallback: SMARD serves the Belgian day-ahead"),
    ],
)
def test_a_spot_fallback_outage_is_retried_like_a_card_fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, down: str, label: str
) -> None:
    """The keyless day-ahead source failing was a catalog row: never retried,
    so one blip on the attempt the loop ended on filed an issue, and filed
    under "new supplier products detected". Each source is its own row, so
    the one that broke is the one named."""

    class _Down:
        def __init__(self, _session: Any) -> None:
            pass

        async def fetch_day_ahead(self, *_args: Any) -> dict[datetime, float]:
            raise TimeoutError

    class _Up:
        def __init__(self, _session: Any) -> None:
            pass

        async def fetch_day_ahead(
            self, start: datetime, *_args: Any
        ) -> dict[datetime, float]:
            return {start + timedelta(hours=h): 0.1 for h in range(24)}

    monkeypatch.setattr(lc, "_ENERGY_CHARTS_CLIENT", _Up)
    monkeypatch.setattr(lc, "_SMARD_CLIENT", _Up)
    monkeypatch.setattr(lc, down, _Down)
    rc = _drive_run(monkeypatch, tmp_path, _check_spot_fallback=lc._check_spot_fallback)
    assert rc == 1
    assert (tmp_path / "extractor_failures.txt").read_text() == f"{label}\n"
    assert "## Failures" not in (tmp_path / "catalog_report.md").read_text()


def _file_catalog_issue(
    tmp_path: Path,
    failures: str,
    step: str = "Open or update new-products issue",
    kind: str = "catalog",
) -> str:
    """Run an issue step's shell out of live_check.yml over a ``kind`` report
    carrying ``failures``, handed over where the check job leaves it, with
    file_ci_issue.sh stubbed, and return the title it would file under."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    script = next(
        s["run"] for s in workflow["jobs"]["file"]["steps"] if s.get("name") == step
    )
    script = re.sub(r"\$\{\{[^}]*\}\}", "x", script)
    (tmp_path / "scripts").mkdir()
    shutil.copy(_CODE_BLOCK, tmp_path / "scripts")
    (tmp_path / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do [ "$1" = --title ] && printf %s "$2" > title; '
        '[ "$1" = --label ] && printf %s "$2" > label; '
        "shift; done\n"
    )
    report = tmp_path / "tmp" / "report"
    report.mkdir(parents=True)
    (report / f"{kind}_report.md").write_text("## Failures\n")
    (report / f"{kind}_failures.txt").write_text(failures)
    subprocess.run(["bash", "-c", script], cwd=tmp_path, check=True)
    return (tmp_path / "title").read_text()


def test_the_products_issue_is_titled_after_what_failed(tmp_path: Path) -> None:
    """A discovery that failed was filed as "new supplier products detected",
    which sends the triager looking for a product that does not exist."""
    new_product = tmp_path / "new"
    new_product.mkdir()
    assert _file_catalog_issue(
        new_product,
        "bolt/catalog: no new products at supplier\n"
        "luminus/catalog: discovery raised\n",
    ) == ("[live-check] new supplier products detected")
    blind = tmp_path / "blind"
    blind.mkdir()
    assert _file_catalog_issue(blind, "luminus/catalog: discovery raised\n") == (
        "[live-check] supplier product discovery failed"
    )
    # A discovery that worked and no longer finds a registered product is a
    # withdrawal, not a broken discovery.
    gone = tmp_path / "gone"
    gone.mkdir()
    assert _file_catalog_issue(
        gone, "octaplus/catalog: no products gone from supplier\n"
    ) == ("[live-check] a registered product left the supplier listing")


# The script the issue job fences each report with.
_CODE_BLOCK = Path(__file__).resolve().parents[1] / "scripts" / "code_block.sh"

# Each issue step, the report it posts and the body it writes.
_POSTED_REPORTS = [
    ("Open or update extractor-broken issue", "report.md", "issue_body.md"),
    ("Open or update drift issue", "drift_report.md", "drift_issue_body.md"),
    ("Open or update new-products issue", "catalog_report.md", "catalog_issue_body.md"),
    ("Open or update tax-block issue", "tax_report.md", "tax_issue_body.md"),
    (
        "Open or update network-figure issue",
        "network_report.md",
        "network_issue_body.md",
    ),
    (
        "Open or update card-editions issue",
        "edition_report.md",
        "edition_issue_body.md",
    ),
    ("Open or update figure-jumps issue", "jump_report.md", "jump_issue_body.md"),
]


def _posted_body(
    tmp_path: Path, posted: tuple[str, str, str], persistent: str, report: str
) -> str:
    """The body an issue step writes, run under bash -e as the runner runs
    it, from ``report`` handed over as its report and ``persistent`` as every
    list of failing labels; read as bytes, since text mode would turn a CR
    into a line ending."""
    import yaml  # type: ignore[import-untyped]

    step, report_name, body_name = posted
    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    script = next(
        s["run"] for s in workflow["jobs"]["file"]["steps"] if s.get("name") == step
    )
    script = re.sub(r"\$\{\{[^}]*\}\}", "x", script)
    (tmp_path / "scripts").mkdir()
    shutil.copy(_CODE_BLOCK, tmp_path / "scripts")
    shutil.copy(_CODE_BLOCK.with_name("file_ci_issue.sh"), tmp_path / "scripts")
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text("#!/bin/sh\nexit 0\n")
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{gh.parent}:{os.environ['PATH']}"}
    handed = tmp_path / "tmp" / "report"
    handed.mkdir(parents=True)
    for name in ("persistent", "catalog", "tax", "network", "edition", "jump"):
        (handed / f"{name}_failures.txt").write_bytes(persistent.encode())
    (handed / report_name).write_bytes(report.encode())
    subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, check=True, env=env)
    posted_body = (tmp_path / body_name).read_bytes().decode()
    body, marker, _ = posted_body.rpartition("\n<!-- ci-fingerprint: ")
    assert marker
    return body


def _extractor_issue_body(tmp_path: Path, persistent: str, report: str) -> str:
    """The body the extractor issue step writes from these two hand-overs."""
    return _posted_body(tmp_path, _POSTED_REPORTS[0], persistent, report)


def _rendered(body: str) -> str:
    """The lines of ``body`` outside its fenced code blocks, which GitHub
    renders as markdown. By CommonMark's rule a block opens on a line of
    three or more backticks or tildes, indented at most three spaces, and
    closes on a line of at least as many of the same character and nothing
    else but spaces and tabs."""
    outside: list[str] = []
    fence = ""
    for line in body.split("\n"):
        text = line.lstrip(" ")
        run = re.match(r"`{3,}|~{3,}", text) if len(line) - len(text) <= 3 else None
        if not fence:
            if run is not None and (run[0][0] == "~" or "`" not in text[run.end() :]):
                fence = run[0]
            else:
                outside.append(line)
        elif (
            run is not None
            and run[0][0] == fence[0]
            and len(run[0]) >= len(fence)
            and not text[run.end() :].strip(" \t")
        ):
            fence = ""
    return "\n".join(outside)


# What a report must never get rendered: a mention, an image, a link, a tag,
# and the fences and line endings that would let them out of a code block.
_CRAFTED_REPORT = (
    "# Live extractor check: 0 pass, 1 fail\n\n## Failures\n\n"
    "| `acme/fix/flanders: fetch` | `HTTP 404` |\n"
    "```\n@someone a mention\n"
    "   `````\n![an image](https://evil.example/x.png)\n"
    "~~~~\n[a link](https://evil.example)\n"
    "```\r```\n<img src=https://evil.example/y.png>\n"
    "\x00```\x00```\x00```\n@someone again"
)
_CRAFTED = ("@someone", "![an image]", "[a link]", "evil.example", "<img", "~~~~")


@pytest.mark.parametrize("posted", _POSTED_REPORTS, ids=lambda p: p[1])
def test_a_report_is_posted_in_a_code_block_it_cannot_close(
    tmp_path: Path, posted: tuple[str, str, str]
) -> None:
    """The reports are written by the job that runs the readers on what the
    suppliers serve, and were posted as markdown by the job that writes
    issues: a report that job was made to write could mention, link and
    embed as the bot. Each is posted in a block fenced longer than any run
    of backticks in it, counted once its control characters are gone, since
    a CR or a NUL dropped later would join two runs. A report not ending
    in a newline still has its block closed on a line of its own."""
    body = _posted_body(
        tmp_path,
        posted,
        "acme/fix/flanders: fetch\n",
        f"{_CRAFTED_REPORT}\n\n## All checks\n\n- [x] a",
    )
    assert "\r" not in body and "\x00" not in body
    rendered = _rendered(body)
    for crafted in _CRAFTED:
        assert crafted in body
        assert crafted not in rendered
    # The longest run is the nine backticks the three NULs kept apart.
    assert body.count(f"\n{'`' * 10}\n") == 2


@pytest.mark.parametrize(
    ("failures", "fenced"),
    [
        ("acme/fix/flanders: fetch\n", True),
        ("acme/fix/flanders: fetch\n" * 3000, False),
    ],
)
def test_a_report_cut_at_the_limit_stays_in_its_code_block(
    tmp_path: Path, failures: str, fenced: bool
) -> None:
    """A body near GitHub's limit is cut, which takes the closing fence
    with it: the block is closed again before the note. A cut that falls in
    the persistent failures, before the report, has no block to close."""
    body = _extractor_issue_body(tmp_path, failures, f"{_CRAFTED_REPORT}\n" * 400)
    assert len(body.encode()) <= 62100
    rendered = _rendered(body)
    assert rendered.endswith(
        "\n\n_[issue body truncated: full report in the run log]_\n"
    )
    for crafted in _CRAFTED:
        assert (crafted in body) is fenced
        assert crafted not in rendered
    assert body.count(f"\n{'`' * 10}\n") == (2 if fenced else 0)


def test_the_extractor_issue_names_the_rows_an_earlier_attempt_passed(
    tmp_path: Path,
) -> None:
    """report.md is rewritten by every attempt, so the table the issue quotes
    is the last attempt's and a row missing from the persistent list passed
    in an EARLIER attempt. The note said a later one, which sent the triager
    looking past the run's end for a pass that came before it."""
    body = _extractor_issue_body(
        tmp_path,
        "eneco/power_fix: fetch\n",
        "# Live extractor check: 1 pass, 2 fail\n\n## Failures\n\n"
        "| Check | Detail |\n| --- | --- |\n"
        "| `eneco/power_fix: fetch` | HTTP 404 |\n"
        "| `ebem/dyn: fetch` | TimeoutError |\n\n## All checks\n\n- [x] a\n",
    )
    assert "`eneco/power_fix: fetch` | HTTP 404" in body
    assert "ebem/dyn" not in body
    assert "1 transient failure(s) that an earlier attempt passed" in body


@pytest.mark.parametrize(
    "label", ["eneco/a|b/flanders: fetch", "eneco/a`b/flanders: fetch\r"]
)
def test_a_persistent_failure_keeps_its_row_whatever_its_label_holds(
    tmp_path: Path, label: str
) -> None:
    """The filter compared the label as the persistent list holds it with
    the label as its code span writes it in the table, so one holding a
    pipe, a backtick or a CR read as two labels and its failing row was
    dropped as transient."""
    body = _extractor_issue_body(
        tmp_path,
        f"{label}\n",
        lc._render_report([lc.Check(label, False, "HTTP 404")]),
    )
    assert "`HTTP 404`" in body
    assert "transient failure(s)" not in body


def test_a_row_left_unjudged_is_shown_with_its_detail(tmp_path: Path) -> None:
    """A row left unjudged makes the attempt retry, and can keep a failure
    the last report shows passing, but it was a plain tick in "All checks",
    which the issue drops: nothing said why. It is counted and listed with
    its detail above, and the issue keeps it."""
    label = "bolt/freshness: serving the newest advertised variable card"
    detail = "page unreadable: ExtractorError: TimeoutError"
    report = lc._render_report(
        [lc.Check(label, True, detail, unjudged=label), lc.Check("bolt/x: fetch", True)]
    )
    head = report.split("## All checks")[0]
    assert head.splitlines()[0].endswith("2 pass, 0 fail, 1 not judged")
    assert "## Not judged this attempt" in head
    assert detail in head
    assert detail in _extractor_issue_body(tmp_path, f"{label}\n", report)


def test_a_persistent_failure_is_listed_as_one_code_span(tmp_path: Path) -> None:
    """The persistent failures are labels, and a label can carry what the
    card archive holds, which its walk writes: a backtick in one closed its
    code span in the list the issue leads with, and a CR ended its line."""
    label = "_archive: x`@renaudallard [l](https://evil.example)`/c/r/2026-11 holds it"
    body = _extractor_issue_body(
        tmp_path, f"{label}\r\n", "# Live extractor check: 0 pass, 1 fail\n"
    )
    assert "\r" not in body
    assert (
        "\n- `_archive: x@renaudallard [l](https://evil.example)/c/r/2026-11 holds it`\n"
        in body
    )


def test_the_tax_issue_is_titled_after_what_failed(tmp_path: Path) -> None:
    """An unreadable Fluvius sheet is a reader to fix here, and filed as "a
    supplier's federal tax block disagrees" it would send the triager looking
    for a card printing a wrong levy."""
    step = "Open or update tax-block issue"
    sheet = tmp_path / "sheet"
    sheet.mkdir()
    assert _file_catalog_issue(
        sheet,
        "_federal: Fluvius 2026 tariff sheet unreadable\n",
        step,
        "tax",
    ) == ("[live-check] the Fluvius tariff sheet can no longer be read")
    analog = tmp_path / "analog"
    analog.mkdir()
    assert _file_catalog_issue(
        analog,
        "_federal: Fluvius 2026 tariff sheet unreadable\n"
        "_federal: Fluvius 2026 analog kWh rate unreadable\n",
        step,
        "tax",
    ) == ("[live-check] the Fluvius tariff sheet can no longer be read")
    supplier = tmp_path / "supplier"
    supplier.mkdir()
    assert _file_catalog_issue(
        supplier,
        "_federal: Fluvius 2026 tariff sheet unreadable\n"
        "mega/VREG ceiling disagrees for 2026-11\n",
        step,
        "tax",
    ) == ("[live-check] a supplier's federal tax block disagrees")
    schedule = tmp_path / "schedule"
    schedule.mkdir()
    assert _file_catalog_issue(
        schedule,
        "_schedule: ORES off-peak hours no longer match\n",
        step,
        "tax",
    ) == ("[live-check] an operator's published hours no longer match")


def test_every_issue_title_files_under_its_own_label(tmp_path: Path) -> None:
    """file_ci_issue.sh finds the open issue by its label and reads the title
    only when it opens one. Two titles sharing a label therefore posted a
    failed discovery inside an open "new products" issue, and a window
    reminder inside an open tax-block one, under the wrong title."""
    cases = (
        (
            "Open or update new-products issue",
            "catalog",
            "a/catalog: no new products at supplier\n",
        ),
        (
            "Open or update new-products issue",
            "catalog",
            "a/catalog: discovery raised\n",
        ),
        (
            "Open or update new-products issue",
            "catalog",
            "a/catalog: no products gone from supplier\n",
        ),
        (
            "Open or update tax-block issue",
            "tax",
            "_federal: Fluvius 2026 tariff sheet unreadable\n",
        ),
        (
            "Open or update tax-block issue",
            "tax",
            "_schedule: ORES off-peak hours no longer match\n",
        ),
        (
            "Open or update tax-block issue",
            "tax",
            "a/federal tax block disagrees for 2026-09\n",
        ),
        (
            "Open or update network-figure issue",
            "network",
            "_network: CWaPE 2026 network sheet unreadable\n",
        ),
        (
            "Open or update network-figure issue",
            "network",
            "a/ores distribution_medium 0.1518 disagrees for 2026-09\n",
        ),
    )
    labels: dict[str, str] = {}
    for n, (step, kind, failures) in enumerate(cases):
        root = tmp_path / str(n)
        root.mkdir()
        title = _file_catalog_issue(root, failures, step, kind)
        labels[title] = (root / "label").read_text()
    assert len(labels) == 8
    assert len(set(labels.values())) == 8, labels

    archive = (
        Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml"
    ).read_text()
    pairs = re.findall(r'--label (\S+) \\\n\s+--title "([^"]+)"', archive)
    # The run failing, the upload token expiring, a card carrying glyphs the
    # OCR library has not learnt, a card the OCR could not read, and rows
    # the replay could not read again.
    assert len(pairs) == 5, pairs
    assert len({label for label, _ in pairs}) == 5, pairs


def test_the_issues_are_filed_by_a_job_that_runs_no_check() -> None:
    """The check job held a github.token that writes issues while the card
    readers ran on what the suppliers serve, and handed it to six later
    steps in their environment, where a process the check left behind could
    read it. The check's token is read only now. A job of its own files the
    issues, runs no Python, and reads only the reports the check hands
    over, every one of which it is given."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    assert workflow["permissions"] == {"contents": "read"}
    check = workflow["jobs"]["check"]
    filer = workflow["jobs"]["file"]
    assert "permissions" not in check
    assert "github.token" not in json.dumps(check)
    assert filer["permissions"] == {"contents": "read", "issues": "write"}
    assert filer["needs"] == "check"
    assert not any(s.get("name", "").startswith("Open or") for s in check["steps"])
    assert sum(s.get("name", "").startswith("Open or") for s in filer["steps"]) == 7
    for step in filer["steps"]:
        assert "setup-python" not in step.get("uses", "")
        assert not re.search(r"\b(python|pip)\b", step.get("run", ""))
        if step.get("uses", "").startswith("actions/checkout"):
            assert step["with"]["persist-credentials"] is False
    upload = next(
        s for s in check["steps"] if s.get("uses", "").startswith("actions/upload")
    )
    download = next(
        s for s in filer["steps"] if s.get("uses", "").startswith("actions/download")
    )
    assert download["with"] == {"name": upload["with"]["name"], "path": "tmp/report"}
    runs = "\n".join(s.get("run", "") for s in filer["steps"])
    read = set(re.findall(r"tmp/report/([\w.]*\w)", runs))
    assert read, runs
    assert read <= set(upload["with"]["path"].split()), read
    # The reports are handed over whenever the issue job runs.
    assert upload["if"] == filer["if"].replace("needs.check.", "steps.check.")


def _failures(run: Callable[[], None]) -> list[str]:
    lc.CHECKS.clear()
    run()
    return [c.label.removeprefix("x: ") for c in lc.CHECKS if not c.ok]


def test_every_populated_rate_is_bounded_against_a_unit_slip(
    _bound_rate_types: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gates bounded one field per shape: FixedRates its mono rate,
    VariableRates its current, the DSO overlay its metering fee and capacity,
    the levies with a floor and no ceiling. A distribution rate read in c/kWh,
    a register, a month coefficient, a per-slot feed-in formula or the excise
    a factor ten out all passed green and billed. Every populated figure now
    sits inside a band sized on the unit slip it catches, and a real card
    (the September 2026 figures below) trips none of them."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        ImpactRates,
        InjectionRates,
        TimeOfUseRates,
        VariableRates,
    )
    from custom_components.be_electricity_prices.providers.base import (
        DsoOverlay,
        TaxOverlay,
    )

    monkeypatch.setitem(lc._EXPECTED_DSOS, "wallonia", frozenset({"ores"}))
    ores = DsoOverlay(
        distribution_single=0.1198,
        distribution_peak=0.1327,
        distribution_offpeak=0.0739,
        distribution_exclusive_night=0.0739,
        transport=0.0274,
        data_management_per_year=14.10,
        prosumer_eur_per_kva_year=85.84,
    )
    taxes = TaxOverlay(
        federal_excise=0.04876, energy_contribution=0.0, wallonia_renewables=0.0581
    )
    fixed = FixedRates(
        single=0.18,
        peak=0.20,
        offpeak=0.14,
        exclusive_night=0.13,
        yearly_fixed_fee=60.0,
    )
    variable = VariableRates(
        current=0.1126,
        peak=0.13,
        offpeak=0.09,
        yearly_fixed_fee=60.0,
        formula_factor=1.0,
        formula_base=0.02,
        formula_factor_peak=1.1,
        formula_base_peak=0.02,
        formula_factor_offpeak=0.9,
        formula_base_offpeak=0.02,
        impact_pic=0.19,
        impact_medium=0.15,
        impact_eco=0.09,
        ceiling_single=0.265,
    )
    tou = TimeOfUseRates(
        peak=0.30,
        transition=0.20,
        offpeak=0.10,
        yearly_fixed_fee=60.0,
        formula_factor_peak=1.5,
        formula_base_peak=0.03,
        formula_factor_transition=1.1,
        formula_base_transition=0.02,
        formula_factor_offpeak=0.44,
        formula_base_offpeak=0.005,
    )
    impact = ImpactRates(
        pic=0.23,
        medium=0.19,
        eco=0.14,
        yearly_fixed_fee=60.0,
        pic_factor=1.5,
        pic_base=0.03,
        medium_factor=1.25,
        medium_base=0.02,
        eco_factor=0.9,
        eco_base=0.01,
        ceiling_pic=0.265,
    )
    spot_inj = InjectionRates(
        current=None, factor=0.94, base=-0.01133, slot_indexed=True
    )
    pair = InjectionRates(
        current=0.057615, peak=0.063329, offpeak=0.04333, bi_hourly=True
    )

    def snap(inj: InjectionRates) -> SimpleNamespace:
        return SimpleNamespace(injection=inj, dsos={"ores": ores}, taxes=taxes)

    # The real figures pass every gate.
    for leg in (fixed, variable, tou, impact):
        assert _failures(functools.partial(lc._validate_energy, "x", "c", leg)) == []
    assert _failures(lambda: lc._validate_injection("x", snap(spot_inj), "spot")) == []
    assert _failures(lambda: lc._validate_injection("x", snap(pair), "bihourly")) == []
    # The December 2026 cards, after a November at 232,8 EUR/MWh: Engie's
    # Empty House rate, Belvus's SPP credit and Engie Flextime's peak slot
    # pass, the same figures read in c/kWh do not.
    empty_house = replace(variable, current=0.5648)
    assert _failures(lambda: lc._validate_energy("x", "c", empty_house)) == []
    assert _failures(
        lambda: lc._validate_energy("x", "c", replace(variable, current=5.648))
    ) == ["variable rate in [0.05, 1.00] EUR/kWh"]
    belvus = InjectionRates(current=0.2097, factor=1.0, base=-0.02, spp_indexed=True)
    assert _failures(lambda: lc._validate_injection("x", snap(belvus), "spp")) == []
    flextime = replace(pair, peak=0.21756)
    assert (
        _failures(lambda: lc._validate_injection("x", snap(flextime), "bihourly")) == []
    )
    assert _failures(
        lambda: lc._validate_injection("x", snap(replace(belvus, current=20.97)), "spp")
    ) == ["injection credit in [-0.10, 0.50] EUR/kWh"]
    assert _failures(lambda: lc._validate_dsos("x", snap(pair))) == []
    assert (
        _failures(lambda: lc._expect_region_basics("x", "wallonia", snap(pair))) == []
    )

    # Each slip trips exactly the bound written for it.
    assert _failures(
        lambda: lc._validate_energy("x", "c", replace(fixed, peak=2.0))
    ) == ["peak rate EUR/kWh in [0.02, 1]"]
    assert _failures(
        lambda: lc._validate_energy("x", "c", replace(variable, formula_factor=0.113))
    ) == ["variable month factor in [0.25, 4]"]
    assert _failures(
        lambda: lc._validate_energy("x", "c", replace(variable, formula_base_peak=0.53))
    ) == ["variable peak month base in [-0.1, 0.2]"]
    assert _failures(
        lambda: lc._validate_energy("x", "c", replace(variable, formula_base=None))
    ) == ["variable month coefficient pair is complete"]
    # Mega's September 2026 Cosy Flex card in Flanders: the off-peak formula
    # went unread and the peak one alone sent a bi-hourly meter back to mono.
    assert _failures(
        lambda: lc._validate_energy(
            "x",
            "c",
            replace(variable, formula_factor_offpeak=None, formula_base_offpeak=None),
        )
    ) == ["variable peak and off-peak month formulas come together"]
    assert _failures(
        lambda: lc._validate_energy("x", "c", replace(tou, formula_factor_peak=15.0))
    ) == ["TOU peak month factor in [0.25, 4]"]
    assert _failures(
        lambda: lc._validate_energy("x", "c", replace(impact, pic_factor=0.15))
    ) == ["Impact pic month factor in [0.25, 4]"]
    assert _failures(
        lambda: lc._validate_injection(
            "x", snap(replace(spot_inj, factor=94.0)), "spot"
        )
    ) == ["injection factor in [0.15, 2]"]
    assert _failures(
        lambda: lc._validate_injection(
            "x", snap(replace(spot_inj, base=-1.133)), "spot"
        )
    ) == ["injection base in [-0.2, 0.05]"]
    assert _failures(
        lambda: lc._validate_injection(
            "x", snap(replace(pair, peak=6.3329)), "bihourly"
        )
    ) == ["injection peak EUR/kWh in [-0.1, 0.5]"]
    slipped = SimpleNamespace(
        injection=pair,
        dsos={"ores": replace(ores, distribution_single=11.98)},
        taxes=taxes,
    )
    assert _failures(lambda: lc._validate_dsos("x", slipped)) == [
        "ores distribution_single EUR/kWh in [0.02, 0.5]"
    ]
    # Both figures in range, but the exclusive night and single columns
    # swapped: only their order gives it away. Equal still passes.
    swapped = replace(
        ores, distribution_single=0.0739, distribution_exclusive_night=0.1198
    )
    slipped = SimpleNamespace(injection=pair, dsos={"ores": swapped}, taxes=taxes)
    assert _failures(lambda: lc._validate_dsos("x", slipped)) == [
        "ores exclusive night distribution <= single"
    ]
    level = replace(ores, distribution_exclusive_night=0.1198)
    slipped = SimpleNamespace(injection=pair, dsos={"ores": level}, taxes=taxes)
    assert _failures(lambda: lc._validate_dsos("x", slipped)) == []
    slipped = SimpleNamespace(
        injection=pair, dsos={"ores": replace(ores, transport=2.74)}, taxes=taxes
    )
    assert _failures(lambda: lc._validate_dsos("x", slipped)) == [
        "ores transport EUR/kWh in [0, 0.05]"
    ]
    slipped = SimpleNamespace(
        injection=pair,
        dsos={"ores": replace(ores, prosumer_eur_per_kva_year=858.4)},
        taxes=taxes,
    )
    assert _failures(lambda: lc._validate_dsos("x", slipped)) == [
        "ores prosumer tariff EUR/kVA/yr in [20, 200]"
    ]
    slipped = SimpleNamespace(
        injection=pair, dsos={"ores": ores}, taxes=replace(taxes, federal_excise=0.4876)
    )
    assert _failures(lambda: lc._expect_region_basics("x", "wallonia", slipped)) == [
        "federal excise at most 0.1 EUR/kWh"
    ]
    slipped = SimpleNamespace(
        injection=pair,
        dsos={"ores": ores},
        taxes=replace(taxes, wallonia_renewables=0.581),
    )
    assert _failures(lambda: lc._expect_region_basics("x", "wallonia", slipped)) == [
        "regional renewables at most 0.1 EUR/kWh"
    ]


def test_a_card_carrying_the_green_cost_in_its_energy_row_bills_none_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Luminus's cards from November 2026 carry the regional green energy cost
    in their energy row: zero is their reading there, and a figure beside it
    would bill the cost twice."""
    from custom_components.be_electricity_prices.providers.base import TaxOverlay

    monkeypatch.setitem(lc._EXPECTED_DSOS, "wallonia", frozenset())
    carried = TaxOverlay(
        federal_excise=0.04876, energy_contribution=0.0, renewables_in_energy=True
    )

    def basics(taxes: TaxOverlay) -> list[str]:
        snap = SimpleNamespace(dsos={}, taxes=taxes)
        return _failures(lambda: lc._expect_region_basics("x", "wallonia", snap))

    assert basics(carried) == []
    assert basics(replace(carried, wallonia_renewables=0.0303)) == [
        "regional renewables carried in the energy row"
    ]
    assert basics(replace(carried, renewables_in_energy=False)) == [
        "regional renewables > 0"
    ]


def test_an_impact_card_may_print_no_walloon_fixed_term(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cociter's October 2026 trihoraire card prints 0,00 as every Walloon
    DSO's terme fixe: Impact has none, and the integration never bills it on
    Impact. A contract sold on Impact alone may print that zero; any other
    contract, and any figure off the bounds that is not zero, still fails."""
    from custom_components.be_electricity_prices.providers.base import DsoOverlay

    monkeypatch.setattr(lc, "_WALLONIA_DSO_KEYS", frozenset({"ores"}))
    snap = SimpleNamespace(
        dsos={
            "ores": DsoOverlay(
                distribution_single=0.1657,
                distribution_exclusive_night=0.0739,
                distribution_pic=0.1657,
                distribution_medium=0.1083,
                distribution_eco=0.0509,
                transport=0.0274,
                data_management_per_year=0.0,
            )
        }
    )
    assert _failures(lambda: lc._validate_dsos("x", snap, impact_only=True)) == []
    assert _failures(lambda: lc._validate_dsos("x", snap)) == [
        "ores metering fee in [5, 40] EUR/yr"
    ]
    snap.dsos["ores"] = replace(snap.dsos["ores"], data_management_per_year=85.84)
    assert _failures(lambda: lc._validate_dsos("x", snap, impact_only=True)) == [
        "ores metering fee in [5, 40] EUR/yr"
    ]


def test_the_energy_contribution_is_bounded_for_every_supplier() -> None:
    """Three suppliers asked for it at their own call sites; the levy is
    federal and a unit slip on it is not supplier-specific."""
    import inspect

    assert "_expect_energy_contribution" in inspect.getsource(lc._validate_snapshot)
    assert inspect.getsource(lc).count("_expect_energy_contribution(prefix, ") == 1


def test_a_mono_only_spot_monthly_card_is_unaffected(_bound_rate_types: None) -> None:
    """energie.be Variabel prints one formula for every meter. The new band
    assertions must not start demanding pairs it never had.

    The card's own 35,00 EUR/yr standing charge is set because the fee bound
    reads every rate shape, and a stub left at the dataclass default 0,0 would
    fail it for a reason this test is not about.
    """
    assert (
        _energy_failures(
            SpotMonthlyRates(factor=1.19, base=0.009, yearly_fixed_fee=35.0)
        )
        == []
    )


def test_sweep_cost_is_reported_and_never_warned_on(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The declared sweep cost is fetch PLUS parse on a Raspberry Pi, and
    parse CPU dominates it for the expensive suppliers. A GitHub runner's CPU
    and network are neither comparable nor stable - four suppliers already
    carry latency-budget notes saying they are slow only from runners - and
    this workflow opens issues by itself, so a threshold here would file
    supplier-side bugs for runner variance.

    Logged for whoever tunes the value later; never a warning."""
    import live_check as lc

    lc.METRICS.clear()
    lc.METRICS["bolt"] = {
        "fetches": 6.0,
        "elapsed_s": 120.0,
        "bytes": 0.0,
        "failed": 0.0,
        "failed_s": 0.0,
    }
    monkeypatch.setitem(lc._DECLARED_SWEEP_COST, "bolt", 45.3)

    # Wildly over the declared figure, which is exactly the runner case.
    lc._record_sweep_cost("bolt", 900.0)
    err = capsys.readouterr().err
    assert "sweep-cost: bolt" in err
    assert "150.00s per card" in err
    assert "declares 45.3s" in err

    # And it contributes nothing to the warning list that files issues.
    assert not any("sweep" in w.lower() for w in lc._drift_warnings(lc.METRICS))


def test_sweep_cost_reporting_is_silent_without_a_measurement(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A supplier whose check made no request, or one this build does not
    ship, must not divide by zero or raise out of a logging helper.

    And must say nothing, which is the half the name promises and nothing
    checked: with no capture here the helper could start warning about every
    supplier that made no request and this would still pass. The sibling above
    reads stderr for the case that DOES report.
    """
    import live_check as lc

    lc.METRICS.clear()
    lc._record_sweep_cost("nosuch", 5.0)
    lc.METRICS["bolt"] = {
        "fetches": 0.0,
        "elapsed_s": 0.0,
        "bytes": 0.0,
        "failed": 0.0,
        "failed_s": 0.0,
    }
    lc._record_sweep_cost("bolt", 5.0)
    assert capsys.readouterr().err == ""


def test_a_withdrawn_suppliers_fetch_failure_does_not_gate_ci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The allowance used to cover only the staleness question. Everything
    else still filed: DATS 24 left residential on 2026-08-31 and its August
    card 404ed the next morning, opening an extractor-broken issue that named
    a supplier which no longer sells electricity (issue #78). A supplier past
    its own date cannot fail in a way this repository can fix.
    """
    monkeypatch.setitem(lc._DEPRECATED_UNTIL, "dats24", date(2026, 8, 31))
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 9, 1)))
    lc._record(
        "dats24/dats24_groen_variabel/flanders: fetch",
        False,
        "ExtractorError: HTTP 404 fetching https://example.invalid/aug.pdf",
    )
    (check,) = lc.CHECKS
    assert check.expected
    assert lc._extractor_regressions(lc.CHECKS) == []


def test_a_withdrawn_suppliers_timeout_does_not_gate_ci_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The marker keyed the supplier on the slash, so the three labels with
    no contract segment, the two hard timeouts and the unexpected error,
    stayed unexpected: a withdrawn supplier whose host stopped answering
    would have filed the extractor-broken issue the marker exists to
    prevent, weekly, for as long as the host stayed down."""
    monkeypatch.setitem(lc._DEPRECATED_UNTIL, "dats24", date(2026, 8, 31))
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 9, 1)))
    lc._record("dats24: hard timeout", False, "no answer in 120 s")
    (check,) = lc.CHECKS
    assert check.expected
    assert lc._extractor_regressions(lc.CHECKS) == []


def test_a_withdrawing_supplier_still_fails_on_its_last_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Narrowness guard. Up to and including its final day the supplier is
    still trading, so a fetch failure then is a real break worth filing."""
    monkeypatch.setitem(lc._DEPRECATED_UNTIL, "dats24", date(2026, 8, 31))
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 8, 31)))
    lc._record("dats24/x/flanders: fetch", False, "ExtractorError: HTTP 500")
    (check,) = lc.CHECKS
    assert not check.expected
    assert lc._extractor_regressions(lc.CHECKS) != []


def test_a_live_suppliers_failure_is_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supplier with no withdrawal date must be unaffected, and a label
    carrying no supplier prefix must not be parsed into one."""
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 9, 1)))
    lc._record("bolt/bolt_variable/flanders: parse", False, "ExtractorError: boom")
    lc._record("spot/fallback: check crashed", False, "RuntimeError: boom")
    assert all(not c.expected for c in lc.CHECKS)


@pytest.mark.parametrize(
    ("today", "valid_until", "fails", "note"),
    [
        pytest.param(
            date(2026, 9, 1),
            date(2026, 8, 31),
            False,
            "1st of the month, card ran to the end of last month",
            id="grace-first-day",
        ),
        pytest.param(
            date(2026, 9, 5),
            date(2026, 8, 31),
            False,
            "last day of the grace window",
            id="grace-last-day",
        ),
        pytest.param(
            date(2026, 9, 6),
            date(2026, 8, 31),
            True,
            "past the window, the supplier really is late",
            id="past-the-window",
        ),
        pytest.param(
            date(2026, 9, 1),
            date(2026, 6, 30),
            True,
            "expired in JUNE: stale, and the allowance must not hide it",
            id="stale-since-june",
        ),
    ],
)
def test_expiry_check_forgives_only_a_card_that_just_lapsed(
    today: date,
    valid_until: date,
    fails: bool,
    note: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The card-period lag check already forgave a supplier publishing a few
    days late; the expiry check did not, so on the 1st of every month every
    card written to run to the end of the previous month failed. Seven did on
    2026-09-01. The allowance is scoped to a card that lapsed at the end of
    LAST month so it cannot cover one that has been stale since June."""
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(today))
    lc._expect_card_period(
        "cociter/cociter_variable",
        "cociter_variable",
        _snap("2026-08", valid_until),
    )
    expired = [c for c in lc.CHECKS if c.label.endswith("card has not expired")]
    assert bool(expired) is fails, note


def test_a_card_whose_month_indexing_disagrees_with_the_registry_fails() -> None:
    """The parser's month_indexed and the registry's month_indexed_energy have
    to agree, like the injection pair: the flow offers the key from the
    registry, the coordinator re-prices from the parse. Contracts the harness
    does not know are left alone."""
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID["harness_month"] = SimpleNamespace(month_indexed_energy=True)
    try:
        lc._expect_month_indexed_registry(
            "x", "harness_month", SimpleNamespace(month_indexed=False)
        )
        rows = [c for c in lc.CHECKS if "registry flag" in c.label]
        assert rows and not rows[0].ok
        lc.CHECKS.clear()
        lc._expect_month_indexed_registry(
            "x", "harness_month", SimpleNamespace(month_indexed=True)
        )
        rows = [c for c in lc.CHECKS if "registry flag" in c.label]
        assert rows and rows[0].ok
        lc.CHECKS.clear()
        lc._expect_month_indexed_registry(
            "x", "unknown_contract", SimpleNamespace(month_indexed=True)
        )
        assert not [c for c in lc.CHECKS if "registry flag" in c.label]
    finally:
        lc._CONTRACTS_BY_ID.pop("harness_month", None)
        lc.CHECKS.clear()


def test_a_card_whose_loyalty_discounts_disagree_with_the_registry_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flow asks how the household pays from the registry and the bill
    takes the discount off from the parse. A card stating one unflagged never
    has it asked for, a flagged card stating none lost its clause. A share or
    a wait no loyalty clause states is another figure read in its place."""
    from custom_components.be_electricity_prices.providers.base import LoyaltyDiscount

    second_year = LoyaltyDiscount(after_months=12, pct_of_energy=0.05)

    def _check(flagged: bool, *stated: LoyaltyDiscount) -> list[str]:
        contract = SimpleNamespace(loyalty_discount=flagged)
        monkeypatch.setitem(lc._CONTRACTS_BY_ID, "harness_loyal", contract)
        card = SimpleNamespace(loyalty_discounts=stated)
        return _failures(
            functools.partial(lc._expect_loyalty_discounts, "x", "harness_loyal", card)
        )

    assert _check(True, second_year) == []
    assert _check(False) == []
    disagree = ["the loyalty discounts and the registry agree"]
    assert _check(True) == disagree
    assert _check(False, second_year) == disagree
    misread = ["loyalty discount of 1 to 25 % after 1 to 5 years"]
    assert _check(True, replace(second_year, pct_of_energy=5.0)) == misread
    assert _check(True, replace(second_year, after_months=1)) == misread
    lc.CHECKS.clear()


# A day of the month the archives below are filed under by default: the
# consensus checks compare the month the calendar names.
_IN_SEPTEMBER = date(2026, 9, 15)


def _federal_archive(
    root: Path,
    rows: dict[tuple[str, str, str], tuple[float, float]],
    vat_rates: dict[str, float] | None = None,
    month: str = "2026-09",
) -> Path:
    """A card archive holding just the tax block each row needs, filed
    under ``month``.

    ``vat_rates`` maps a supplier to the vat_rate its rows store; a row of any
    other supplier stores none, as a card printed including VAT does.
    """
    import json

    for (supplier, contract, region), (excise, contribution) in rows.items():
        path = root / "cards" / supplier / contract / region / f"{month}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        taxes: dict[str, float] = {
            "federal_excise": excise,
            "energy_contribution": contribution,
        }
        if vat_rates and supplier in vat_rates:
            taxes["vat_rate"] = vat_rates[supplier]
        path.write_text(json.dumps({"taxes": taxes}), encoding="utf-8")
    return root


def test_a_supplier_printing_last_quarters_federal_tax_block_is_caught(
    tmp_path: Path,
) -> None:
    """The federal excise and contribution are set by law, so every residential
    card for one month and region carries the same pair. A generator that
    renders the tax block from a template and does not update it prints the old
    scheme while parsing perfectly: healthy fetch, healthy parse, wrong money.

    Measured on the real September 2026 archive, three suppliers still carried
    the contribution the other fourteen had folded into the excise.
    """
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
            "c_fixed": SimpleNamespace(professional=False),
            "stale_fixed": SimpleNamespace(professional=False),
        }
    )
    archive = _federal_archive(
        tmp_path,
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.04876, 0.0),
            ("c", "c_fixed", "flanders"): (0.04876, 0.0),
            ("stale", "stale_fixed", "flanders"): (0.0503288, 0.0020417),
        },
    )
    lc._check_federal_tax_consensus(archive, today=_IN_SEPTEMBER)
    assert len(lc.CHECKS) == 1
    check = lc.CHECKS[0]
    assert not check.ok
    assert check.label.startswith("stale/")
    assert "0.0503288" in check.detail and "0.04876" in check.detail


def test_a_card_printing_no_federal_levy_is_not_measured(tmp_path: Path) -> None:
    """Its zeros are placeholders billed from the law, not a stale block."""
    import json

    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            name: SimpleNamespace(professional=False)
            for name in ("a_fixed", "b_fixed", "none_fixed")
        }
    )
    archive = _federal_archive(
        tmp_path,
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.04876, 0.0),
        },
    )
    row = archive / "cards" / "none" / "none_fixed" / "flanders" / "2026-09.json"
    row.parent.mkdir(parents=True)
    taxes = {
        "federal_excise": 0.0,
        "energy_contribution": 0.0,
        "federal_levies_unread": True,
    }
    row.write_text(json.dumps({"taxes": taxes}), encoding="utf-8")
    lc._check_federal_tax_consensus(archive, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []


def _december_consensus(
    tmp_path: Path, rows: dict[str, tuple[float, float]]
) -> list[Any]:
    """The checks the consensus records over one Flemish row per supplier
    of December 2026."""
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {f"{name}_fixed": SimpleNamespace(professional=False) for name in rows}
    )
    archive = _federal_archive(
        tmp_path,
        {(name, f"{name}_fixed", "flanders"): pair for name, pair in rows.items()},
        month="2026-12",
    )
    lc._check_federal_tax_consensus(archive, today=date(2026, 12, 10))
    return list(lc.CHECKS)


def test_a_card_printing_the_fleets_levy_rounded_agrees(tmp_path: Path) -> None:
    """Bolt and Elegant print December 2026's 4,4732 as 4,473 and
    TotalEnergies as 4,47 (issue #196): the right figure, not a stale one,
    and they count towards the pair they round."""
    checks = _december_consensus(
        tmp_path,
        {
            "a": (0.044732, 0.0),
            "b": (0.044732, 0.0),
            "bolt": (0.04473, 0.0),
            "totalenergies": (0.0447, 0.0),
            "stale": (0.04876, 0.0),
        },
    )
    assert [check.label for check in checks] == [
        "stale/federal tax block disagrees for 2026-12"
    ]
    assert "0.044732 + 0.0 on 4 other suppliers" in checks[0].detail


@pytest.mark.parametrize(
    "printed",
    [
        # Three decimals in EUR could hide a step of the excise.
        (0.045, 0.0),
        # Five decimals, but not the fleet's rounded.
        (0.04474, 0.0),
        # The excise rounded beside a contribution the fleet does not print.
        (0.0447, 0.002),
    ],
)
def test_a_card_printing_another_figure_is_no_rounding(
    tmp_path: Path, printed: tuple[float, float]
) -> None:
    checks = _december_consensus(
        tmp_path,
        {"a": (0.044732, 0.0), "b": (0.044732, 0.0), "odd": printed},
    )
    assert [check.label for check in checks] == [
        "odd/federal tax block disagrees for 2026-12"
    ]


@pytest.mark.parametrize("right", [["a", "b"], ["a", "b", "c"]])
def test_stale_pairs_rounding_one_another_are_not_pooled(
    tmp_path: Path, right: list[str]
) -> None:
    """Aspiravi's and Belvus's pre-August blocks are Ecofix's rounded: pooled,
    they tied three cards that are right or outnumbered two and filed them."""
    rows = {name: (0.044732, 0.0) for name in right}
    rows |= {
        "ecofix": (0.0503288, 0.0020417),
        "aspiravi": (0.0503288, 0.002042),
        "belvus": (0.050329, 0.002042),
    }
    checks = _december_consensus(tmp_path, rows)
    assert sorted(check.label.split("/")[0] for check in checks) == [
        "aspiravi",
        "belvus",
        "ecofix",
    ]
    assert all(
        f"0.044732 + 0.0 on {len(right)} other suppliers" in check.detail
        for check in checks
    )


def test_a_rounded_card_does_not_break_a_tie(tmp_path: Path) -> None:
    """One card printing the pair in full against one printing a stale pair
    is a tie, whoever else prints the first rounded: which is right is not
    the fleet's to say."""
    checks = _december_consensus(
        tmp_path,
        {"a": (0.044732, 0.0), "bolt": (0.04473, 0.0), "stale": (0.04876, 0.0)},
    )
    assert checks == []


def test_rounded_block_reads_the_printed_decimals() -> None:
    assert lc._rounded_block((0.04473, 0.0), (0.044732, 0.0))
    assert lc._rounded_block((0.0447, 0.0), (0.044732, 0.0))
    assert lc._rounded_block((0.0488, 0.0), (0.04876, 0.0))
    assert lc._rounded_block((0.04155, 0.0), (0.041552, 0.0))
    # Half up, as a card prints it, where half even would give 0,0442.
    assert lc._rounded_block((0.0443, 0.0), (0.04425, 0.0))
    assert not lc._rounded_block((0.044732, 0.0), (0.044732, 0.0))
    assert not lc._rounded_block((0.044732, 0.0), (0.04473, 0.0))
    assert not lc._rounded_block((0.045, 0.0), (0.044732, 0.0))
    assert not lc._rounded_block((0.0447, 0.0), (0.044762, 0.0))


def _justel(name: str) -> str:
    """A Justel page as the fixtures keep it."""
    path = Path(__file__).resolve().parent / "fixtures" / name
    return path.read_bytes().decode("iso-8859-1")


async def test_the_excise_law_is_read_as_the_integration_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The integration bills every residential month's excise and the social
    tariff's protected rate from Justel's article 419, and a card standing in
    for a month before it from the archived wording. A page that no longer
    reads is a tax row, one the network did not serve passes, and only a law
    read and held is measured against."""
    from custom_components.be_electricity_prices import excise_law
    from custom_components.be_electricity_prices.providers import _pdf, base

    pages = {
        excise_law.EXCISE_LAW_URL: _justel("justel_loi_programme_2004_fr.html"),
        excise_law.EXCISE_LAW_ARCHIVE_URL: _justel(
            "justel_loi_programme_2004_fr_arch070.html"
        ),
    }
    amending = _justel("justel_loi_2023_03_19_fr.html")

    async def _fetch(_session: Any, url: str) -> str:
        return pages.get(url, amending)

    monkeypatch.setattr(lc, "_EXCISE_LAW", excise_law)
    monkeypatch.setattr(lc, "_fetch_text", _fetch)
    monkeypatch.setattr(lc, "_EXTRACTOR_ERROR", base.ExtractorError)
    monkeypatch.setattr(lc, "_is_transient_fetch_error", _pdf.is_transient_fetch_error)
    monkeypatch.setattr(lc, "_RETRY_BACKOFF_S", (0.0,))
    excise_law._HELD.clear()
    today = date(2026, 11, 2)
    assert await lc._check_excise_law(None, today) is True
    assert [(c.label, c.ok, c.kind) for c in lc.CHECKS] == [
        ("_federal: the excise law on Justel unreadable", True, "tax"),
        (
            "_federal: the excise law's earlier wording on Justel unreadable",
            True,
            "tax",
        ),
    ]
    assert excise_law.standard_excise(today) is not None

    # A month before the wording in force has no household rate to bill.
    lc.CHECKS.clear()
    assert await lc._check_excise_law(None, date(2025, 1, 2)) is True
    assert not lc.CHECKS[0].ok
    assert lc.CHECKS[0].detail == "no household rate for 2025-01; see excise_law.py"

    lc.CHECKS.clear()
    pages[excise_law.EXCISE_LAW_ARCHIVE_URL] = "<html>maintenance</html>"
    assert await lc._check_excise_law(None, today) is True
    assert [c.ok for c in lc.CHECKS] == [True, False]
    assert lc.CHECKS[1].detail.endswith("; see excise_law.py")

    lc.CHECKS.clear()
    pages[excise_law.EXCISE_LAW_URL] = "<html>maintenance</html>"
    assert await lc._check_excise_law(None, today) is False
    (row,) = lc.CHECKS
    assert not row.ok and row.detail.endswith("; see excise_law.py")

    lc.CHECKS.clear()

    async def _down(_session: Any, url: str) -> str:
        raise base.ExtractorError(f"HTTP 503 fetching {url}")

    monkeypatch.setattr(lc, "_fetch_text", _down)
    assert await lc._check_excise_law(None, today) is False
    (row,) = lc.CHECKS
    assert row.ok and row.detail.startswith("not fetched: HTTP 503")


def test_the_fleet_s_tax_block_is_measured_against_the_law(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every card agreeing is not enough: the excise is billed from the law and
    the contribution struck out since August 2026, so a fleet printing
    another pair means the law was misread or changed, or the contribution
    came back. Only measured once the law has been read."""
    from custom_components.be_electricity_prices import excise_law, vat_rates

    monkeypatch.setattr(lc, "_EXCISE_LAW", excise_law)
    monkeypatch.setattr(lc, "_VAT_RATES", vat_rates)
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {f"{s}_fixed": SimpleNamespace(professional=False) for s in ("a", "b", "c")},
    )
    label = "_federal: the tax block of 2026-09 disagrees with the law"

    def _fleet(name: str, pair: tuple[float, float]) -> Path:
        rows = {(s, f"{s}_fixed", "flanders"): pair for s in ("a", "b", "c")}
        return _federal_archive(tmp_path / name, rows)

    billed = _fleet("billed", (0.04876, 0.0))
    lc._check_federal_tax_consensus(billed, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []
    lc._check_federal_tax_consensus(billed, law_read=True, today=_IN_SEPTEMBER)
    (row,) = lc.CHECKS
    assert (row.label, row.ok, row.kind) == (label, True, "tax")
    for name, pair in (("stale", (0.0503288, 0.0020417)), ("back", (0.04876, 0.0021))):
        lc.CHECKS.clear()
        lc._check_federal_tax_consensus(
            _fleet(name, pair), law_read=True, today=_IN_SEPTEMBER
        )
        (row,) = lc.CHECKS
        assert row.label == label and not row.ok
        assert row.detail == (
            f"flanders: excise {pair[0]} + contribution {pair[1]} on a, b, c, "
            "where the integration bills excise 0.04876 + contribution 0.0"
        )
    # Grossed at the month's rate, as the integration grosses the law's.
    lc.CHECKS.clear()
    vat_rates.hold({"residential": {"2026-09": {"rate": 0.21}}})
    grossed = _fleet("grossed", (round(0.046 * 1.21, 7), 0.0))
    lc._check_federal_tax_consensus(grossed, law_read=True, today=_IN_SEPTEMBER)
    (row,) = lc.CHECKS
    assert row.ok
    # One card is no fleet to measure the law against.
    lc.CHECKS.clear()
    alone = _federal_archive(
        tmp_path / "alone", {("a", "a_fixed", "flanders"): (0.0503288, 0.0020417)}
    )
    lc._check_federal_tax_consensus(alone, law_read=True, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []


def test_the_run_measures_the_fleet_on_the_law_it_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    read: list[bool] = []

    async def _law(*_args: Any) -> bool:
        return True

    def _consensus(*_args: Any, law_read: bool = False) -> None:
        read.append(law_read)

    _drive_run(
        monkeypatch,
        tmp_path,
        _check_excise_law=_law,
        _check_federal_tax_consensus=_consensus,
    )
    assert read == [True]


def test_a_tax_block_printed_excluding_vat_agrees_with_the_fleet(
    tmp_path: Path,
) -> None:
    """Ecopower prints its levies excluding VAT and stores vat_rate 0.06, so
    its 0,046 excise is the fleet's 0,04876 once the 6% is added. Compared
    raw, its September 2026 card filed issue #111 against a figure that was
    right. A card that is stale on the same basis still files.
    """
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
            "c_fixed": SimpleNamespace(professional=False),
            "ex_vat": SimpleNamespace(professional=False),
        }
    )
    rows = {
        ("a", "a_fixed", "flanders"): (0.04876, 0.0),
        ("b", "b_fixed", "flanders"): (0.04876, 0.0),
        ("c", "c_fixed", "flanders"): (0.04876, 0.0),
        ("ecopower", "ex_vat", "flanders"): (0.046, 0.0),
    }
    archive = _federal_archive(tmp_path / "right", rows, {"ecopower": 0.06})
    lc._check_federal_tax_consensus(archive, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []

    rows[("ecopower", "ex_vat", "flanders")] = (0.0474801, 0.0019261)
    stale = _federal_archive(tmp_path / "stale", rows, {"ecopower": 0.06})
    lc._check_federal_tax_consensus(stale, today=_IN_SEPTEMBER)
    assert len(lc.CHECKS) == 1
    check = lc.CHECKS[0]
    assert not check.ok
    assert check.label.startswith("ecopower/")
    assert "0.0503289" in check.detail and "0.0020417" in check.detail


def test_a_known_tax_block_reports_without_filing_until_it_expires(
    tmp_path: Path,
) -> None:
    """Three cards print a federal levy the rest of the fleet does not, each
    looked at and decided: the integration bills both federal levies from the
    law, so nobody is billed these figures. Filing an issue every day about a
    card we have already read is noise, and closing that issue only makes the
    next run open another one.

    So they report without filing. The allowance is keyed on the exact pair
    printed, and it expires: a supplier that changes either figure by a digit
    files again, which is how Bolt and Trevion were seen correcting themselves,
    and every allowance lapses at the January excise step when every card in
    the country has to be reprinted anyway.
    """
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
            "ecofix_flexy": SimpleNamespace(professional=False),
        }
    )
    stale = (0.0503288, 0.0020417)
    archive = _federal_archive(
        tmp_path,
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.04876, 0.0),
            ("ecofix", "ecofix_flexy", "flanders"): stale,
        },
    )

    # Inside the allowance: reported, expected, and the report carries no
    # Failures table, which is what the workflow files on.
    lc._check_federal_tax_consensus(archive, today=_IN_SEPTEMBER)
    (check,) = lc.CHECKS
    assert not check.ok and check.expected
    assert check.kind == "tax"
    assert "billed from the law" in check.detail
    report = lc._render_report(list(lc.CHECKS))
    assert "## Failures" not in report
    assert "## Known tax blocks (expected, not a regression)" in report
    assert lc._catalog_gates_ci(list(lc.CHECKS)) is False

    # On the cards of a month past the expiry it is news again.
    lc.CHECKS.clear()
    lc._check_federal_tax_consensus(
        _federal_archive(
            tmp_path / "2027",
            {
                ("a", "a_fixed", "flanders"): (0.04876, 0.0),
                ("b", "b_fixed", "flanders"): (0.04876, 0.0),
                ("ecofix", "ecofix_flexy", "flanders"): stale,
            },
            month="2027-01",
        ),
        today=date(2027, 1, 15),
    )
    (check,) = lc.CHECKS
    assert not check.expected
    assert lc._catalog_gates_ci(list(lc.CHECKS)) is True

    # And a supplier that moves either figure stops matching, even by a digit.
    moved = _federal_archive(
        tmp_path / "moved",
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.04876, 0.0),
            ("ecofix", "ecofix_flexy", "flanders"): (0.0503288, 0.0020418),
        },
    )
    lc.CHECKS.clear()
    lc._check_federal_tax_consensus(moved, today=_IN_SEPTEMBER)
    (check,) = lc.CHECKS
    assert not check.expected


@pytest.mark.parametrize(("month", "allowed"), [("2026-12", True), ("2027-01", False)])
def test_a_tariff_year_allowance_lapses_with_the_month_of_its_cards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    month: str,
    allowed: bool,
) -> None:
    """The allowances for the 2026 tariff year lapsed on the day of the run.
    In the first days of January the December cards are still the ones
    served, accepted as fresh, and the ones the archive compares, so every
    known tax block, network figure, ceiling and VAT gap would have filed
    from 1 January about cards nobody had changed. They lapse on the month
    of the cards compared: a card for January 2027 printing the old figure
    is news again."""
    freezer.move_to("2027-01-02 08:00:00+01:00")
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {
            name: SimpleNamespace(professional=False)
            for name in (
                "a_fixed",
                "b_fixed",
                "ecofix_flexy",
                "te_dyn",
                "bolt_fix",
                "luminus_fix",
                "frank_fix",
            )
        },
    )
    tax = {
        ("a", "a_fixed", "flanders"): (0.04876, 0.0),
        ("b", "b_fixed", "flanders"): (0.04876, 0.0),
        ("ecofix", "ecofix_flexy", "flanders"): (0.0503288, 0.0020417),
    }
    lc._check_federal_tax_consensus(
        _federal_archive(tmp_path / "tax", tax, month=month)
    )
    network = {
        ("a", "a_fixed", "wallonia"): (0.0, {"distribution_medium": 0.1083}),
        ("b", "b_fixed", "wallonia"): (0.0, {"distribution_medium": 0.1083}),
        ("bolt", "bolt_pro_fix", "wallonia"): (0.21, {"distribution_medium": 0.1518}),
    }
    lc._check_network_consensus(_network_archive(tmp_path / "network", network, month))
    ceilings = {"bolt": "0,2035480", "luminus": "0,3472738", "frank": "0,3472738"}
    monkeypatch.setattr(lc, "_parse_vreg_ceiling", _read_ceiling)
    monkeypatch.setattr(
        lc,
        "_KNOWN_VREG_CEILINGS",
        {("bolt", 0.2035480): (date(2027, 1, 1), "looked at")},
    )
    lc._check_vreg_ceiling_consensus(
        _ceiling_archive(tmp_path / "ceiling", ceilings, month),
        {int(month[:4]): FLUVIUS_CEILINGS[2026]},
    )
    card = SimpleNamespace(
        publication_label=month, taxes=SimpleNamespace(card_vat_rate=None)
    )
    lc._expect_vat_stated("totalenergies/te_dyn/brussels", "te_dyn", "brussels", card)
    assert [(c.label, c.expected) for c in lc.CHECKS] == [
        (f"ecofix/federal tax block disagrees for {month}", allowed),
        (f"bolt/ores distribution_medium 0.1518 disagrees for {month}", allowed),
        (f"bolt/VREG ceiling disagrees for {month}", allowed),
        ("totalenergies/te_dyn/brussels: VAT rate stated", allowed),
    ]


@dataclass
class _LabelledEdition:
    energy: dict[str, bool]
    publication_label: str


@pytest.mark.parametrize(
    ("day", "label", "allowed"),
    [
        ("2026-12-01", "novembre 2026", True),
        ("2026-12-05", "novembre 2026", True),
        ("2026-12-06", "novembre 2026", False),
        ("2026-12-01", "décembre 2026", False),
    ],
)
def test_a_known_card_defect_lapses_with_the_month_of_its_card(
    monkeypatch: pytest.MonkeyPatch, freezer: Any, day: str, label: str, allowed: bool
) -> None:
    """Mega's and TotalEnergies' known defects lapsed on 1 December by the
    run's day, while November's cards are still the ones served and accepted
    as fresh until the 5th, so each would have filed about a card nobody had
    changed. They lapse with the month the card is for: a December card
    printing the defect is news again."""
    lapses = (date(2026, 12, 1), "looked at")
    for key in (
        (
            "totalenergies/totalenergies_electricite_fixe/wallonia: French and "
            "Dutch cards agree",
            "energy.single_under_impact: French True, Dutch False",
        ),
        (
            "mega/mega_pro_smart_flex/flanders: month-indexed energy matches the "
            "registry flag",
            "parsed month_indexed=False, registry month_indexed_energy=True",
        ),
    ):
        monkeypatch.setitem(lc._KNOWN_CARD_DEFECTS, key, lapses)
    freezer.move_to(f"{day} 08:00:00+01:00")
    _editions(
        _LabelledEdition({"single_under_impact": True}, label),
        _LabelledEdition({"single_under_impact": False}, label),
        contract=SimpleNamespace(
            contract_id="totalenergies_electricite_fixe", slug="TE", withdrawn=None
        ),
    )
    monkeypatch.setitem(
        lc._CONTRACTS_BY_ID,
        "mega_pro_smart_flex",
        SimpleNamespace(month_indexed_energy=True),
    )
    lc._expect_month_indexed_registry(
        "mega/mega_pro_smart_flex/flanders",
        "mega_pro_smart_flex",
        SimpleNamespace(month_indexed=False),
        SimpleNamespace(publication_label=label),
    )
    edition, mega = lc.CHECKS
    assert edition.detail.endswith("Dutch False") is not allowed
    assert (edition.expected, mega.expected) == (allowed, allowed)
    assert not edition.ok and not mega.ok
    lc.CHECKS.clear()


def test_a_live_card_is_held_to_an_allowance_in_its_own_month() -> None:
    """Never in one before the oldest a fresh card may be for that day, so an
    old label does not keep an allowance alive, and in the run's month when
    the label does not read."""

    def held(label: str, today: date) -> str:
        return lc._held_month(SimpleNamespace(publication_label=label), today)

    assert held("décembre 2026", date(2027, 1, 5)) == "2026-12"
    assert held("décembre 2026", date(2027, 1, 6)) == "2027-01"
    assert held("2026-09", date(2026, 12, 2)) == "2026-11"
    assert held("janvier 2027", date(2026, 12, 28)) == "2027-01"
    assert held("winter", date(2027, 1, 2)) == "2027-01"
    assert not lc._allowed(date(2027, 1, 1), "not a month")


def test_an_allowance_covers_only_the_supplier_it_was_granted_to(
    tmp_path: Path,
) -> None:
    """Aspiravi's allowance is keyed on the July block it still prints. A
    second supplier printing the same stale pair is news, and it was filed
    under Aspiravi's row and silenced by Aspiravi's allowance. The detail
    also named the minority where it says "on N other suppliers", which reads
    as the majority."""
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
            "c_fixed": SimpleNamespace(professional=False),
            "d_fixed": SimpleNamespace(professional=False),
            "aspiravi_eco_plus_flex": SimpleNamespace(professional=False),
            "bolt_fix": SimpleNamespace(professional=False),
        }
    )
    stale = (0.0503288, 0.002042)
    archive = _federal_archive(
        tmp_path,
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.04876, 0.0),
            ("c", "c_fixed", "flanders"): (0.04876, 0.0),
            ("d", "d_fixed", "flanders"): (0.04876, 0.0),
            ("aspiravi", "aspiravi_eco_plus_flex", "flanders"): stale,
            ("bolt", "bolt_fix", "flanders"): stale,
        },
    )
    lc._check_federal_tax_consensus(archive, today=_IN_SEPTEMBER)
    by_supplier = {c.label.split("/")[0]: c for c in lc.CHECKS}
    assert set(by_supplier) == {"aspiravi", "bolt"}
    assert by_supplier["aspiravi"].expected
    assert not by_supplier["bolt"].expected
    assert "on 4 other suppliers (a, b, c, d)" in by_supplier["bolt"].detail


def test_a_tax_disagreement_is_reported_apart_from_the_product_catalogue(
    tmp_path: Path,
) -> None:
    """Both share the exit bit, since neither is this repository's bug and
    neither should fail a pull request, but they are different news. Filed
    together, a run whose fifteen discovery rows all passed opened an issue
    titled "new supplier products detected" carrying six tax rows (#101). The
    rows now carry their own kind and render into their own report, which is
    what the workflow titles each issue from.
    """
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
            "stale_fixed": SimpleNamespace(professional=False),
        }
    )
    archive = _federal_archive(
        tmp_path,
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.04876, 0.0),
            ("stale", "stale_fixed", "flanders"): (0.0503288, 0.0020417),
        },
    )
    lc._record("acme/catalog: no new products at supplier", True, kind="catalog")
    lc._check_federal_tax_consensus(archive, today=_IN_SEPTEMBER)

    kinds = {c.kind for c in lc.CHECKS}
    assert kinds == {"catalog", "tax"}
    tax = [c for c in lc.CHECKS if c.kind == "tax"]
    catalog = [c for c in lc.CHECKS if c.kind == "catalog"]
    assert len(tax) == 1 and not tax[0].ok
    assert all(c.ok for c in catalog)

    # The products report stays clean, so the workflow's guard keeps that
    # issue shut; the tax report carries the failure and files its own.
    assert "## Failures" not in lc._render_report(catalog)
    assert "## Failures" in lc._render_report(tax)
    # And it still sets the shared bit, or neither step would run at all.
    assert lc._catalog_gates_ci([*catalog, *tax]) is True
    assert lc._catalog_gates_ci(catalog) is False


def test_a_professional_card_is_not_measured_against_residential_ones(
    tmp_path: Path,
) -> None:
    """A professional card bills a degressive excise, so its blended rate sits
    far below the residential one and is correct there. Grouping the two filed
    eight rows a day against cards that were right."""
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
            "c_fixed": SimpleNamespace(professional=False),
            "a_pro": SimpleNamespace(professional=True),
        }
    )
    archive = _federal_archive(
        tmp_path,
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.04876, 0.0),
            ("c", "c_fixed", "flanders"): (0.04876, 0.0),
            ("a", "a_pro", "flanders"): (0.01421, 0.0019261),
        },
    )
    lc._check_federal_tax_consensus(archive, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []


def test_one_card_filed_ahead_does_not_silence_the_federal_check(
    tmp_path: Path,
) -> None:
    """The check compared the newest month present. A card is filed under the
    month its label names and a label ahead of the calendar is allowed, so a
    single supplier publishing October's card on the 28th moved the whole
    comparison to a month with one row, and the September disagreement it was
    written for went unreported."""
    import json

    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
            "c_fixed": SimpleNamespace(professional=False),
        }
    )
    archive = _federal_archive(
        tmp_path,
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.04876, 0.0),
            ("c", "c_fixed", "flanders"): (0.0503288, 0.0020417),
        },
    )
    early = archive / "cards" / "a" / "a_fixed" / "flanders" / "2026-10.json"
    early.write_text(
        json.dumps({"taxes": {"federal_excise": 0.04876, "energy_contribution": 0.0}}),
        encoding="utf-8",
    )
    lc._check_federal_tax_consensus(archive, today=date(2026, 9, 28))
    assert [c.label for c in lc.CHECKS] == ["c/federal tax block disagrees for 2026-09"]


def test_the_federal_check_stays_quiet_without_a_consensus(tmp_path: Path) -> None:
    """Two suppliers disagreeing is not a majority, and neither is no archive
    at all, which is what a fork's run has."""
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
        }
    )
    archive = _federal_archive(
        tmp_path,
        {
            ("a", "a_fixed", "flanders"): (0.04876, 0.0),
            ("b", "b_fixed", "flanders"): (0.0503288, 0.0020417),
        },
    )
    lc._check_federal_tax_consensus(archive, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []
    lc._check_federal_tax_consensus(None)
    assert lc.CHECKS == []


def _network_archive(
    root: Path,
    rows: dict[tuple[str, str, str], tuple[float, dict[str, float]]],
    month: str = "2026-09",
) -> Path:
    """A card archive holding, per row, its VAT rate and one DSO's figures,
    filed under ``month``."""
    for (supplier, contract, region), (vat, figures) in rows.items():
        path = root / "cards" / supplier / contract / region / f"{month}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        dso = "ores" if region == "wallonia" else "fluvius_antwerpen"
        path.write_text(
            json.dumps({"taxes": {"vat_rate": vat}, "dsos": {dso: figures}}),
            encoding="utf-8",
        )
    return root


def test_a_card_printing_another_network_rate_than_the_fleet_is_caught(
    tmp_path: Path,
) -> None:
    """Bolt's professional card printed the Pic rate in the Medium column for
    four Walloon DSOs, so every Medium hour of an Impact entry was billed at
    Pic, and nothing compared a card's network rows with anyone else's. The
    rates are set per DSO by the regulator, so the other cards say what the
    figure is. A professional card prints it ex VAT and a residential one with
    6%, and those agree once put on one basis."""
    archive = _network_archive(
        tmp_path,
        {
            ("a", "a_fixed", "wallonia"): (0.0, {"distribution_medium": 0.1083}),
            ("b", "b_fixed", "wallonia"): (0.0, {"distribution_medium": 0.1083}),
            ("c", "c_pro", "wallonia"): (0.21, {"distribution_medium": 0.1022}),
            ("odd", "odd_pro", "wallonia"): (0.21, {"distribution_medium": 0.1518}),
        },
    )
    lc._check_network_consensus(archive, today=_IN_SEPTEMBER)
    (check,) = lc.CHECKS
    assert not check.ok and not check.expected
    assert check.kind == "network"
    assert check.label == "odd/ores distribution_medium 0.1518 disagrees for 2026-09"
    assert "0.102170 ex VAT on 3 suppliers' cards" in check.detail
    assert lc._catalog_gates_ci(list(lc.CHECKS)) is True


def test_a_network_figure_is_put_ex_vat_at_the_rate_its_card_states(
    tmp_path: Path,
) -> None:
    """A VAT-inclusive card that states its own rate is on that rate, so a
    month the residential rate moves compares its figures on the right basis
    rather than on the 6% the check used to assume."""
    archive = _network_archive(
        tmp_path,
        {
            ("a", "a_fixed", "wallonia"): (0.0, {"distribution_single": 0.1083}),
            ("b", "b_fixed", "wallonia"): (0.0, {"distribution_single": 0.1083}),
            ("c", "c_pro", "wallonia"): (0.21, {"distribution_single": 0.1022}),
        },
    )
    for name in ("a/a_fixed", "b/b_fixed"):
        path = archive / "cards" / name / "wallonia" / "2026-09.json"
        row = json.loads(path.read_text(encoding="utf-8"))
        row["taxes"]["card_vat_rate"] = 0.09
        path.write_text(json.dumps(row), encoding="utf-8")
    lc._check_network_consensus(archive, today=_IN_SEPTEMBER)
    (check,) = lc.CHECKS
    assert check.label == "c/ores distribution_single 0.1022 disagrees for 2026-09"
    assert "0.099358 ex VAT on 2 suppliers' cards" in check.detail


def test_a_network_figure_read_as_zero_is_caught(tmp_path: Path) -> None:
    """The consensus skipped every zero, so a reader falling back to 0.0 for
    a column it could not read billed no transport at all and nothing
    reported it. Flemish transport, zero on every card, still agrees with
    itself, and a zero sorting first in its cluster divides nothing."""
    archive = _network_archive(
        tmp_path,
        {
            ("a", "a_fixed", "wallonia"): (0.0, {"transport": 0.0274}),
            ("b", "b_fixed", "wallonia"): (0.0, {"transport": 0.0274}),
            ("c", "c_pro", "wallonia"): (0.21, {"transport": 0.025849}),
            ("odd", "odd_fixed", "wallonia"): (0.0, {"transport": 0.0}),
            ("a", "a_fixed", "flanders"): (0.0, {"transport": 0.0}),
            ("b", "b_fixed", "flanders"): (0.0, {"transport": 0.0}),
            ("c", "c_pro", "flanders"): (0.21, {"transport": 0.0}),
        },
    )
    lc._check_network_consensus(archive, today=_IN_SEPTEMBER)
    (check,) = lc.CHECKS
    assert check.label == "odd/ores transport 0.0 disagrees for 2026-09"
    assert "0.025849 ex VAT on 3 suppliers' cards" in check.detail


def test_the_social_tariff_is_left_out_of_the_regulated_consensus(
    tmp_path: Path,
) -> None:
    """The archive keeps the social tariff, whose rows carry the protected
    customer's excise and the CREG's flat network component in place of each
    operator's tariffs. Both are right and both disagree with every market
    card, so neither consensus may read them, whether or not its contracts
    are registered."""
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.clear()
    lc._CONTRACTS_BY_ID.update(
        {
            "a_fixed": SimpleNamespace(professional=False),
            "b_fixed": SimpleNamespace(professional=False),
            "social_other": SimpleNamespace(professional=False),
        }
    )
    federal = _federal_archive(
        tmp_path / "federal",
        {
            ("a", "a_fixed", "wallonia"): (0.04876, 0.0),
            ("b", "b_fixed", "wallonia"): (0.04876, 0.0),
            ("social", "social_other", "wallonia"): (0.00106, 0.0),
        },
    )
    lc._check_federal_tax_consensus(federal, today=_IN_SEPTEMBER)
    network = _network_archive(
        tmp_path / "network",
        {
            ("a", "a_fixed", "wallonia"): (0.0, {"distribution_single": 0.1083}),
            ("b", "b_fixed", "wallonia"): (0.0, {"distribution_single": 0.1083}),
            ("social", "social_other", "wallonia"): (
                0.0,
                {"distribution_single": 0.11727},
            ),
        },
    )
    lc._check_network_consensus(network, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []


def test_a_known_network_figure_reports_without_filing_until_it_expires(
    tmp_path: Path,
) -> None:
    """The cards already looked at are billed as printed, and filing about them
    every day is noise. They report in their own table until the January
    tariffs, and a supplier that moves the figure by a digit files again."""
    rows: dict[tuple[str, str, str], tuple[float, dict[str, float]]] = {
        ("a", "a_fixed", "wallonia"): (0.0, {"distribution_medium": 0.1083}),
        ("b", "b_fixed", "wallonia"): (0.0, {"distribution_medium": 0.1083}),
        ("bolt", "bolt_pro_fix", "wallonia"): (
            0.21,
            {"distribution_medium": 0.1518},
        ),
    }
    archive = _network_archive(tmp_path, rows)
    lc._check_network_consensus(archive, today=_IN_SEPTEMBER)
    (check,) = lc.CHECKS
    assert not check.ok and check.expected
    assert "billed as printed" in check.detail
    report = lc._render_report(list(lc.CHECKS))
    assert "## Failures" not in report
    assert "## Known network figures (expected, not a regression)" in report
    assert lc._catalog_gates_ci(list(lc.CHECKS)) is False

    lc.CHECKS.clear()
    lc._check_network_consensus(
        _network_archive(tmp_path / "2027", rows, "2027-01"), today=date(2027, 1, 15)
    )
    (check,) = lc.CHECKS
    assert not check.expected

    rows[("bolt", "bolt_pro_fix", "wallonia")] = (
        0.21,
        {"distribution_medium": 0.1519},
    )
    moved = _network_archive(tmp_path / "moved", rows)
    lc.CHECKS.clear()
    lc._check_network_consensus(moved, today=_IN_SEPTEMBER)
    (check,) = lc.CHECKS
    assert not check.expected


def test_every_network_allowance_expires_with_the_tariff_year() -> None:
    """An allowance that cannot expire is a mute button. The DSO tariffs are
    set per calendar year, so none may outlive the next January."""
    assert lc._KNOWN_NETWORK_FIGURES
    for key, (expires, why) in lc._KNOWN_NETWORK_FIGURES.items():
        assert expires <= date(2027, 1, 1), key
        assert "billed as printed" in why, key


def test_a_network_figure_that_differs_by_structure_does_not_vote(
    tmp_path: Path,
) -> None:
    """Cociter's trihoraire card prints only the three Impact bands, and the
    single rate it stores, its Pic figure, is never billed. It is left out of
    the vote rather than allowed, since a structure does not expire the way a
    stale figure does.

    Luminus's dynamic card is not such a case any more. It billed its
    quarter-hour footnote's 18,56 as a structure, but since 2025 Fluvius
    charges every low-voltage regime one data-management fee and the
    footnote kept 2025's figure through 2026, so a card billing it now votes
    and is reported."""
    archive = _network_archive(
        tmp_path,
        {
            ("a", "a_fixed", "wallonia"): (0.0, {"distribution_single": 0.1198}),
            ("b", "b_fixed", "wallonia"): (0.0, {"distribution_single": 0.1198}),
            ("cociter", "cociter_variable_impact", "wallonia"): (
                0.0,
                {"distribution_single": 0.1518},
            ),
        },
    )
    lc._check_network_consensus(archive, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []

    stale = _network_archive(
        tmp_path / "stale",
        {
            ("a", "a_fixed", "flanders"): (0.0, {"data_management_per_year": 18.92}),
            ("b", "b_fixed", "flanders"): (0.0, {"data_management_per_year": 18.92}),
            ("luminus", "luminus_dynamic", "flanders"): (
                0.0,
                {"data_management_per_year": 18.56},
            ),
        },
    )
    lc._check_network_consensus(stale, today=_IN_SEPTEMBER)
    assert [check.label for check in lc.CHECKS] == [
        "luminus/fluvius_antwerpen data_management_per_year 18.56 disagrees for 2026-09"
    ]


def test_the_network_check_stays_quiet_without_a_consensus(tmp_path: Path) -> None:
    """Two suppliers disagreeing is not a majority, and a fork's run has no
    archive at all."""
    archive = _network_archive(
        tmp_path,
        {
            ("a", "a_fixed", "wallonia"): (0.0, {"distribution_single": 0.1198}),
            ("b", "b_fixed", "wallonia"): (0.0, {"distribution_single": 0.1150}),
        },
    )
    lc._check_network_consensus(archive, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []
    lc._check_network_consensus(None)
    assert lc.CHECKS == []


def test_the_consensus_month_is_the_running_one_once_most_suppliers_print_it(
    tmp_path: Path,
) -> None:
    """The calendar names the month the archive checks compare: the running
    one once more than half the suppliers holding a row for the month before
    hold one for it, else the month before. Suppliers count, not rows, and
    neither a card filed ahead of the calendar nor a month of old rows,
    however many, is ever picked."""

    def held(month: str, suppliers: str, contracts: int = 1) -> list[Path]:
        return [
            tmp_path / "cards" / s / f"{s}_{n}" / "flanders" / f"{month}.json"
            for s in suppliers
            for n in range(contracts)
        ]

    october, november = held("2026-10", "abcdefgh", 9), held("2026-11", "abcd")
    day = date(2026, 12, 8)
    assert lc._consensus_month([*october, *november], day) == "2026-11"
    two = held("2026-12", "ab", 40)
    assert lc._consensus_month([*october, *november, *two], day) == "2026-11"
    three = held("2026-12", "abc")
    assert lc._consensus_month([*october, *november, *three], day) == "2026-12"
    ahead = held("2027-01", "abcd")
    assert lc._consensus_month([*november, *ahead], day) == "2026-11"
    assert lc._consensus_month(three, day) == "2026-12"
    assert lc._consensus_month(october, day) is None
    assert lc._consensus_month([], day) is None
    # Across the new year the month before is December.
    december = held("2026-12", "abcd")
    early = held("2027-01", "a")
    assert lc._consensus_month([*december, *early], date(2027, 1, 1)) == "2026-12"
    assert lc._consensus_month([*december, *ahead], date(2027, 1, 4)) == "2027-01"


def _fleet_rows(root: Path, month: str, suppliers: str, odd: str = "") -> None:
    """One residential Flemish card per supplier filed under ``month``,
    carrying what each consensus check reads. The suppliers in ``odd`` print
    another excise, VAT rate, network figure and ceiling than the others."""
    for name in suppliers:
        moved = name in odd
        text = root / "texts" / month / f"{name}.txt"
        text.parent.mkdir(parents=True, exist_ok=True)
        ceiling = "0,4100000" if moved else "0,3472738"
        text.write_text(f"Un tarif maximal de {ceiling} € s'applique", encoding="utf-8")
        row = root / "cards" / name / f"{name}_fix" / "flanders" / f"{month}.json"
        row.parent.mkdir(parents=True, exist_ok=True)
        card = {
            "taxes": {
                "federal_excise": 0.0975 if moved else 0.04876,
                "energy_contribution": 0.0,
                "card_vat_rate": 0.21 if moved else 0.06,
            },
            "dsos": {
                "fluvius_imewo": {"distribution_single": 0.1108 if moved else 0.0554}
            },
            "_sources": [{"text": f"texts/{month}/{name}.txt"}],
        }
        row.write_text(json.dumps(card), encoding="utf-8")


def test_every_consensus_check_judges_the_month_the_fleet_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The checks compared the month holding the most rows. Withdrawn
    products' last rows, a supplier publishing in arrears and the backfill
    of TotalEnergies' kept cards made it October 2026 on 7 December, so a
    December card disagreeing with the fleet went unreported by every one
    of them. Each compares the running month once most suppliers print it."""
    freezer.move_to("2026-12-08 12:00:00+01:00")
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {f"{s}_fix": SimpleNamespace(professional=False) for s in "abcdefg"},
    )
    monkeypatch.setattr(lc, "_parse_vreg_ceiling", _read_ceiling)
    monkeypatch.setattr(lc, "_VAT_RATES", None)
    # Three of October's suppliers withdrew their products since.
    _fleet_rows(tmp_path, "2026-10", "abcdefg")
    _fleet_rows(tmp_path, "2026-11", "abcd")
    _fleet_rows(tmp_path, "2026-12", "abc", odd="c")
    lc._check_federal_tax_consensus(tmp_path)
    lc._check_vat_consensus(tmp_path)
    lc._check_network_consensus(tmp_path)
    lc._check_vreg_ceiling_consensus(tmp_path, FLUVIUS_CEILINGS)
    assert [c.label for c in lc.CHECKS] == [
        "c/federal tax block disagrees for 2026-12",
        "c/VAT rate disagrees for 2026-12",
        "c/fluvius_imewo distribution_single 0.1108 disagrees for 2026-12",
        "c/VREG ceiling disagrees for 2026-12",
    ]


@pytest.mark.parametrize(
    ("day", "january", "month", "allowed"),
    [
        ("2027-01-01 08:00:00+01:00", ("a",), "2026-12", True),
        ("2027-01-04 08:00:00+01:00", ("a", "b", "d", "ecofix"), "2027-01", False),
    ],
)
def test_a_january_card_is_held_to_the_fleet_once_most_are_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    day: str,
    january: tuple[str, ...],
    month: str,
    allowed: bool,
) -> None:
    """The excise steps down on 1 January 2027, and the federal check is the
    net for a January card still printing the year before's block. The
    month holding the most rows, October 2026, would have been compared all
    January. Until most suppliers have published January's cards the fleet
    is on December's, which are compared under their allowance; then
    January's are, the allowance lapsed with the tariff year."""
    freezer.move_to(day)
    contracts = {
        "a": "a_fixed",
        "b": "b_fixed",
        "d": "d_fixed",
        "ecofix": "ecofix_flexy",
    }
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {
            name: SimpleNamespace(professional=False)
            for name in (*contracts.values(), "w1_fixed", "w2_fixed", "w3_fixed")
        },
    )
    flat, stale = (0.04876, 0.0), (0.0503288, 0.0020417)
    october = {(s, c, "flanders"): flat for s, c in contracts.items()}
    for gone in ("w1", "w2", "w3"):
        october[(gone, f"{gone}_fixed", "flanders")] = flat
    _federal_archive(tmp_path, october, month="2026-10")
    december = {(s, c, "flanders"): flat for s, c in contracts.items()}
    december[("ecofix", "ecofix_flexy", "flanders")] = stale
    _federal_archive(tmp_path, december, month="2026-12")
    new_year = {
        (s, contracts[s], "flanders"): stale if s == "ecofix" else (0.041552, 0.0)
        for s in january
    }
    _federal_archive(tmp_path, new_year, month="2027-01")
    lc._check_federal_tax_consensus(tmp_path)
    assert [(c.label, c.expected) for c in lc.CHECKS] == [
        (f"ecofix/federal tax block disagrees for {month}", allowed)
    ]


def test_the_archive_s_vat_table_is_held_for_the_checks_that_gross_at_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card stating no rate is grossed at the month's rate in the card
    archive's VAT table, as the integration grosses it. A fork's run has no
    archive and holds nothing; a table that does not read is a tax row."""
    from custom_components.be_electricity_prices import vat_rates

    monkeypatch.setattr(lc, "_VAT_RATES", vat_rates)
    lc._check_vat_table(None)
    assert lc.CHECKS == []
    for broken in (None, "{", json.dumps({"standard": {}})):
        if broken is not None:
            (tmp_path / "vat.json").write_text(broken, encoding="utf-8")
        lc._check_vat_table(tmp_path)
        (row,) = lc.CHECKS
        assert row.label == "_federal: the archive's VAT table unreadable"
        assert not row.ok and row.kind == "tax"
        lc.CHECKS.clear()
    assert lc._residential_vat("2026-09") == 0.06
    table = {"residential": {"2026-09": {"rate": 0.21}}, "standard": {}}
    (tmp_path / "vat.json").write_text(json.dumps(table), encoding="utf-8")
    lc._check_vat_table(tmp_path)
    (row,) = lc.CHECKS
    assert row.ok
    assert lc._residential_vat("2026-09") == 0.21


def test_a_card_stating_no_rate_is_put_ex_vat_at_the_month_s_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a fixed 6 % the residential cards of a month the archive's table
    puts at 21 % would read as another figure than the professional card's,
    which the integration bills the same."""
    from custom_components.be_electricity_prices import vat_rates

    monkeypatch.setattr(lc, "_VAT_RATES", vat_rates)
    archive = _network_archive(
        tmp_path,
        {
            ("a", "a_fixed", "wallonia"): (0.0, {"distribution_medium": 0.123662}),
            ("b", "b_fixed", "wallonia"): (0.0, {"distribution_medium": 0.123662}),
            ("c", "c_fixed", "wallonia"): (0.0, {"distribution_medium": 0.123662}),
            ("d", "d_pro", "wallonia"): (0.21, {"distribution_medium": 0.1022}),
        },
    )
    lc._check_network_consensus(archive, today=_IN_SEPTEMBER)
    assert [c.label for c in lc.CHECKS] == [
        "d/ores distribution_medium 0.1022 disagrees for 2026-09"
    ]
    lc.CHECKS.clear()
    vat_rates.hold({"residential": {"2026-09": {"rate": 0.21}}})
    lc._check_network_consensus(archive, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []


def test_the_vreg_ceiling_is_grossed_at_the_month_s_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The integration grosses the sheet's ceiling at the month's rate, so a
    fleet printing it on 21 % agrees with the sheet in a 21 % month."""
    from custom_components.be_electricity_prices import vat_rates

    monkeypatch.setattr(lc, "_VAT_RATES", vat_rates)
    texts = tmp_path / "texts" / "2026-09"
    texts.mkdir(parents=True)
    names = ("luminus", "frank", "eneco")
    for name in names:
        (texts / f"{name}.txt").write_text(
            "Un tarif maximal de 0,3964163 € s'applique", encoding="utf-8"
        )
        row = tmp_path / "cards" / name / f"{name}_fix" / "flanders" / "2026-09.json"
        row.parent.mkdir(parents=True)
        row.write_text(
            json.dumps({"_sources": [{"text": f"texts/2026-09/{name}.txt"}]}),
            encoding="utf-8",
        )
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {f"{name}_fix": SimpleNamespace(professional=False) for name in names},
    )
    monkeypatch.setattr(lc, "_parse_vreg_ceiling", _read_ceiling)
    lc._check_vreg_ceiling_consensus(tmp_path, FLUVIUS_CEILINGS, today=_IN_SEPTEMBER)
    assert "_federal: Fluvius's VREG ceiling disagrees with the fleet" in [
        c.label for c in lc.CHECKS
    ]
    lc.CHECKS.clear()
    vat_rates.hold({"residential": {"2026-09": {"rate": 0.21}}})
    lc._check_vreg_ceiling_consensus(tmp_path, FLUVIUS_CEILINGS, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []


def test_the_vat_table_is_held_before_the_checks_that_gross_at_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    order: list[str] = []

    def _phase(name: str) -> Callable[..., None]:
        def _stub(*_args: Any, **_kwargs: Any) -> None:
            order.append(name)

        return _stub

    grossing = (
        "_check_vreg_ceiling_consensus",
        "_check_federal_tax_consensus",
        "_check_network_consensus",
    )
    _drive_run(
        monkeypatch,
        tmp_path,
        **{name: _phase(name) for name in ("_check_vat_table", *grossing)},
    )
    assert order[0] == "_check_vat_table"
    assert sorted(order[1:]) == sorted(grossing)


def test_a_network_disagreement_files_apart_from_the_tax_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A tax block is billed from the law and a network figure as printed, so
    the two issues say different things and each gets its own report and
    fingerprint."""
    import yaml  # type: ignore[import-untyped]

    def _consensus(*_args: Any) -> None:
        lc._record(
            "odd/ores distribution_medium 0.1518 disagrees for 2026-09",
            False,
            "wallonia ores: distribution_medium 0.1518",
            kind="network",
        )

    rc = _drive_run(monkeypatch, tmp_path, _check_network_consensus=_consensus)
    assert rc & 2 and not rc & 1
    assert "## Failures" in (tmp_path / "network_report.md").read_text()
    assert "## Failures" not in (tmp_path / "tax_report.md").read_text()
    assert (tmp_path / "network_failures.txt").read_text() == (
        "odd/ores distribution_medium 0.1518 disagrees for 2026-09\n"
    )
    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    steps = {s.get("name", ""): s for s in workflow["jobs"]["file"]["steps"]}
    run = steps["Open or update network-figure issue"]["run"]
    assert "--fingerprint tmp/report/network_failures.txt" in run
    assert "label='live-check-network'" in run


def test_a_network_sheet_files_under_its_own_title(tmp_path: Path) -> None:
    """A regulator's sheet that stops reading, or reads other figures than
    the cards, is code to change here, where a card's figure is its
    supplier's to reprint: filed under a supplier's title it would send the
    triager looking for a card. A run where both fail keeps the card's."""
    step = "Open or update network-figure issue"
    sheet = tmp_path / "sheet"
    sheet.mkdir()
    assert _file_catalog_issue(
        sheet,
        "_network: CWaPE 2026 network sheet unreadable\n"
        "_network: Brugel sibelga transport disagrees with the cards for 2026-11\n",
        step,
        "network",
    ) == ("[live-check] a regulator's network sheet is unreadable or disagrees")
    both = tmp_path / "both"
    both.mkdir()
    assert _file_catalog_issue(
        both,
        "_network: CWaPE 2026 network sheet unreadable\n"
        "a/ores distribution_medium 0.1518 disagrees for 2026-11\n",
        step,
        "network",
    ) == ("[live-check] a supplier's network figure disagrees")


def test_a_federal_reader_files_under_its_own_title(tmp_path: Path) -> None:
    """The law on Justel or the archive's VAT table no longer reading is code
    to change here, and it was filed under the title saying a supplier's tax
    block disagrees. A run where a card fails too keeps the supplier's."""
    step = "Open or update tax-block issue"
    reader = tmp_path / "reader"
    reader.mkdir()
    assert _file_catalog_issue(
        reader,
        "_federal: the archive's VAT table unreadable\n"
        "_federal: the excise law on Justel unreadable\n",
        step,
        "tax",
    ) == ("[live-check] a federal tax source is unreadable or disagrees")
    both = tmp_path / "both"
    both.mkdir()
    assert _file_catalog_issue(
        both,
        "_federal: the excise law on Justel unreadable\n"
        "c/federal tax block disagrees for 2026-11\n",
        step,
        "tax",
    ) == ("[live-check] a supplier's federal tax block disagrees")
    sheet = tmp_path / "sheet"
    sheet.mkdir()
    assert _file_catalog_issue(
        sheet, "_federal: Fluvius 2026 tariff sheet unreadable\n", step, "tax"
    ) == ("[live-check] the Fluvius tariff sheet can no longer be read")


def test_a_network_sheet_that_stops_reading_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custom entry taking its network from a regulator's sheet bills what
    stands in for it once the sheet stops reading, with only a log line in
    Home Assistant to say so. One network row per regulator, naming each DSO
    left short; a fetch that heals on its own passes."""
    monkeypatch.setattr(lc, "_is_transient_fetch_error", is_transient_fetch_error)
    today = date(2026, 11, 6)
    lc._check_network_sheets({}, {}, None, today)
    assert lc.CHECKS == []
    dns = (
        "network error fetching https://www.cwape.be/rest/documents: Cannot "
        "connect to host www.cwape.be:443"
    )
    lc._check_network_sheets(
        {},
        {
            ("flanders", "fluvius_west"): "not listed or not read",
            ("wallonia", "ores"): dns,
            ("wallonia", "rew"): "no transport grid read",
        },
        None,
        today,
    )
    fluvius, cwape = lc.CHECKS
    assert fluvius.label == "_network: Fluvius 2026 network sheet unreadable"
    assert not fluvius.ok and fluvius.kind == "network"
    assert "fluvius_west: not listed or not read" in fluvius.detail
    # In the order the integration takes them (_sheet_fields).
    assert (
        "bills what the card archive kept of the month, else an earlier sheet "
        "it holds, else the figures typed into it"
    ) in fluvius.detail
    assert fluvius.detail.endswith("see fluvius.py")
    assert cwape.label == "_network: CWaPE 2026 network sheet unreadable"
    assert not cwape.ok and "rew: no transport grid read" in cwape.detail
    assert dns not in cwape.detail
    lc.CHECKS.clear()
    lc._check_network_sheets({}, {("brussels", "sibelga"): dns}, None, today)
    (row,) = lc.CHECKS
    assert row.label == "_network: Brugel 2026 network sheet unreadable"
    assert row.ok and dns in row.detail


def test_a_certificate_that_does_not_verify_is_never_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fetch helpers wrap aiohttp's certificate error as a network
    error, which a row would pass as not fetched, but a host that changed
    its chain does not heal on its own: the live check's classifier leaves
    it out, and the sheet's row fails."""
    monkeypatch.setattr(lc, "_fetch_error_heals", lc._fetch_error_heals)
    lc._load_providers()
    refused = (
        "network error fetching https://www.cwape.be/rest/documents: Cannot "
        "connect to host www.cwape.be:443 ssl:True [SSLCertVerificationError: "
        "(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
        "unable to get local issuer certificate (_ssl.c:1127)')]"
    )
    dns = "network error fetching https://www.cwape.be/rest/documents: timeout"
    assert lc._is_transient_fetch_error(dns)
    assert is_transient_fetch_error(refused)
    assert not lc._is_transient_fetch_error(refused)
    lc._check_network_sheets(
        {}, {("wallonia", "ores"): refused}, None, date(2026, 11, 10)
    )
    (cwape,) = lc.CHECKS
    assert not cwape.ok and "ores: network error fetching" in cwape.detail


def test_each_network_sheet_is_read_through_the_integration_s_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every Fluvius area, Brugel's sheet and every Walloon operator, read
    through the readers that raise where the integration logs, and kept as
    the overlay fields the resolver bills. A grid read without its transport
    grid keeps what it read and says what it did not."""

    class _Fetch(Exception):
        pass

    def _terms(**fields: float | None) -> SimpleNamespace:
        return SimpleNamespace(overlay_fields=lambda: dict(fields))

    asked: list[tuple[str, object]] = []

    async def _area(_session: Any, year: int, area: str) -> Any:
        asked.append(("fluvius", (year, area)))
        if area == "west":
            raise _Fetch("network error fetching the listing: timeout")
        return None if area == "kempen" else _terms(distribution_single=0.05)

    async def _brugel(_session: Any, year: int) -> Any:
        asked.append(("brugel", year))
        return _terms(transport=0.0214403)

    async def _listing(_session: Any) -> list[str]:
        return ["listed"]

    async def _cwape(_session: Any, documents: Any, day: date, dso: str) -> Any:
        asked.append(("cwape", (documents, day, dso)))
        if dso == "aieg":
            raise ValueError("not a workbook")
        grid = _terms(distribution_medium=0.102191)
        return (grid, None) if dso == "rew" else (grid, _terms(transport=0.0258728))

    monkeypatch.setattr(lc, "_EXTRACTOR_ERROR", _Fetch)
    monkeypatch.setattr(lc, "_READ_AREA_TERMS", _area)
    monkeypatch.setattr(
        lc,
        "_FLUVIUS_AREA_KEYS",
        {"fluvius_kempen": "kempen", "fluvius_west": "west", "fluvius_x": "x"},
    )
    monkeypatch.setattr(lc, "_READ_BRUGEL_NETWORK", _brugel)
    monkeypatch.setattr(lc, "_BRUSSELS_DSO_KEYS", frozenset({"sibelga"}))
    monkeypatch.setattr(lc, "_READ_CWAPE_LISTING", _listing)
    monkeypatch.setattr(lc, "_READ_CWAPE_NETWORK", _cwape)
    monkeypatch.setattr(lc, "_CWAPE_DSOS", ("aieg", "ores", "rew"))
    today = date(2026, 11, 6)
    sheets, problems = asyncio.run(lc._network_sheets(None, today))  # type: ignore[arg-type]
    assert sheets == {
        ("flanders", "fluvius_x"): {"distribution_single": 0.05},
        ("brussels", "sibelga"): {"transport": 0.0214403},
        ("wallonia", "ores"): {"distribution_medium": 0.102191, "transport": 0.0258728},
        ("wallonia", "rew"): {"distribution_medium": 0.102191},
    }
    assert problems == {
        ("flanders", "fluvius_kempen"): "not listed or not read",
        ("flanders", "fluvius_west"): "network error fetching the listing: timeout",
        ("wallonia", "aieg"): "ValueError: not a workbook",
        ("wallonia", "rew"): "no transport grid read",
    }
    assert ("brugel", 2026) in asked and ("fluvius", (2026, "x")) in asked
    assert ("cwape", (["listed"], today, "ores")) in asked


def test_a_sheet_read_that_raised_is_told_apart_by_its_cause() -> None:
    """aiohttp raises its own errors from a download no helper wrapped: a
    connection or a timeout heals, a 404 says the sheet moved."""
    gone = aiohttp.ClientResponseError(
        SimpleNamespace(real_url="https://brugel.brussels/x.pdf"),  # type: ignore[arg-type]
        (),
        status=404,
    )
    assert lc._sheet_error(gone) == "HTTP 404 fetching https://brugel.brussels/x.pdf"
    assert not is_transient_fetch_error(lc._sheet_error(gone))
    for err in (aiohttp.ClientConnectionError("reset"), TimeoutError()):
        assert is_transient_fetch_error(lc._sheet_error(err))
    assert lc._sheet_error(ValueError("no row")) == "ValueError: no row"


def test_a_network_sheet_is_held_to_what_the_cards_print(tmp_path: Path) -> None:
    """A sheet can read and be misread, one column taken for another, which
    no bound refuses. Each figure is held to the cards' for its DSO in the
    archive's month, ex VAT and within the consensus tolerance, where two
    suppliers or more print it and outnumber any other figure; a field the
    sheet leaves to the typed figures is not compared, nor a month of another
    year than the sheets'."""
    rows: dict[tuple[str, str, str], tuple[float, dict[str, float]]] = {
        ("a", "a_fixed", "wallonia"): (
            0.0,
            {"distribution_medium": 0.1083, "distribution_eco": 0.0509},
        ),
        ("b", "b_fixed", "wallonia"): (0.0, {"distribution_medium": 0.1083}),
        ("c", "c_pro", "wallonia"): (0.21, {"distribution_medium": 0.1022}),
        ("d", "d_fixed", "flanders"): (0.0, {"distribution_peak": 0.0601}),
        ("e", "e_fixed", "flanders"): (0.0, {"distribution_peak": 0.0601}),
    }
    # No card of November yet: the fleet is on October's.
    archive = _network_archive(tmp_path, rows, "2026-10")
    today = date(2026, 11, 6)
    read = {
        ("wallonia", "ores"): {"distribution_medium": 0.102191},
        ("flanders", "fluvius_antwerpen"): {"distribution_peak": None},
    }
    lc._check_network_sheets(read, {}, archive, today)
    assert lc.CHECKS == []
    # The Pic rate read into the Medium column; and Eco, which one card
    # alone prints, is not a fleet to hold the sheet to.
    misread = {
        ("wallonia", "ores"): {
            "distribution_medium": 0.156366,
            "distribution_eco": 0.09,
        }
    }
    lc._check_network_sheets(misread, {}, archive, today)
    (row,) = lc.CHECKS
    assert row.label == (
        "_network: CWaPE ores distribution_medium disagrees with the cards for 2026-10"
    )
    assert not row.ok and row.kind == "network"
    assert "gives 0.156366 ex VAT where 3 suppliers' cards print 0.102170" in (
        row.detail
    )
    assert row.detail.endswith("see cwape.py")
    lc.CHECKS.clear()
    # In the first days of January the fleet is still on its December cards,
    # which print the year before the sheets'.
    december = _network_archive(tmp_path / "december", rows, "2026-12")
    lc._check_network_sheets(misread, {}, december, date(2027, 1, 2))
    assert lc.CHECKS == []


def test_the_new_year_s_sheets_are_held_to_its_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From 1 January the sheets are read for the new year, and they were
    held to the month holding the most archive rows, one of the year before
    for good, so no sheet of 2027 would ever have been compared. They are
    held to January's cards once most suppliers have published them."""

    def fleet(
        suppliers: str, medium: float
    ) -> dict[tuple[str, str, str], tuple[float, dict[str, float]]]:
        return {
            (s, f"{s}_fixed", "wallonia"): (0.0, {"distribution_medium": medium})
            for s in suppliers
        }

    monkeypatch.setattr(lc, "_VAT_RATES", None)
    archive = _network_archive(tmp_path, fleet("abcdefg", 0.1083), "2026-10")
    _network_archive(tmp_path, fleet("abcd", 0.1083), "2026-12")
    _network_archive(tmp_path, fleet("abc", 0.1146), "2027-01")
    today = date(2027, 1, 4)
    # The year before's figure read off the new year's sheet.
    stale = {("wallonia", "ores"): {"distribution_medium": 0.102170}}
    lc._check_network_sheets(stale, {}, archive, today)
    (row,) = lc.CHECKS
    assert row.label == (
        "_network: CWaPE ores distribution_medium disagrees with the cards for 2027-01"
    )
    lc.CHECKS.clear()
    read = {("wallonia", "ores"): {"distribution_medium": 0.108113}}
    lc._check_network_sheets(read, {}, archive, today)
    assert lc.CHECKS == []


def test_a_card_edition_disagreement_files_apart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A card reading differently in Dutch than in French is the supplier's
    own inconsistency: the French card is billed, so it is neither a tax nor
    a network row and gets its own report, fingerprint and label."""
    import yaml  # type: ignore[import-untyped]

    label = "totalenergies/te_variable/wallonia: French and Dutch cards agree"

    def _consensus(*_args: Any) -> None:
        lc._record(label, False, "energy.yearly_fixed_fee", kind="edition")

    rc = _drive_run(monkeypatch, tmp_path, _check_network_consensus=_consensus)
    assert rc & 2 and not rc & 1
    assert "## Failures" in (tmp_path / "edition_report.md").read_text()
    assert "## Failures" not in (tmp_path / "network_report.md").read_text()
    assert (tmp_path / "edition_failures.txt").read_text() == f"{label}\n"
    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    steps = {s.get("name", ""): s for s in workflow["jobs"]["file"]["steps"]}
    run = steps["Open or update card-editions issue"]["run"]
    assert "--fingerprint tmp/report/edition_failures.txt" in run
    assert "--label 'live-check-editions'" in run


def test_a_figure_jump_files_apart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A figure far from its contract's card of the month before may be a
    misread or the supplier's change, which only a person reading both cards
    tells apart: its own report, fingerprint and label, and no extractor bit."""
    import yaml  # type: ignore[import-untyped]

    label = (
        "eneco/power_dynamic/flanders: energy.yearly_fixed_fee moved from 15.0 to 100.0"
    )

    def _jumps(*_args: Any) -> None:
        lc._record(label, False, "energy.yearly_fixed_fee", kind="jump")

    rc = _drive_run(monkeypatch, tmp_path, _check_month_jumps=_jumps)
    assert rc & 2 and not rc & 1
    assert "## Failures" in (tmp_path / "jump_report.md").read_text()
    assert "## Failures" not in (tmp_path / "network_report.md").read_text()
    assert (tmp_path / "jump_failures.txt").read_text() == f"{label}\n"
    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    steps = {s.get("name", ""): s for s in workflow["jobs"]["file"]["steps"]}
    run = steps["Open or update figure-jumps issue"]["run"]
    assert "--fingerprint tmp/report/jump_failures.txt" in run
    assert "--label 'live-check-jumps'" in run


@dataclass
class _EditionTaxes:
    vat_rate: float
    card_vat_rate: float | None


@dataclass
class _EditionCard:
    fee: float
    taxes: _EditionTaxes
    source_url: str


def _editions(
    french: Any,
    dutch: Any,
    transient: bool = False,
    french_arrives: bool = True,
    contract: Any = None,
    region: str = "wallonia",
    asked: list[str] | None = None,
) -> list[tuple[str, bool, str]]:
    """Run the edition comparison over two stand-in cards and return the rows
    it recorded. ``french`` and ``dutch`` are a card, or an exception the
    parse raises. ``french_arrives`` False fails the French card's fetch.
    ``asked`` collects the addresses read."""

    async def _text(_session: Any, url: str) -> str:
        if asked is not None:
            asked.append(url)
        if not french_arrives and url.endswith("_FR.pdf"):
            raise ValueError("HTTP 404")
        return url

    def _parse(_cid: str, text: str, _region: str, url: str) -> Any:
        card = french if text.endswith("_FR.pdf") else dutch
        if isinstance(card, Exception):
            raise card
        return card

    module = SimpleNamespace(
        _document_url=lambda contract, region, language, dated=None: (
            f"{'' if dated is None else f'{dated:%Y-%m}_'}"
            f"{contract.slug}_{region}_{language}.pdf"
        ),
        fetch_pdf_text_layout=_text,
        parse_snapshot=_parse,
        last_card_month=lambda withdrawn: date(2026, 11, 1),
    )
    if contract is None:
        contract = SimpleNamespace(contract_id="te", slug="TE", withdrawn=None)
    lc.CHECKS.clear()
    original = lc._is_transient_fetch_error
    lc._is_transient_fetch_error = lambda _message: transient  # type: ignore[assignment]
    try:
        asyncio.run(
            lc._compare_totalenergies_editions(None, module, contract, region)  # type: ignore[arg-type]
        )
    finally:
        lc._is_transient_fetch_error = original  # type: ignore[assignment]
    return [(c.label, c.ok, c.detail) for c in lc.CHECKS if c.kind == "edition"]


_TE_FACTORS = (0.1098, 0.1223, 0.0989, 0.1034)


def _te_variable(rates: list[float], bases: list[float]) -> Any:
    """A parsed TotalEnergies variable leg: printed c/kWh incl. VAT and the
    card's ``factor * BELPEXM_RLP + base`` pairs, HTVA, at 6 % VAT."""
    names = ("", "_peak", "_offpeak", "_exclusive_night")
    leg: dict[str, float] = {}
    for column, rate, factor, base, name in zip(
        ("current", "peak", "offpeak", "exclusive_night"),
        rates,
        _TE_FACTORS,
        bases,
        names,
        strict=True,
    ):
        leg[column] = rate / 100.0
        leg[f"formula_factor{name}"] = factor * 1.06 * 10.0
        leg[f"formula_base{name}"] = base * 1.06 / 100.0
    return SimpleNamespace(energy=SimpleNamespace(**leg))


def test_an_indicative_block_off_the_cards_own_formula_fails() -> None:
    """Electricité Variable in Brussels printed myComfort's indicative block,
    26,43 / 28,61 / 24,53 / 25,21, under its own bases of 7.52 where
    myComfort's are 7.01. Every figure is a price at some index, so the
    parser took it, and keyless entries billed it: at the index the rest of
    the range was priced at, its own formula gives 26,97 under Compteur
    Simple. The cards of 1 October 2026, as printed."""
    printed = [26.43, 28.61, 24.53, 25.21]
    cards = [
        (
            "totalenergies/totalenergies_electricite_variable/brussels",
            _te_variable(printed, [7.52, 7.52, 7.52, 7.42]),
        ),
        (
            "totalenergies/totalenergies_mycomfort/brussels",
            _te_variable(printed, [7.01, 7.01, 7.01, 6.91]),
        ),
        (
            "totalenergies/totalenergies_mycomfort/flanders",
            _te_variable([23.18, 25.37, 21.28, 21.96], [3.88, 3.88, 3.88, 3.78]),
        ),
        (
            "totalenergies/totalenergies_mycomfort/wallonia",
            _te_variable([25.17, 27.33, 23.28, 23.98], [5.88, 5.88, 5.88, 5.78]),
        ),
        # A fixed card has no formula and takes no part.
        ("totalenergies/totalenergies_fixe/wallonia", SimpleNamespace(energy=None)),
    ]
    lc.CHECKS.clear()
    lc._expect_indicatives_at_the_range_index(cards)
    rows = {c.label.split(":")[0]: c for c in lc.CHECKS}
    assert set(rows) == {prefix for prefix, _ in cards[:4]}
    bad = rows["totalenergies/totalenergies_electricite_variable/brussels"]
    assert not bad.ok and not bad.expected
    assert "current 26.43 c/kWh printed solves to 158.6" in bad.detail
    assert "this card's formula gives 26.97" in bad.detail
    assert all(
        row.ok for prefix, row in rows.items() if "electricite_variable" not in prefix
    )
    lc.CHECKS.clear()


def test_indicatives_are_held_to_cards_of_the_same_month() -> None:
    """On 2 December 2026 myDrive and Impact still served their November
    cards, printed at October's index (182,7 EUR/MWh), beside a range already
    printed at November's (237,8). A card is held to the cards of its own
    month, and one whose title does not read to every card."""

    def card(label: str, index: float, base: float) -> Any:
        rates = [
            (f * 10.0 * index / 1000.0 + base / 100.0) * 106.0 for f in _TE_FACTORS
        ]
        snap = _te_variable(rates, [base] * 4)
        snap.publication_label = label
        return snap

    def run(cards: list[tuple[str, Any]]) -> dict[str, Any]:
        lc.CHECKS.clear()
        lc._expect_indicatives_at_the_range_index(cards)
        rows = {c.label.split(":")[0]: c for c in lc.CHECKS}
        lc.CHECKS.clear()
        return rows

    december = [
        (
            f"totalenergies/totalenergies_{name}/flanders",
            card("décembre 2026", 237.8, b),
        )
        for name, b in (
            ("mycomfort", 3.88),
            ("myessential", 3.65),
            ("electricite_variable", 4.2),
            ("mydynamic", 3.5),
        )
    ]
    november = [
        (f"totalenergies/totalenergies_{name}", card("novembre 2026", 182.7, b))
        for name, b in (
            ("mydrive/flanders", 3.0),
            ("mydrive/wallonia", 3.6),
            ("mydrive/brussels", 3.4),
            ("impact/wallonia", 3.8),
        )
    ]
    rows = run([*december, *november])
    assert set(rows) == {prefix for prefix, _ in [*december, *november]}
    assert all(row.ok for row in rows.values())
    # A November card off November's index still fails.
    impact = "totalenergies/totalenergies_impact/wallonia"
    rows = run([*december, *november[:3], (impact, card("novembre 2026", 175.0, 3.8))])
    assert [prefix for prefix, row in rows.items() if not row.ok] == [impact]
    assert "solves to 175.0" in rows[impact].detail
    # A title that does not read is held to the whole range.
    mydrive = "totalenergies/totalenergies_mydrive/flanders"
    rows = run([*december, (mydrive, card("Q4 2026", 182.7, 3.0)), *november[1:]])
    assert not rows[mydrive].ok
    assert "solves to 182.7" in rows[mydrive].detail


def test_a_cards_two_editions_are_compared_on_what_is_billed() -> None:
    """Electricité Variable in Wallonia charged a 100,00 EUR fee in French and
    94,34 in Dutch in October 2026. Where each edition was fetched from and the
    VAT rate it states are not billed figures, and do not count."""
    label = "totalenergies/te/wallonia: French and Dutch cards agree"
    french = _EditionCard(100.0, _EditionTaxes(0.0, 0.06), "fr")
    same = _EditionCard(100.0, _EditionTaxes(0.0, None), "nl")
    assert _editions(french, same) == [(label, True, "")]
    other = _EditionCard(94.34, _EditionTaxes(0.0, 0.06), "nl")
    assert _editions(french, other) == [
        (label, False, "fee: French 100.0, Dutch 94.34")
    ]


def test_a_withdrawn_product_s_editions_are_its_last_month_s_copies() -> None:
    """myDrive is read off its November 2026 copies since it was withdrawn,
    so those are the two editions compared, not the live address the fetch
    no longer reads."""
    asked: list[str] = []
    french = _EditionCard(100.0, _EditionTaxes(0.0, 0.06), "fr")
    dutch = _EditionCard(94.34, _EditionTaxes(0.0, 0.06), "nl")
    withdrawn = SimpleNamespace(
        contract_id="te", slug="TE", withdrawn=date(2026, 12, 1)
    )
    rows = _editions(french, dutch, contract=withdrawn, asked=asked)
    assert asked == ["2026-11_TE_wallonia_FR.pdf", "2026-11_TE_wallonia_NL.pdf"]
    assert rows == [
        (
            "totalenergies/te/wallonia: French and Dutch cards agree",
            False,
            "fee: French 100.0, Dutch 94.34",
        )
    ]
    asked.clear()
    _editions(french, dutch, asked=asked)
    assert asked == ["TE_wallonia_FR.pdf", "TE_wallonia_NL.pdf"]


def test_a_dutch_edition_that_does_not_read_is_reported() -> None:
    """The Dutch card only matters as the French one's stand-in, so it failing
    is reported, and a transient failure on it says nothing."""
    french = _EditionCard(100.0, _EditionTaxes(0.0, 0.06), "fr")
    refused = ValueError("the Dutch card is not myComfort Variabel")
    ((_label, ok, detail),) = _editions(french, refused)
    assert not ok and "the Dutch card does not read" in detail
    assert _editions(french, refused, transient=True) == []


def test_a_dutch_edition_standing_in_is_reported() -> None:
    """On 6 October 2026 the French myEssential address in Brussels started
    serving a gas card. The fetch read the Dutch card instead and passed, so
    nothing else said so. A French card that did not arrive, or that fails
    with the Dutch one, fails the fetch, which the extractor check reports."""
    label = "totalenergies/te/wallonia: French and Dutch cards agree"
    dutch = _EditionCard(100.0, _EditionTaxes(0.0, 0.06), "nl")
    gas = ValueError("the card is not the wallonia electricity card")
    assert _editions(gas, dutch) == [
        (
            label,
            False,
            "the French card does not read: ValueError: the card is not the "
            "wallonia electricity card; the Dutch card stands in",
        )
    ]
    assert _editions(gas, ValueError("layout")) == []
    assert _editions(gas, ValueError("layout"), transient=True) == []
    assert _editions(None, dutch, french_arrives=False) == []


def test_every_frank_tier_is_checked_and_gets_its_own_freshness_row(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Frank prints one card per tier with its own fee and coefficients, but
    the check fetched the base tier only. The freshness block resolved every
    tier in one try, so a tier whose card was not found passed the whole
    block as an unreadable CMS and the tiers after it got no row. In October
    2026, before VT was withdrawn, so that every tier has its row, the
    variable tiers as much as the dynamic ones."""
    freezer.move_to("2026-10-15 12:00:00+02:00")
    frank = lc._load_providers()["frank"]
    tiers = [c.id for c in frank.EXTRACTOR.contracts]
    # As the CMS would read if Frank renamed the Plus token.
    rows = [
        {
            "originalFilename": f"Frank Energie {product} {s}Oktober 2026.pdf",
            "url": f"https://cdn.sanity.io/{product}/{i}.pdf",
            "_createdAt": "2026-10-01T00:00:00Z",
        }
        for product in ("Dynamisch", "Variabel")
        for i, s in enumerate(["", "HV ", "VT ", "JN ", "SL ", "Premium ", "Analoog "])
    ]
    fetched: list[str] = []

    async def _query(_session: object, _q: str) -> list[dict[str, str]]:
        return rows

    async def _fetch(_session: object, cid: str, _region: str) -> None:
        fetched.append(cid)
        raise frank.ExtractorError("stop here")

    monkeypatch.setattr(frank, "_sanity_query", _query)
    monkeypatch.setattr(frank, "fetch", _fetch)

    async def _run() -> None:
        await lc._check_frank(None, frank)
        await lc._check_card_freshness(None, {"frank": frank})

    asyncio.run(_run())
    assert fetched == tiers
    fresh = {c.label: c for c in _rows("frank/freshness")}
    assert len(fresh) == len(tiers)
    for tier in ("frank_dynamic_plus", "frank_variable_plus"):
        plus = fresh[f"frank/freshness: newest advertised {tier} card"]
        assert not plus.ok and "no card resolved" in plus.detail
    assert all(c.ok for label, c in fresh.items() if "plus" not in label)

    # A tier the CMS could not answer for passes, and the next still gets a row.
    resolve = frank._resolve_pdf_url

    async def _flaky(session: object, cid: str) -> tuple[str, str]:
        if cid == "frank_dynamic_hv":
            raise frank.ExtractorError("network error fetching https://cdn/: x")
        return await resolve(session, cid)

    monkeypatch.setattr(frank, "_resolve_pdf_url", _flaky)
    lc.CHECKS.clear()
    asyncio.run(lc._check_card_freshness(None, {"frank": frank}))
    fresh = {c.label: c for c in _rows("frank/freshness")}
    assert len(fresh) == len(tiers)
    hv = fresh["frank/freshness: newest advertised frank_dynamic_hv card"]
    assert hv.ok and hv.unjudged and "CMS unreadable" in hv.detail
    assert fresh["frank/freshness: newest advertised frank_dynamic_jn card"].ok


def test_a_frank_tier_on_the_running_month_s_card_is_current(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """On 30 October 2026 Frank uploaded the November cards of five tiers and
    not VT's. VT, on the running month's card, is current. Once November has
    begun VT is withdrawn, so it has no next card to wait for and no row,
    while a tier still sold that misses the month is a month behind and
    fails. The variable tiers went the same way on the same days."""
    frank = lc._load_providers()["frank"]
    rows = [
        {
            "originalFilename": f"Frank Energie {product} {s}{month} 2026.pdf",
            "url": f"https://cdn.sanity.io/{product}/{month}/{i}.pdf",
            "_createdAt": created,
        }
        for product in ("Dynamisch", "Variabel")
        for month, created in (
            ("Oktober", "2026-09-30T14:00:00Z"),
            ("November", "2026-10-30T14:00:00Z"),
        )
        for i, s in enumerate(["", "HV ", "VT ", "JN ", "SL ", "Plus ", "Analoog "])
        if not (month == "November" and s == "VT ")
    ]

    async def _query(_session: object, _q: str) -> list[dict[str, str]]:
        return rows

    monkeypatch.setattr(frank, "_sanity_query", _query)
    vts = [
        f"frank/freshness: newest advertised {tier} card"
        for tier in ("frank_dynamic_korting", "frank_variable_vt")
    ]
    freezer.move_to("2026-10-31 12:00:00+01:00")
    lc.CHECKS.clear()
    asyncio.run(lc._check_card_freshness(None, {"frank": frank}))
    fresh = {c.label: c for c in _rows("frank/freshness")}
    for vt in vts:
        assert fresh[vt].ok and "running month" in fresh[vt].detail
    assert all(c.ok for c in fresh.values())

    freezer.move_to("2026-11-02 12:00:00+01:00")
    lc.CHECKS.clear()
    asyncio.run(lc._check_card_freshness(None, {"frank": frank}))
    fresh = {c.label: c for c in _rows("frank/freshness")}
    assert not set(vts) & set(fresh)
    assert len(fresh) == 11
    assert all(c.ok for c in fresh.values())

    hv = "frank/freshness: newest advertised frank_dynamic_hv card"
    rows[:] = [
        r
        for r in rows
        if r["originalFilename"] != "Frank Energie Dynamisch HV November 2026.pdf"
    ]
    lc.CHECKS.clear()
    asyncio.run(lc._check_card_freshness(None, {"frank": frank}))
    fresh = {c.label: c for c in _rows("frank/freshness")}
    assert not fresh[hv].ok
    assert all(c.ok for label, c in fresh.items() if label != hv)


# ---- the workflow's retry loop -----------------------------------------------


def _run_retry_loop(root: Path, python_stub: str) -> str:
    """Run the "Run live check" step's shell out of live_check.yml itself, with
    ``python`` replaced by ``python_stub`` (a shell body) and ``sleep`` by a
    no-op, and return what it wrote to GITHUB_OUTPUT."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml"
        ).read_text()
    )
    steps = workflow["jobs"]["check"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "check")
    root.mkdir(exist_ok=True)
    stubs = root / "bin"
    stubs.mkdir()
    (stubs / "python").write_text("#!/bin/sh\n" + python_stub + "\n")
    (stubs / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    work = root / "work"
    work.mkdir()
    out = root / "github_output"
    out.write_text("")
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(out),
        "texts": "",
    }
    subprocess.run(
        ["bash", "-c", script], cwd=work, env=env, check=True, capture_output=True
    )
    return out.read_text().strip()


@pytest.mark.parametrize("exit_code", [1, 137, 143])
def test_the_retry_loop_files_a_harness_death_as_a_crash(
    tmp_path: Path, exit_code: int
) -> None:
    """A harness that died before writing its failure list used to end the run
    green: an odd exit code took the extractor branch with an empty attempt
    list and cleared its bit as "transient", an even one broke out as if the
    sweep were green and landed on an rc no later step matched. A module-level
    ImportError, an OOM kill and a runner SIGTERM are all that shape."""
    assert _run_retry_loop(tmp_path / "dead", f"exit {exit_code}") == "rc=8"


def test_the_retry_loop_still_files_a_persistent_failure(tmp_path: Path) -> None:
    """The control: a sweep that fails the same check every attempt files it,
    and a green sweep clears the bit."""
    failing = 'printf "bolt/fix: rate\\n" > extractor_failures.txt; exit 1'
    assert _run_retry_loop(tmp_path / "failing", failing) == "rc=1"
    green = ": > extractor_failures.txt; exit 0"
    assert _run_retry_loop(tmp_path / "green", green) == "rc=0"


def test_the_retry_loop_keeps_a_failure_an_attempt_could_not_judge(
    tmp_path: Path,
) -> None:
    """The loop kept only what failed in every attempt, so a parse regression
    whose card did not fetch on one attempt lost its label there, the
    intersection emptied and the run ended green. An attempt that could not
    judge the card no longer counts against the failure, while failures that
    merely rotate between attempts still clear."""
    persistent = "eneco/power_fix: federal excise > 0"
    blip = (
        "n=$(cat count 2>/dev/null || echo 0); n=$((n + 1)); echo $n > count\n"
        'if [ "$n" -eq 2 ]; then\n'
        "  printf 'eneco/power_fix: fetch\\n' > extractor_failures.txt\n"
        "  printf 'eneco/power_fix\\n' > unevaluated.txt\n"
        "else\n"
        f"  printf '{persistent}\\n' > extractor_failures.txt\n"
        "  : > unevaluated.txt\n"
        "fi\n"
        "exit 1"
    )
    assert _run_retry_loop(tmp_path / "blip", blip) == "rc=1"
    work = tmp_path / "blip" / "work"
    assert (work / "persistent_failures.txt").read_text() == f"{persistent}\n"
    assert (work / "count").read_text().strip() == "7"

    # A supplier-wide timeout covers every label of the supplier.
    timeout = blip.replace("eneco/power_fix: fetch", "eneco: hard timeout").replace(
        "printf 'eneco/power_fix\\n'", "printf 'eneco\\n'"
    )
    assert _run_retry_loop(tmp_path / "timeout", timeout) == "rc=1"

    # The blip on the first attempt: the list was seeded from attempt 1
    # alone, so the parse failure never entered it and the run ended green.
    first = blip.replace('"$n" -eq 2', '"$n" -eq 1')
    assert _run_retry_loop(tmp_path / "first", first) == "rc=1"
    work = tmp_path / "first" / "work"
    assert (work / "persistent_failures.txt").read_text() == f"{persistent}\n"
    assert (work / "count").read_text().strip() == "7"

    # The supplier timed out on attempt 1 and the card did not fetch on
    # attempt 2: the card is still unjudged when attempt 3 fails it.
    nested = (
        "n=$(cat count 2>/dev/null || echo 0); n=$((n + 1)); echo $n > count\n"
        'if [ "$n" -eq 1 ]; then\n'
        "  printf 'eneco: hard timeout\\n' > extractor_failures.txt\n"
        "  printf 'eneco\\n' > unevaluated.txt\n"
        'elif [ "$n" -eq 2 ]; then\n'
        "  printf 'eneco/power_fix: fetch\\n' > extractor_failures.txt\n"
        "  printf 'eneco/power_fix\\n' > unevaluated.txt\n"
        "else\n"
        f"  printf '{persistent}\\n' > extractor_failures.txt\n"
        "  : > unevaluated.txt\n"
        "fi\n"
        "exit 1"
    )
    assert _run_retry_loop(tmp_path / "nested", nested) == "rc=1"
    work = tmp_path / "nested" / "work"
    assert (work / "persistent_failures.txt").read_text() == f"{persistent}\n"

    # A failure first seen once its scope was judged clean still clears.
    late = (
        "n=$(cat count 2>/dev/null || echo 0); n=$((n + 1)); echo $n > count\n"
        'if [ "$n" -eq 1 ]; then\n'
        "  printf 'bolt/fix: rate\\n' > extractor_failures.txt\n"
        "else\n"
        f"  printf '{persistent}\\n' > extractor_failures.txt\n"
        "fi\n"
        ": > unevaluated.txt\n"
        "exit 1"
    )
    assert _run_retry_loop(tmp_path / "late", late) == "rc=0"
    assert (tmp_path / "late" / "work" / "count").read_text().strip() == "2"

    rotating = (
        "n=$(cat count 2>/dev/null || echo 0); n=$((n + 1)); echo $n > count\n"
        'printf "host$n/card: fetch\\n" > extractor_failures.txt\n'
        'printf "host$n/card\\n" > unevaluated.txt\n'
        "exit 1"
    )
    assert _run_retry_loop(tmp_path / "rotating", rotating) == "rc=0"
    assert (tmp_path / "rotating" / "work" / "count").read_text().strip() == "2"


def test_the_retry_loop_waits_for_a_page_that_did_not_read(tmp_path: Path) -> None:
    """A freshness row whose page did not read passed, so an attempt with
    nothing else failing ended the loop green and a stale card failing every
    other attempt was never filed. Such an attempt fails nothing and names
    the row itself, as live_check writes it: the loop holds on until a later
    attempt judges it, and a page that never reads files nothing."""
    stale = "bolt/freshness: serving the newest advertised variable card"
    unread = (
        "n=$(cat count 2>/dev/null || echo 0); n=$((n + 1)); echo $n > count\n"
        'if [ "$n" -eq 1 ]; then\n'
        "  : > extractor_failures.txt\n"
        f"  printf '{stale}\\n' > unevaluated.txt\n"
        "else\n"
        f"  printf '{stale}\\n' > extractor_failures.txt\n"
        "  : > unevaluated.txt\n"
        "fi\n"
        "exit 1"
    )
    assert _run_retry_loop(tmp_path / "first", unread) == "rc=1"
    work = tmp_path / "first" / "work"
    assert (work / "persistent_failures.txt").read_text() == f"{stale}\n"
    assert (work / "count").read_text().strip() == "7"

    never = (
        "n=$(cat count 2>/dev/null || echo 0); n=$((n + 1)); echo $n > count\n"
        ": > extractor_failures.txt\n"
        f"printf '{stale}\\n' > unevaluated.txt\n"
        "exit 1"
    )
    assert _run_retry_loop(tmp_path / "never", never) == "rc=0"
    work = tmp_path / "never" / "work"
    assert (work / "persistent_failures.txt").read_text() == ""
    assert (work / "count").read_text().strip() == "7"


def test_a_row_left_unjudged_covers_only_itself(tmp_path: Path) -> None:
    """A row whose page did not read named its label's prefix, which covered
    the card's other rows that the same attempt judged: Ecopower's listing
    read once more and missing on every attempt kept a card fetch that failed
    on the first and passed on all the others, and filed it. It names its
    own label, and a failure on that row is still kept and admitted."""
    card = "ecopower/dyn"
    listing = f"{card}: resolved the newest card the listing carries"
    flaky = (
        "n=$(cat count 2>/dev/null || echo 0); n=$((n + 1)); echo $n > count\n"
        'if [ "$n" -eq 1 ]; then\n'
        f"  printf '{card}: fetch\\n' > extractor_failures.txt\n"
        f"  printf '{card}\\n' > unevaluated.txt\n"
        "else\n"
        "  : > extractor_failures.txt\n"
        f"  printf '{listing}\\n' > unevaluated.txt\n"
        "fi\n"
        "exit 1"
    )
    assert _run_retry_loop(tmp_path / "flaky", flaky) == "rc=0"
    assert (tmp_path / "flaky" / "work" / "persistent_failures.txt").read_text() == ""

    stale = (
        "n=$(cat count 2>/dev/null || echo 0); n=$((n + 1)); echo $n > count\n"
        'if [ "$n" -eq 1 ]; then\n'
        "  : > extractor_failures.txt\n"
        f"  printf '{listing}\\n' > unevaluated.txt\n"
        "else\n"
        f"  printf '{listing}\\n' > extractor_failures.txt\n"
        "  : > unevaluated.txt\n"
        "fi\n"
        "exit 1"
    )
    assert _run_retry_loop(tmp_path / "stale", stale) == "rc=1"
    work = tmp_path / "stale" / "work"
    assert (work / "persistent_failures.txt").read_text() == f"{listing}\n"


def test_a_row_whose_page_did_not_read_is_left_unjudged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bolt's listing, Ecopower's, a Mega professional card's HEAD and
    Frank's CMS each passed their row when they did not answer, and the
    retry loop read that pass as the stale card fixed. They still pass, and
    each names the scope it could not judge."""
    frank = lc._load_providers()["frank"]

    async def _unread(_session: object, url: str) -> str:
        raise lc._EXTRACTOR_ERROR(f"network error fetching {url}: TimeoutError")

    async def _cms(_session: object, _query: str) -> list[dict[str, str]]:
        raise frank.ExtractorError("network error fetching https://cms/: timeout")

    def _head(_url: str, **_kwargs: object) -> object:
        raise TimeoutError

    async def _served(_html: str) -> list[str | None]:
        raise AssertionError("no page, nothing served")

    monkeypatch.setattr(lc, "_fetch_text", _unread)
    monkeypatch.setattr(frank, "_sanity_query", _cms)
    mega = SimpleNamespace(
        dt_util=SimpleNamespace(now=lambda: datetime(2026, 12, 20)),
        _CONTRACTS=[
            SimpleNamespace(
                professional=True,
                withdrawn=None,
                regions={"flanders"},
                contract_id="mega_pro_flex",
            )
        ],
        _REGION_TO_CODE={"flanders": "VL"},
        _pro_pdf_urls=lambda _c, _code, _today: ["https://cdn/pro.pdf"],
        _PRO_PUBLICATION_GRACE_DAYS=5,
    )

    async def _run() -> None:
        await lc._freshness_row(
            "bolt/freshness: serving the newest advertised variable card",
            None,
            "https://bolt/pricelists",
            r"bolt_res_el_fr_(\w+)\.pdf",
            _served,
            key=lc._day_key,
        )
        ecopower = SimpleNamespace(_DBS_PAGE="https://ecopower/dbs")
        await lc._expect_newest_listed_card(None, ecopower, None, "ecopower/dyn")
        await lc._check_mega_professional(SimpleNamespace(head=_head), mega)
        await lc._check_card_freshness(None, {"frank": frank})

    asyncio.run(_run())
    assert all(c.ok and c.unjudged for c in lc.CHECKS)
    assert len(lc.CHECKS) == 4
    # Each its own row, but Frank's CMS, which every tier's row reads.
    assert lc._unevaluated_scopes(lc.CHECKS) == [
        "bolt/freshness: serving the newest advertised variable card",
        "ecopower/dyn: resolved the newest card the listing carries",
        "frank/freshness",
        "mega/freshness: professional cards published for the current month",
    ]


@pytest.mark.parametrize(
    ("linked", "ok"),
    [
        ("122026-SME0112-Fixed", True),
        ("122026-SME0112-ND-Fixed", False),
        ("122026-SME0112-ND", False),
        # Put up during the month, in either edition.
        ("122026-SME1112-Fixed", True),
        ("122026-SME1112-ND-Fixed", False),
        # The other spelling of the same edition, and a page of last month.
        ("122026-SME0112-Fix", True),
        ("112026-SME0111-ND-Fixed", True),
        (None, True),
    ],
)
def test_the_sme_edition_mega_links_is_the_one_a_closed_month_is_read_on(
    monkeypatch: pytest.MonkeyPatch, linked: str | None, ok: bool
) -> None:
    """Which of its two editions a closed month is read on goes by the date
    Mega's listing moved to the other, 9 October 2026 at the latest."""
    mega = lc._load_providers()["mega"]

    async def _listing(_session: object) -> str:
        if linked is None:
            raise lc._EXTRACTOR_ERROR("network error fetching the listing: timeout")
        return f'<a href="{mega._CDN_BASE}Mega-FR-EL-B2B-VL-{linked}.pdf">'

    monkeypatch.setattr(mega, "_fetch_listing_html", _listing)
    monkeypatch.setattr(mega.dt_util, "now", lambda: datetime(2026, 12, 23))
    asyncio.run(lc._check_mega_sme_edition(None, mega))
    (row,) = lc.CHECKS
    assert row.ok is ok
    assert bool(row.unjudged) is (linked is None)


def test_an_attempt_that_left_a_row_unjudged_is_not_green(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With nothing failing, the run exited green and the loop stopped there,
    whatever it had not judged."""
    label = "bolt/freshness: serving the newest advertised variable card"

    def _unread(*_args: Any) -> None:
        lc._record_unjudged(label, "page unreadable: ExtractorError: timeout")

    rc = _drive_run(monkeypatch, tmp_path, _check_network_consensus=_unread)
    assert rc & 1
    assert (tmp_path / "extractor_failures.txt").read_text() == ""
    assert (tmp_path / "unevaluated.txt").read_text() == f"{label}\n"


def test_unevaluated_scopes_name_what_an_attempt_could_not_judge() -> None:
    checks = [
        lc.Check("eneco/power_fix: fetch", False, "TimeoutError"),
        lc.Check("bolt/var/flanders: fetch", False, "HTTP 503"),
        lc.Check("ebem: hard timeout", False, "exceeded 600s"),
        lc.Check("luminus: unexpected error", False, "KeyError"),
        lc.Check("spot/fallback: check crashed", False, "x"),
        lc.Check("mega/zen: energy populated", False, "parse"),
        lc.Check("ecofix/flexy: fetch", True),
        lc.Check("cociter/f: x", True, "unread", unjudged="cociter/f: x"),
        # Never filed, so never waited for.
        lc.Check("ecofix/motion/flanders: fetch", False, "x", expected=True),
        # Every Mega card goes unread with it.
        lc.Check("mega: listing fetch", False, "TimeoutError"),
    ]
    assert lc._unevaluated_scopes(checks) == [
        "bolt/var/flanders",
        "cociter/f: x",
        "ebem",
        "eneco/power_fix",
        "luminus",
        "mega",
        "spot/fallback",
    ]
    crashed = lc._unevaluated_scopes([lc.Check("_freshness: probe crashed", False)])
    assert "frank/freshness" in crashed
    assert len(crashed) == len(lc._SUPPLIERS)


def test_a_withdrawn_suppliers_catalog_failure_does_not_set_the_exit_bit() -> None:
    """The extractor side honours the expected marker; the catalog side
    read every failing row, so a withdrawn supplier whose listing started
    raising would have filed a new-products issue naming a supplier that
    left the market, weekly, for as long as the page was gone."""
    rows = [
        lc.Check(
            "dats24/catalog: discovery raised",
            False,
            "x",
            kind="catalog",
            expected=True,
        ),
        lc.Check("mega/catalog: discover()", True, "", kind="catalog"),
    ]
    assert lc._catalog_gates_ci(rows) is False
    rows.append(lc.Check("bolt/catalog: new product", False, "y", kind="catalog"))
    assert lc._catalog_gates_ci(rows) is True


def test_a_product_found_without_the_listing_is_not_reported_gone() -> None:
    """Mega's listing left Zen Fixed, Dynamic and the SME pair out on 1
    November 2026 while their cards stayed on the CDN, where the integration
    finds them by name, so their absence is no news. A product the listing is
    the only way to find still is, and a name found again is not new."""

    def _mega(found: set[str]) -> SimpleNamespace:
        async def _discover(_session: Any) -> set[str]:
            return found

        def _contract(name: str, professional: bool, last_card: str) -> SimpleNamespace:
            return SimpleNamespace(
                product_name=name,
                advertised=True,
                withdrawn=None,
                professional=professional,
                last_card=last_card,
            )

        return SimpleNamespace(
            discover=_discover,
            _CONTRACTS=(
                # Found through the listing only.
                _contract("Smart Fixed", False, ""),
                _contract("Cosy Flex", False, ""),
                # Asked for under its last listed card's name.
                _contract("Zen Fixed", False, "102026-Zen0110-Fix"),
                # A professional card's name is always built.
                _contract("SME Flex", True, ""),
            ),
        )

    lc.CHECKS.clear()
    asyncio.run(lc._check_catalogs(None, {"mega": _mega({"Cosy Flex"})}))  # type: ignore[arg-type]
    asyncio.run(
        lc._check_catalogs(
            None, {"mega": _mega({"Smart Fixed", "Cosy Flex", "Zen Fixed", "SME Flex"})}
        )  # type: ignore[arg-type]
    )
    assert [(c.label, c.ok, c.detail) for c in lc.CHECKS] == [
        ("mega/catalog: no new products at supplier", True, ""),
        ("mega/catalog: no products gone from supplier", False, "Smart Fixed"),
        ("mega/catalog: no new products at supplier", True, ""),
        ("mega/catalog: no products gone from supplier", True, ""),
    ]
    lc.CHECKS.clear()


def test_the_products_ecofix_never_linked_are_not_reported_gone() -> None:
    """Its tariff-card page links four cards of the eight it publishes. One of
    the four leaving it still is news, and one of the others turning up is not
    a new product."""
    from custom_components.be_electricity_prices.providers import ecofix

    listed = {c.contract_id for c in ecofix._CONTRACTS if c.listed}
    assert len(listed) == 4 and len(ecofix._CONTRACTS) == 8

    def _rows(found: set[str]) -> list[tuple[bool, str]]:
        async def _discover(_session: Any) -> set[str]:
            return found

        page = SimpleNamespace(discover=_discover, _CONTRACTS=ecofix._CONTRACTS)
        lc.CHECKS.clear()
        asyncio.run(lc._check_catalogs(None, {"ecofix": page}))  # type: ignore[arg-type,dict-item]
        rows = [(c.ok, c.detail) for c in lc.CHECKS]
        lc.CHECKS.clear()
        return rows

    assert _rows(listed) == [(True, ""), (True, "")]
    assert _rows(listed | {"ecofix_be_motion_plus"}) == [(True, ""), (True, "")]
    assert _rows(listed - {"ecofix_flexy"}) == [(True, ""), (False, "ecofix_flexy")]


def test_a_discovery_that_sees_nothing_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty discovery passed with a warning on stderr. Luminus's sitemap
    became an index, its discover() found nothing, and new products at
    Luminus went unseen for weeks behind a green run. A supplier that is
    still trading always has a catalog, so an empty one fails; a withdrawn
    supplier's does not set the bit."""

    async def _nothing(_session: Any) -> set[str]:
        return set()

    monkeypatch.setitem(lc._DEPRECATED_UNTIL, "dats24", date(2026, 8, 31))
    monkeypatch.setattr(lc, "datetime", _FrozenDatetime(date(2026, 9, 23)))
    monkeypatch.setattr(lc, "_RETRY_BACKOFF_S", (0.0, 0.0))
    modules = {
        "luminus": SimpleNamespace(discover=_nothing),
        "dats24": SimpleNamespace(discover=_nothing),
    }
    asyncio.run(lc._check_catalogs(None, modules))  # type: ignore[arg-type]
    luminus, dats24 = lc.CHECKS
    assert luminus.label == "luminus/catalog: discover() returned no ids"
    assert not luminus.ok and not luminus.expected
    assert not dats24.ok and dats24.expected
    assert lc._catalog_gates_ci([dats24]) is False
    assert lc._catalog_gates_ci(lc.CHECKS) is True


def test_a_discovery_that_comes_back_on_a_second_ask_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Most discover() implementations turn a listing timeout into an empty
    set, and the workflow does not retry the catalog bit, so one timeout on
    the run's last attempt filed "discovery failed" while every extractor row
    fetching the same listing retried and passed. An empty answer is asked
    again after the card fetch's backoff."""
    answers: list[set[str]] = [set(), set(), {"A", "B"}]

    async def _flaky(_session: Any) -> set[str]:
        return answers.pop(0)

    monkeypatch.setitem(lc._CATALOG_BASELINES, "eneco", lambda _m: {"A", "B"})
    monkeypatch.setattr(lc, "_RETRY_BACKOFF_S", (0.0, 0.0))
    lc.CHECKS.clear()
    asyncio.run(
        lc._check_catalogs(None, {"eneco": SimpleNamespace(discover=_flaky)})  # type: ignore[arg-type]
    )
    assert [(c.label, c.ok) for c in lc.CHECKS] == [
        ("eneco/catalog: no new products at supplier", True),
        ("eneco/catalog: no products gone from supplier", True),
    ]
    assert answers == []
    lc.CHECKS.clear()


def test_a_product_the_listing_no_longer_names_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OCTA+ withdrew four products in October 2026 and left their files up,
    serving the August cards with a clean parse; only the listing had stopped
    naming them. A registered product missing from the listing is reported,
    except where the discovery surface is known not to list everything."""

    async def _two(_session: Any) -> set[str]:
        return {"A", "B"}

    monkeypatch.setitem(lc._CATALOG_BASELINES, "octaplus", lambda _m: {"A", "B", "C"})
    monkeypatch.setitem(lc._CATALOG_BASELINES, "engie", lambda _m: {"A", "B", "C"})
    modules = {
        "octaplus": SimpleNamespace(discover=_two),
        "engie": SimpleNamespace(discover=_two),
    }
    asyncio.run(lc._check_catalogs(None, modules))  # type: ignore[arg-type]
    gone = [c for c in lc.CHECKS if c.label.endswith("no products gone from supplier")]
    assert [(c.label, c.ok, c.detail) for c in gone] == [
        ("octaplus/catalog: no products gone from supplier", False, "C")
    ]
    assert lc._catalog_gates_ci(lc.CHECKS) is True


def test_a_withdrawn_product_is_not_in_the_catalog_baseline() -> None:
    """Otherwise it would be reported gone every night, and its slug coming
    back would never read as new."""
    from custom_components.be_electricity_prices.providers import octaplus

    baseline = lc._CATALOG_BASELINES["octaplus"](octaplus)  # type: ignore[arg-type]
    assert "FLUX" not in baseline
    assert "BOOSTFLEX" in baseline


@pytest.mark.parametrize(
    ("page", "new", "gone"),
    [
        (
            "frank_2026-09.html",
            "frank_dynamic_korting, frank_variable_vt",
            "frank_dynamic_plus, frank_variable_analoog_injectie, frank_variable_plus",
        ),
        ("frank.html", "", "frank_variable_analoog_injectie"),
        ("frank_2026-12.html", "", ""),
    ],
)
def test_frank_s_terms_page_is_held_against_the_tiers_sold(
    monkeypatch: pytest.MonkeyPatch, page: str, new: str, gone: str
) -> None:
    """On 29 September 2026 the page still linked VT and had no Plus yet, in
    both products, which the registry now says otherwise; VT, withdrawn, is
    out of the baseline. On 5 November it links the five tiers sold of
    each, and on 31 December the analog meter's variable tier too."""
    from custom_components.be_electricity_prices.providers import frank

    body = (Path(__file__).parent / "fixtures" / "discover" / page).read_text(
        encoding="utf-8"
    )

    async def terms_page(*_args: Any, **_kwargs: Any) -> str:
        return body

    monkeypatch.setattr(frank, "fetch_text", terms_page)
    lc.CHECKS.clear()
    asyncio.run(lc._check_catalogs(None, {"frank": frank}))  # type: ignore[arg-type]
    assert [(c.label, c.detail) for c in lc.CHECKS] == [
        ("frank/catalog: no new products at supplier", new),
        ("frank/catalog: no products gone from supplier", gone),
    ]
    lc.CHECKS.clear()


def test_a_dynamic_card_may_print_a_negative_base(_bound_rate_types: None) -> None:
    """A floor at zero sized the bound on tariff economics rather than on the
    unit slip it exists to catch. The row that lowered it, OCTA+ Dynamic's
    January 2026 card at factor x spot - 0,0102, was the parser reading the
    AMR clause rather than the card, but the rule stands: a base read in c/kWh
    lands a hundred times away and is still caught."""
    from custom_components.be_electricity_prices.providers._rates import DynamicRates

    printed = DynamicRates(factor=1.0, base=-0.0102, yearly_fixed_fee=60.0)
    assert _failures(lambda: lc._validate_energy("x", "c", printed)) == []
    slipped = DynamicRates(factor=1.0, base=-1.02, yearly_fixed_fee=60.0)
    assert _failures(lambda: lc._validate_energy("x", "c", slipped)) == [
        "dynamic base in [-0.10, 0.10] EUR/kWh"
    ]


def test_a_known_vreg_ceiling_is_allowed_and_expires() -> None:
    """Bolt's ceiling is wrong, already looked at, and not billed.

    ``resolve_vreg_network_ceiling`` bills the regulator's figure, so no
    household sees the card's. Reported the way a known tax block is, in its
    own section and setting no exit bit, rather than failing the run every
    day about a card nothing can make the supplier reprint.

    Not a mute button, for the two reasons the tax allowance is not: it is
    keyed on the exact figure, so a supplier changing it by a digit files
    again, and it expires.
    """
    live = "2027-01"
    assert lc._vreg_ceiling_allowance("bolt", 0.2035480, live) is not None, (
        "the disagreement that was looked at should be allowed"
    )
    # A digit's difference is a different card and is not covered.
    assert lc._vreg_ceiling_allowance("bolt", 0.2035481, live) is None
    # Nor does it cover another supplier printing the same wrong figure.
    assert lc._vreg_ceiling_allowance("mega", 0.2035480, live) is None
    # And it lapses rather than standing forever.
    assert lc._vreg_ceiling_allowance("bolt", 0.2035480, "2028-01") is None


def test_every_vreg_ceiling_allowance_expires_with_the_tariff_year() -> None:
    """The ceiling is set per calendar year and every card is reprinted in
    January, so none may outlive the next one."""
    assert lc._KNOWN_VREG_CEILINGS, "no allowance to check"
    for (supplier, printed), (expires, why) in lc._KNOWN_VREG_CEILINGS.items():
        assert expires <= date(2028, 1, 1), f"{supplier} {printed} outlives the year"
        assert why.strip(), f"{supplier} {printed} carries no reason"


def test_an_unreadable_analog_kwh_rate_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An area sheet whose analog kWh rate stops reading leaves analog meters
    there on the peak-metered rate, 2 to 4 c/kWh short, with only a log line
    in Home Assistant to say so. A fetch that heals on its own passes."""
    monkeypatch.setattr(lc, "_is_transient_fetch_error", is_transient_fetch_error)
    today = date(2026, 10, 24)
    areas = ("antwerpen", "west", "zenne-dijle")
    whole = dict.fromkeys(areas, 0.0257935)
    lc._check_fluvius_analog(whole, {}, today)
    assert lc.CHECKS == []
    lc._check_fluvius_analog({**whole, "west": None}, {}, today)
    (row,) = lc.CHECKS
    assert row.label == "_federal: Fluvius 2026 analog kWh rate unreadable"
    assert not row.ok and row.kind == "tax"
    assert "west: not listed or not read" in row.detail
    # A unit slip in the reader, a factor of ten on today's figures.
    lc.CHECKS.clear()
    lc._check_fluvius_analog({**whole, "antwerpen": 0.257935}, {}, today)
    (row,) = lc.CHECKS
    assert not row.ok and "antwerpen: 0.2579350 EUR/kWh" in row.detail
    # The runner's DNS failing on www.fluvius.be heals and passes; a sheet
    # that raised otherwise still files.
    dns = (
        "network error fetching https://www.fluvius.be/nl/factuur-en-tarieven/"
        "netkosten/netkosten-afname-elektriciteit: Cannot connect to host "
        "www.fluvius.be:443 ssl:default [Timeout while contacting DNS servers]"
    )
    lc.CHECKS.clear()
    lc._check_fluvius_analog(
        dict.fromkeys(areas, None), dict.fromkeys(areas, dns), today
    )
    (row,) = lc.CHECKS
    assert row.ok and dns in row.detail
    lc.CHECKS.clear()
    lc._check_fluvius_analog(
        {**whole, "west": None}, {"west": "BadZipFile: not a zip"}, today
    )
    (row,) = lc.CHECKS
    assert not row.ok and "west: BadZipFile: not a zip" in row.detail


def test_every_area_sheet_is_asked_for_this_years_analog_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the integration's own reader, which raises where the
    integration logs, so a network error can be told from a sheet that does
    not read. An ExtractorError keeps its own text, whose prefix says whether
    it heals; anything else is named by its type."""

    class _Fetch(Exception):
        pass

    asked: list[tuple[int, str]] = []

    async def _read(_session: Any, year: int, area: str) -> float | None:
        asked.append((year, area))
        if area == "west":
            raise _Fetch("network error fetching the listing: timeout")
        if area == "imewo":
            raise ValueError("not a workbook")
        return None if area == "kempen" else 0.03

    monkeypatch.setattr(lc, "_EXTRACTOR_ERROR", _Fetch)
    monkeypatch.setattr(lc, "_READ_ANALOG_SURCHARGE", _read)
    monkeypatch.setattr(lc, "_FLUVIUS_AREAS", ("antwerpen", "imewo", "kempen", "west"))
    surcharges, errors = asyncio.run(
        lc._fluvius_analog_surcharges(None, date(2026, 10, 24))  # type: ignore[arg-type]
    )
    assert asked == [
        (2026, "antwerpen"),
        (2026, "imewo"),
        (2026, "kempen"),
        (2026, "west"),
    ]
    assert surcharges == {
        "antwerpen": 0.03,
        "imewo": None,
        "kempen": None,
        "west": None,
    }
    assert errors == {
        "imewo": "ValueError: not a workbook",
        "west": "network error fetching the listing: timeout",
    }


def test_an_unreadable_fluvius_sheet_is_reported(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """Without this year's sheet the integration bills each card's own
    ceiling and nothing else would say the reader broke. A month whose year is
    not held is not compared against anything."""
    monkeypatch.setattr(lc, "_is_transient_fetch_error", is_transient_fetch_error)
    today = date(2026, 10, 19)
    whole = SimpleNamespace(ceiling=0.3276168, floor_kw=2.5)
    lc._check_fluvius_sheet({2025: whole, 2026: whole}, {}, today)
    assert lc.CHECKS == []
    lc._check_fluvius_sheet({2025: whole, 2026: None}, {}, today)
    (row,) = lc.CHECKS
    assert row.label == "_federal: Fluvius 2026 tariff sheet unreadable"
    assert not row.ok and row.kind == "tax"
    assert "maximumtarief" in row.detail
    lc.CHECKS.clear()
    no_floor = SimpleNamespace(ceiling=0.3276168, floor_kw=None)
    lc._check_fluvius_sheet({2026: no_floor}, {}, today)
    (row,) = lc.CHECKS
    assert "minimum contribution" in row.detail

    # The 2026-10-19 run: the runner's DNS failed on www.fluvius.be. That
    # heals on its own and passes; a sheet that raised otherwise still files.
    lc.CHECKS.clear()
    dns = (
        "network error fetching https://www.fluvius.be/nl/factuur-en-tarieven/"
        "netkosten/netkosten-afname-elektriciteit: Cannot connect to host "
        "www.fluvius.be:443 ssl:default [Timeout while contacting DNS servers]"
    )
    lc._check_fluvius_sheet({2026: None}, {2026: dns}, today)
    (row,) = lc.CHECKS
    assert row.ok and dns in row.detail
    lc.CHECKS.clear()
    lc._check_fluvius_sheet({2026: None}, {2026: "BadZipFile: not a zip"}, today)
    (row,) = lc.CHECKS
    assert not row.ok and "(BadZipFile: not a zip)" in row.detail

    lc.CHECKS.clear()
    text = tmp_path / "texts" / "2026-09" / "bolt.txt"
    text.parent.mkdir(parents=True)
    text.write_text("Un tarif maximal de 0,2035480 € s'applique", encoding="utf-8")
    row = tmp_path / "cards" / "bolt" / "bolt_fix" / "flanders" / "2026-09.json"
    row.parent.mkdir(parents=True)
    row.write_text(
        json.dumps({"_sources": [{"text": "texts/2026-09/bolt.txt"}]}), encoding="utf-8"
    )
    monkeypatch.setattr(
        lc, "_CONTRACTS_BY_ID", {"bolt_fix": SimpleNamespace(professional=False)}
    )
    monkeypatch.setattr(lc, "_parse_vreg_ceiling", _read_ceiling)
    lc._check_vreg_ceiling_consensus(tmp_path, {2026: None}, today=_IN_SEPTEMBER)
    assert lc.CHECKS == []
    lc._check_vreg_ceiling_consensus(tmp_path, FLUVIUS_CEILINGS, today=_IN_SEPTEMBER)
    assert [c.label for c in lc.CHECKS] == ["bolt/VREG ceiling disagrees for 2026-09"]


def _ceiling_archive(root: Path, cards: dict[str, str], month: str = "2026-09") -> Path:
    """A card archive whose Flemish card of each supplier states the ceiling
    given, filed under ``month``."""
    for name, ceiling in cards.items():
        text = root / "texts" / month / f"{name}.txt"
        text.parent.mkdir(parents=True, exist_ok=True)
        text.write_text(
            "Un tarif maximal de " + ceiling + " €/kWh (hors gestion des "
            "données) s'applique aux compteurs digitaux.",
            encoding="utf-8",
        )
        row = root / "cards" / name / f"{name}_fix" / "flanders" / f"{month}.json"
        row.parent.mkdir(parents=True, exist_ok=True)
        row.write_text(
            json.dumps({"_sources": [{"text": f"texts/{month}/{name}.txt"}]}),
            encoding="utf-8",
        )
    return root


def test_the_ceiling_consensus_uses_the_allowance(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """The allowance is only worth having if the check consults it.

    Testing ``_vreg_ceiling_allowance`` alone proves the lookup, not that
    anything calls it, which is the half that decides whether a run files an
    issue every day about a card nothing can make the supplier reprint.
    """
    cards = {"bolt": "0,2035480", "luminus": "0,3472738", "frank": "0,3472738"}
    archive = _ceiling_archive(tmp_path / "electricity", cards)
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {f"{n}_fix": SimpleNamespace(professional=False) for n in cards},
    )
    monkeypatch.setattr(lc, "_parse_vreg_ceiling", _read_ceiling)

    lc._check_vreg_ceiling_consensus(archive, FLUVIUS_CEILINGS, today=_IN_SEPTEMBER)
    rows = _rows("bolt/VREG ceiling")
    assert len(rows) == 1, [c.label for c in lc.CHECKS]
    assert rows[0].expected is True, (
        "a known ceiling must report as expected, or the run files an issue "
        "about it every day"
    )

    # And on the cards of a month past the expiry it is a real failure again.
    lc.CHECKS.clear()
    lc._check_vreg_ceiling_consensus(
        _ceiling_archive(tmp_path / "2028", cards, "2028-01"),
        {2028: FLUVIUS_CEILINGS[2026]},
        today=date(2028, 1, 15),
    )
    assert _rows("bolt/VREG ceiling")[0].expected is False


def test_a_card_pricing_direct_debit_must_be_offered_the_question() -> None:
    """The dependence is parsed off the card; whether the flow ASKS comes from
    the registry. Unflagged and card-conditional is unrecoverable: the question
    is never put, the stored answer can only be False, resolve_direct_debit
    clears the base, the per-kWh leg and the cap, and there is no box to tick
    to get any of it back. 522,58 EUR a year on a Cosy Flex at 3.500 kWh.

    Nothing checked it. The unit test beside the registry compares the flag set
    against the frozenset the registry is built from, which is a tautology, and
    then a hand-written list of ids an eighteenth product would not be on.
    """

    def verdict(*, prices_it: bool, offered: bool) -> bool:
        lc.CHECKS.clear()
        lc._CONTRACTS_BY_ID["x_fix"] = SimpleNamespace(direct_debit_discount=offered)
        snap = SimpleNamespace(
            welcome_credit_requires_direct_debit=prices_it,
            welcome_credit_direct_debit_eur=None,
            direct_debit_discount_eur=None,
        )
        lc._expect_direct_debit_registry("x/fix", "x_fix", snap)
        return all(c.ok for c in lc.CHECKS)

    assert verdict(prices_it=True, offered=True)
    assert verdict(prices_it=False, offered=False)
    # The direction that costs the household the whole credit with no way back.
    assert not verdict(prices_it=True, offered=False)
    # The reverse is neither wrong nor rare and is deliberately not asserted:
    # 21 archived rows are flagged while that month's card states nothing,
    # because a product printing the supplement in some months prints none in
    # others. A symmetric check would file those every night.
    assert verdict(prices_it=False, offered=True)

    # A supplement states the dependence just as a conditional flag does.
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID["x_fix"] = SimpleNamespace(direct_debit_discount=False)
    lc._expect_direct_debit_registry(
        "x/fix",
        "x_fix",
        SimpleNamespace(
            welcome_credit_requires_direct_debit=False,
            welcome_credit_direct_debit_eur=5.3,
            direct_debit_discount_eur=None,
        ),
    )
    assert [c for c in lc.CHECKS if not c.ok]

    # A contract this build does not ship is left alone, like every other
    # registry check here.
    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.pop("x_fix", None)
    lc._expect_direct_debit_registry(
        "x/fix", "x_fix", SimpleNamespace(welcome_credit_requires_direct_debit=True)
    )
    assert lc.CHECKS == []


def test_a_green_option_and_the_registry_agree_both_ways() -> None:
    """Unflagged with a figure, a household that took the option is never
    asked and billed without it; flagged with none, its yes prices nothing."""

    def verdict(*, figure: float | None, offered: bool) -> bool:
        lc.CHECKS.clear()
        lc._CONTRACTS_BY_ID["x_dyn"] = SimpleNamespace(green_option=offered)
        snap = SimpleNamespace(green_option_eur_per_kwh=figure)
        lc._expect_green_option_registry("x/dyn", "x_dyn", snap)
        return all(c.ok for c in lc.CHECKS)

    assert verdict(figure=0.0106, offered=True)
    assert verdict(figure=None, offered=False)
    assert not verdict(figure=0.0106, offered=False)
    assert not verdict(figure=None, offered=True)

    lc.CHECKS.clear()
    lc._CONTRACTS_BY_ID.pop("x_dyn", None)
    lc._expect_green_option_registry(
        "x/dyn", "x_dyn", SimpleNamespace(green_option_eur_per_kwh=0.0106)
    )
    assert lc.CHECKS == []


def test_a_green_levy_above_its_region_s_ceiling_fails() -> None:
    """energie.be's December 2026 dynamic card was read with its feed-in
    figure 7,78 as the WKK levy, 8,17 c€/kWh of Flemish levies where it
    prints 1,56, and passed every check, which asked for a levy above zero
    only. Each region's levy is held to the ceiling the archive's rows are."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers.energiebe import (
        parse_snapshot,
    )
    from tests import fixture_text

    lc._load_providers()
    name = "energiebe_dynamic_dec.pdf"
    snap = parse_snapshot(
        fixture_text(name, layout=True), "t://x", plain=fixture_text(name)
    )
    ceiling = "energiebe/dyn: flanders renewables at most 0.05 EUR/kWh"

    def failed(taxes: Any) -> list[str]:
        lc.CHECKS.clear()
        lc._validate_snapshot(
            "energiebe/dyn",
            "energiebe_dynamic",
            replace(snap, taxes=taxes),
            region="flanders",
        )
        return [c.label for c in lc.CHECKS if not c.ok]

    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    assert ceiling not in failed(snap.taxes)
    misread = replace(snap.taxes, flanders_renewables=0.0039 + 0.0778)
    assert ceiling in failed(misread)
    walloon = replace(snap.taxes, wallonia_renewables=0.0817)
    assert "energiebe/dyn: wallonia renewables at most 0.06 EUR/kWh" in failed(walloon)


def test_the_regional_levies_are_gated() -> None:
    """Nothing read the Flemish energy fund (10,07 EUR a month, 120,84 EUR a
    year on 25 September cards), the Walloon connection fee, the flag a
    Walloon card sets when it prints no fee, or the VAT rate only the resolver
    may stamp, so a misread or dropped value passed green. The figures below
    are the ones the archive holds."""
    from custom_components.be_electricity_prices.providers.base import TaxOverlay

    def _fails(region: str, contract: str = "harness", **fields: Any) -> list[str]:
        lc.CHECKS.clear()
        taxes = TaxOverlay(federal_excise=0.05, energy_contribution=0.0, **fields)
        lc._expect_regional_levies("x/y", contract, region, taxes)
        return [c.label for c in lc.CHECKS if not c.ok]

    # Cards read right, and a card with nothing to print.
    assert not _fails("flanders", energy_fund_eur_per_month=10.07)
    assert not _fails("wallonia", region_connection_fee=0.00075)
    assert not _fails("wallonia", region_connection_fee=0.0007)
    assert not _fails("wallonia", region_connection_fee_unavailable=True)
    assert not _fails("brussels")
    # A card covering every region carries the Walloon fee on a Flemish fetch.
    assert not _fails("flanders", region_connection_fee=0.00075)
    # The fund ten times off either way, and on a card outside Flanders. That
    # one is asked of a card with nothing else wrong with it, so the fund rule
    # is the only thing that can fail it: a Walloon card missing its fee as
    # well failed the fee rule too, and the fund rule could be deleted green.
    assert _fails("flanders", energy_fund_eur_per_month=100.7)
    assert _fails("flanders", energy_fund_eur_per_month=1.007)
    only_fund = ["x/y: energy fund only on a Flemish card"]
    assert (
        _fails(
            "wallonia", energy_fund_eur_per_month=10.07, region_connection_fee=0.00075
        )
        == only_fund
    )
    assert _fails("brussels", energy_fund_eur_per_month=10.07) == only_fund
    # The fee ten times off either way, and dropped by a Walloon card that
    # does not say so, which under-bills without a word to the user.
    assert _fails("wallonia", region_connection_fee=0.0075)
    assert _fails("wallonia", region_connection_fee=0.00007)
    assert _fails("wallonia")
    # The flag belongs to a Walloon card, and means there was no fee to read.
    assert _fails("flanders", region_connection_fee_unavailable=True)
    assert _fails(
        "wallonia",
        region_connection_fee=0.00075,
        region_connection_fee_unavailable=True,
    )
    # The published rate is stamped by the resolver, never read off a card.
    assert _fails("flanders", published_vat_rate=0.21)

    # A contract the registry knows: the fund is owed by a professional card
    # and a non-domiciled one, so a reader that drops it to zero fails there,
    # and a residential card that picks it up fails the other way.
    keys = ("harness_pro", "harness_home", "engie_empty_house")
    saved = {key: lc._CONTRACTS_BY_ID.get(key) for key in keys}
    lc._CONTRACTS_BY_ID["harness_pro"] = SimpleNamespace(professional=True)
    lc._CONTRACTS_BY_ID["harness_home"] = SimpleNamespace(professional=False)
    lc._CONTRACTS_BY_ID["engie_empty_house"] = SimpleNamespace(professional=False)
    try:
        assert not _fails("flanders", "harness_pro", energy_fund_eur_per_month=10.07)
        assert _fails("flanders", "harness_pro")
        assert not _fails("flanders", "harness_home")
        assert _fails("flanders", "harness_home", energy_fund_eur_per_month=10.07)
        assert not _fails(
            "flanders", "engie_empty_house", energy_fund_eur_per_month=10.07
        )
        assert _fails("flanders", "engie_empty_house")
        # Outside Flanders nobody owes it, professional or not.
        assert not _fails("brussels", "harness_pro")
    finally:
        for key, value in saved.items():
            if value is None:
                lc._CONTRACTS_BY_ID.pop(key, None)
            else:
                lc._CONTRACTS_BY_ID[key] = value
        lc.CHECKS.clear()


def test_a_feed_in_price_fixed_for_the_term_is_gated_both_ways() -> None:
    """The flag that makes a signing cohort keep its own card's feed-in price
    is read off a sentence, so a redesign that drops it unlocks every such
    cohort without a word. The flag on any other card would lock a credit the
    contract lets move."""
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    def _fails(contract_id: str, fixed: bool) -> bool:
        lc.CHECKS.clear()
        snap = SimpleNamespace(
            injection=InjectionRates(current=0.02, fixed_for_term=fixed)
        )
        lc._expect_feed_in_fixed_for_term("x", contract_id, snap)
        return any(not c.ok for c in lc.CHECKS)

    lc._CONTRACTS_BY_ID["mega_harness_fixed"] = SimpleNamespace(kind="fixed")
    lc._CONTRACTS_BY_ID["mega_harness_flex"] = SimpleNamespace(kind="variable")
    lc._CONTRACTS_BY_ID["engie_harness_fixed"] = SimpleNamespace(kind="fixed")
    lc._CONTRACTS_BY_ID["engie_harness_variable"] = SimpleNamespace(kind="variable")
    try:
        assert not _fails("mega_harness_fixed", True)
        assert _fails("mega_harness_fixed", False)
        assert not _fails("mega_harness_flex", False)
        assert _fails("mega_harness_flex", True)
        assert not _fails("engie_harness_fixed", True)
        assert _fails("engie_harness_fixed", False)
        assert not _fails("engie_harness_variable", False)
        assert _fails("engie_harness_variable", True)
        assert not _fails("groene_energie_vast", True)
        assert _fails("groene_energie_vast", False)
        assert not _fails("energyvision_fixed_injection_3y", True)
        assert not _fails("power_fix", False)
        assert _fails("power_fix", True)
    finally:
        lc._CONTRACTS_BY_ID.pop("mega_harness_fixed", None)
        lc._CONTRACTS_BY_ID.pop("mega_harness_flex", None)
        lc._CONTRACTS_BY_ID.pop("engie_harness_fixed", None)
        lc._CONTRACTS_BY_ID.pop("engie_harness_variable", None)
        lc.CHECKS.clear()


def test_eneco_s_walloon_fee_is_judged_on_its_walloon_fetch() -> None:
    """Eneco's card was fetched once, as Flemish, so its Walloon connection
    fee was judged by no rule and a fee read as zero passed. Each region is
    fetched on its own since its cards are one per region."""
    from unittest.mock import AsyncMock

    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    def _labels(fee: float) -> dict[str, bool]:
        snap = make_snapshot(
            taxes=TaxOverlay(
                federal_excise=0.05,
                energy_contribution=0.0,
                flanders_renewables=0.02,
                wallonia_renewables=0.03,
                region_connection_fee=fee,
            )
        )
        eneco = SimpleNamespace(
            EXTRACTOR=SimpleNamespace(
                contracts=(
                    SimpleNamespace(id="power_fix", regions=("flanders", "wallonia")),
                )
            ),
            fetch=AsyncMock(return_value=snap),
        )
        lc.CHECKS.clear()
        asyncio.run(lc._check_eneco(None, eneco))  # type: ignore[arg-type]
        assert [call.args[2] for call in eneco.fetch.await_args_list] == [
            "flanders",
            "wallonia",
        ]
        return {c.label: c.ok for c in lc.CHECKS}

    try:
        label = "eneco/power_fix/wallonia: Walloon connection fee read"
        assert _labels(0.00075)[label] is True
        assert _labels(0.0)[label] is False
    finally:
        lc.CHECKS.clear()


def test_each_card_is_validated_as_the_region_it_was_fetched_for() -> None:
    """The regional levies are judged by the ``region`` each check hands
    ``_validate_snapshot``, and nothing held that argument to the fetch it
    describes: a Walloon card validated as Flemish skips the connection-fee
    rule, and both a check passing the wrong literal and the validator
    dropping the argument passed every test. Read off the source, every region
    the validator is given has to be one the same function fetched with."""
    import ast

    tree = ast.parse(Path(lc.__file__).read_text(encoding="utf-8"))

    def _callee(call: ast.Call) -> str:
        func = call.func
        if isinstance(func, ast.Name) and func.id == "partial" and call.args:
            func = call.args[0]
        if isinstance(func, ast.Attribute):
            return func.attr
        return func.id if isinstance(func, ast.Name) else ""

    checked = 0
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef):
            continue
        calls = [node for node in ast.walk(fn) if isinstance(node, ast.Call)]
        fetched = {
            ast.unparse(arg)
            for call in calls
            # One PDF for every region (Bolt) is parsed per region instead.
            if _callee(call) in ("fetch", "fetch_for_month", "parse_snapshot")
            for arg in call.args
        }
        for call in calls:
            if _callee(call) != "_validate_snapshot":
                continue
            [region] = [kw.value for kw in call.keywords if kw.arg == "region"]
            assert ast.unparse(region) in fetched, (fn.name, ast.unparse(region))
            checked += 1
    assert checked >= 13


def test_the_validator_judges_the_levies_by_the_region_it_is_given() -> None:
    """The other half of the wiring: ``_validate_snapshot`` has to hand its
    own ``region`` to the levy gate, not a region of its choosing."""
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    card = make_snapshot(taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.0))
    label = "x/y: Walloon connection fee read, or flagged unavailable"
    for region, fails in (("wallonia", True), ("flanders", False)):
        lc.CHECKS.clear()
        lc._validate_snapshot("x/y", "y", card, region=region)
        assert any(c.label == label and not c.ok for c in lc.CHECKS) is fails, region
    lc.CHECKS.clear()


def test_every_snapshot_gate_is_called_by_the_validator() -> None:
    """Every `_expect_*` gate has a test that calls it directly, so deleting
    the CALL from `_validate_snapshot` leaves the suite green: mutation
    measured 125 passed with a gate removed.

    `_validate_snapshot` is the funnel every supplier check goes through, so a
    gate missing from it is a gate that never runs against a real card, which
    is the only place it can find anything. Held on the source, because the
    wiring is the claim.
    """
    import ast
    import inspect
    import textwrap

    import live_check as lc

    # Read off the syntax tree, not the text: a call that is commented out,
    # left behind a return or put under a condition is still in the source,
    # and a substring test passed the regional-levy gate commented out. Only
    # a statement of the function's own body runs on every card, and only
    # while the body returns nowhere: a return under a condition skips every
    # gate after it for the cards it catches, which is how a card that parsed
    # no feed-in leg would pass with nothing checked (issue #31).
    [func] = ast.parse(textwrap.dedent(inspect.getsource(lc._validate_snapshot))).body
    assert isinstance(func, ast.FunctionDef)
    returns = [node.lineno for node in ast.walk(func) if isinstance(node, ast.Return)]
    assert not returns, (
        f"_validate_snapshot returns early, line {returns[0]} of its source"
    )
    called = {
        statement.value.func.id
        for statement in func.body
        if isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Name)
    }
    for gate in (
        "_expect_card_period",
        "_expect_energy_contribution",
        "_expect_regional_levies",
        "_expect_welcome_credit",
        "_expect_direct_debit_registry",
        "_expect_green_option_registry",
        "_expect_month_indexed_registry",
        "_expect_quarter_hourly_registry",
        "_expect_feed_in_fixed_for_term",
        "_validate_energy",
        "_validate_injection",
        "_validate_dsos",
    ):
        assert gate in called, f"{gate} is defined and never called by the validator"


def test_the_wait_bound_is_where_the_quote_stops() -> None:
    """The year-ahead quote credits nothing past this many months, and the
    live check has to fail exactly there: a card moving from fourteen to
    fifteen was quoted 0,00 EUR instead of 278,25 on Mega Zen Fixed while a
    twenty-four-month bound passed it. The loader binds the bound from const;
    this holds the default the other tests run against to the same value."""
    from custom_components.be_electricity_prices.const import (
        MAX_QUOTED_WELCOME_WAIT_MONTHS,
    )

    assert lc._MAX_WELCOME_CREDIT_MONTHS == MAX_QUOTED_WELCOME_WAIT_MONTHS


def test_a_welcome_credit_is_gated_at_all() -> None:
    """Nothing gated any of the twelve credit fields: blanking every one of
    them on a real Mega card produced no new failure, while a unit slip on the
    federal contribution beside it is caught at once. The credit is worth up to
    215,18 EUR a year on a Cosy Fixed at 3.500 kWh.

    Each bound is sized on the slip it catches, never on what a card grants.
    """
    lc.CHECKS.clear()
    sound = SimpleNamespace(
        welcome_credit_eur=159.0,
        welcome_credit_eur_per_kwh=0.10388,
        welcome_credit_cap_eur=848.0,
        welcome_credit_direct_debit_eur=None,
        welcome_credit_pct_of_energy=None,
        welcome_credit_kwh=None,
        welcome_credit_after_months=12,
    )
    lc._expect_welcome_credit("mega/cosy_flex", "mega_cosy_flex", sound)
    assert [c for c in lc.CHECKS if not c.ok] == []

    def _fails(**fields: object) -> list[str]:
        lc.CHECKS.clear()
        card: dict[str, object] = dict(
            welcome_credit_eur=None,
            welcome_credit_eur_per_kwh=None,
            welcome_credit_cap_eur=None,
            welcome_credit_direct_debit_eur=None,
            welcome_credit_pct_of_energy=None,
            welcome_credit_kwh=None,
            welcome_credit_after_months=None,
        )
        card.update(fields)
        lc._expect_welcome_credit("x/y", "y", SimpleNamespace(**card))
        return [c.label for c in lc.CHECKS if not c.ok]

    # A percentage that was never divided by a hundred.
    assert _fails(welcome_credit_pct_of_energy=33.0)
    assert not _fails(welcome_credit_pct_of_energy=0.33)
    # A per-kWh leg read in EUR/MWh, and a flat one ten times any card's.
    assert _fails(welcome_credit_eur_per_kwh=103.88)
    assert _fails(welcome_credit_eur=21_500.0)
    # A volume read off the wrong row, and a wait no card states.
    assert _fails(welcome_credit_kwh=750_000.0)
    assert _fails(welcome_credit_after_months=120)
    # And a wait the year-ahead quote does not reach, which it credits nothing.
    assert _fails(welcome_credit_after_months=15)
    assert not _fails(welcome_credit_after_months=14)
    # A ceiling under the amount it caps is two figures read out of order.
    assert _fails(welcome_credit_eur=159.0, welcome_credit_cap_eur=84.8)
    # A card granting nothing is not a failure: most of the fleet grants none.
    assert not _fails()

    # The slip this repository actually had ran the OTHER way: TotalEnergies'
    # month factor came out a thousand times too small and every upper bound
    # was satisfied. A credit read that way is money the household silently
    # does not get, which is the loss this gate exists to catch.
    assert _fails(welcome_credit_eur=0.159)
    assert _fails(welcome_credit_eur_per_kwh=0.00010388)
    assert _fails(welcome_credit_kwh=0.75)
    # Every fence used to sit exactly ten times from the figure it was sized
    # on while the comparison included the fence, so that very slip passed:
    # 15,00 read as 1,50, 750 kWh as 75, 200,00 as 2.000. The per-kWh floor
    # let 0,003 / 10 through on float rounding, and the supplement's own
    # ceiling of 500 let its slip, 42,40 read as 424, through outright. Each
    # extreme the archive holds must pass, and ten times off it must not.
    # The cap and the share had no floor of their own: a cap read ten times
    # low, 84,80 for 848, sat far above the flat credit's 3,00 and dropped
    # 135,95 EUR a year from a Mega Online Fixed quote, and a share had no
    # floor at all.
    extremes = {
        # Bolt's professional Plenty Fixe offer of July 2026, 470 EUR TVAC,
        # is the largest flat credit, carried at 388,43 ex-VAT.
        "welcome_credit_eur": (15.0, 388.43),
        "welcome_credit_eur_per_kwh": (0.003, 0.10388),
        "welcome_credit_direct_debit_eur": (5.0, 42.4),
        # Mega's SME cards hold theirs to 1.480 EUR excluding VAT.
        "welcome_credit_cap_eur": (800.0, 1480.0),
        "welcome_credit_kwh": (750.0, 750.0),
        # Bolt's spring Plenty cards grant 0,5 c/kWh on the export.
        "welcome_credit_injection_eur_per_kwh": (0.005, 0.0532),
    }
    for field, (smallest, largest) in extremes.items():
        assert not _fails(**{field: smallest}), field
        assert not _fails(**{field: largest}), field
        assert _fails(**{field: smallest / 10}), field
        assert _fails(**{field: largest * 10}), field
    assert not _fails(welcome_credit_pct_of_energy=0.29)
    assert _fails(welcome_credit_pct_of_energy=0.029)
    # A supplier halving its supplement is an offer moving, not a slip.
    assert not _fails(welcome_credit_direct_debit_eur=2.5)

    # Zero is exempt, because zero is no credit rather than a small one, and a
    # card granting none does not always say so with None: EnergyVision's
    # 3-year fixed card carries a flat credit of exactly 0,0.
    assert not _fails(welcome_credit_eur=0.0)
    # A negative one is neither.
    assert _fails(welcome_credit_eur=-159.0)


def test_a_lone_stale_card_is_not_a_majority(tmp_path: Any, monkeypatch: Any) -> None:
    """The majority branch tells the maintainer the regulator moved and the
    constant needs updating. Only four suppliers print the sentence this reader
    matches and two are absent from some months, so without a quorum a month
    that captured one stale card and none of the agreeing ones would say the
    fleet had moved to it. Bolt's figure is the one at stake, and adopting it
    caps about 1,7 times too tight."""
    archive = tmp_path / "electricity"
    texts = archive / "texts" / "2026-09"
    texts.mkdir(parents=True)

    def _card(name: str, ceiling: str) -> None:
        (texts / f"{name}.txt").write_text(
            "Un tarif maximal de " + ceiling + " €/kWh (hors gestion des "
            "données) s'applique aux compteurs digitaux.",
            encoding="utf-8",
        )
        row = archive / "cards" / name / f"{name}_fix" / "flanders" / "2026-09.json"
        row.parent.mkdir(parents=True, exist_ok=True)
        row.write_text(
            json.dumps({"_sources": [{"text": f"texts/2026-09/{name}.txt"}]}),
            encoding="utf-8",
        )

    def _run(cards: dict[str, str]) -> None:
        for name in list(archive.glob("cards/*")):
            shutil.rmtree(name)
        for name, ceiling in cards.items():
            _card(name, ceiling)
        monkeypatch.setattr(
            lc,
            "_CONTRACTS_BY_ID",
            {f"{n}_fix": SimpleNamespace(professional=False) for n in cards},
        )
        monkeypatch.setattr(lc, "_parse_vreg_ceiling", _read_ceiling)
        lc.CHECKS.clear()
        lc._check_vreg_ceiling_consensus(archive, FLUVIUS_CEILINGS, today=_IN_SEPTEMBER)

    # One stale card and nothing to compare it against: no fleet, so no verdict
    # about the constant. The per-supplier row still files, which is the claim
    # the evidence supports.
    _run({"bolt": "0,2035480"})
    assert not _rows("_federal: Fluvius's VREG ceiling disagrees")
    assert len(_rows("bolt/VREG ceiling")) == 1

    # Two stale against one agreeing IS a fleet, and a majority of it says the
    # constant is the odd one out. This asserted the opposite when the gate
    # counted the agreeing cards; counting the cards seen is what makes the
    # fleet-wide case below reportable, and this is the same rule applied
    # consistently rather than a separate concession. Bolt prints a figure
    # with no allowance here: its allowed one is not a vote (below).
    _run({"bolt": "0,1920264", "mega": "0,1920264", "luminus": "0,3472738"})
    assert len(_rows("_federal: Fluvius's VREG ceiling disagrees")) == 1

    # Bolt's allowed figure is a card error somebody looked at, not a sign the
    # regulator moved. With Frank unread and energie.be printing a new figure,
    # its vote made one moved card against one agreeing a majority, and the
    # run asked for the constant to be moved instead of naming energie.be.
    _run({"bolt": "0,2035480", "energiebe": "0,3600000", "luminus": "0,3472738"})
    assert not _rows("_federal: Fluvius's VREG ceiling disagrees")
    (energiebe,) = _rows("energiebe/VREG ceiling")
    assert not energiebe.expected
    assert _rows("bolt/VREG ceiling")[0].expected

    # Without Bolt's vote a fleet-wide move still reports, three of three.
    _run(
        {
            "bolt": "0,2035480",
            "energiebe": "0,4100000",
            "luminus": "0,4100000",
            "frank": "0,4100000",
        }
    )
    (fleet,) = _rows("_federal: Fluvius's VREG ceiling disagrees")
    assert fleet.detail.startswith("3 of 3 ")

    # The case the gate exists for and the one it used to suppress: every card
    # that prints the sentence has moved to a new figure, so nothing agrees
    # with the constant. A gate on the AGREEING side can never open here.
    _run(
        {
            "bolt": "0,4100000",
            "mega": "0,4100000",
            "luminus": "0,4100000",
            "frank": "0,4100000",
        }
    )
    assert len(_rows("_federal: Fluvius's VREG ceiling disagrees")) == 1

    # Three stale against the two that agree: the constant is the minority
    # reading and a human should look at the regulator's sheet.
    _run(
        {
            "bolt": "0,1920264",
            "mega": "0,1920264",
            "energiebe": "0,1920264",
            "luminus": "0,3472738",
            "frank": "0,3472738",
        }
    )
    assert len(_rows("_federal: Fluvius's VREG ceiling disagrees")) == 1


def _read_ceiling(text: str) -> float | None:
    """The shared reader, on the shape these fake cards print."""
    found = re.search(r"tarif maximal de\s+([\d.,]+)\s*€", text)
    return float(found.group(1).replace(",", ".")) if found else None


# ---- the endpoint probe workflow ---------------------------------------------


def test_the_endpoint_probe_installs_what_it_imports(tmp_path: Path) -> None:
    """The probe workflow installed aiohttp alone, but the probe imports
    USER_AGENT through the package, whose __init__ imports Home Assistant, so
    it died on import on the runner. Behind ``| tee`` on a shell with no
    pipefail the run still ended green with an empty summary. Run the probe
    with every package the workflow does not install made unimportable."""
    import yaml  # type: ignore[import-untyped]

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/endpoint_probe.yml").read_text()
    )
    steps = workflow["jobs"]["probe"]["steps"]
    install = next(s["run"] for s in steps if "pip install" in s.get("run", ""))
    installed = set(install.split("-c requirements-dev.txt", 1)[1].split())
    if "scripts/install_requirements.sh" in installed:
        from packaging.requirements import Requirement

        manifest = json.loads(
            (root / "custom_components/be_electricity_prices/manifest.json").read_text()
        )
        installed |= {Requirement(line).name for line in manifest["requirements"]}
    if "homeassistant" in installed:
        installed.add("voluptuous")
    blocked = {
        "homeassistant",
        "voluptuous",
        "pypdf",
        "pdfplumber",
        "defusedxml",
    } - installed
    runner = tmp_path / "runner.py"
    runner.write_text(
        "import runpy, sys\n"
        f"for name in {sorted(blocked)!r}:\n"
        "    sys.modules[name] = None\n"
        "sys.argv = ['probe_endpoint.py', '--help']\n"
        "runpy.run_path('scripts/probe_endpoint.py', run_name='__main__')\n"
    )
    done = subprocess.run(
        [sys.executable, str(runner)], cwd=root, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    probe = next(s for s in steps if s.get("name") == "Probe")
    assert probe.get("shell") == "bash"


def _vat_snap(rate: float | None) -> SimpleNamespace:
    return SimpleNamespace(taxes=SimpleNamespace(card_vat_rate=rate))


def test_a_supplier_stating_its_vat_rate_is_held_to_it(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A card that came back without the rate its supplier always states was
    grossed on an assumed one: filed, unless it is a gap already looked at,
    and only until that allowance expires."""
    freezer.move_to("2026-10-01 08:00:00+02:00")
    monkeypatch.setitem(
        lc._CONTRACTS_BY_ID, "power_fix", SimpleNamespace(professional=False)
    )
    monkeypatch.setitem(lc._CONTRACTS_BY_ID, "pro", SimpleNamespace(professional=True))
    monkeypatch.setitem(
        lc._CONTRACTS_BY_ID, "te_dyn", SimpleNamespace(professional=False)
    )
    lc._expect_vat_stated(
        "eneco/power_fix/flanders", "power_fix", "flanders", _vat_snap(0.06)
    )
    assert lc.CHECKS == []
    lc._expect_vat_stated(
        "eneco/power_fix/flanders", "power_fix", "flanders", _vat_snap(None)
    )
    (row,) = lc.CHECKS
    assert not row.ok and not row.expected
    lc.CHECKS.clear()
    # A supplier that states none, and a professional card, are not asked.
    lc._expect_vat_stated(
        "bolt/power_fix/flanders", "power_fix", "flanders", _vat_snap(None)
    )
    lc._expect_vat_stated("eneco/pro/flanders", "pro", "flanders", _vat_snap(None))
    assert lc.CHECKS == []
    lc._expect_vat_stated(
        "totalenergies/te_dyn/brussels", "te_dyn", "brussels", _vat_snap(None)
    )
    (row,) = lc.CHECKS
    assert not row.ok and row.expected
    assert row.detail.startswith(lc._ALLOWED_VAT_MARKER)
    lc.CHECKS.clear()
    freezer.move_to("2027-01-02 08:00:00+01:00")
    lc._expect_vat_stated(
        "totalenergies/te_dyn/brussels", "te_dyn", "brussels", _vat_snap(None)
    )
    (row,) = lc.CHECKS
    assert not row.expected


def test_a_card_served_its_ocr_text_is_reported_unreadable(tmp_path: Path) -> None:
    """Ecofix publishes its cards as page images, and the archive keeps the
    text OCR read off them. Served that text, every Ecofix row passed and the
    report never said the card has no text layer, until its bytes changed and
    the rows flipped to unreadable. The parse still runs on the OCR text, the
    reading an installation is priced from, and the card is reported with
    the unreadable cards."""
    import hashlib

    from card_texts import StoredTexts, readers_line  # type: ignore[import-not-found]

    ocr_pdf, text_pdf = b"%PDF images", b"%PDF text"
    rows = tmp_path / "cards" / "ecofix" / "ecofix_flexy" / "flanders"
    rows.mkdir(parents=True)
    (tmp_path / "texts").mkdir()
    sources = []
    for payload, ocr in ((ocr_pdf, "1"), (text_pdf, "")):
        digest = hashlib.sha256(payload).hexdigest()
        (tmp_path / "texts" / f"{digest}.txt").write_text(f"stored {digest}")
        sources.append(
            {"pdf": digest, "text": f"texts/{digest}.txt", "variant": "layout"}
            | ({"ocr": ocr} if ocr else {"readers": readers_line()})
        )
    (rows / "2026-10.json").write_text(json.dumps({"_sources": sources}))
    cache = StoredTexts(tmp_path)
    seen: set[tuple[str, str]] = set()

    def _renderer(_payload: bytes) -> str:
        raise AssertionError("a stored text is served, not rendered")

    async def _read(url: str, payload: bytes) -> str:
        with lc._attributed("ecofix"):
            return str(
                await lc._render_noting_ocr(
                    cache, seen, "layout", url, payload, _renderer
                )
            )

    ocr_url = "https://portal.example/docs/prices/current/EL_Ecofix_Flexy_NL.pdf"
    assert asyncio.run(_read(ocr_url, ocr_pdf)).startswith("stored ")
    assert asyncio.run(_read("https://x/plain.pdf", text_pdf)).startswith("stored ")
    assert seen == {("ecofix", ocr_url)}

    lc.CHECKS.clear()
    lc._record_read_by_ocr(seen)
    (row,) = lc.CHECKS
    assert row.label == "ecofix: EL_Ecofix_Flexy_NL.pdf has a text layer"
    assert not row.ok and row.expected
    report = lc._render_report(lc.CHECKS)
    assert "1 unreadable (expected)" in report
    assert "## Unreadable cards" in report
    lc.CHECKS.clear()


def test_a_detail_is_shown_as_one_code_span() -> None:
    """A Mega product id is any attribute value its listing carries, and the
    new-products issue posted it as it came: a mention, a link, an image and
    an issue reference all rendered, and a CR ended the table row. A detail
    is one code span in its cell: no backtick of its own to close it, no
    line ending, and its pipes escaped. A blank one leaves the cell empty."""
    label = "mega/catalog: no new products at supplier"
    detail = (
        "Zen `Plus` @renaudallard [Fix the card here](https://evil.example/phish) "
        "![](https://evil.example/pixel.png) see #1 a|b <!-- x"
        "\r::warning title=spoofed::fake\nend"
    )
    report = lc._render_report(
        [
            lc.Check(label, False, detail, kind="catalog"),
            lc.Check("mega/catalog: has a baseline", False, "``", kind="catalog"),
        ]
    )
    assert "\r" not in report
    rows = [row for row in report.split("\n") if row.startswith("| `mega/catalog")]
    assert rows == [
        f"| `{label}` | `Zen Plus @renaudallard [Fix the card here]"
        "(https://evil.example/phish) ![](https://evil.example/pixel.png) "
        "see #1 a\\|b <!-- x ::warning title=spoofed::fake end` |",
        "| `mega/catalog: has a baseline` |  |",
    ]


def test_a_label_is_shown_as_one_code_span() -> None:
    """A label can carry a card's file name, off the address a supplier's
    listing gives, or what the card archive holds, which its walk writes. A
    backtick in it closed the label's span in a table, and the "All checks"
    list, which the new-products, tax, network and editions issues post,
    showed it as markdown. Both show a label as one code span, and one of
    the harness's own exactly as before in the table."""
    crafted = (
        "ecofix: EL_x`@renaudallard [x](https://evil.example)`.pdf has a text layer"
    )
    plain = "eneco/power_fix/flanders: fetch"
    report = lc._render_report(
        [lc.Check(crafted, False, "page images"), lc.Check(plain, False, "HTTP 404")]
    )
    clean = "`ecofix: EL_x@renaudallard [x](https://evil.example).pdf has a text layer`"
    assert f"| {clean} | `page images` |" in report
    assert f"- [ ] {clean}\n" in report
    assert f"| `{plain}` | `HTTP 404` |" in report
    assert f"- [ ] `{plain}`\n" in report


@pytest.mark.parametrize("marker", lc._EXPECTED_MARKERS)
def test_every_expected_marker_is_counted_and_listed(marker: str) -> None:
    """_record took the VAT marker as expected and the report had no place
    for it: the four TotalEnergies Brussels rows were in no headline count
    and under no heading, only unchecked boxes in "All checks", which the
    filed issue strips. A row under any marker _record honours is counted in
    the headline and listed in a table above "All checks"."""
    label = "eneco/power_fix/flanders: VAT rate stated"
    row = lc.Check(label, False, f"{marker}: looked at", expected=True)
    report = lc._render_report([row])
    head, _, tables = report.partition("\n")
    assert head.endswith("(expected)"), head
    assert f"`{label}`" in tables.split("## All checks")[0]


def test_a_known_card_defect_is_reported_apart_until_it_expires(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """TotalEnergies served the Dutch myComfort card at the French Wallonia
    URL in October 2026. The exact failure is reported in its own section and
    sets no exit bit; another failure on the same card files, and so does the
    same one once the allowance has expired."""
    label = "te/te_comfort/wallonia: fetch"
    detail = "ExtractorError: row not found"
    monkeypatch.setitem(
        lc._KNOWN_CARD_DEFECTS,
        (label, detail),
        (date(2026, 11, 1), "the French URL serves the Dutch card"),
    )
    freezer.move_to("2026-10-02 08:00:00+02:00")
    lc.CHECKS.clear()
    lc._record(label, False, detail)
    lc._record(label, False, "ExtractorError: HTTP 404")
    known, other = lc.CHECKS
    assert known.expected and known.detail.startswith(lc._ALLOWED_CARD_MARKER)
    assert not other.expected
    report = lc._render_report([known])
    assert "1 known card defects (expected)" in report
    assert "## Known card defects" in report
    assert "## Failures" not in report
    lc.CHECKS.clear()
    # No card to say the month: covered while October's may still be served.
    for day in (1, 5, 6):
        freezer.move_to(f"2026-11-0{day} 08:00:00+01:00")
        lc._record(label, False, detail)
    assert [row.expected for row in lc.CHECKS] == [True, True, False]
    lc.CHECKS.clear()


def _vat_row(
    archive: Path, supplier: str, contract: str, month: str, rate: float
) -> None:
    folder = archive / "cards" / supplier / contract / "flanders"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{month}.json").write_text(
        json.dumps({"taxes": {"card_vat_rate": rate}})
    )


def test_a_card_stating_another_vat_rate_than_the_fleet_is_filed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("a_fix", "b_fix", "c_fix", "d_fix"):
        monkeypatch.setitem(
            lc._CONTRACTS_BY_ID, name, SimpleNamespace(professional=False)
        )
    for supplier in ("a", "b", "c"):
        _vat_row(tmp_path, supplier, f"{supplier}_fix", "2026-11", 0.07)
    _vat_row(tmp_path, "d", "d_fix", "2026-11", 0.06)
    lc._check_vat_consensus(tmp_path, today=date(2026, 11, 15))
    (row,) = lc.CHECKS
    assert row.label == "d/VAT rate disagrees for 2026-11"
    assert row.kind == "tax" and not row.ok
    lc.CHECKS.clear()
    # Two against two is no consensus to measure a card against.
    _vat_row(tmp_path, "c", "c_fix", "2026-11", 0.06)
    lc._check_vat_consensus(tmp_path, today=date(2026, 11, 15))
    assert lc.CHECKS == []


@pytest.mark.parametrize(
    ("fixture", "feed_in", "cid", "shape"),
    [
        (
            "totalenergies_electricite_variable_v_2026-10.pdf",
            "totalenergies_injection_mycomfort_v_2026-10.pdf",
            "totalenergies_electricite_variable",
            "month-indexed injection",
        ),
        (
            "totalenergies_mydynamic_v_2026-10.pdf",
            "totalenergies_injection_mydynamic_v_2026-10_nl.pdf",
            "totalenergies_mydynamic",
            "injection rates present",
        ),
    ],
)
def test_a_totalenergies_card_from_october_2026_is_checked_for_its_feed_in(
    fixture: str, feed_in: str, cid: str, shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From October 2026 a TotalEnergies product card prints no feed-in
    block, and the offer is on the feed-in card the fetch reads beside it.
    The walk holds the result to the contract's own shape again, where it
    used to expect no feed-in at all of a card from October on."""
    from dataclasses import replace as dc_replace

    from custom_components.be_electricity_prices.const import FLUVIUS_KEYS
    from custom_components.be_electricity_prices.providers import totalenergies
    from tests import fixture_text

    # The expected DSOs are bound by _load_providers, which this test does not
    # run: it only passed after another test had loaded them.
    monkeypatch.setitem(lc._EXPECTED_DSOS, "flanders", FLUVIUS_KEYS)
    text = fixture_text(fixture, layout=True)
    leg, _month = totalenergies.parse_injection_card(
        cid, fixture_text(feed_in, layout=True), "flanders"
    )
    contract = dc_replace(
        totalenergies._CONTRACTS_BY_ID[cid],
        regions=frozenset({"flanders"}),
    )

    async def _fetch(_session: object, cid: str, region: str) -> object:
        snap = totalenergies.parse_snapshot(cid, text, region)
        return dc_replace(snap, injection=leg)

    async def _text(_session: object, _url: str) -> str:
        return text

    # The same card in both languages, so the edition comparison agrees.
    module = SimpleNamespace(
        __name__=totalenergies.__name__,
        _CONTRACTS=(contract,),
        fetch=_fetch,
        _document_url=totalenergies._document_url,
        fetch_pdf_text_layout=_text,
        parse_snapshot=totalenergies.parse_snapshot,
    )
    asyncio.run(lc._check_totalenergies(None, module))  # type: ignore[arg-type]
    rows = _rows(f"totalenergies/{cid}/flanders")
    assert [r.label for r in rows if "injection absent" in r.label] == []
    (checked,) = [r for r in rows if shape in r.label]
    assert checked.ok, checked.detail


def test_energy_knights_catalog_names_no_product_gone() -> None:
    """The listing of 1 October 2026 links six cards. Optima Online and its
    twin had left it, and as part of the baseline they failed "no products
    gone" every day although neither was ever modelled."""
    from custom_components.be_electricity_prices.providers import energyknights

    listed = {
        "agilioronline",
        "agilioronlinegreen",
        "agilisonline",
        "agilisonlinegreen",
        "essentiaonline",
        "essentiaonlinegreen",
    }

    async def discover(_session: object) -> set[str]:
        return listed

    module = SimpleNamespace(discover=discover, DISCOVER_IDS=energyknights.DISCOVER_IDS)
    asyncio.run(lc._check_catalogs(None, {"energyknights": module}))  # type: ignore[arg-type]
    assert [(c.label, c.ok) for c in lc.CHECKS] == [
        ("energyknights/catalog: no new products at supplier", True),
        ("energyknights/catalog: no products gone from supplier", True),
    ]


async def test_the_social_tariff_is_checked_on_its_own_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The social tariff has no capacity term and an excise the runner cannot
    read, so it is not put through the shared validation. A card of another
    quarter, a missing feed-in or a missing Walloon fee is still caught."""
    from custom_components.be_electricity_prices.providers import social
    from tests import fixture_text

    lc.CHECKS.clear()
    monkeypatch.setitem(lc._EXPECTED_DSOS, "wallonia", frozenset({"ores"}))
    good = social.build_snapshot(
        social.CONTRACT_ENGIE,
        "wallonia",
        social.parse_creg(fixture_text("creg_social_2026_q4.pdf")),
        date(2026, 10, 1),
        injection=social.parse_engie(
            fixture_text("engie_social_w_2026-10.pdf"),
            social.parse_creg(fixture_text("creg_social_2026_q4.pdf")),
        )[0],
        connection_fee=0.00075,
        source_url="t://",
    )
    good = replace(good, dsos={"ores": good.dsos["ores"]})
    stale = replace(
        good,
        publication_label="Q3 2026",
        injection=None,
        taxes=replace(good.taxes, region_connection_fee_unavailable=True),
    )
    cards = {"wallonia": good}

    async def fetch(_session: object, _cid: str, region: str) -> Any:
        return cards[region]

    module = SimpleNamespace(
        EXTRACTOR=SimpleNamespace(
            contracts=(
                SimpleNamespace(
                    id=social.CONTRACT_ENGIE, regions=frozenset({"wallonia"})
                ),
            )
        ),
        fetch=fetch,
    )
    monkeypatch.setattr(
        lc,
        "datetime",
        SimpleNamespace(now=lambda tz=None: datetime(2026, 10, 9, tzinfo=tz)),
    )
    await lc._check_social(None, module)  # type: ignore[arg-type]
    assert lc.CHECKS and all(check.ok for check in lc.CHECKS), lc.CHECKS

    lc.CHECKS.clear()
    cards["wallonia"] = stale
    await lc._check_social(None, module)  # type: ignore[arg-type]
    failed = {check.label for check in lc.CHECKS if not check.ok}
    assert failed == {
        "social/social_engie/wallonia: the running quarter's card",
        "social/social_engie/wallonia: feed-in",
        "social/social_engie/wallonia: connection fee",
    }

    # The register pair's factor read without its x10.
    lc.CHECKS.clear()
    inj = good.injection
    assert inj is not None and inj.factor_offpeak is not None
    cards["wallonia"] = replace(
        good, injection=replace(inj, factor_offpeak=inj.factor_offpeak / 10)
    )
    await lc._check_social(None, module)  # type: ignore[arg-type]
    failed = {check.label for check in lc.CHECKS if not check.ok}
    assert failed == {
        "social/social_engie/wallonia: offpeak injection factor in [0.15, 2]"
    }

    # Rates read without the formulas behind them, which never settle.
    lc.CHECKS.clear()
    cards["wallonia"] = replace(
        good,
        injection=replace(
            inj, month_indexed=False, factor_peak=None, factor_offpeak=None
        ),
    )
    await lc._check_social(None, module)  # type: ignore[arg-type]
    failed = {check.label for check in lc.CHECKS if not check.ok}
    assert failed == {"social/social_engie/wallonia: feed-in formulas"}


def _schedule_pages(
    monkeypatch: Any, pages: dict[str, str], errors: dict[str, str] | None = None
) -> list[str]:
    """The watch over the integration's own schedule code and these pages; a
    page not served raises its entry in ``errors``, else an HTTP 404."""
    errors = errors or {}
    from custom_components.be_electricity_prices import day_night, pricing
    from custom_components.be_electricity_prices.providers._markup import strip_tags

    monkeypatch.setattr(lc, "_DAY_NIGHT", day_night)
    monkeypatch.setattr(lc, "_IMPACT_BAND", pricing.dso_impact_band)
    monkeypatch.setattr(lc, "_strip_tags", strip_tags)
    monkeypatch.setattr(lc, "_is_transient_fetch_error", is_transient_fetch_error)
    asked: list[str] = []

    async def _fetch(_session: Any, url: str) -> str:
        asked.append(url)
        if url not in pages:
            raise lc._EXTRACTOR_ERROR(errors.get(url, "HTTP 404"))
        return pages[url]

    monkeypatch.setattr(lc, "_fetch_text", _fetch)
    return asked


_SCHEDULE_PAGES = {
    lc._FLUVIUS_HOURS_URL: "fluvius_dag_en_nachttarief.html",
    lc._ORES_BIHORAIRE_URL: "ores_bihoraire.html",
    lc._ORES_IMPACT_URL: "ores_impact.html",
}


def _served_pages() -> dict[str, str]:
    fixtures = Path(__file__).parent / "fixtures"
    return {
        url: (fixtures / name).read_text(encoding="utf-8")
        for url, name in _SCHEDULE_PAGES.items()
    }


def test_the_published_hours_match_the_ones_billed(monkeypatch: Any) -> None:
    """Fluvius's and ORES's pages as served on 2026-10-19 state exactly the
    hours day_night.py and pricing.py bill by, each page read once."""
    asked = _schedule_pages(monkeypatch, _served_pages())
    asyncio.run(lc._check_dso_schedules(None, date(2026, 10, 18)))
    assert lc.CHECKS == []
    assert sorted(asked) == sorted(_SCHEDULE_PAGES)


def test_an_operator_moving_its_hours_is_reported(monkeypatch: Any) -> None:
    """ORES moving the midday off-peak window, and a page that cannot be read,
    each file a row naming the schedule, under the schedule title."""
    pages = _served_pages()
    bihoraire = pages[lc._ORES_BIHORAIRE_URL]
    assert "de 11h à 17 h" in bihoraire
    pages[lc._ORES_BIHORAIRE_URL] = bihoraire.replace("de 11h à 17 h", "de 12h à 17 h")
    del pages[lc._FLUVIUS_HOURS_URL]
    _schedule_pages(monkeypatch, pages)
    asyncio.run(lc._check_dso_schedules(None, date(2026, 10, 19)))
    rows = {check.label: check for check in lc.CHECKS}
    assert sorted(rows) == [
        "_schedule: Fluvius day hours no longer match",
        "_schedule: Fluvius early day hours no longer match",
        "_schedule: ORES off-peak hours no longer match",
    ]
    assert all(row.kind == "tax" and not row.ok for row in rows.values())
    assert "could not be read: HTTP 404" in (
        rows["_schedule: Fluvius day hours no longer match"].detail
    )
    assert "[0, 1, 2, 3, 4, 5, 6, 12, 13" in (
        rows["_schedule: ORES off-peak hours no longer match"].detail
    )


def test_a_page_the_runner_could_not_reach_passes(monkeypatch: Any) -> None:
    """The 2026-10-19 run: the runner's DNS failed on www.fluvius.be. A fetch
    that heals on its own passes both Fluvius rows; the ORES pages are still
    held against the code."""
    pages = _served_pages()
    del pages[lc._FLUVIUS_HOURS_URL]
    dns = (
        f"network error fetching {lc._FLUVIUS_HOURS_URL}: Cannot connect to host "
        "www.fluvius.be:443 ssl:default [DNS server returned general failure]"
    )
    _schedule_pages(monkeypatch, pages, {lc._FLUVIUS_HOURS_URL: dns})
    asyncio.run(lc._check_dso_schedules(None, date(2026, 10, 19)))
    assert sorted(check.label for check in lc.CHECKS) == [
        "_schedule: Fluvius day hours no longer match",
        "_schedule: Fluvius early day hours no longer match",
    ]
    assert all(check.ok and dns in check.detail for check in lc.CHECKS)


def test_a_page_of_stray_brackets_costs_its_length(monkeypatch: Any) -> None:
    """An operator's page is read through the integration's tag stripper. The
    pattern the live check kept of its own read each "<" with no ">" after it
    to the end of the page."""
    from custom_components.be_electricity_prices.providers._markup import strip_tags

    monkeypatch.setattr(lc, "_strip_tags", strip_tags, raising=False)
    started = time.perf_counter()
    assert lc._page_text("<" * 100_000) == "<" * 100_000
    assert time.perf_counter() - started < 2.0


def test_a_page_of_unclosed_scripts_costs_its_length(monkeypatch: Any) -> None:
    """A script block with no closing tag after it stays as it is, as the
    pattern the live check used left it, and a closed block after it still
    goes. That pattern read to the end of the page again from every unclosed
    opening: 200,000 characters of them."""
    from custom_components.be_electricity_prices.providers._markup import strip_tags

    monkeypatch.setattr(lc, "_strip_tags", strip_tags, raising=False)
    page = "<script " * 25_000 + "<style>hidden</style>shown"
    started = time.perf_counter()
    assert lc._page_text(page) == " ".join(["<script"] * 25_000 + ["shown"])
    assert time.perf_counter() - started < 2.0


def test_an_archive_row_holding_another_months_card_is_reported(
    tmp_path: Path,
) -> None:
    """The replay of 3 November 2026 put November's cards into four October
    rows of the card archive (issue #156). A live row is filed under the
    month its card names, so one naming another month is reported, a row
    with no mark being a live one. A row mirrored from a supplier's archive
    answers for its month whatever its title says, as Ecopower's dynamic card
    does across months, and a title naming no month says nothing. Nor does a
    card with no end date naming an earlier month, which the archive files
    under each month it was seen in force in as well, known by that shape as
    in the gas archive, whoever the supplier: an Ecopower card filed under
    the month after it would pass too. One with an end date is reported."""

    def row(path: str, label: str, via: str | None = None, **extra: Any) -> None:
        target = tmp_path / "cards" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "publication_label": label,
            "valid_until": None,
            **({"_via": via} if via else {}),
            **extra,
        }
        target.write_text(json.dumps(data), encoding="utf-8")

    row("elegant/elegant_flex/flanders/2026-10.json", "november 2026", "live")
    row("elegant/elegant_flex/flanders/2026-11.json", "november 2026", "live")
    row("acme/acme_fix/flanders/2026-10.json", "november 2026")
    row("ecopower/ecopower_dbs/flanders/2025-02.json", "2025-01", "archive")
    row("social/social_engie/flanders/2026-10.json", "Q4 2026", "live")
    row("bolt/bolt_variable/flanders/2026-07.json", "Juin 2026", "live")
    row("ecopower/ecopower_burgerstroom/flanders/2026-12.json", "2026-11", "live")
    row(
        "bolt/bolt_fix/flanders/2026-07.json",
        "juin 2026",
        None,
        valid_until="2026-06-30",
    )
    lc._check_archive_row_months(tmp_path)
    assert sorted(c.label for c in lc.CHECKS if not c.ok) == [
        "_archive: acme/acme_fix/flanders/2026-10 holds its month's card",
        "_archive: bolt/bolt_fix/flanders/2026-07 holds its month's card",
        "_archive: elegant/elegant_flex/flanders/2026-10 holds its month's card",
    ]
    assert all(c.kind == "extractor" for c in lc.CHECKS)
    lc.CHECKS.clear()
    for name in ("elegant/elegant_flex", "acme/acme_fix"):
        (tmp_path / "cards" / name / "flanders" / "2026-10.json").unlink()
    (tmp_path / "cards/bolt/bolt_fix/flanders/2026-07.json").unlink()
    lc._check_archive_row_months(tmp_path)
    assert [(c.ok, c.label) for c in lc.CHECKS] == [
        (True, "_archive: every live row holds its month's card")
    ]


def test_a_card_seen_in_force_after_its_month_votes_for_its_own_month(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A copy the archive filed for a card seen in force after the month it
    names is no card published for its month. Counted, two December cards
    still current on 5 January moved the comparison to January, where they
    stated December's VAT rate against the one January card out."""
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {c: SimpleNamespace(professional=False) for c in ("a_var", "b_var", "c_var")},
    )

    def row(path: str, label: str, rate: float) -> None:
        target = tmp_path / "cards" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "publication_label": label,
            "valid_until": None,
            "taxes": {"card_vat_rate": rate},
        }
        target.write_text(json.dumps(data), encoding="utf-8")

    for supplier in ("a", "b", "c"):
        row(f"{supplier}/{supplier}_var/flanders/2026-12.json", "december 2026", 0.06)
    row("a/a_var/flanders/2027-01.json", "januari 2027", 0.21)
    for supplier in ("b", "c"):
        row(f"{supplier}/{supplier}_var/flanders/2027-01.json", "december 2026", 0.06)
    today = date(2027, 1, 5)
    every = sorted(tmp_path.glob("cards/*/*/*/????-??.json"))
    rows = lc.card_rows(tmp_path, "cards/*/*/*/????-??.json")
    assert lc._consensus_month(every, today) == "2027-01"
    assert lc._consensus_month(rows, today) == "2026-12"
    lc._check_vat_consensus(tmp_path, today=today)
    assert [c for c in lc.CHECKS if not c.ok] == []


_SPOT_SCALE = (
    "spot/scale: the keyless day-ahead is on the scale of the cards' settled index"
)
# October 2026's plain mean of the Belgian day-ahead, from energy-charts.
_OCTOBER_2026_MEAN = 0.17419


def _settled_row(
    root: Path, path: str, energy: float, injection: float | None = None
) -> None:
    target = root / "cards" / path
    target.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {"energy": {"index_realised": energy}}
    if injection is not None:
        data["injection"] = {"index_realised": injection}
    target.write_text(json.dumps(data), encoding="utf-8")


def _keyless(value: float | None, hours: int = 745) -> Any:
    """A keyless client answering every hour of the window at ``value``, or
    raising when it is None; ``hours`` cuts the answer short."""

    class _Client:
        def __init__(self, _session: Any) -> None:
            pass

        async def fetch_day_ahead(
            self, start: datetime, end: datetime
        ) -> dict[datetime, float]:
            if value is None:
                raise RuntimeError("down")
            slots = int((end - start).total_seconds() // 3600)
            return {start + timedelta(hours=n): value for n in range(min(slots, hours))}

    return _Client


def _settle_october(root: Path) -> None:
    # The values the archive's October 2026 rows settle at: Aspiravi on the
    # plain mean, Engie's Easy on its forward price, Ecopower on the RLP one,
    # and an SPP feed-in leg well below the plain mean, which is not held.
    _settled_row(root, "aspiravi/aspiravi_variabel/flanders/2026-10.json", 0.17419)
    _settled_row(root, "engie/engie_easy_variable/flanders/2026-10.json", 0.1744)
    _settled_row(
        root, "ecopower/ecopower_dbs/flanders/2026-10.json", 0.18183624, 0.14152081
    )


async def test_the_keyless_day_ahead_is_held_to_the_cards_settled_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source read a tenth of itself passed the publishable band, as
    Engie's gas index page did in c€/kWh in November 2026. October's
    settled values put it ten times off; one card misread is named alone."""
    _settle_october(tmp_path)
    monkeypatch.setattr(lc, "_SMARD_CLIENT", _keyless(None))
    today = date(2026, 11, 15)

    async def check(mean: float) -> lc.Check:
        lc.CHECKS.clear()
        monkeypatch.setattr(lc, "_ENERGY_CHARTS_CLIENT", _keyless(mean))
        await lc._check_spot_scale(None, tmp_path, today)
        (row,) = lc.CHECKS
        assert row.label == _SPOT_SCALE
        return row

    assert (await check(_OCTOBER_2026_MEAN)).ok
    tenth = await check(_OCTOBER_2026_MEAN / 10)
    assert not tenth.ok
    assert tenth.detail.startswith(
        "2026-10 averages 17.42 EUR/MWh on the keyless day-ahead, and 3 of 3 cards"
    )
    _settled_row(tmp_path, "engie/engie_easy_variable/flanders/2026-10.json", 1.744)
    misread = await check(_OCTOBER_2026_MEAN)
    assert not misread.ok
    assert misread.detail.endswith(
        "1 of 3 cards settle the month off its scale: "
        "engie/engie_easy_variable/flanders at 1744.00 EUR/MWh"
    )


async def test_the_spot_scale_falls_back_to_smard_and_to_the_month_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """energy-charts down or short of the month leaves it to SMARD; both
    failing is reported. Early in a month the closed one is not settled yet
    and the month before it is held instead; nothing settled, nothing to
    say."""
    today = date(2026, 11, 15)

    async def run(when: date = today) -> list[lc.Check]:
        lc.CHECKS.clear()
        await lc._check_spot_scale(None, tmp_path, when)
        return list(lc.CHECKS)

    assert await run() == []
    _settle_october(tmp_path)
    monkeypatch.setattr(
        lc, "_ENERGY_CHARTS_CLIENT", _keyless(_OCTOBER_2026_MEAN, hours=600)
    )
    monkeypatch.setattr(lc, "_SMARD_CLIENT", _keyless(_OCTOBER_2026_MEAN))
    assert [c.ok for c in await run()] == [True]
    monkeypatch.setattr(lc, "_SMARD_CLIENT", _keyless(None))
    (down,) = await run()
    assert not down.ok
    assert down.detail == (
        "energy-charts: 600 of 745 hours of 2026-10; SMARD: RuntimeError: down"
    )
    # On 3 December November is not settled yet: October is held.
    monkeypatch.setattr(lc, "_ENERGY_CHARTS_CLIENT", _keyless(_OCTOBER_2026_MEAN))
    assert [c.ok for c in await run(date(2026, 12, 3))] == [True]
    assert await run(date(2027, 1, 3)) == []
