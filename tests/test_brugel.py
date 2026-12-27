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

"""Brugel's published Sibelga power term, and the card it completes."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import brugel, snapshot_resolve
from custom_components.be_electricity_prices.const import DSO_SIBELGA
from custom_components.be_electricity_prices.providers._resolve import (
    resolve_brussels_power_term,
)
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    ExtractorError,
    TaxOverlay,
)
from tests import FakeBody, make_entry, make_snapshot

# Brugel's final 2026 sheet as published at its address for 2026.
_SHEET_2026 = (Path(__file__).parent / "fixtures" / "brugel_elec_2026.pdf").read_bytes()

# The two rows as the 2026 sheet prints them, under "1.2. Sans mesure de
# pointe", which is the block a residential connection is billed on. The dashes
# are the MT columns a household has none of, and the figure repeats once per
# BT column.
_SHEET = (
    "Grille tarifaire - Electricité\n"
    "Distribution Électricité Année 2026\n"
    "prix hors TVA\n"
    "1.2. Sans mesure de pointe (**)\n"
    "Puissance mise à disposition inférieure ou égale à 13 kVA EUR / an (°)"
    " - - - 47,24 47,24\n"
    "EUR / jour - - - 0,1294270 0,1294270\n"
    "Puissance mise à disposition supérieure à 13 kVA EUR / an (°)"
    " - - - 94,48 94,48\n"
    "EUR / jour - - - 0,2588540 0,2588540\n"
)


@pytest.fixture(autouse=True)
def _clear_brugel_cache() -> Iterator[None]:
    """The module caches per year for the life of the process.

    ``_locks`` belongs in this list as much as the two caches do, and more
    dangerously: an uncontended ``asyncio.Lock`` never binds an event loop, so
    one left behind is invisible until a test actually contends it, and the
    next test in the file then dies with "bound to a different event loop".
    The lock shipped without a test for exactly that reason, and the test it
    needs is the one that trips over it.
    """
    brugel._cache.clear()
    brugel._failed_at.clear()
    brugel._locks.clear()
    brugel._indicative.clear()
    brugel._network.clear()
    yield
    brugel._cache.clear()
    brugel._failed_at.clear()
    brugel._locks.clear()
    brugel._indicative.clear()
    brugel._network.clear()


def test_the_power_term_is_read_off_the_published_sheet() -> None:
    """47,24 and 94,48 EUR/year, excluding VAT, for 2026."""
    assert brugel._parse(_SHEET) == (pytest.approx(47.24), pytest.approx(94.48))


# A sheet a host could serve instead: each row's label followed on its line by
# 100,000 digits and no decimal comma, which was read again from every digit
# before the row failed, or a line of the label over and over (130,000), read
# to its end again from each.
@pytest.mark.parametrize(
    "crafted",
    [
        pytest.param(
            "Puissance mise à disposition inférieure ou égale à 13 kVA "
            + "1" * 100_000
            + "\nPuissance mise à disposition supérieure à 13 kVA "
            + "1" * 100_000
            + "\n",
            id="digits",
        ),
        pytest.param(
            "Puissance mise à disposition inférieure ou égale à 13 kVA " * 2_200,
            id="labels",
        ),
    ],
)
def test_a_crafted_sheet_is_read_in_time_linear_in_its_length(crafted: str) -> None:
    started = time.perf_counter()
    assert brugel._parse(crafted) is None
    assert time.perf_counter() - started < 2.0


def test_the_per_day_figure_beside_it_is_not_mistaken_for_the_term() -> None:
    """Each row is followed by the same charge per DAY, three orders of
    magnitude smaller. Anchoring on the label alone and taking the first
    number on the block would read 0,1294270 as an annual term."""
    assert brugel._parse(_SHEET) != (
        pytest.approx(0.1294270),
        pytest.approx(0.2588540),
    )
    # Against the real sheet the anchors do the work, so the SIZE bound was
    # only ever detectable together with a broken anchor: `None` satisfies
    # the assertion above too. Drive _parse on rows that match and carry the
    # wrong magnitude, which is the bound on its own.
    assert brugel._parse(_row_sheet("0,1294270", "0,2588540")) is None
    assert brugel._parse(_row_sheet("472,40", "944,80")) is None
    assert brugel._parse(_row_sheet("47,24", "94,48")) == (
        pytest.approx(47.24),
        pytest.approx(94.48),
    )


def _row_sheet(low: str, high: str) -> str:
    """The two rows the parser anchors on, carrying whatever figures a test
    wants to put past the anchors."""
    return (
        f"Puissance mise à disposition inférieure ou égale à 13 kVA {low}\n"
        f"Puissance mise à disposition supérieure à 13 kVA {high}\n"
    )


# The 2025 to 2027 grid as it reads: its first page prints label and figures
# on one line like the yearly sheet, the later pages print the labels and then
# the figures on rows of their own, each annual term followed by its per-day
# figure. Abridged from the published file.
_GRID_LABELS = (
    "1.2. Sans mesure de pointe (**)\n"
    "Puissance mise à disposition inférieure ou égale à 13 kVA EUR / an (°)\n"
    "EUR / jour\n"
    "Puissance mise à disposition supérieure à 13 kVA EUR / an (°)\n"
    "EUR / jour\n"
)
_GRID = (
    "Grille tarifaire - Electricité\n"
    "Distribution Électricité Année 2025\n"
    "Puissance mise à disposition inférieure ou égale à 13 kVA EUR / an (°)"
    " - - - 41,41 41,41\n"
    "EUR / jour - - - 0,1134521 0,1134521\n"
    "Puissance mise à disposition supérieure à 13 kVA EUR / an (°)"
    " - - - 82,83 82,83\n"
    "EUR / jour - - - 0,2269315 0,2269315\n"
    + _GRID_LABELS
    + "Grille tarifaire - Electricité\n"
    "Année 2026\n"
    "59,98 29,99 66,87 - -\n"
    "- - - 47,24 47,24\n"
    "- - - 0,1294270 0,1294270\n"
    "- - - 94,48 94,48\n"
    "- - - 0,2588540 0,2588540\n"
    "- - - 0,0572329 0,0572329\n" + _GRID_LABELS + "Grille tarifaire - Electricité\n"
    "Année 2027\n"
    "60,80 30,40 68,42 - -\n"
    "- - - 53,22 53,22\n"
    "- - - 0,1457997 0,1457997\n"
    "- - - 106,43 106,43\n"
    "- - - 0,2915994 0,2915994\n"
    "- - - 0,0588215 0,0588215\n"
)


def test_the_grid_is_read_on_the_page_of_the_year_asked() -> None:
    """Read whole, the grid gave its first page, 2025's figures, whatever year
    was asked, which would have billed 2027 on 2025's term."""
    assert brugel._parse(_GRID) == (pytest.approx(41.41), pytest.approx(82.83))
    assert brugel._parse_grid(_GRID, 2025) == (41.41, 82.83)
    assert brugel._parse_grid(_GRID, 2026) == (47.24, 94.48)
    assert brugel._parse_grid(_GRID, 2027) == (53.22, 106.43)
    assert brugel._parse_grid(_GRID, 2028) is None
    # The per-day rows have to match the annual ones, or nothing is taken.
    shifted = _GRID.replace("- - - 0,1457997 0,1457997\n", "")
    assert brugel._parse_grid(shifted, 2027) is None


