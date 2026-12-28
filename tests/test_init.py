"""Entry-level setup: the current-year-cost unique_id migration and the
time listeners ``async_setup_entry`` registers."""

from __future__ import annotations

import asyncio
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    _migrate_bolt_dynamic_contract,
    _migrate_current_year_cost_unique_id,
    async_setup_entry,
)
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from tests import make_entry, make_snapshot


def _register(hass: HomeAssistant, entry: object, unique_id: str) -> str:
    registry = er.async_get(hass)
    return registry.async_get_or_create(
        "sensor",
        DOMAIN,
        unique_id,
        config_entry=entry,  # type: ignore[arg-type]
        suggested_object_id="eneco_yearly_cost",
    ).entity_id


def test_migrate_yearly_cost_renames_unique_id(hass: HomeAssistant) -> None:
    """The pre-0.5.2 ``yearly_cost`` entity is adopted under the new key,
    keeping its entity_id (and therefore its history and dashboard refs)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    entity_id = _register(hass, entry, f"{entry.entry_id}_yearly_cost")

    _migrate_current_year_cost_unique_id(hass, entry)

    registry = er.async_get(hass)
    # Same entity_id, new unique_id.
    assert registry.async_get(entity_id) is not None
    assert (
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_current_year_cost"
        )
        == entity_id
    )
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_yearly_cost")
        is None
    )


def test_migrate_yearly_cost_noop_when_absent(hass: HomeAssistant) -> None:
    """A fresh install (no legacy entity) migrates nothing."""
    entry = make_entry()
    entry.add_to_hass(hass)

    _migrate_current_year_cost_unique_id(hass, entry)

    registry = er.async_get(hass)
    assert (
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_current_year_cost"
        )
        is None
    )


def test_migrate_yearly_cost_skips_on_collision(hass: HomeAssistant) -> None:
    """When the new id already exists (the entry ran past the rename), the
    legacy orphan is left untouched rather than colliding with the live one."""
    entry = make_entry()
    entry.add_to_hass(hass)
    old_id = _register(hass, entry, f"{entry.entry_id}_yearly_cost")
    registry = er.async_get(hass)
    new_id = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_current_year_cost",
        config_entry=entry,  # type: ignore[arg-type]
    ).entity_id

    _migrate_current_year_cost_unique_id(hass, entry)

    # Both survive unchanged; no rename attempted onto the live id.
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_yearly_cost")
        == old_id
    )
    assert (
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_current_year_cost"
        )
        == new_id
    )


_MODULE = "custom_components.be_electricity_prices"


async def _setup_capturing_time_listeners(
    hass: HomeAssistant, **extra: Any
) -> tuple[list[tuple[dict[str, Any], Any]], AsyncMock]:
    """Run ``async_setup_entry`` with the network and platform work stubbed,
    capturing every ``async_track_time_change`` registration.

    ``async_request_refresh`` is stubbed on the coordinator INSTANCE rather
    than the class, so it stays stubbed after the patch context closes: the
    listeners are invoked by the tests, and letting the real refresh run there
    would reach for the network.
    """
    registered: list[tuple[dict[str, Any], Any]] = []

    def _capture(
        _hass: HomeAssistant,
        action: Any,
        hour: Any = None,
        minute: Any = None,
        second: Any = None,
    ) -> Any:
        registered.append(({"hour": hour, "minute": minute, "second": second}, action))
        return lambda: None

    async def _no_backfill(*_a: object, **_kw: object) -> None:
        return None

    entry = make_entry(**extra)
    entry.add_to_hass(hass)
    with (
        patch.object(BePricesCoordinator, "async_load_persistent", AsyncMock()),
        patch.object(
            BePricesCoordinator, "async_config_entry_first_refresh", AsyncMock()
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch(f"{_MODULE}.async_track_time_change", _capture),
        patch(f"{_MODULE}.backfill_if_missing", _no_backfill),
    ):
        assert await async_setup_entry(hass, entry) is True
    refresh = AsyncMock()
    entry.runtime_data.async_request_refresh = refresh  # type: ignore[method-assign]
    return registered, refresh


async def test_the_slot_push_follows_the_resolution_the_table_ends_up_with(
    hass: HomeAssistant,
) -> None:
    """The cadence was fixed once at setup from coordinator.data, which is
    None after a first refresh tolerated for an unreadable card. A
    quarter-hourly Ecofix entry set up that way was pushed hourly for as long
    as it lived, so once the archive's reading was adopted current_price sat
    on a stale quarter for up to 45 minutes. The push has to follow the
    resolution the table ends up with."""
    from custom_components.be_electricity_prices.const import RESOLUTION_QUARTER
    from custom_components.be_electricity_prices.coordinator_data import CoordinatorData

    registered: list[dict[str, Any]] = []
    cancelled: list[dict[str, Any]] = []

    def _capture(
        _hass: HomeAssistant,
        action: Any,
        hour: Any = None,
        minute: Any = None,
        second: Any = None,
    ) -> Any:
        spec = {"hour": hour, "minute": minute, "second": second}
        registered.append(spec)
        return lambda: cancelled.append(spec)

    async def _no_backfill(*_a: object, **_kw: object) -> None:
        return None

    entry = make_entry()
    entry.add_to_hass(hass)
    with (
        patch.object(BePricesCoordinator, "async_load_persistent", AsyncMock()),
        patch.object(
            BePricesCoordinator, "async_config_entry_first_refresh", AsyncMock()
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch(f"{_MODULE}.async_track_time_change", _capture),
        patch(f"{_MODULE}.backfill_if_missing", _no_backfill),
    ):
        assert await async_setup_entry(hass, entry) is True
        # No table yet, so the push is hourly, as before.
        slot = [r for r in registered if r["hour"] is None]
        assert [r["minute"] for r in slot] == [0]

        # The first tick that prices the entry does so on the 15-minute grid.
        entry.runtime_data.async_set_updated_data(
            CoordinatorData(hourly={}, resolution=RESOLUTION_QUARTER)
        )
        slot = [r for r in registered if r["hour"] is None]
        assert [r["minute"] for r in slot] == [0, [0, 15, 30, 45]]
        assert cancelled == [slot[0]]

        # A tick that keeps the grid registers nothing new.
        entry.runtime_data.async_set_updated_data(
            CoordinatorData(hourly={}, resolution=RESOLUTION_QUARTER)
        )
        assert len([r for r in registered if r["hour"] is None]) == 2


async def test_the_slot_push_follows_a_feed_in_credited_per_quarter_hour(
    hass: HomeAssistant,
) -> None:
    """A Bolt fixed card prices energy on an hourly table and credits the
    feed-in per quarter-hour. Pushed on the table's grid alone, the
    injection_price sensor was read again only at the hour and showed its
    first quarter for the whole of it."""
    from custom_components.be_electricity_prices.const import (
        RESOLUTION_HOURLY,
        RESOLUTION_QUARTER,
    )
    from custom_components.be_electricity_prices.coordinator_data import CoordinatorData

    registered: list[dict[str, Any]] = []

    def _capture(
        _hass: HomeAssistant,
        action: Any,
        hour: Any = None,
        minute: Any = None,
        second: Any = None,
    ) -> Any:
        registered.append({"hour": hour, "minute": minute, "second": second})
        return lambda: None

    async def _no_backfill(*_a: object, **_kw: object) -> None:
        return None

    entry = make_entry(solar_regime="injection")
    entry.add_to_hass(hass)
    with (
        patch.object(BePricesCoordinator, "async_load_persistent", AsyncMock()),
        patch.object(
            BePricesCoordinator, "async_config_entry_first_refresh", AsyncMock()
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch(f"{_MODULE}.async_track_time_change", _capture),
        patch(f"{_MODULE}.backfill_if_missing", _no_backfill),
    ):
        assert await async_setup_entry(hass, entry) is True
        entry.runtime_data.async_set_updated_data(
            CoordinatorData(
                hourly={},
                resolution=RESOLUTION_HOURLY,
                injection_resolution=RESOLUTION_QUARTER,
            )
        )
    slot = [r for r in registered if r["hour"] is None]
    assert slot[-1]["minute"] == [0, 15, 30, 45]


class _RankedAtMidnight:
    """An entry whose daily ranking falls at 00:00 on 1 January 2027, as the
    last tick of December left it. ``swept`` holds, for each sweep run, the
    household excise the entry's own card was resolved at."""

    def __init__(self, hass: HomeAssistant, ranking: Callable[[datetime], None]):
        self._ranking = ranking
        (self.entry,) = hass.config_entries.async_entries(DOMAIN)
        self.coordinator: BePricesCoordinator = self.entry.runtime_data
        # No timer is armed for the next hourly tick, which outlived the test.
        self.coordinator.update_interval = None
        self.listeners = len(self.coordinator._listeners)
        self.swept: list[float | None] = []

    async def tick(self, body: Callable[[], Awaitable[None]] | None = None) -> None:
        """A tick as far as the ranking goes: the card is asked for, which is
        ``body``, and resolved for the month it runs in."""

        async def update() -> Any:
            if body is not None:
                await body()
            self.coordinator._set_snapshot(make_snapshot())
            return MagicMock(resolution="hourly", injection_resolution="hourly")

        # Asked for as the midnight rebuild is, which MIN_FETCH_INTERVAL does
        # not hold.
        self.coordinator._tick_asked = True
        with patch.object(self.coordinator, "_update_body", update):
            await self.coordinator.async_refresh()

    async def ranked(self) -> list[float | None]:
        """What was swept, once the entry's tasks have had a turn."""
        for _ in range(10):
            await asyncio.sleep(0)
        return self.swept

    async def rank(self) -> list[float | None]:
        self._ranking(dt_util.now())
        return await self.ranked()

    async def _sweep(self, *_a: object) -> None:
        self.swept.append(self.coordinator._snapshot_excise[0])


