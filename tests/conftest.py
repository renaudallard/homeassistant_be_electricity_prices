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

"""Make the integration importable from tests without a Home Assistant install."""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.card_texts import RENDER_THREAD  # noqa: E402
from tests import FLUVIUS_CEILINGS  # noqa: E402


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    enable_custom_integrations: None,
) -> None:
    """Enable custom_components/ loading for every test that uses hass."""
    return


@pytest.fixture(autouse=True)
def _render_threads_wound_down() -> Iterator[None]:
    """A card render settles its awaited result from a daemon thread, which
    may still be winding down when the test ends: waited for here, before
    Home Assistant's check for threads a test left behind."""
    yield
    for thread in threading.enumerate():
        if thread.name == RENDER_THREAD:
            thread.join(timeout=10)


@pytest.fixture(autouse=True)
def _force_brussels_timezone(request: pytest.FixtureRequest) -> Iterator[None]:
    """Pin every test to Europe/Brussels.

    The pytest-homeassistant-custom-component ``hass`` fixture sets
    ``US/Pacific`` by default; for a Belgian-electricity integration
    that hides DST, off-peak window, and per-month archive bugs that
    would surface in production. Stays sync because pytest-asyncio's
    auto mode wraps an async autouse fixture in an asyncio.Runner that
    can't run while another fixture's loop is already up -- the sync
    branch then short-circuits cleanly for pure-helper tests that
    don't request ``hass``. The hass branch routes through the loop
    that ``hass`` itself owns; that loop is set up at fixture setup
    time but isn't running yet, so ``run_until_complete`` is safe.
    """
    if "hass" in request.fixturenames:
        hass: HomeAssistant = request.getfixturevalue("hass")
        hass.loop.run_until_complete(hass.config.async_set_time_zone("Europe/Brussels"))
        yield
        return
    orig = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Brussels"))
    try:
        yield
    finally:
        dt_util.set_default_time_zone(orig)


@pytest.fixture(autouse=True)
def _clear_energy_charts_cooldown() -> Iterator[None]:
    """Start every test with the keyless sources' module state clear: the
    rate-limit cooldown and the days shared across entries.

    The cooldown a 429 imposes is module state, because the limit it tracks is
    per client IP rather than per entry. Left standing it would leak out of the
    test that tripped it and make the next test's fallback refuse to fetch,
    which reads as an unrelated failure in whichever test happened to run next.
    """
    from custom_components.be_electricity_prices import api

    api._energy_charts_retry_at = None
    api._shared_days.clear()
    api._missed_days.clear()
    api._inflight.clear()
    try:
        yield
    finally:
        api._energy_charts_retry_at = None
        api._shared_days.clear()
        api._missed_days.clear()
        api._inflight.clear()


@pytest.fixture(autouse=True)
def _forget_read_daily_shapes() -> None:
    """Start every test with no meter judged read once a day. What the days
    before a window showed is kept for the day, keyed on the sensor names,
    and tests reuse the names and the frozen dates with other readings."""
    from custom_components.be_electricity_prices import meter_hourly

    meter_hourly._READ_DAILY_BEFORE.clear()


@pytest.fixture(autouse=True)
def _forget_logged_drops() -> None:
    """Start every test with no dropped meter energy logged: a day is warned
    about once in a run, and tests reuse the names and the days."""
    from custom_components.be_electricity_prices import meter_outages

    meter_outages._LOGGED.clear()


@pytest.fixture(autouse=True)
def _recorder_as_loaded() -> Iterator[None]:
    """Count Home Assistant's recorder as running, as it is in production.

    The tests read the meters through stubs on a Home Assistant that never
    loads the recorder, and without it the cost sensors stay unknown on
    purpose (``energy_meters.recorder_loaded``). A test of that case patches
    it back to False.
    """
    from custom_components.be_electricity_prices import energy_meters

    with patch.object(energy_meters, "recorder_loaded", lambda _hass: True):
        yield


@pytest.fixture
def quiet_recorder() -> Iterator[None]:
    """A recorder that answers, and holds nothing for the meters.

    The compare pages quote no year on a meter that could not be read, and a
    Home Assistant that never loads the recorder fails every read. For tests of
    those pages that stub the volumes above the recorder.
    """
    from custom_components.be_electricity_prices import energy_meters

    with patch.object(energy_meters, "_query_rows", AsyncMock(return_value=[])):
        yield


@pytest.fixture(autouse=True)
def _forget_rolled_back_mega_cards() -> None:
    """Mega keeps last month's professional cards read during a publication
    grace for the rest of it, keyed on the contract and month, and tests serve
    other text under the same keys."""
    from custom_components.be_electricity_prices.providers import mega

    mega._ROLLED_BACK.clear()


@pytest.fixture(autouse=True)
def _forget_heard_totalenergies_range() -> None:
    """TotalEnergies keeps what each card of its range said for an hour when
    settling a month, keyed on the contract, region and month read, and tests
    serve other cards under the same keys."""
    from custom_components.be_electricity_prices.providers import (
        _totalenergies_range,
    )

    _totalenergies_range._RANGE_HEARD.clear()