async def test_without_the_final_sheet_the_indicative_figure_is_billed(
    freezer: Any,
) -> None:
    """Brugel has published no final 2027 sheet. The grid's 2027 page is
    billed meanwhile and flagged as indicative, and the final sheet replaces it
    once it is served."""
    freezer.move_to("2027-01-05 12:00:00+01:00")
    served: dict[str, str | None] = {"final": None}
    asked: list[str] = []

    async def _pdf(_session: object, url: str) -> str | None:
        asked.append(url)
        if url == brugel._GRID_URL:
            return _GRID
        return served["final"]

    with patch.object(brugel, "_read_pdf", _pdf):
        got = await brugel.ensure_power_term(cast(Any, None), 2027)
        assert got == (53.22, 106.43)
        assert brugel.power_term_is_indicative(2027)
        assert brugel.cached_power_term(2027) == (53.22, 106.43)
        assert asked[0] == brugel._sheet_urls(2027)[0], "final first"

        # Within the back-off nothing is downloaded and the figure holds.
        asked.clear()
        assert await brugel.ensure_power_term(cast(Any, None), 2027) == (
            53.22,
            106.43,
        )
        assert asked == []

        # The final sheet appears: it wins at the next attempt.
        served["final"] = _SHEET.replace("47,24", "53,10").replace("94,48", "106,20")
        freezer.move_to("2027-01-05 19:00:00+01:00")
        assert await brugel.ensure_power_term(cast(Any, None), 2027) == (
            53.10,
            106.20,
        )
        assert not brugel.power_term_is_indicative(2027)

    # A year the grid does not cover still yields nothing.
    served["final"] = None
    with patch.object(brugel, "_read_pdf", _pdf):
        assert await brugel.ensure_power_term(cast(Any, None), 2028) is None