@pytest.fixture
async def at_midnight(
    hass: HomeAssistant, freezer: Any
) -> AsyncIterator[_RankedAtMidnight]:
    freezer.move_to("2026-12-31 23:59:10+01:00")
    registered, _refresh = await _setup_capturing_time_listeners(
        hass, daily_compare=True
    )
    ranking = next(fn for _spec, fn in registered if fn.__name__ == "_daily_compare")
    midnight = _RankedAtMidnight(hass, ranking)
    await midnight.tick()
    freezer.move_to("2027-01-01 00:00:00+01:00")
    with patch(
        f"{_MODULE}.compare_sweep_flow.async_run_daily_compare", midnight._sweep
    ):
        yield midnight
    await midnight.entry._async_process_on_unload(hass)


# The household excise of December 2026 and of January 2027, EUR/kWh.
_DECEMBER, _JANUARY = 0.0422, 0.0392


async def test_the_daily_ranking_waits_for_the_day_s_first_tick(
    at_midnight: _RankedAtMidnight, freezer: Any
) -> None:
    """The midnight rebuild comes 15 to 59 seconds into the day and the
    ranking of one entry in 1408 before it: on 1 January it set the own row at
    December's excise beside every other contract at January's. A tick still
    asking for the card has not priced on it either."""
    assert await at_midnight.rank() == []
    freezer.move_to("2027-01-01 00:00:20+01:00")
    answered = asyncio.Event()

    async def slow() -> None:
        await answered.wait()

    tick = asyncio.ensure_future(at_midnight.tick(slow))
    assert await at_midnight.ranked() == []
    answered.set()
    await tick
    assert await at_midnight.ranked() == [_JANUARY]
    await at_midnight.tick()
    assert await at_midnight.ranked() == [_JANUARY]
    assert len(at_midnight.coordinator._listeners) == at_midnight.listeners