@pytest.fixture(autouse=True)
def _energyvision_index_holds_nothing() -> Iterator[None]:
    """EnergyVision's document index is read over the network and held for
    the process. Tests that are not about it get an index that holds
    nothing, so every card is the first version found by its name; a test
    about it patches the same name itself and its patch wins."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices.providers import (
        _energyvision_index,
    )

    _energyvision_index.forget()
    with patch.object(_energyvision_index, "index_files", AsyncMock(return_value={})):
        yield
    _energyvision_index.forget()


@pytest.fixture(autouse=True)
def _card_archive_holds_nothing() -> Iterator[None]:
    """The month cache asks the repository's card archive first for every
    closed month, over the network. Tests that are not about that tier get a
    branch that holds nothing, which is also what a fresh checkout sees; a
    test about the tier patches the same name itself and its patch wins."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import snapshot_months

    with patch.object(
        snapshot_months, "_archived_card_from_github", AsyncMock(return_value=None)
    ):
        yield


@pytest.fixture(autouse=True)
def _vat_table_holds_nothing() -> Iterator[None]:
    """The tick reads the card archive's VAT table over the network. Tests
    that are not about it see no table, so every month takes the constants,
    and whatever a test holds is gone before the next one."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import coordinator_tick, vat_rates

    with patch.object(coordinator_tick, "ensure_vat_rates", AsyncMock()):
        yield
    vat_rates._RESIDENTIAL.clear()
    vat_rates._STANDARD.clear()


@pytest.fixture(autouse=True)
def _law_table_holds_nothing() -> Iterator[None]:
    """The tick reads the card archive's law table over the network. Tests
    see no table, so every month is billed on the law as read and the rates
    typed beside it, and whatever a test holds is gone before the next one."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import coordinator_tick, law_archive

    law_archive._HELD.clear()
    law_archive._TABLE.fetched_at = None
    law_archive._TABLE.failed_at = None
    with patch.object(coordinator_tick, "ensure_law_archive", AsyncMock()):
        yield
    law_archive._HELD.clear()


@pytest.fixture(autouse=True)
def _network_table_holds_nothing() -> Iterator[None]:
    """The tick reads the card archive's network table over the network, for
    an entry taking its network from a sheet. Tests see no table, so a month
    the sheets do not cover keeps the figures typed, and whatever a test
    holds is gone before the next one."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import (
        coordinator_tick,
        network_archive,
    )

    network_archive._HELD.clear()
    network_archive._TABLE.fetched_at = None
    network_archive._TABLE.failed_at = None
    with patch.object(coordinator_tick, "ensure_network_archive", AsyncMock()):
        yield
    network_archive._HELD.clear()


@pytest.fixture(autouse=True)
def _fluvius_sheets_as_published() -> Iterator[None]:
    """The tick reads the VREG network ceiling off Fluvius's tariff sheets,
    and an analog meter's kWh rate off its area's. Tests see the figures the
    sheets print instead of the network, no analog rate unless a test holds
    one, and whatever a test holds is gone before the next one."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import (
        backfill_window,
        compare_household,
        contract_periods,
        coordinator_tick,
        fluvius,
        period_cards,
    )

    def _forget() -> None:
        fluvius._cache.clear()
        fluvius._failed_at.clear()
        fluvius._analog.clear()
        fluvius._analog_failed_at.clear()
        fluvius._area.clear()
        fluvius._area_failed_at.clear()
        fluvius._stored.clear()
        fluvius._stored_analog.clear()
        fluvius._stored_area.clear()
        fluvius._listing = None

    _forget()
    # Every sheet from 2023 to 2026 gives a 2,50 kW minimum peak.
    fluvius._cache.update(
        {
            year: fluvius.SheetTerms(ceiling, 2.5)
            for year, ceiling in FLUVIUS_CEILINGS.items()
        }
    )
    with (
        patch.object(coordinator_tick, "ensure_tariff_sheet", AsyncMock()),
        patch.object(backfill_window, "ensure_tariff_sheet", AsyncMock()),
        patch.object(coordinator_tick, "ensure_analog_surcharge", AsyncMock()),
        patch.object(backfill_window, "ensure_analog_surcharge", AsyncMock()),
        patch.object(contract_periods, "ensure_analog_surcharge", AsyncMock()),
        patch.object(coordinator_tick, "ensure_custom_network", AsyncMock()),
        patch.object(backfill_window, "ensure_custom_network", AsyncMock()),
        patch.object(contract_periods, "ensure_custom_network", AsyncMock()),
        patch.object(compare_household, "ensure_custom_network", AsyncMock()),
        patch.object(coordinator_tick, "ensure_delivery_year_sheet", AsyncMock()),
        patch.object(backfill_window, "ensure_delivery_year_sheet", AsyncMock()),
        patch.object(period_cards, "ensure_delivery_year_sheet", AsyncMock()),
        patch.object(compare_household, "ensure_delivery_year_sheet", AsyncMock()),
    ):
        yield
    _forget()


_JUSTEL_PAGE = ROOT / "tests" / "fixtures" / "justel_loi_programme_2004_fr.html"


@pytest.fixture(scope="session")
def excise_law_table() -> dict[str, tuple[tuple[date, float], ...]]:
    """Article 419 as Justel served it on 2026-10-09, parsed once."""
    from custom_components.be_electricity_prices import excise_law

    return excise_law.parse(_JUSTEL_PAGE.read_bytes().decode("iso-8859-1"))


@pytest.fixture(autouse=True)
def _excise_law_as_published(
    excise_law_table: dict[str, tuple[tuple[date, float], ...]],
) -> Iterator[None]:
    """The tick reads the excise law from Justel. Tests see the article as it
    was published instead of the network, and whatever a test holds is put
    back before the next one."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import coordinator_tick, excise_law

    excise_law._HELD.clear()
    excise_law._HELD.update(excise_law_table)
    with patch.object(coordinator_tick, "ensure_excise_law", AsyncMock()):
        yield
    excise_law._HELD.clear()