def test_a_sheet_that_cannot_be_read_yields_nothing() -> None:
    """Never a guess: the caller then bills what it billed before."""
    assert brugel._parse("no tariff table here") is None
    assert brugel._parse("Puissance mise à disposition inférieure") is None
    # A pair the wrong way round is two columns read out of order.
    assert (
        brugel._parse(
            "Puissance mise à disposition inférieure ou égale à 13 kVA 94,48\n"
            "Puissance mise à disposition supérieure à 13 kVA 47,24\n"
        )
        is None
    )


def _brussels_card(*, fixed_term: float, vat_rate: float, above: float | None = None):
    return make_snapshot(
        dsos={
            DSO_SIBELGA: DsoOverlay(
                distribution_single=0.0996,
                transport=0.0227,
                data_management_per_year=fixed_term,
                brussels_power_term_above_13kva=above,
            )
        },
        taxes=TaxOverlay(
            federal_excise=0.05, energy_contribution=0.0, vat_rate=vat_rate
        ),
    )


def test_a_card_printing_only_the_metering_half_is_completed() -> None:
    """Bolt prints 14,73 where Engie, Mega, TotalEnergies and EnergyVision
    print the 64,80 sum and a 114,88 band above 13 kVA. The household pays
    Sibelga either way, so the entry was about 50 EUR a year short."""
    out = resolve_brussels_power_term(
        _brussels_card(fixed_term=14.73, vat_rate=0.0), terms=(47.24, 94.48)
    )
    overlay = out.dsos[DSO_SIBELGA]
    # The published figures are ex-VAT and a residential card is VAT-inclusive.
    assert overlay.data_management_per_year == pytest.approx(64.80, abs=0.01)
    assert overlay.brussels_power_term_above_13kva == pytest.approx(114.88, abs=0.01)


def test_a_professional_card_takes_the_figures_on_its_own_basis() -> None:
    """A professional card prints excluding VAT, which is what Brugel
    publishes, so nothing is grossed: 13,90 + 47,24 is the 61,14 its peers
    print."""
    out = resolve_brussels_power_term(
        _brussels_card(fixed_term=13.90, vat_rate=0.21), terms=(47.24, 94.48)
    )
    overlay = out.dsos[DSO_SIBELGA]
    assert overlay.data_management_per_year == pytest.approx(61.14, abs=0.01)
    assert overlay.brussels_power_term_above_13kva == pytest.approx(108.38, abs=0.01)


def test_a_card_that_already_carries_the_term_is_left_alone() -> None:
    """Both signals have to agree, so a complete card is untouched and the
    workaround retires itself if Bolt completes its row."""
    complete = _brussels_card(fixed_term=64.80, vat_rate=0.0, above=114.88)
    assert resolve_brussels_power_term(complete, terms=(47.24, 94.48)) is complete

    # No band above 13 kVA, but a fixed term already larger than the power
    # part alone: it cannot be the metering half by itself.
    summed = _brussels_card(fixed_term=64.80, vat_rate=0.0)
    out = resolve_brussels_power_term(summed, terms=(47.24, 94.48))
    assert out.dsos[DSO_SIBELGA].data_management_per_year == pytest.approx(64.80)


def test_without_the_sheet_the_card_bills_exactly_as_before() -> None:
    """Before the sheet is fetched, and if Brugel cannot be read at all."""
    card = _brussels_card(fixed_term=14.73, vat_rate=0.0)
    assert resolve_brussels_power_term(card, terms=None) is card
    assert brugel.cached_power_term(2026) is None


class _Response:
    """Whatever Brugel answered, as an async context manager."""

    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status = status
        self.content_length = None
        self.headers: dict[str, str] = {}
        self.content = FakeBody(body)

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_a: object) -> bool:
        return False


class _Session:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self._status = status
        self.calls = 0

    def get(self, *_a: object, **_k: object) -> _Response:
        self.calls += 1
        return _Response(self._body, self._status)


@pytest.mark.parametrize(
    ("label", "body"),
    [
        ("a maintenance page answered with 200", b"<html>maintenance</html>"),
        ("a truncated download", b"%PDF-1.7 truncated"),
        ("an empty body", b""),
    ],
)
async def test_a_body_that_is_not_a_sheet_never_raises(label: str, body: bytes) -> None:
    """The docstring promises this never raises, and it has to be true.

    The reader raises ExtractorError for a body that is not a PDF, and
    ExtractorError is not a ValueError: catching a tuple of the usual network
    errors let it escape ``ensure_power_term`` into the coordinator tick,
    whose only handler is for ``UpdateFailed``. One maintenance page from
    Brugel therefore took every entity on the device unavailable, and on a
    first refresh it became ConfigEntryNotReady and the entry never set up.
    """
    session = _Session(body)
    assert await brugel.ensure_power_term(session, 2026) is None, label  # type: ignore[arg-type]
    assert brugel.cached_power_term(2026) is None