async def test_the_daily_ranking_waits_past_a_tick_that_failed(
    at_midnight: _RankedAtMidnight, freezer: Any
) -> None:
    async def failing() -> None:
        raise UpdateFailed("the day-ahead could not be read")

    assert await at_midnight.rank() == []
    await at_midnight.tick(failing)
    assert await at_midnight.ranked() == []
    freezer.move_to("2027-01-01 01:00:20+01:00")
    await at_midnight.tick()
    assert await at_midnight.ranked() == [_JANUARY]


async def test_a_tick_begun_before_midnight_is_not_the_day_s(
    at_midnight: _RankedAtMidnight, freezer: Any
) -> None:
    """The month's 23:59 close may end after midnight, on December's card."""
    freezer.move_to("2026-12-31 23:59:50+01:00")
    answered = asyncio.Event()

    async def slow() -> None:
        await answered.wait()

    close = asyncio.ensure_future(at_midnight.tick(slow))
    await at_midnight.ranked()
    freezer.move_to("2027-01-01 00:00:00+01:00")
    assert await at_midnight.rank() == []
    answered.set()
    await close
    assert await at_midnight.ranked() == []


async def test_the_daily_ranking_is_not_lost_to_the_wait(
    at_midnight: _RankedAtMidnight, freezer: Any
) -> None:
    """Hours of ticks that all fail leave it the card in hand."""
    assert await at_midnight.rank() == []
    freezer.move_to("2027-01-01 02:59:00+01:00")
    assert await at_midnight.ranked() == []
    freezer.move_to("2027-01-01 03:00:01+01:00")
    assert await at_midnight.ranked() == [_DECEMBER]
    assert len(at_midnight.coordinator._listeners) == at_midnight.listeners


async def test_the_daily_ranking_is_not_held_back_without_a_tick_to_wait_for(
    hass: HomeAssistant, at_midnight: _RankedAtMidnight, freezer: Any
) -> None:
    """At any later minute the day has been priced already, and to an entry
    Home Assistant does not poll no tick may come."""
    freezer.move_to("2026-12-31 23:59:30+01:00")
    assert await at_midnight.rank() == [_DECEMBER]
    freezer.move_to("2027-01-01 00:00:00+01:00")
    hass.config_entries.async_update_entry(at_midnight.entry, pref_disable_polling=True)
    assert await at_midnight.rank() == [_DECEMBER, _DECEMBER]


