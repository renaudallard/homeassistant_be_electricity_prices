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

"""A refresh whose caller goes away before it is done: an automation turned
off, reloaded or started over. And one its entry goes away under: settings
saved, a removal, a stop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import date, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import coordinator_tick
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.providers.base import CardNotReadableError
from custom_components.be_electricity_prices.repairs import RetryFetchFlow
from tests import make_entry, make_snapshot
from tests.harness import MockConfigEntry
from tests.test_fetch_pacing import _a_probed_entry

pytestmark = [
    pytest.mark.freeze_time("2026-11-06 09:00:00+01:00"),
    pytest.mark.parametrize("expected_lingering_timers", [True]),
]


class _SlowSite:
    """A supplier's probe that answers when told to, once told to hang."""

    def __init__(self) -> None:
        self.hang = False
        self.asked = asyncio.Event()
        self.answer = asyncio.Event()
        self.times = 0
        self.at_once = 0
        self.most_at_once = 0

    async def probe(self, *_args: Any) -> str:
        self.times += 1
        self.at_once += 1
        self.most_at_once = max(self.most_at_once, self.at_once)
        self.asked.set()
        try:
            if self.hang:
                await self.answer.wait()
        finally:
            self.at_once -= 1
        return "etag-1"


class _Home:
    """An entry whose next refresh is a full tick, its supplier slow to answer."""

    def __init__(self, entry: MockConfigEntry, site: _SlowSite, fetch: Any) -> None:
        self.entry = entry
        self.site = site
        self.fetch = fetch
        self.coordinator: BePricesCoordinator = entry.runtime_data


async def _past_the_hold(
    entry: MockConfigEntry, probe: AsyncMock, fetch: Any, freezer: Any
) -> _Home:
    site = _SlowSite()
    probe.side_effect = site.probe
    # Past the hold and short of the next slot, day and hourly tick: a timer
    # that comes due would do the work of the refresh asked for.
    freezer.tick(timedelta(minutes=16))
    site.hang = True
    return _Home(entry, site, fetch)