async def test_a_failure_is_only_attempted_once() -> None:
    """The backoff used to sit below the raise, so it was never recorded and
    the next tick tried again: a blocked Brugel cost a download an hour
    forever."""
    session = _Session(b"<html>nope</html>")
    await brugel.ensure_power_term(session, 2026)  # type: ignore[arg-type]
    assert "sheet 2026" in brugel._failed_at
    after_first = session.calls
    assert after_first > 0

    await brugel.ensure_power_term(session, 2026)  # type: ignore[arg-type]
    assert session.calls == after_first, "the backoff did not hold"


async def test_a_good_sheet_is_fetched_once_and_kept() -> None:
    """A success is cached for the life of the process: the figure is annual."""
    session = _Session(_SHEET_2026)
    assert await brugel.ensure_power_term(session, 2026) == (  # type: ignore[arg-type]
        pytest.approx(47.24),
        pytest.approx(94.48),
    )
    after_first = session.calls
    assert await brugel.ensure_power_term(session, 2026) == (  # type: ignore[arg-type]
        pytest.approx(47.24),
        pytest.approx(94.48),
    )
    assert session.calls == after_first, "a cached year was fetched twice"


def test_the_sheet_is_fetched_before_the_card_is_resolved() -> None:
    """The resolver reads the cache synchronously and cannot await.

    ``_resolve_snapshot`` calls ``cached_power_term``, so the term has to
    already be there when ``_set_snapshot`` runs. Fetching afterwards left
    the card resolved without it for the whole tick that fetched it, 50,07
    EUR a year short on a Brussels Bolt entry, and the tick disagreed with
    the one after it, which is the shape of a bug nobody can reproduce.

    Held on the source rather than by driving a tick: the defect is an
    ordering one and nothing but the order can express it.
    """
    import inspect

    from custom_components.be_electricity_prices.coordinator import BePricesCoordinator

    body = inspect.getsource(BePricesCoordinator._update_body)
    published = inspect.getsource(BePricesCoordinator._ensure_published_rates)
    assert "_ensure_network_sheets(dt_util.now().year)" in published
    sheets = inspect.getsource(BePricesCoordinator._ensure_network_sheets)
    assert "ensure_power_term(" in sheets
    fetch = body.index("_ensure_published_rates()")
    resolve = body.index("_maybe_refresh_snapshot()")
    assert fetch < resolve, (
        "ensure_power_term must run before the snapshot is resolved, "
        "or the tick that fetched the card bills without the term"
    )
    # And the resolver really does read it synchronously, which is why.

    assert "cached_power_term(" in inspect.getsource(snapshot_resolve._resolve_snapshot)


async def test_one_request_per_year_and_no_search_for_the_link() -> None:
    """Brugel's theme page carries no PDF href, so searching it never worked.

    The fallback fetched the page on every cold start, matched nothing (it is
    rendered client side, and serves no link to curl or to a browser user
    agent either), and charged 71 KB to the one request the setup budget can
    least afford. One request per file name the sheet has been published
    under, and no more.
    """
    session = _Session(_SHEET_2026)
    assert await brugel.ensure_power_term(session, 2026) is not None  # type: ignore[arg-type]
    assert session.calls == 1, f"{session.calls} requests for one sheet"

    # And a miss costs one request per name, not those plus a search.
    missing = _Session(b"", status=404)
    assert await brugel.ensure_power_term(missing, 2031) is None  # type: ignore[arg-type]
    assert missing.calls == len(brugel._NAMES) == 2, (
        f"{missing.calls} requests for a sheet that is not there"
    )


async def test_a_backfill_fetches_the_term_for_every_year_it_prices() -> None:
    """``_resolve_snapshot`` asks the cache for the DELIVERY month's year.

    The coordinator tick only ever fetches the current one, so a run
    rebuilding rows in a finished year found nothing cached and priced those
    months without Sibelga's power term, while the live sensor beside them
    carried it. Sized by the window, so an ordinary year-to-date run still
    asks for one year.
    """
    import inspect

    from custom_components.be_electricity_prices import backfill, backfill_window

    source = inspect.getsource(backfill._build_context)
    sheets = inspect.getsource(backfill_window.ensure_year_sheets)
    assert "ensure_year_sheets(" in source
    assert "ensure_power_term(" in sheets, (
        "the backfill never fetches the term, so a past-year window prices "
        "Brussels rows without it"
    )
    # Every year the hours span, not today's.
    assert "for hour in hours" in source
    assert "REGION_BRUSSELS" in sheets, "fetched for every region, not just Brussels"