async def test_an_unload_ends_the_wait_for_the_day_s_first_tick(
    hass: HomeAssistant, at_midnight: _RankedAtMidnight
) -> None:
    assert await at_midnight.rank() == []
    await at_midnight.entry._async_process_on_unload(hass)
    await at_midnight.tick()
    assert await at_midnight.ranked() == []


async def test_the_daily_compare_stops_with_the_entry(hass: HomeAssistant) -> None:
    """The sweep fetches a card from every supplier in the region and runs for
    minutes. Home Assistant runs a coroutine time listener as a background
    task of its own, which an unload does not cancel, so a reload during the
    sweep kept it fetching for a coordinator that was gone. It has to run as a
    task of the entry."""
    from homeassistant.core import is_callback

    from custom_components.be_electricity_prices import compare_sweep_flow

    registered, _refresh = await _setup_capturing_time_listeners(
        hass, daily_compare=True
    )
    action = next(fn for _spec, fn in registered if fn.__name__ == "_daily_compare")
    assert is_callback(action)
    started = asyncio.Event()

    async def _sweep(*_a: object) -> None:
        started.set()
        await asyncio.Event().wait()

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    entry.runtime_data.priced_day = dt_util.now().date()
    with patch.object(compare_sweep_flow, "async_run_daily_compare", _sweep):
        action(dt_util.now())
        await started.wait()
    (task,) = [
        t
        for t in entry._background_tasks
        if isinstance(t, asyncio.Task) and "daily_compare" in t.get_name()
    ]

    await entry._async_process_on_unload(hass)
    assert task.cancelled()


async def test_setup_registers_a_local_midnight_rebuild(hass: HomeAssistant) -> None:
    """Crossing local midnight leaves the price table anchored on the previous
    day, so the tomorrow_* sensors read unknown and tomorrow_prices_available
    drops off until the next (non-clock-aligned) tick. The day boundary must
    therefore request a rebuild, which re-reading the same data cannot do."""
    registered, refresh = await _setup_capturing_time_listeners(hass)

    midnight = [(spec, fn) for spec, fn in registered if spec["hour"] == 0]
    assert len(midnight) == 1
    spec, action = midnight[0]
    assert spec["hour"] == 0 and spec["minute"] == 0
    # Spread over the first minute so the whole (single-timezone) user base
    # does not probe its supplier on the same second, but stable per entry.
    assert spec["second"] in range(60)

    assert refresh.await_count == 0
    await action(dt_util.now())
    assert refresh.await_count == 1


async def test_the_last_day_of_a_month_ticks_once_more_before_midnight(
    hass: HomeAssistant,
) -> None:
    """The midnight rebuild anchors the hourly ticks at HH:00, so the last
    tick of a month ran at 23:00: a capacity peak set after it was never
    banked and that hour was missing from the month's last cost. A tick a
    minute before midnight on the month's last day closes the month, and on
    no other day."""
    registered, refresh = await _setup_capturing_time_listeners(hass)

    closing = [(spec, fn) for spec, fn in registered if spec["hour"] == 23]
    assert len(closing) == 1
    spec, action = closing[0]
    assert spec["minute"] == 59 and spec["second"] in range(30)

    brussels = dt_util.get_time_zone("Europe/Brussels")
    await action(datetime(2026, 9, 29, 23, 59, 10, tzinfo=brussels))
    assert refresh.await_count == 0
    await action(datetime(2026, 9, 30, 23, 59, 10, tzinfo=brussels))
    assert refresh.await_count == 1
    await action(datetime(2026, 12, 31, 23, 59, 10, tzinfo=brussels))
    assert refresh.await_count == 2


async def test_a_close_still_running_at_midnight_does_not_swallow_the_rebuild(
    hass: HomeAssistant,
) -> None:
    """HA's debouncer drops a refresh asked for while another holds its lock
    if that lock is still held when its cooldown ends. A month's 23:59 close
    that ran past midnight therefore swallowed the rebuild, and the 1st was
    priced for an hour off a table anchored on the month's last day. The
    rebuild waits for the close, then runs. HA's own coordinator and
    debouncer, a close that takes two minutes."""
    import asyncio

    from tests.harness import async_fire_time_changed

    entry = make_entry()
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    release = asyncio.Event()
    runs: list[int] = []

    async def _update() -> Any:
        runs.append(len(runs))
        if len(runs) == 1:
            await release.wait()
        return None

    coordinator._async_update_data = _update  # type: ignore[method-assign]
    close = hass.async_create_task(coordinator.async_request_refresh())
    await asyncio.sleep(0)
    rebuild = hass.async_create_task(coordinator.async_request_refresh_after_tick())
    # Past the debouncer's ten-second cooldown with the close still running.
    for _ in range(3):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
        await asyncio.sleep(0)
    release.set()
    await close
    await rebuild
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()
    assert runs == [0, 1]
    await coordinator.async_shutdown()


