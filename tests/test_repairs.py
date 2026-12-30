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

"""The stale-card Repairs card's fix flow: fetch the card again, and close
the card only when that cleared it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.api import EntsoeError
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.markdown_text import escape_markdown
from custom_components.be_electricity_prices.providers._rates import DynamicRates
from custom_components.be_electricity_prices.providers.base import ExtractorError
from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
from tests import make_entry, make_snapshot, make_stub_extractor

_SNAPSHOT = "custom_components.be_electricity_prices.coordinator_snapshot"


def _stale_entry(hass: HomeAssistant) -> BePricesCoordinator:
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    coord._set_snapshot(make_snapshot())
    coord._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=10)
    coord._last_error = "HTTP 503 fetching https://card.test/x.pdf"
    coord._sync_stale_issue(coord._snapshot_overdue())
    return coord


@contextmanager
def _supplier(
    answer: object, archived: tuple[date, ArchivedCard, bool] | None = None
) -> Iterator[None]:
    """The supplier answers the card fetch with ``answer``, a card or an
    error, and the card archive with ``archived``."""

    async def _fetch(*_args: object, **_kwargs: object) -> object:
        if isinstance(answer, Exception):
            raise answer
        return answer

    with (
        patch(
            f"{_SNAPSHOT}.get_extractor", return_value=make_stub_extractor(fetch=_fetch)
        ),
        patch(f"{_SNAPSHOT}.newest_archived_card", AsyncMock(return_value=archived)),
    ):
        yield


@pytest.mark.parametrize("cured", [True, False])
async def test_fetching_again_closes_the_card_only_when_it_is_cleared(
    hass: HomeAssistant, cured: bool
) -> None:
    # The integration set up before its entry is added, so the entry's
    # coordinator is the one made here rather than one its setup would make.
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, DOMAIN, {})
    coord = _stale_entry(hass)
    issue_id = f"snapshot_stale_{coord.entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.is_fixable
    assert issue.data == {"entry_id": coord.entry.entry_id}

    manager = hass.data["repairs"]["flow_manager"]
    form = await manager.async_init(DOMAIN, data={"issue_id": issue_id})
    assert form["type"] is FlowResultType.FORM
    # The card's own wording, placeholders filled.
    assert form["description_placeholders"] is not None
    assert form["description_placeholders"]["days"] == "7"

    async def _refresh(*_args: object, wait: bool = False) -> None:
        assert wait
        if cured:
            coord._snapshot_fetched_at = dt_util.utcnow()

    with patch.object(coord, "async_force_refresh", AsyncMock(side_effect=_refresh)):
        done = await manager.async_configure(form["flow_id"], {})
    left = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if cured:
        assert done["type"] is FlowResultType.CREATE_ENTRY
        assert left is None
    else:
        # An abort leaves the Repairs card where it is.
        assert done["type"] is FlowResultType.ABORT
        assert done["reason"] == "still_stale"
        # Escaped for the markdown the reason is shown as.
        assert done["description_placeholders"] == {
            "last_error": escape_markdown("HTTP 503 fetching https://card.test/x.pdf")
        }
        assert left is not None


async def test_a_card_the_supplier_has_not_replaced_says_the_supplier_is_late(
    hass: HomeAssistant,
) -> None:
    """The supplier still serves a card whose period ended weeks ago: the
    fetch the flow asks for works and the card stays overdue by its
    period. The flow said the card "could not be refreshed", with "unknown"
    for the error, and now says the supplier has published none since."""
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, DOMAIN, {})
    coord = _stale_entry(hass)
    coord._set_snapshot(
        make_snapshot(valid_until=dt_util.now().date() - timedelta(days=20))
    )
    issue_id = f"snapshot_stale_{coord.entry.entry_id}"
    manager = hass.data["repairs"]["flow_manager"]
    form = await manager.async_init(DOMAIN, data={"issue_id": issue_id})

    late = make_snapshot(valid_until=dt_util.now().date() - timedelta(days=20))

    async def _body() -> None:
        await coord._maybe_refresh_snapshot()
        raise UpdateFailed("the rest of the tick")

    with _supplier(late), patch.object(coord, "_update_body", side_effect=_body):
        done = await manager.async_configure(form["flow_id"], {})
    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "supplier_late"
    assert done["description_placeholders"] == {"supplier": "Eneco"}
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_a_spot_outage_after_the_fetch_still_says_the_supplier_is_late(
    hass: HomeAssistant,
) -> None:
    """last_error holds whatever step of the tick failed last. Both day-ahead
    sources down after the card was fetched filled it, and the flow said the
    card still could not be refreshed, quoting ENTSO-E."""
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, DOMAIN, {})
    late = dt_util.now().date() - timedelta(days=20)
    coord = _stale_entry(hass)
    coord._set_snapshot(make_snapshot(valid_until=late))
    issue_id = f"snapshot_stale_{coord.entry.entry_id}"
    manager = hass.data["repairs"]["flow_manager"]
    form = await manager.async_init(DOMAIN, data={"issue_id": issue_id})
    dynamic = make_snapshot(
        energy=DynamicRates(factor=1.0, base=0.01), valid_until=late
    )
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    outage = EntsoeError("ENTSO-E: HTTP 503; fallback: energy-charts: HTTP 502")

    async def _body() -> None:
        # The card fetch works, then the spot step serves the cached curve.
        await coord._maybe_refresh_snapshot()
        with (
            patch.object(coord, "_fetch_spot_prices", AsyncMock(side_effect=outage)),
            patch.object(coord, "_fallback_spots", return_value={hour: 0.1}),
        ):
            await coord._tick_spot_prices(dynamic)
        raise UpdateFailed("the rest of the tick")

    with (
        _supplier(make_snapshot(valid_until=late)),
        patch.object(coord, "_update_body", side_effect=_body),
    ):
        done = await manager.async_configure(form["flow_id"], {})
    assert coord._last_error.startswith("ENTSO-E:")
    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "supplier_late"


async def test_a_tick_refused_after_the_fetch_still_says_the_supplier_is_late(
    hass: HomeAssistant,
) -> None:
    """A step after the card fetch that refuses to publish, the excise law
    gate here, has its message copied into last_error, which read as the
    fetch having failed."""
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, DOMAIN, {})
    coord = _stale_entry(hass)
    coord._set_snapshot(
        make_snapshot(valid_until=dt_util.now().date() - timedelta(days=20))
    )
    issue_id = f"snapshot_stale_{coord.entry.entry_id}"
    manager = hass.data["repairs"]["flow_manager"]
    form = await manager.async_init(DOMAIN, data={"issue_id": issue_id})

    late = make_snapshot(valid_until=dt_util.now().date() - timedelta(days=20))

    async def _body() -> None:
        await coord._maybe_refresh_snapshot()
        raise UpdateFailed(
            "the excise is not known yet: the law could not be read from Justel"
        )

    # The real refresh runs; only the rest of the tick body is stubbed.
    with _supplier(late), patch.object(coord, "_update_body", side_effect=_body):
        done = await manager.async_configure(form["flow_id"], {})
    assert coord._last_error.startswith("the excise is not known yet")
    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "supplier_late"


async def test_an_archived_card_after_a_failed_fetch_is_not_a_late_supplier(
    hass: HomeAssistant,
) -> None:
    """The card archive stands in a later card after the fetch failed, which
    moves the card's stamp although the supplier never answered. A check
    keyed on that stamp would read the still overdue card as a late
    supplier; the flow keys on whether the fetch itself worked, and reports
    the 503."""
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, DOMAIN, {})
    today = dt_util.now().date()
    coord = _stale_entry(hass)
    coord._set_snapshot(make_snapshot(valid_until=today - timedelta(days=45)))
    issue_id = f"snapshot_stale_{coord.entry.entry_id}"
    manager = hass.data["repairs"]["flow_manager"]
    form = await manager.async_init(DOMAIN, data={"issue_id": issue_id})
    month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    archived = ArchivedCard(
        snapshot=make_snapshot(valid_until=today - timedelta(days=15)),
        read_by_ocr=False,
    )
    error = ExtractorError("HTTP 503 fetching https://card.test/x.pdf")

    async def _body() -> None:
        await coord._maybe_refresh_snapshot()
        raise UpdateFailed("the rest of the tick")

    with (
        _supplier(error, (month, archived, False)),
        patch.object(coord, "_update_body", side_effect=_body),
    ):
        done = await manager.async_configure(form["flow_id"], {})
    # The archive's card stood in, stamped with the end of its month at most.
    assert coord._snapshot_fetched_at is not None
    assert coord._snapshot_fetched_at <= datetime(
        today.year, today.month, 1, tzinfo=UTC
    )
    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "still_stale"


async def test_an_entry_that_is_not_loaded_keeps_its_card(
    hass: HomeAssistant,
) -> None:
    """While setup is being retried the entry holds no coordinator, so there
    is nothing to fetch with. Finishing the flow anyway deleted the Repairs
    card with the tariff card still out of date."""
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, DOMAIN, {})
    coord = _stale_entry(hass)
    issue_id = f"snapshot_stale_{coord.entry.entry_id}"
    manager = hass.data["repairs"]["flow_manager"]
    form = await manager.async_init(DOMAIN, data={"issue_id": issue_id})
    del coord.entry.runtime_data

    done = await manager.async_configure(form["flow_id"], {})

    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "not_loaded"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_the_fix_flow_runs_the_real_refresh(hass: HomeAssistant) -> None:
    """End to end with only the update body stubbed, so the refresh the flow
    asks for goes through Home Assistant's own coordinator and debouncer."""
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, DOMAIN, {})
    coord = _stale_entry(hass)
    issue_id = f"snapshot_stale_{coord.entry.entry_id}"
    manager = hass.data["repairs"]["flow_manager"]
    form = await manager.async_init(DOMAIN, data={"issue_id": issue_id})
    update = AsyncMock(return_value=None)
    with patch.object(coord, "_async_update_data", update):
        done = await manager.async_configure(form["flow_id"], {})
    update.assert_awaited_once()
    # The stub fetched nothing, so the card is still overdue.
    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "still_stale"


async def test_a_forced_refresh_can_wait_for_its_tick(hass: HomeAssistant) -> None:
    """The fix flow reads the card after the fetch, so the refresh it asks
    for runs now rather than after the debouncer's cooldown, and after a
    tick still running. Only the update body is stubbed: Home Assistant's own
    async_refresh takes the debouncer lock, and taking it here as well raised
    "Debouncer lock is not re-entrant" on every call."""
    import asyncio

    coord = _stale_entry(hass)
    update = AsyncMock(return_value=None)
    with patch.object(coord, "_async_update_data", update):
        await coord.async_force_refresh(wait=True)
        assert update.await_count == 1
        # A tick holding the lock is waited for, not refused or dropped.
        release = asyncio.Event()

        async def tick() -> None:
            async with coord._debounced_refresh.async_lock():
                await release.wait()

        running = hass.async_create_task(tick())
        await asyncio.sleep(0)
        forced = hass.async_create_task(coord.async_force_refresh(wait=True))
        await asyncio.sleep(0)
        assert not forced.done()
        release.set()
        await running
        await forced
        assert update.await_count == 2
    assert coord._force_refresh