def _sheet_text() -> str:
    from custom_components.be_electricity_prices.providers._pdf_render import (
        extract_pdf_text,
    )

    return extract_pdf_text(_SHEET_2026)


def test_the_network_is_read_off_the_2026_sheet() -> None:
    """A connection without a peak meter, excluding VAT: each kWh rate with
    the five charges below the table, transport, and the metering term with
    each band's power term. With 6% VAT they are the 9,96 and 7,53 c/kWh and
    the 2,27 c/kWh every commercial Brussels card prints, and the 64,80 EUR a
    year Engie prints for the whole fixed charge."""
    terms = brugel._parse_network(_sheet_text())
    assert terms is not None
    charges = 0.0 + 0.0217516 + 0.0007664 + 0.0087329 + 0.0054389
    assert terms.day == pytest.approx(0.0572325 + charges)
    assert terms.night == pytest.approx(0.0343395 + charges)
    assert terms.transport == pytest.approx(0.0214403)
    assert terms.fixed_le13 == pytest.approx(13.90 + 47.24)
    assert terms.fixed_gt13 == pytest.approx(13.90 + 94.48)
    assert round(terms.day * 1.06, 4) == 0.0996
    assert round(terms.night * 1.06, 4) == 0.0753
    assert round(terms.transport * 1.06, 4) == 0.0227
    assert round(terms.fixed_le13 * 1.06, 1) == 64.8


def test_the_peak_metered_rows_are_not_mistaken_for_a_household_s() -> None:
    """The kWh rows above them carry the same labels and print the column a
    household is billed on as a dash, so their 0,0047539 is never taken."""
    text = _sheet_text()
    assert "heures pleines  Y = EUR / kWh HI 0,0047539" in text
    assert brugel._bt_figure(text, brugel._DAY_RE) == pytest.approx(0.0572325)


@pytest.mark.parametrize(
    "row", ["Redevance de voirie", "Tarifs de transport", "heures creuses"]
)
def test_a_sheet_missing_a_row_gives_no_network(row: str) -> None:
    """A row the sheet stops printing refuses the sheet: the entry keeps what
    it typed rather than billing a network short of a charge."""
    text = "\n".join(line for line in _sheet_text().splitlines() if row not in line)
    assert brugel._parse(text) is not None, "the power term still reads"
    assert brugel._parse_network(text) is None


async def test_the_network_comes_with_the_power_term_in_one_request() -> None:
    """Read off the text fetched for the power term, so no request of its
    own; a later year stands on it until its own sheet is read, an earlier
    one does not."""
    session = _Session(_SHEET_2026)
    assert await brugel.ensure_power_term(session, 2026) is not None  # type: ignore[arg-type]
    assert session.calls == 1
    held = brugel.cached_network_terms(2026)
    assert held is not None
    assert held.transport == pytest.approx(0.0214403)
    assert brugel.cached_network_terms(2027) == held
    assert brugel.cached_network_terms(2025) is None


async def test_the_live_check_reads_the_network_as_it_is_now() -> None:
    """``read_network_terms`` holds nothing, gives nothing for a sheet Brugel
    does not serve, and raises for a body that is not a PDF, where the
    integration logs, so the live check can tell a sheet gone from a reader
    that broke."""
    session = _Session(_SHEET_2026)
    terms = await brugel.read_network_terms(session, 2026)  # type: ignore[arg-type]
    assert terms == brugel._parse_network(_sheet_text())
    assert brugel.cached_network_terms(2026) is None
    missing = _Session(b"", status=404)
    assert await brugel.read_network_terms(missing, 2026) is None  # type: ignore[arg-type]
    page = _Session(b"<html>maintenance</html>")
    with pytest.raises(ExtractorError):
        await brugel.read_network_terms(page, 2026)  # type: ignore[arg-type]


# Brugel's final 2027 sheet, served on 2026-12-09 under a longer file name
# than 2026's.
_SHEET_2027 = (Path(__file__).parent / "fixtures" / "brugel_elec_2027.pdf").read_bytes()


class _ByName:
    """Brugel as it answers: each sheet at its own file name, 404 elsewhere,
    or a network error for every address."""

    def __init__(self, served: dict[str, bytes], *, down: bool = False) -> None:
        self._served = served
        self._down = down
        self.asked: list[str] = []

    def get(self, url: str, *_a: object, **_k: object) -> _Response:
        self.asked.append(url)
        if self._down:
            raise TimeoutError
        body = self._served.get(url.rsplit("/", 1)[-1])
        return _Response(b"", status=404) if body is None else _Response(body)