@pytest.mark.parametrize("asked", ["peak reset", "month cards"])
async def test_a_change_made_during_a_long_tick_is_priced_after_it(
    hass: HomeAssistant, asked: str
) -> None:
    """The debouncer drops a request whose cooldown ends while the tick still
    runs, so a peak reset by hand, or cards the background fill had just read,
    showed at the next hourly tick instead of at once."""
    from custom_components.be_electricity_prices import coordinator_costs
    from tests.harness import async_fire_time_changed

    entry = make_entry()
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._snapshot = make_snapshot()
    release = asyncio.Event()
    runs: list[int] = []

    async def _update() -> Any:
        runs.append(len(runs))
        if len(runs) == 1:
            await release.wait()
        return None

    coordinator._async_update_data = _update  # type: ignore[method-assign]
    tick = hass.async_create_task(coordinator.async_request_refresh())
    await asyncio.sleep(0)
    fill: Any = None
    if asked == "peak reset":
        # The form behind it does not wait for the tick.
        await asyncio.wait_for(coordinator.reset_monthly_peak(), 5)
    else:
        present = MagicMock(side_effect=[set(), {1}])
        with (
            patch.object(coordinator_costs, "archived_months_present", present),
            patch.object(
                coordinator_costs, "_effective_snapshot_for_month", AsyncMock()
            ),
        ):
            fill = hass.async_create_task(coordinator._fill_month_cards())
            await asyncio.sleep(0.01)
    for _ in range(3):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
        await asyncio.sleep(0)
    release.set()
    await tick
    if fill is not None:
        await fill
    await hass.async_block_till_done(wait_background_tasks=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert runs == [0, 1]
    await coordinator.async_shutdown()


async def test_midnight_rebuild_second_is_stable_and_spread(
    hass: HomeAssistant,
) -> None:
    """The per-entry offset must survive a restart (so it is derived from the
    entry id, not a per-process hash) and must differ between entries."""
    seconds = []
    for _ in range(2):
        registered, _ = await _setup_capturing_time_listeners(hass)
        seconds.append(
            next(spec["second"] for spec, _fn in registered if spec["hour"] == 0)
        )
    # Two separate entries, so two independently derived offsets; each run is
    # deterministic for its own entry id.
    assert all(s in range(15, 60) for s in seconds)
    assert all(
        15 + zlib.crc32(e.entry_id.encode()) % 45 == s
        for e, s in zip(hass.config_entries.async_entries(DOMAIN), seconds, strict=True)
    )


async def test_the_midnight_rebuild_waits_for_yesterdays_last_hour(
    hass: HomeAssistant,
) -> None:
    """Yesterday is read off the long-term statistics, and the recorder
    compiles its last hour at 00:00:10 and commits it when its queue gets
    there. A rebuild before that left the hour out of the year-to-date until
    the next tick, on one entry in six and on any slow database. The rebuild
    fires after the compile is queued and waits for the recorder's commit."""
    import asyncio

    registered, refresh = await _setup_capturing_time_listeners(hass)
    _spec, action = next((s, fn) for s, fn in registered if s["hour"] == 0)
    committed: asyncio.Future[None] = hass.loop.create_future()
    recorder = MagicMock()
    recorder.async_get_commit_future.return_value = committed
    hass.config.components.add("recorder")
    with patch("homeassistant.components.recorder.get_instance", return_value=recorder):
        rebuild = hass.async_create_task(action(dt_util.now()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert refresh.await_count == 0
        committed.set_result(None)
        await rebuild
    assert refresh.await_count == 1


async def test_setup_keeps_the_hourly_slot_boundary_push(hass: HomeAssistant) -> None:
    """The slot-boundary push stays a plain listener notification on every
    other hour: the price sensors read the wall clock themselves, so they need
    no refetch, and the midnight rebuild must not replace that."""
    registered, refresh = await _setup_capturing_time_listeners(hass)

    boundary = [(spec, fn) for spec, fn in registered if spec["hour"] is None]
    assert len(boundary) == 1
    spec, action = boundary[0]
    # Eneco power_fix is an hourly contract, so the push fires only at :00.
    assert spec == {"hour": None, "minute": 0, "second": 0}

    action(dt_util.now().replace(hour=13, minute=0))
    assert refresh.await_count == 0


async def _tomorrow_through_midnight(
    hass: HomeAssistant, freezer: Any, entry: Any, patches: Any
) -> tuple[tuple[str, str], list[tuple[str, str]]]:
    """tomorrow_prices_available and tomorrow_average at 23:30 on 2 December,
    then at every second of the next day's first minute, through the real
    slot push and the real midnight rebuild."""
    from contextlib import ExitStack

    from tests.harness import async_fire_time_changed

    freezer.move_to("2026-12-02 23:30:00+01:00")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        flag = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_tomorrow_prices_available"
        )
        average = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_tomorrow_average"
        )
        assert flag is not None and average is not None

        def _states() -> tuple[str, str]:
            on, avg = hass.states.get(flag), hass.states.get(average)
            assert on is not None and avg is not None
            return on.state, avg.state

        before = _states()
        seen = []
        midnight = datetime(
            2026, 12, 3, tzinfo=dt_util.get_time_zone("Europe/Brussels")
        )
        for second in range(61):
            freezer.move_to(midnight + timedelta(seconds=second))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
            seen.append(_states())
        # The rebuild did land in that minute: the table is the new day's.
        hourly = entry.runtime_data.data.hourly
        assert dt_util.as_local(min(hourly)).date() == midnight.date()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    return before, seen


async def test_a_fixed_cards_tomorrow_holds_until_the_midnight_rebuild(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The slot push at 00:00:00 re-read the table built the day before, which
    holds yesterday and today, so a fixed card's tomorrow_prices_available
    went off and tomorrow_average unknown every night until the rebuild, 15
    to 59 seconds in, turned them back on: an automation on the flag turning
    on ran every night."""
    entry = make_entry(contract="power_fix_one")
    before, seen = await _tomorrow_through_midnight(
        hass, freezer, entry, await _setup_with_ev_box(hass, entry)
    )
    assert before[0] == "on" and before[1] != "unknown"
    assert seen == [before] * len(seen)


async def test_a_dynamic_contracts_tomorrow_goes_at_midnight(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The new tomorrow's day-ahead curve is out around 13:00, so a dynamic
    contract has no tomorrow from midnight on, before the rebuild as after
    it: the table built the day before does not hold the tomorrow it had."""
    from tests.harness import MockConfigEntry

    async def _day_ahead(
        _key: Any, _session: Any, start: Any, end: Any, *, quarter_hourly: bool = False
    ) -> Any:
        return {
            start + timedelta(hours=h): 0.1
            for h in range(int((end - start).total_seconds()) // 3600)
        }, "entsoe"

    spots = "custom_components.be_electricity_prices.coordinator_spots"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Expert dynamic",
        data={
            "supplier": "custom",
            "contract": "custom_dynamic",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "api_key": "test-token",
            "custom_energy_factor": 1.0,
            "custom_energy_base": 0.01,
        },
    )
    before, seen = await _tomorrow_through_midnight(
        hass,
        freezer,
        entry,
        (
            patch(spots + ".fetch_day_ahead_or_fallback", _day_ahead),
            patch(spots + ".EntsoeClient.fetch_day_ahead", AsyncMock(return_value={})),
            patch(spots + ".fill_missing_days", AsyncMock(return_value=({}, {}, []))),
            patch(
                "custom_components.be_electricity_prices.backfill_if_missing",
                AsyncMock(return_value=None),
            ),
        ),
    )
    assert before[0] == "on" and before[1] != "unknown"
    assert seen == [("off", "unknown")] * len(seen)


# ---- the retired Bolt dynamic contracts ------------------------------------------


def _bolt_entry(hass: HomeAssistant, contract: str, title: str = "") -> Any:
    entry = make_entry(
        supplier="bolt",
        contract=contract,
        region="flanders",
        dso="fluvius_antwerpen",
        meter="dynamic",
        title=title or f"Bolt - {contract} (Flanders)",
    )
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, unique_id=f"bolt:{contract}:flanders:fluvius_antwerpen"
    )
    return entry


def test_retired_bolt_dynamic_entry_moves_to_its_variable_card(
    hass: HomeAssistant,
) -> None:
    """The quarter-hourly settlement stopped being a product of its own, so an
    entry stored under the old id points at a contract the registry no longer
    knows and has no card to fetch. It moves to the variable card with the
    settlement box ticked, which bills exactly what it billed before."""
    entry = _bolt_entry(
        hass,
        "bolt_plenty_online_dynamic",
        "Bolt - Bolt Plenty Online Dynamisch (Flanders)",
    )

    _migrate_bolt_dynamic_contract(hass, entry)

    assert entry.data["contract"] == "bolt_plenty_online"
    assert entry.data["quarter_hourly"] is True
    # The unique id and the title both name the contract, so both move.
    assert entry.unique_id == "bolt:bolt_plenty_online:flanders:fluvius_antwerpen"
    assert entry.title == "Bolt - Bolt Plenty Online (Flanders)"


def test_migration_keeps_a_title_the_user_typed(hass: HomeAssistant) -> None:
    """Only the title the wizard made names the retired product. A renamed
    entry keeps its name, as an edit in the options flow keeps it."""
    entry = _bolt_entry(hass, "bolt_dynamic", "Huis Kerkstraat")

    _migrate_bolt_dynamic_contract(hass, entry)

    assert entry.data["contract"] == "bolt_variable"
    assert entry.title == "Huis Kerkstraat"


def test_migration_leaves_every_other_entry_alone(hass: HomeAssistant) -> None:
    """Only the eight retired ids move, and only on Bolt."""
    kept = _bolt_entry(hass, "bolt_variable")
    _migrate_bolt_dynamic_contract(hass, kept)
    assert kept.data["contract"] == "bolt_variable"
    assert "quarter_hourly" not in kept.data

    other = make_entry(supplier="frank", contract="bolt_dynamic")
    other.add_to_hass(hass)
    _migrate_bolt_dynamic_contract(hass, other)
    assert other.data["contract"] == "bolt_dynamic"


def test_migration_keeps_its_unique_id_when_the_target_is_taken(
    hass: HomeAssistant,
) -> None:
    """A household that deliberately ran both readings as two entries would
    otherwise have the second claim the first's key. The data migration still
    happens for both; only the id stays put, which costs nothing but a
    duplicate check the user has already passed."""
    existing = _bolt_entry(hass, "bolt_variable")
    entry = _bolt_entry(hass, "bolt_dynamic")

    _migrate_bolt_dynamic_contract(hass, entry)

    assert entry.data["contract"] == "bolt_variable"
    assert entry.data["quarter_hourly"] is True
    assert entry.unique_id == "bolt:bolt_dynamic:flanders:fluvius_antwerpen"
    assert existing.unique_id == "bolt:bolt_variable:flanders:fluvius_antwerpen"


async def test_a_setup_that_fails_before_the_first_refresh_leaves_no_coordinator(
    hass: HomeAssistant,
) -> None:
    """The attribute was taken back on ConfigEntryNotReady only. A store that
    cannot be read fails the setup before the first refresh, and Home
    Assistant deletes runtime_data only when unloading an entry that loaded,
    so a coordinator that never ran stayed on an entry in SETUP_ERROR."""
    entry = make_entry()
    entry.add_to_hass(hass)
    with patch.object(
        BePricesCoordinator,
        "async_load_persistent",
        AsyncMock(side_effect=OSError("store unreadable")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not hasattr(entry, "runtime_data")
    assert not entry.update_listeners


# ---- entities an options change stops creating --------------------------------


async def _setup_with_ev_box(hass: HomeAssistant, entry: Any) -> Any:
    from custom_components.be_electricity_prices.providers.base import DsoOverlay
    from tests import make_snapshot, make_stub_extractor

    overlay = DsoOverlay(distribution_single=0.10, transport=0.0145)

    async def _fetch(*_a: Any, **_k: Any) -> Any:
        # Both regions' DSOs, so an entry may move between them.
        return make_snapshot(dsos={"ores": overlay, "fluvius_antwerpen": overlay})

    return (
        patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=make_stub_extractor(fetch=_fetch),
        ),
        patch(
            "custom_components.be_electricity_prices.backfill_if_missing",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_tick.ensure_ev_rates",
            AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_tick.ev_rate_for",
            lambda *_a: 0.25,
        ),
    )


def _ev_entity(hass: HomeAssistant, entry: Any) -> er.RegistryEntry | None:
    registry = er.async_get(hass)
    return next(
        (
            e
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
            if e.unique_id == f"{entry.entry_id}_ev_home_charging_rate"
        ),
        None,
    )


async def test_settings_saved_while_the_entry_is_set_up_are_applied(
    hass: HomeAssistant,
) -> None:
    """The update listener was registered after the first refresh: an edit
    saved while the first card was being read reloaded nothing, so the entry
    showed the new contract and went on with the old one, and its next tick
    filed the old card under the new contract for every entry on it."""
    from contextlib import ExitStack

    from custom_components.be_electricity_prices.const import CONF_CONTRACT
    from tests import make_snapshot, make_stub_extractor

    entry = make_entry()
    entry.add_to_hass(hass)
    old = entry.data[CONF_CONTRACT]
    asked: list[str] = []

    async def _fetch(_session: Any, contract: str, *_a: Any, **_k: Any) -> Any:
        asked.append(contract)
        if len(asked) == 1:
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_CONTRACT: "power_flex"}
            )
        return make_snapshot(publication_label=contract)

    patches = await _setup_with_ev_box(hass, entry)
    with ExitStack() as stack:
        for p in patches[1:]:
            stack.enter_context(p)
        stack.enter_context(
            patch(
                f"{_MODULE}.coordinator_snapshot.get_extractor",
                return_value=make_stub_extractor(fetch=_fetch),
            )
        )
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        coordinator = entry.runtime_data
        assert old != "power_flex"
        assert coordinator._supplier_tuple[1] == "power_flex"
        assert coordinator._snapshot.publication_label == "power_flex"
        assert asked == [old, "power_flex"]
        assert len(entry.update_listeners) == 1