@pytest.fixture
async def home(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> AsyncIterator[_Home]:
    fetch = AsyncMock(return_value=make_snapshot())
    async with _a_probed_entry(hass, fetch) as (entry, probe):
        yield await _past_the_hold(entry, probe, fetch, freezer)


async def _cancel(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _all_done(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def _a_few_turns() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def _price(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_current_price"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


async def _update_entity(hass: HomeAssistant, coordinator: Any) -> None:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{coordinator.entry.entry_id}_current_price"
    )
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": entity_id}, blocking=True
    )


async def _refresh(_hass: HomeAssistant, coordinator: Any) -> None:
    await coordinator.async_refresh()


async def _repairs_retry(hass: HomeAssistant, coordinator: Any) -> Any:
    flow = RetryFetchFlow(coordinator.entry.entry_id)
    flow.hass = hass
    return await flow.async_step_confirm({})


type _Ask = Callable[[HomeAssistant, Any], Awaitable[Any]]


async def _asking(hass: HomeAssistant, ask: _Ask, coordinator: Any) -> Any:
    return await ask(hass, coordinator)


@pytest.mark.parametrize("ask", [_update_entity, _refresh, _repairs_retry])
async def test_a_refresh_ends_when_its_caller_is_cancelled(
    hass: HomeAssistant, home: _Home, ask: _Ask
) -> None:
    """Cancelled with its caller, it left the entry failed: every sensor was
    unavailable from its next state write to the next hourly tick."""
    coordinator = home.coordinator
    caller = hass.async_create_task(_asking(hass, ask, coordinator))
    await home.site.asked.wait()
    await _cancel(caller)
    coordinator.async_update_listeners()
    assert coordinator.last_update_success
    assert _price(hass, home.entry) != "unavailable"
    home.site.answer.set()
    await _all_done(hass)
    assert home.site.times == 1
    assert coordinator.last_update_success
    assert coordinator.fetch_held_for() == timedelta(minutes=15)
    assert coordinator._unsub_refresh is not None, "the next hourly tick is armed"


async def test_an_automation_starting_over_does_not_ask_each_time(
    hass: HomeAssistant, home: _Home
) -> None:
    """Each trigger cancels the update of the one before. Every one of them
    asked the supplier, and none was ever done."""
    for _ in range(10):
        caller = hass.async_create_task(_asking(hass, _refresh, home.coordinator))
        await _a_few_turns()
        await _cancel(caller)
    assert home.site.times == 1
    home.site.answer.set()
    await _all_done(hass)
    assert home.site.times == 1
    assert home.coordinator.last_update_success


async def test_the_next_refresh_waits_for_the_one_left_running(
    hass: HomeAssistant, home: _Home
) -> None:
    """The caller of the first gone, no lock holds it. The next ones wait for
    it all the same: the held one finds its work done, the forced one and the
    one a landed input asks for run after it."""
    coordinator, site = home.coordinator, home.site
    first = hass.async_create_task(coordinator.async_refresh())
    await site.asked.wait()
    await _cancel(first)
    second = hass.async_create_task(coordinator.async_refresh())
    await _a_few_turns()
    assert not second.done()
    after = hass.async_create_task(coordinator.async_request_refresh_after_tick())
    forced = hass.async_create_task(coordinator.async_force_refresh(wait=True))
    await _a_few_turns()
    assert not after.done() and not forced.done()
    assert site.times == 1
    site.answer.set()
    await asyncio.gather(second, after, forced)
    await _all_done(hass)
    assert site.most_at_once == 1
    assert site.times > 1
    assert coordinator.last_update_success


async def test_a_refresh_asked_for_after_the_tick_waits_for_one_left_running(
    hass: HomeAssistant, home: _Home
) -> None:
    """A past card that lands while the tick runs was not priced by it. Asked
    for at once, the refresh was one the running tick's end cancelled."""
    coordinator, site = home.coordinator, home.site
    first = hass.async_create_task(coordinator.async_refresh())
    await site.asked.wait()
    await _cancel(first)
    asked = AsyncMock()
    coordinator.async_request_reprice = asked  # type: ignore[method-assign]
    after = hass.async_create_task(coordinator.async_request_refresh_after_tick())
    await _a_few_turns()
    asked.assert_not_awaited()
    site.answer.set()
    await after
    asked.assert_awaited_once()


async def test_an_entry_with_nothing_to_publish_ends_its_refresh_too(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Set up on a card it cannot read, it has no data after its setup: the
    hourly tick that finds the archive's reading was put off each time."""
    fetch = AsyncMock(side_effect=CardNotReadableError("no text layer"))
    async with _a_probed_entry(hass, fetch) as (entry, probe):
        home = await _past_the_hold(entry, probe, fetch, freezer)
        assert home.coordinator.data is None
        fetch.side_effect = None
        fetch.return_value = make_snapshot()
        caller = hass.async_create_task(_asking(hass, _refresh, home.coordinator))
        await home.site.asked.wait()
        await _cancel(caller)
        home.site.answer.set()
        await _all_done(hass)
        assert home.coordinator.last_update_success
        assert _price(hass, entry) != "unavailable"


@pytest.mark.parametrize("late", [False, True])
async def test_settings_saved_during_a_retry_are_waited_for(
    hass: HomeAssistant, home: _Home, late: bool
) -> None:
    """The reload ends the retry's fetch. The flow makes it again on the entry
    as set up again: a setup that stands on the stored card fetches none, and
    a supplier still on an old card was answered as a fetch that failed."""
    old, site = home.coordinator, home.site
    old._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=9)
    assert old._snapshot_overdue()
    if late:
        home.fetch.return_value = make_snapshot(valid_until=date(2026, 10, 17))
    caller = hass.async_create_task(_asking(hass, _repairs_retry, old))
    await site.asked.wait()
    site.asked.clear()
    hass.config_entries.async_update_entry(
        home.entry, data={**home.entry.data, "annual_consumption_kwh": 4000.0}
    )
    await site.asked.wait()
    await _a_few_turns()
    assert home.entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    assert not caller.done()
    site.answer.set()
    result = await caller
    assert home.entry.state is ConfigEntryState.LOADED
    assert home.entry.runtime_data is not old
    if late:
        assert result["reason"] == "supplier_late"
    else:
        assert result["type"] is FlowResultType.CREATE_ENTRY
    await _all_done(hass)
    assert _price(hass, home.entry) != "unavailable"
    assert site.most_at_once == 1


@pytest.mark.parametrize("reload", [False, True])
async def test_a_retry_behind_a_tick_makes_its_own_fetch(
    hass: HomeAssistant, home: _Home, reload: bool
) -> None:
    """A tick still reading its meters, the one setup starts among them, made
    the fetch the retry had asked for, and the retry answered that the
    supplier could not be read."""
    old, site = home.coordinator, home.site
    old._snapshot_fetched_at = dt_util.utcnow() - timedelta(days=9)
    home.fetch.return_value = make_snapshot(valid_until=date(2026, 10, 17))
    site.hang = reload
    reading, go_on = asyncio.Event(), asyncio.Event()
    real = coordinator_tick.warm_meter_reads

    async def slow(*args: Any, **kwargs: Any) -> Any:
        reading.set()
        await go_on.wait()
        return await real(*args, **kwargs)

    with patch.object(coordinator_tick, "warm_meter_reads", slow):
        if reload:
            retry = hass.async_create_task(_asking(hass, _repairs_retry, old))
            await asyncio.wait_for(reading.wait(), None)
            hass.config_entries.async_update_entry(
                home.entry, data={**home.entry.data, "annual_consumption_kwh": 4000.0}
            )
            await _a_few_turns()
            site.answer.set()
        else:
            tick = hass.async_create_task(old.async_refresh())
            await reading.wait()
            retry = hass.async_create_task(_asking(hass, _repairs_retry, old))
        for _ in range(200):
            await asyncio.sleep(0)
        assert not retry.done()
        go_on.set()
        result = await retry
    assert result["reason"] == "supplier_late"
    if not reload:
        await tick
    await _all_done(hass)
    assert site.most_at_once == 1


@pytest.mark.parametrize("ask", [_refresh, _repairs_retry])
async def test_an_entry_removed_during_a_refresh_takes_it_along(
    hass: HomeAssistant, home: _Home, hass_storage: dict[str, Any], ask: _Ask
) -> None:
    """Nothing follows it either: the refresh waiting its turn starts none on
    the entry that is gone."""
    fetched = home.fetch.await_count
    caller = hass.async_create_task(_asking(hass, ask, home.coordinator))
    await home.site.asked.wait()
    waiting = hass.async_create_task(home.coordinator.async_refresh())
    await hass.config_entries.async_remove(home.entry.entry_id)
    result, _ = await asyncio.gather(caller, waiting)
    home.site.answer.set()
    await _all_done(hass)
    assert home.site.at_once == 0 and home.site.times == 1
    assert home.fetch.await_count == fetched
    assert f"{DOMAIN}_cache_{home.entry.entry_id}" not in hass_storage
    if ask is _repairs_retry:
        assert (result["type"], result["reason"]) == (
            FlowResultType.ABORT,
            "not_loaded",
        )


async def test_a_stop_ends_a_refresh_its_caller_left_running(
    hass: HomeAssistant, home: _Home
) -> None:
    caller = hass.async_create_task(home.coordinator.async_refresh())
    await home.site.asked.wait()
    await _cancel(caller)
    assert home.site.at_once == 1
    await hass.async_stop(force=True)
    assert home.site.at_once == 0 and home.site.times == 1


async def test_the_setup_takes_its_own_refresh_along(hass: HomeAssistant) -> None:
    """A setup cancelled on its way leaves no refresh running on an entry that
    is not set up."""
    async with _a_probed_entry(hass, AsyncMock(return_value=make_snapshot())) as (
        _entry,
        probe,
    ):
        site = _SlowSite()
        site.hang = True
        probe.side_effect = site.probe
        entry = make_entry(title="Second", contract="power_fix_two")
        entry.add_to_hass(hass)
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await site.asked.wait()
        setup.cancel()
        await asyncio.gather(setup, return_exceptions=True)
        assert site.at_once == 0
        assert entry.state is not ConfigEntryState.LOADED


async def test_the_setup_still_sees_why_its_refresh_failed(
    hass: HomeAssistant,
) -> None:
    """Raised in the refresh's own task, it is raised to the setup as before."""
    entry = make_entry(contract="power_fix_one")
    entry.add_to_hass(hass)
    with patch.object(
        BePricesCoordinator,
        "_async_update_data",
        AsyncMock(side_effect=ConfigEntryError("never again")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.reason == "never again"