async def test_each_year_s_sheet_is_found_under_its_own_file_name() -> None:
    """The 2026 sheet is "Tarif-distribution-Elec-2026.pdf" and the 2027 one
    "Tarif-distribution-Electricite-2027.pdf". Asked only by the first name,
    2027 found no sheet: Brussels billed the indicative grid's 53,22 and a
    custom entry kept 2026's network."""
    session = _ByName(
        {
            "Tarif-distribution-Elec-2026.pdf": _SHEET_2026,
            "Tarif-distribution-Electricite-2027.pdf": _SHEET_2027,
        }
    )
    with patch.object(brugel, "_indicative_term", return_value=None):
        got = await brugel.ensure_power_term(session, 2027)  # type: ignore[arg-type]
        assert got == (pytest.approx(54.30), pytest.approx(108.59))
        assert not brugel.power_term_is_indicative(2027)
        assert await brugel.ensure_power_term(session, 2026) == (  # type: ignore[arg-type]
            pytest.approx(47.24),
            pytest.approx(94.48),
        )
    terms = brugel.own_network_terms(2027)
    assert terms is not None
    charges = 0.0 + 0.0208494 + 0.0006971 + 0.0090432 + 0.0054501
    assert terms.day == pytest.approx(0.0608892 + charges)
    assert terms.night == pytest.approx(0.0365335 + charges)
    assert terms.transport == pytest.approx(0.0239311)
    assert terms.fixed_le13 == pytest.approx(15.21 + 54.30)
    assert terms.fixed_gt13 == pytest.approx(15.21 + 108.59)
    assert await brugel.read_network_terms(session, 2027) == terms  # type: ignore[arg-type]
    assert brugel.own_network_terms(2026) is not None


async def test_a_brugel_that_does_not_answer_costs_one_request() -> None:
    """Only a "not served" moves on to the next name: a timeout at the first
    is not paid again at the second, on the multi-year grid or for the year
    before, inside the tick, on the setup budget."""
    session = _ByName({}, down=True)
    for year in (2027, 2026, 2027):
        assert await brugel.ensure_power_term(session, year) is None  # type: ignore[arg-type]
    assert len(session.asked) == 1
    with pytest.raises(TimeoutError):
        await brugel.read_network_terms(session, 2027)  # type: ignore[arg-type]
    assert len(session.asked) == 2


async def test_a_sheet_that_never_comes_leaves_the_grid_its_turn(
    freezer: Any,
) -> None:
    """A file that ran past the time allowed held every other back for as long
    as itself and was asked first again, so the grid's figure was never read."""
    freezer.move_to("2027-01-05 12:00:00+01:00")
    asked: list[str] = []

    async def _pdf(_session: object, url: str) -> str:
        asked.append(url)
        if url != brugel._GRID_URL:
            raise TimeoutError
        return _GRID

    session = cast(Any, None)
    with patch.object(brugel, "_read_pdf", _pdf):
        assert await brugel.ensure_power_term(session, 2027) is None
        assert asked == [brugel._sheet_urls(2027)[0]]
        freezer.tick(brugel._HOST_RETRY_S + 1)
        assert await brugel.ensure_power_term(session, 2027) == (53.22, 106.43)
        assert asked[1:] == [brugel._GRID_URL]
        assert brugel.power_term_is_indicative(2027)


async def test_the_indicative_grid_gives_no_network() -> None:
    """Without the final sheet the power term stands on the grid's figure,
    and the network on nothing: the entry keeps what it typed."""
    with patch.object(brugel, "_indicative_term", return_value=(48.0, 96.0)):
        missing = _Session(b"", status=404)
        assert await brugel.ensure_power_term(missing, 2027) == (48.0, 96.0)  # type: ignore[arg-type]
    assert brugel.cached_network_terms(2027) is None


def test_both_signals_have_to_agree_before_a_card_is_touched() -> None:
    """A card is completed only when it carries NEITHER half of the term.

    ``docs/providers/bolt.md`` says two signals have to agree, and they catch
    different cards: the band above 13 kVA says the card already prints the
    power part, and the size of the metering figure says the same thing for a
    card printing one combined number. Only Bolt's card fails both.

    The size guard was doing all the work on the archive, so the band signal
    could be removed with every test still green. This drives the one case
    that separates them: a band present beside a metering figure small enough
    for the size guard to wave through.
    """
    terms = (47.24, 94.48)
    banded = _brussels_card(fixed_term=14.73, vat_rate=0.0, above=112.04)
    assert resolve_brussels_power_term(banded, terms=terms) is banded

    # The same small figure with no band is Bolt's card, and is completed.
    bolt = _brussels_card(fixed_term=14.73, vat_rate=0.0)
    assert resolve_brussels_power_term(bolt, terms=terms) is not bolt