async def test_a_card_of_the_contract_before_an_edit_is_not_offered(
    hass: HomeAssistant,
) -> None:
    """Between the edit and the reload it causes, a tick of the coordinator
    that is about to go asks for the new contract's card, and must not put
    forward its own, still under a day old."""
    from custom_components.be_electricity_prices.const import CONF_CONTRACT
    from tests import make_snapshot, make_stub_extractor

    entry = make_entry()
    entry.add_to_hass(hass)

    async def _fetch(_session: Any, contract: str, *_a: Any, **_k: Any) -> Any:
        return make_snapshot(publication_label=contract)

    coordinator = BePricesCoordinator(hass, entry)
    with patch(
        f"{_MODULE}.coordinator_snapshot.get_extractor",
        return_value=make_stub_extractor(fetch=_fetch),
    ):
        await coordinator._refresh_from_supplier()
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_CONTRACT: "power_flex"}
        )
        await coordinator._refresh_from_supplier()
    assert coordinator._snapshot is not None
    assert coordinator._snapshot.publication_label == "power_flex"


async def test_an_entity_the_options_stop_creating_leaves_the_registry(
    hass: HomeAssistant,
) -> None:
    """Unticking the EV box stops creating its sensor, and the reload used to
    leave the registry row behind, restored as unavailable ("no longer
    provided") until the user deleted it by hand. The same happened to the
    band, capacity, solar, contract-end and saving sensors and to the peak
    reset button whenever an edit, or a recorded switch, moved the meter,
    region or regime."""
    from contextlib import ExitStack

    from custom_components.be_electricity_prices.const import (
        CONF_EV_HOME_CHARGING_RATE,
    )

    entry = make_entry(ev_home_charging_rate=True)
    entry.add_to_hass(hass)
    with ExitStack() as stack:
        for p in await _setup_with_ev_box(hass, entry):
            stack.enter_context(p)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert _ev_entity(hass, entry) is not None

        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_EV_HOME_CHARGING_RATE: False}
        )
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert _ev_entity(hass, entry) is None
        # Everything still provided keeps its row.
        registry = er.async_get(hass)
        assert registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_current_price"
        )