async def test_a_restart_does_not_bill_a_brussels_entry_without_the_term(
    hass: Any,
) -> None:
    """The cache is a module global, so it is empty after every restart.

    ``async_load_persistent`` resolves the stored card before the first refresh
    can fill it, which correctly leaves the term out, and the tick that does
    fetch it then keeps the card it already has without resolving anything.
    ``_reresolve_snapshot`` asked only whether the yearly volume had moved, so
    the term never arrived: 50,07 EUR a year short on a Brussels entry, and on
    one with no meter configured, never healed at all.
    """
    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
    from tests.harness import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "bolt",
            "contract": "bolt_fix",
            "region": "brussels",
            "dso": DSO_SIBELGA,
            "meter": "mono",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    # Boot: the card is resolved with the cache empty, as a restart does.
    brugel._cache.clear()
    card = _brussels_card(fixed_term=14.73, vat_rate=0.0)
    coord._set_snapshot(card)
    booted = coord._snapshot
    assert booted is not None
    assert coord._snapshot_power_term is None

    # Nothing has changed yet, so nothing is redone.
    coord._reresolve_snapshot()
    assert coord._snapshot is booted

    # The tick fetches the term. The volume has not moved, and before this the
    # card was left exactly as it booted.
    brugel._cache[dt_util.now().year] = (47.24, 94.48)
    coord._reresolve_snapshot()
    assert coord._snapshot is not booted
    assert coord._snapshot_power_term == (47.24, 94.48)
    # 14,73 metering alone while the cache was empty, then the 64,80 its peers
    # print once Brugel answers: 14,73 plus the 47,24 power term grossed to the
    # card's own VAT-inclusive basis. The 50,07 difference is the year's.
    assert booted.dsos[DSO_SIBELGA].data_management_per_year == pytest.approx(
        14.73, abs=0.01
    )
    assert coord._snapshot.dsos[DSO_SIBELGA].data_management_per_year == pytest.approx(
        64.80, abs=0.01
    )

    # And it settles: a second tick with the same term redoes nothing.
    again = coord._snapshot
    coord._reresolve_snapshot()
    assert coord._snapshot is again


async def test_a_brussels_entry_billing_without_the_term_says_so(hass: Any) -> None:
    """Four suppliers print Sibelga's fixed charge whole and Bolt prints the
    metering half alone, so the power part is completed from Brugel's sheet.
    When that sheet cannot be read the card is billed as printed, 50,07 EUR a
    year short, and the four sibling gaps all raise a Repairs card where this
    said nothing.

    The signal needs no threshold: a card carrying the power part prints the
    band above 13 kVA, and the resolver sets that band on any card it
    completes, so a resolved Brussels snapshot without one is billing short.
    Measured over the 349 archived Brussels rows: every supplier printing the
    sum prints the band on all of its rows, Bolt on none of its 44.
    """
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_brussels_power_term,
    )
    from tests.harness import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "bolt",
            "contract": "bolt_fix",
            "region": "brussels",
            "dso": DSO_SIBELGA,
            "meter": "mono",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"brussels_power_term_missing_{entry.entry_id}"
    registry = ir.async_get(hass)

    # This year's sheet cannot be read, and last year's is still in hand: the
    # metering figure can be recognised for what it is, and the entry is short.
    brugel._cache[dt_util.now().year - 1] = (46.10, 92.20)
    card = _brussels_card(fixed_term=14.73, vat_rate=0.0)
    coord._snapshot = resolve_brussels_power_term(card, terms=None)
    coord._sync_brussels_power_term_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    # Brugel answers: the term lands and the notice clears by itself.
    coord._snapshot = resolve_brussels_power_term(card, terms=(47.24, 94.48))
    coord._sync_brussels_power_term_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # A card that prints the whole charge never needed it and never says so.
    coord._snapshot = resolve_brussels_power_term(
        _brussels_card(fixed_term=64.80, vat_rate=0.0, above=114.88), terms=None
    )
    coord._sync_brussels_power_term_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # And the shape the band signal ALONE cannot see: one combined number, no
    # band. Correctly priced, and the first version of this card told it that
    # it was 50 EUR a year short. The resolver has always used two signals and
    # this now asks the same question it does.
    brugel._cache.clear()
    brugel._cache[dt_util.now().year] = (47.24, 94.48)
    coord._snapshot = resolve_brussels_power_term(
        _brussels_card(fixed_term=64.80, vat_rate=0.0), terms=None
    )
    coord._sync_brussels_power_term_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # With no term known for any year there is nothing to compare a metering
    # figure against, so it says nothing rather than guessing.
    brugel._cache.clear()
    coord._snapshot = resolve_brussels_power_term(
        _brussels_card(fixed_term=14.73, vat_rate=0.0), terms=None
    )
    coord._sync_brussels_power_term_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_an_indicative_power_term_is_disclosed(hass: Any, freezer: Any) -> None:
    """Billing on the grid's indicative figure is priced, but the household is
    told so until the final sheet is read, under the same issue id."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_brussels_power_term,
    )
    from tests.harness import MockConfigEntry

    freezer.move_to("2027-01-05 12:00:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "bolt",
            "contract": "bolt_fix",
            "region": "brussels",
            "dso": DSO_SIBELGA,
            "meter": "mono",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"brussels_power_term_missing_{entry.entry_id}"
    registry = ir.async_get(hass)

    card = _brussels_card(fixed_term=14.73, vat_rate=0.0)
    brugel._cache[2027] = (53.22, 106.43)
    brugel._indicative.add(2027)
    coord._snapshot_raw = card
    coord._snapshot = resolve_brussels_power_term(card, terms=(53.22, 106.43))
    coord._sync_brussels_power_term_issue()
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "brussels_power_term_indicative"

    # The final sheet lands: the notice clears.
    brugel._indicative.discard(2027)
    coord._sync_brussels_power_term_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # A card printing the whole charge is never told about it.
    brugel._indicative.add(2027)
    whole = _brussels_card(fixed_term=64.80, vat_rate=0.0, above=114.88)
    coord._snapshot_raw = whole
    coord._snapshot = whole
    coord._sync_brussels_power_term_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_an_ignored_power_term_notice_outlives_a_restart(
    hass: Any, freezer: Any
) -> None:
    """The figure is held in memory, so a restart starts without one. The
    notice was taken down until Brugel's sheet was read again and then came
    back as new to a household that had ignored it."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_brussels_power_term,
    )

    freezer.move_to("2027-01-05 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt", contract="bolt_fix", region="brussels", dso=DSO_SIBELGA
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    issue_id = f"brussels_power_term_missing_{entry.entry_id}"
    card = _brussels_card(fixed_term=14.73, vat_rate=0.0)
    brugel._cache[2027] = (53.22, 106.43)
    brugel._indicative.add(2027)
    coord._snapshot_raw = card
    coord._snapshot = resolve_brussels_power_term(card, terms=(53.22, 106.43))
    coord._sync_brussels_power_term_issue()
    ir.async_ignore_issue(hass, DOMAIN, issue_id, True)

    brugel._cache.clear()
    brugel._indicative.clear()
    coord._snapshot = card
    coord._sync_brussels_power_term_issue()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.dismissed_version is not None


async def test_the_power_term_notice_is_silent_outside_brussels(hass: Any) -> None:
    """Sibelga is Brussels only, so a Flemish or Walloon entry has no term to
    miss and raising there would be noise on most of the fleet."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
    from tests.harness import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "bolt",
            "contract": "bolt_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = _brussels_card(fixed_term=14.73, vat_rate=0.0)
    coord._sync_brussels_power_term_issue()
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"brussels_power_term_missing_{entry.entry_id}"
        )
        is None
    )


async def test_one_fetch_per_year_however_many_entries_ask() -> None:
    """Entries tick together and a backfill asks for several years at once, so
    without the lock a cold start opens the same download once per Brussels
    entry. The answer is identical either way; what it costs is the setup
    budget, where the sheet's 30 s ceiling is 10% of the 300 s HA allows.
    """
    calls: list[int] = []

    async def _slow_sheet(_session: object, year: int) -> str:
        calls.append(year)
        await asyncio.sleep(0.05)
        return _SHEET

    with patch.object(brugel, "_sheet_text", _slow_sheet):
        got = await asyncio.gather(
            *(brugel.ensure_power_term(cast(Any, None), 2026) for _ in range(4))
        )

    assert calls == [2026], "one download, however many entries asked"
    assert got == [(47.24, 94.48)] * 4, "and every caller gets the answer"

    # Asking again costs nothing at all: the answer is cached, so the lock is
    # never even reached.
    calls.clear()
    with patch.object(brugel, "_sheet_text", _slow_sheet):
        await brugel.ensure_power_term(cast(Any, None), 2026)
    assert calls == []

    # A different year is a different lock, so a backfill spanning two still
    # fetches both, concurrently.
    brugel._cache.clear()
    calls.clear()
    with patch.object(brugel, "_sheet_text", _slow_sheet):
        await asyncio.gather(
            brugel.ensure_power_term(cast(Any, None), 2026),
            brugel.ensure_power_term(cast(Any, None), 2026),
            brugel.ensure_power_term(cast(Any, None), 2027),
        )
    assert sorted(calls) == [2026, 2027]