async def test_a_disabled_entity_keeps_its_row(hass: HomeAssistant) -> None:
    """A row the user disabled is their choice, even for an entity the
    settings no longer create."""
    from contextlib import ExitStack

    entry = make_entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    disabled = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_ev_home_charging_rate",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    with ExitStack() as stack:
        for p in await _setup_with_ev_box(hass, entry):
            stack.enter_context(p)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert registry.async_get(disabled.entity_id) is not None


async def test_a_platform_that_fails_to_set_up_keeps_its_rows(
    hass: HomeAssistant,
) -> None:
    """Home Assistant catches whatever a platform's setup raises and carries
    on, so a failed platform adds nothing. That is not the settings dropping
    its entities: removing its rows would lose every rename, area and icon
    the user gave them."""
    from contextlib import ExitStack

    from custom_components.be_electricity_prices import sensor

    entry = make_entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    with ExitStack() as stack:
        for p in await _setup_with_ev_box(hass, entry):
            stack.enter_context(p)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        price = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_current_price"
        )
        assert price is not None
        registry.async_update_entity(price, name="My price")

        async def _broken(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("platform setup failed")

        stack.enter_context(patch.object(sensor, "async_setup_entry", _broken))
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    kept = registry.async_get(price)
    assert kept is not None
    assert kept.name == "My price"


async def test_the_refresh_service_can_target_one_entry(hass: HomeAssistant) -> None:
    """Without entry_id every loaded entry fetches again; with one, only that
    entry does, and an id no loaded entry has is refused rather than taken
    for a refresh that happened."""
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.be_electricity_prices import async_setup

    assert await async_setup(hass, {})
    entries = []
    for contract in ("power_fix", "power_dynamic"):
        entry = make_entry(contract=contract)
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        entry.runtime_data = MagicMock(spec=BePricesCoordinator)
        entry.runtime_data.async_force_refresh = AsyncMock()
        entries.append(entry)
    first, second = (e.runtime_data.async_force_refresh for e in entries)

    await hass.services.async_call(
        DOMAIN, "refresh", {"entry_id": entries[0].entry_id}, blocking=True
    )
    assert first.await_count == 1
    assert second.await_count == 0

    await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
    assert first.await_count == 2
    assert second.await_count == 1

    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call(
            DOMAIN, "refresh", {"entry_id": "nope"}, blocking=True
        )
    assert raised.value.translation_key == "no_loaded_entry_with_id"
    assert first.await_count == 2
    assert second.await_count == 1
