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

"""Long-term-statistics backfill for Belgian Electricity Prices.

Populates the recorder's hourly statistics for this entry's price
sensors over an arbitrary date range so the Energy dashboard and the
Statistics graph card can show price history that predates the entry's
first live update tick.

Reads the same data sources as the live coordinator (per-month tariff
cards via :func:`_snapshot_for_month`, ENTSO-E historical spots via the
coordinator's persistent cache) and pushes ``mean`` rows through
:func:`async_import_statistics` keyed on each sensor's entity id.

Two entry points:

* :func:`backfill_range`: service-call path. Always runs over the
  requested range, so a user who fixed their tariff card can redo a
  window; ``clear=True`` first deletes the whole of each price series it
  has a row for every hour of the window of.
* :func:`backfill_if_missing`: automatic run called from
  ``async_setup_entry``. Probes the recorder for statistics at the Jan
  1 anchor, of a price sensor and of the running cost, and only runs when
  one of them has none, so we don't redo the work on every HA restart.
  When a card read failed, or the recorder did not answer for the running
  cost, it runs again an hour later, then less often, until
  it is all written, carrying on at the next setup when Home Assistant
  stopped before then. A probe the recorder did not answer is asked again
  on the same waits.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HassJob, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import energy_meters
from .backfill_cost import (
    _backfill_cost_sensor,
    _compiled,
    _injection_rate_for_hour,
)
from .backfill_window import (
    _COST_SENSOR_KEY,
    _build_context,
    _clear_all,
    _compiled_end,
    _compiled_until,
    _contract_segments,
    _earlier_periods,
    _existing_stat_window,
    _floor_to_hour_utc,
    _hour_iter,
    _normalize_window,
    _recorder_models,
    _stand_in_spans,
    _stat_id,
)
from .cohort import (
    _cohort_energy_leg,
)
from .const import (
    CONF_CONTRACT,
    CONF_REGION,
    CONF_SOLAR_REGIME,
    CONF_SUPPLIER,
    DOMAIN,
    SOLAR_REGIME_INJECTION,
)
from .contract_periods import periods_need_spots
from .coordinator import BePricesCoordinator
from .coordinator_data import ytd_window_reset
from .injection import (
    _injection_needs_month_spot,
    _injection_needs_spot,
)
from .meter_hourly import _in_turns
from .pricing import (
    compute_breakdown,
)
from .providers import get as get_extractor
from .snapshot_resolve import meter_segment
from .spot_stats import (
    _bucket_by_local_month,
    _energy_needs_spot,
    _hour_spot,
    index_window_start,
    own_day_ahead,
)

_LOGGER = logging.getLogger(__name__)

# Sensor description ``key`` values whose live ``native_value`` is a
# EUR/kWh price. Each one becomes one ``mean`` statistic id during
# backfill. Kept in sync by hand with sensor.py (small, stable list);
# pulling it from the SENSORS / INJECTION_SENSORS tuples would couple
# this module to the entity-construction path for no real win: the
# backfill values come straight out of compute_breakdown, not from the
# live entities.
_PRICE_SENSOR_KEYS: tuple[str, ...] = (
    "current_price",
    "energy_component",
    "network_component",
    "taxes_component",
)
_INJECTION_PRICE_SENSOR_KEY = "injection_price"

# How long the automatic backfill waits before running again when a card read
# failed: past the half hour a failed month read waits before it is asked
# again (``_MONTHLY_FAILURE_TTL``). Each wait doubles up to a day, so a house
# that cannot reach the card archive at all does not rewrite months of rows
# every hour. A recorder that did not answer is waited for the same way.
_RETRY_AFTER = timedelta(hours=1)
_RETRY_AT_MOST = timedelta(days=1)
# When an hour is taken as compiled: the recorder does it ten seconds after the
# hour, later on a slow database.
_HOUR_COMPILED_AFTER = timedelta(minutes=5)


async def _ensure_dynamic_spots(
    coordinator: BePricesCoordinator,
    entry: ConfigEntry,
    start: datetime,
    end: datetime,
) -> tuple[dict[datetime, float], dict[datetime, list[float]]]:
    """Make sure ``coordinator._historical_spots`` covers [start, end] for a
    dynamic supplier, then return the hourly spots and the hour's own
    15-minute slots.

    The second dict is populated only for an entry whose feed-in formula is
    floored, whose hour its mean does not price (see
    ``_injection_needs_spot_quarters``); it is empty for everyone else. Both
    are returned together so the question "are spots wanted at all" is
    answered in exactly one place.

    Reuses the coordinator's existing ENTSO-E backfill helper so the
    bulk-fetch logic (week-sized chunks, partial-day tolerance, negative
    cache) stays in one place. Returns an empty dict when no spot is
    needed (static energy with a monthly or no injection); callers should
    not look up spots in that case. A static-energy contract whose
    injection is itself spot-indexed (Cociter Variable) still needs spots
    so its feed-in credit lands in the backfilled cost and price rows,
    matching the live coordinator's gate; otherwise the backfill would
    drop that credit and leave a sum-chain step at the backfill->live
    seam.
    """
    snap = coordinator._snapshot
    if snap is None:
        return {}, {}
    # A variable contract with a contract start date re-prices to a
    # SpotMonthlyRates cohort, which needs spots for its monthly mean just like
    # a dynamic contract. Resolve the effective (cohort) energy here as well,
    # so the backfill fetches spots for the cohort too, matching the live
    # coordinator (which gates the historical-spot fetch on ``priced.energy``);
    # otherwise the cohort hours get no spot and are dropped, leaving a
    # fees-only backfill.
    # Resolved unconditionally rather than only for an entry with a start
    # date. Cociter Variable's month-indexed re-price fires for ANY entry
    # holding an ENTSO-E key, through _month_indexed_leg, so gating on the
    # start date left the pricing side resolving a SpotMonthlyRates leg while
    # this side had already decided no spots were needed and thrown the cache
    # away: measured, a backfilled April hour came out at 0,23003 EUR/kWh
    # instead of 0,34578, its energy term zeroed outright, and the persisted
    # year-to-date ran 36,6% low without ever self-healing.
    #
    # The common path still never fetches: with no cohort month at all, which
    # means neither a tariff card month nor a start date, _cohort_energy_leg
    # returns through _month_indexed_leg before any I/O.
    eff_energy = snap.energy
    cohort = await _cohort_energy_leg(
        coordinator.hass,
        coordinator._session,
        get_extractor(entry.data[CONF_SUPPLIER]),
        entry.data[CONF_CONTRACT],
        entry.data.get(CONF_REGION, ""),
        entry,
        snap,
    )
    if cohort is not None:
        eff_energy = cohort
    # A contract the household held earlier may settle on the day-ahead when
    # this one does not, and its hours are in the window too.
    earlier = _earlier_periods(
        entry, dt_util.as_local(start).date(), dt_util.as_local(end).date()
    )
    if (
        not _energy_needs_spot(eff_energy)
        and not _injection_needs_spot(snap, entry)
        and not _injection_needs_month_spot(snap, entry)
        and not periods_need_spots(earlier)
    ):
        return {}, {}
    # _ensure_historical_spots anchors each fetched day on LOCAL midnight,
    # so feed it LOCAL dates: passing the UTC date of end (which lands on
    # the previous local day when the backfill runs in the 00:00-01:59
    # local window) would leave the final UTC hour _hour_iter requests
    # unfetched, re-introducing a one-hour sum step at the seam. Matches
    # the live coordinator, which fetches through dt_util.now().date(),
    # from the first day of the month or quarter a leg indexes on too.
    await coordinator._ensure_historical_spots(
        index_window_start(
            dt_util.as_local(start).date(), replace(snap, energy=eff_energy), entry.data
        ),
        dt_util.as_local(end).date(),
    )
    return coordinator._historical_spots, coordinator._historical_spot_quarters


async def _backfill_price_sensors(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: BePricesCoordinator,
    hours: list[datetime],
    spots: dict[datetime, float],
    quarters: dict[datetime, list[float]],
    wipe_at: int | None = None,
    on_wiped: Callable[[list[str]], None] | None = None,
) -> dict[str, int]:
    """Write ``mean`` rows for every price sensor across ``hours``.

    Returns a per-statistic-id row count for the service response so
    the caller (or a CLI user) can verify the backfill landed.
    Sensors that have no entity in the registry yet (auto path firing
    before platform setup completes) are skipped silently and reported
    with a 0 count. So is a sensor the recorder does not compile, disabled
    or excluded from it, which gets no count at all.

    With ``wipe_at``, the hours the window holds, a series with a row for
    each is wiped before its import. One short of a row keeps what it holds:
    the recorder deletes whole series alone, and the hours this run could
    not price would be gone with it. ``on_wiped`` is called with them once
    the recorder has deleted them.
    """
    (
        StatisticData,
        StatisticMetaData,
        StatisticMeanType,
        async_import_statistics,
    ) = _recorder_models()
    from .price_history import watch_again  # it imports this module

    # Which series exist is the entry's own business: an earlier contract on
    # another regime prices its hours, it does not add or remove a sensor.
    keys = list(_PRICE_SENSOR_KEYS)
    if entry.data.get(CONF_SOLAR_REGIME, "none") == SOLAR_REGIME_INJECTION:
        keys.append(_INJECTION_PRICE_SENSOR_KEY)

    # Resolve statistic ids up front; skip the whole pass if nothing
    # is registered yet.
    stat_ids: dict[str, str] = {}
    for key in keys:
        sid = _stat_id(hass, entry, key)
        if sid is not None and _compiled(hass, sid):
            stat_ids[key] = sid
    if not stat_ids:
        _LOGGER.debug(
            "backfill: no price-sensor entities registered yet for %s",
            entry.entry_id,
        )
        return {}

    # Bucketed once, like the live walk: the closed-month coverage gate needs
    # to know how much of a month is actually cached, not just its mean.
    month_bucket = _bucket_by_local_month(spots) if spots else {}
    today = dt_util.now().date()
    rows_per_key: dict[str, list[Any]] = {key: [] for key in stat_ids}
    # Each hour on the contract that supplied it: one piece for an entry that
    # recorded no switch, one per contract for one that did.
    for seg_entry, seg_snap, seg_raw, seg_hours in await _contract_segments(
        hass, entry, coordinator, hours
    ):
        # The entry's own contract on its own day-ahead (own_day_ahead), one
        # held earlier on the cache its own key filled.
        seg_spots = spots if seg_snap is not None else own_day_ahead(entry.data, spots)
        seg_quarters = (
            quarters if seg_snap is not None else own_day_ahead(entry.data, quarters)
        )
        seg_bucket = month_bucket if seg_spots is spots else {}
        ctx = await _build_context(
            hass,
            seg_entry,
            coordinator,
            seg_hours,
            snapshot=seg_snap,
            snapshot_raw=seg_raw,
            spots=seg_spots,
        )
        if seg_snap is None:
            await watch_again(entry, coordinator, seg_hours, ctx)
        region = ctx.region
        day_start = ctx.day_start
        dso = ctx.dso
        meter = ctx.meter
        dso_mode = ctx.dso_mode
        _snap_for = ctx.snap_for
        spp_weights = ctx.spp_weights
        month_spp_cache = ctx.month_spp_cache
        month_mean_cache = ctx.month_mean_cache
        hourly_injection = ctx.hourly_injection
        async for utc_hour in _in_turns(seg_hours):
            local = dt_util.as_local(utc_hour)
            snap_h = await _snap_for(meter_segment(seg_entry.data, local.date()))
            spot = _hour_spot(
                snap_h.energy,
                local,
                utc_hour,
                seg_spots,
                seg_bucket,
                month_mean_cache,
                today,
                ctx.rlp_index_weights,
            )
            # Dynamic / spot-monthly without a spot for this hour: nothing to
            # write, the formula factor*spot+base (or factor*mean+base) needs both.
            # Fixed / variable pass spot=None and ignore it in compute_breakdown.
            if spot is None and _energy_needs_spot(snap_h.energy):
                continue
            try:
                bd = compute_breakdown(
                    snap_h,
                    dso,
                    region,
                    local,
                    spot,
                    meter,
                    dso_mode,
                    day_start=day_start,
                )
            except (KeyError, ValueError):
                # Missing DSO row for an archived month or non-static rate
                # kind in the static path; skip the hour rather than
                # tearing the whole backfill down.
                continue

            for key in stat_ids:
                if key == "current_price":
                    value = bd.all_in
                elif key == "energy_component":
                    value = bd.energy
                elif key == "network_component":
                    value = bd.network
                elif key == "taxes_component":
                    value = bd.taxes
                elif key == _INJECTION_PRICE_SENSOR_KEY:
                    inj_rate = _injection_rate_for_hour(
                        snap_h,
                        spot=spot,
                        spots=seg_spots,
                        bucket=seg_bucket,
                        quarters=seg_quarters,
                        utc_hour=utc_hour,
                        local=local,
                        spp_weights=spp_weights,
                        month_spp_cache=month_spp_cache,
                        hourly_injection=hourly_injection,
                        today=today,
                        meter=meter,
                        region=region,
                        day_start=day_start,
                    )
                    if inj_rate is None:
                        continue
                    value = inj_rate
                else:  # pragma: no cover - guarded by _PRICE_SENSOR_KEYS
                    continue
                rows_per_key[key].append(
                    StatisticData(start=utc_hour, mean=value, min=value, max=value)
                )

    counts: dict[str, int] = {}
    wiped = [sid for key, sid in stat_ids.items() if len(rows_per_key[key]) == wipe_at]
    if wiped:
        _clear_all(hass, wiped, on_wiped and partial(on_wiped, wiped))
    for key, sid in stat_ids.items():
        rows = rows_per_key[key]
        counts[sid] = len(rows)
        if not rows:
            continue
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=sid,
            unit_class=None,
            unit_of_measurement="EUR/kWh",
        )
        async_import_statistics(hass, metadata, rows)
    return counts


async def _write_back_since(
    hass: HomeAssistant, entry: ConfigEntry, end: datetime, wiped: list[str]
) -> None:
    """Write what a clear of ``wiped``, which has just gone through, took
    along: the hours compiled since ``end`` was read as the end of the newest
    one, now, and the running hour once it is over. The recorder deletes the
    five-minute rows of that one too, and compiles it from those after alone.

    Nothing is written into an hour the recorder has still to compile, which
    costs every entity that hour (``_compiled_end``).
    """
    running = _floor_to_hour_utc(dt_util.utcnow())
    since = end

    async def _written_through(least: datetime) -> bool:
        nonlocal since
        compiled = await _compiled_end(hass)
        if compiled is None or compiled < least:
            return False
        if compiled > since:
            if not await _write_back(hass, entry, since, compiled, wiped):
                return False
            since = compiled
        return True

    async def _hour_over(_now: datetime) -> None:
        # With whatever could not be written at once.
        if not await _written_through(running + timedelta(hours=1)):
            _warn()

    def _warn() -> None:
        held = hass.config_entries.async_get_entry(entry.entry_id)
        if held is None or held.disabled_by:
            return
        _LOGGER.warning(
            "backfill for %s cleared its price history, and hours since %s may be "
            "missing from it or hold part of the hour: run it again without clear "
            "in an hour",
            entry.entry_id,
            since.isoformat(),
        )

    over = running + timedelta(hours=1) + _HOUR_COMPILED_AFTER
    async_call_later(
        hass, over - dt_util.utcnow(), HassJob(_hour_over, cancel_on_shutdown=True)
    )
    if not await _written_through(end):
        _warn()


async def _write_back(
    hass: HomeAssistant,
    entry: ConfigEntry,
    start: datetime,
    end: datetime,
    wiped: list[str],
) -> bool:
    """Write the price rows from ``start`` to ``end``, and whether each series
    in ``wiped`` got one for every hour, but for one renamed or no longer
    recorded."""
    # An entry being reloaded has no coordinator until it is set up again.
    async with entry.setup_lock:
        pass
    coordinator = getattr(entry, "runtime_data", None)
    if (
        not isinstance(coordinator, BePricesCoordinator)
        or coordinator._snapshot is None
    ):
        return False
    result = await backfill_range(hass, entry, start, end, prices_only=True)
    hours = (end - start) // timedelta(hours=1)
    return result["range"][1] == end.isoformat() and all(
        result["sensors"].get(sid, hours) == hours for sid in wiped
    )


async def backfill_range(
    hass: HomeAssistant,
    entry: ConfigEntry,
    start: datetime | date | None = None,
    end: datetime | date | None = None,
    *,
    clear: bool = False,
    retry_later: bool = False,
    prices_only: bool = False,
) -> dict[str, Any]:
    """Backfill long-term statistics for ``entry`` over ``[start, end)``.

    Always runs (even if statistics already exist in the range);
    ``async_import_statistics`` upserts on (statistic_id, start) so a
    re-run just overwrites. Pass ``clear=True`` to delete the existing
    price series first when the underlying tariff or formula changed enough
    that the old rows would mislead. One with an hour of the window this run
    could not price is not deleted, only overwritten where it could, which
    ``not_cleared`` says.

    The days whose card read failed just now are left out of the price
    series and listed under ``retry``, for a later run to write. ``retry_later``
    is the automatic backfill, which runs again by itself: the first of those
    days is kept on the coordinator (``_backfill_retry_from``) for that run to
    start from. A service call says to call it again instead.

    The cost series is not written at all when the recorder did not answer a
    read it is priced or chained from, which ``skipped`` says. The automatic
    backfill then keeps the last day, or the first one left out when it is
    earlier: the run that writes the series writes it whole.

    ``prices_only`` writes the price sensors alone, for a month whose price
    settled after the sensors showed it (``price_history``): the running cost
    already bills it. Days left out are then only listed under ``retry``,
    since the caller asks again the next day.
    """
    coordinator = getattr(entry, "runtime_data", None)
    if not isinstance(coordinator, BePricesCoordinator):
        raise RuntimeError("entry has no live coordinator; reload the entry first")
    if coordinator._snapshot is None:
        raise RuntimeError("supplier snapshot not loaded; refresh the entry first")
    if not energy_meters.recorder_loaded(hass):
        raise ServiceValidationError(
            "the recorder is not loaded, so there are no statistics to write to; "
            "enable it and restart Home Assistant"
        )
    # Both passes read the coordinator's own spot cache and yield to the loop
    # once a day, and every tick prunes that cache to the trailing year. A
    # window older than that lost every hour the pass had not reached when a
    # tick landed, so the prune waits until the backfill is done.
    coordinator._spot_prune_holds += 1
    try:
        return await _backfill_range(
            hass, entry, coordinator, start, end, clear, retry_later, prices_only
        )
    finally:
        coordinator._spot_prune_holds -= 1


async def _backfill_range(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: BePricesCoordinator,
    start: datetime | date | None,
    end: datetime | date | None,
    clear: bool,
    retry_later: bool,
    prices_only: bool = False,
) -> dict[str, Any]:
    # Never into an hour the recorder has still to compile, which after a
    # restart can be hours behind the clock: its own rows for that hour go in
    # without an upsert, and one of ours got in first lost the hour for every
    # entity.
    # Read before the clock, or an hour turning meanwhile would leave the
    # window short of it, as if an earlier ``end`` had been asked for.
    compiled_utc = await _compiled_until(hass)
    start_utc, end_utc = _normalize_window(start, end, ytd_window_reset(entry))
    end_utc = min(end_utc, compiled_utc)
    if start_utc >= end_utc:
        return {"rows_written": 0, "sensors": {}, "range": [None, None]}

    # The cost sensor is a cumulative TOTAL that resets each Jan 1, and
    # the recorder renders the Energy dashboard's cost change as
    # (sum - prev_sum), ignoring last_reset for imported stats. So the
    # cost series must stay within ONE calendar year: anchor it on Jan 1
    # of the END year and accumulate forward from there. A mid-year start
    # in the same year still gets the correct YTD because we accumulate
    # from Jan 1 and only emit from the requested start; a multi-year
    # request simply backfills the current (end) year's cost, never
    # crossing a boundary that would drop the sum to ~0 and paint a
    # spurious negative cost. The price (mean) sensors are unaffected by
    # this and keep the full requested window.
    # Anchor on the LAST hour actually backfilled, not on ``end_utc``, which
    # is exclusive. services.yaml documents ``end`` as "first hour NOT to
    # backfill", so the canonical way to rebuild a whole year is
    # start = 1 Jan YYYY, end = 1 Jan YYYY+1, and taking the year off that
    # end lands on the NEXT year's anchor, which equals end_utc itself. The
    # cost window was then empty and the service reported success having
    # written 8760 price rows and zero cost rows.
    cost_anchor_utc = _floor_to_hour_utc(
        ytd_window_reset(entry, dt_util.as_local(end_utc - timedelta(hours=1)))
    )
    # A window that ends on or before the CURRENT accumulation window's start
    # (1 January, or the contract start date on an entry, or a contract a
    # recorded switch kept, that bills from it)
    # rebuilds cost the sensor never accumulates there, and that series would
    # sit immediately before the current one in the same statistic id. The recorder renders change as
    # (sum - prev_sum) and ignores last_reset on imported rows even when it is
    # set (measured: a boundary row carrying the new year's last_reset still
    # reported change = -1197), so the join would paint roughly minus one
    # annual bill onto the Energy dashboard's Cost card at 1 January.
    #
    # There is no representation that avoids it while the cost sum restarts at
    # the window start, so skip the cost leg rather than corrupt the card. The
    # price series carry no sum, cross no boundary, and are still rebuilt over
    # the whole requested window, which is most of what a past-year request is
    # for. Report the skip: silently writing zero cost rows here is the bug
    # this window used to have.
    this_year_anchor_utc = _floor_to_hour_utc(ytd_window_reset(entry))
    skip_cost = end_utc <= this_year_anchor_utc
    if skip_cost and not prices_only:
        _LOGGER.warning(
            "backfill for %s covers %s..%s, which ends on or before %s, where "
            "the cost sensor starts accumulating: rebuilding the cost sensor "
            "there would paint a large negative cost onto the Energy dashboard "
            "at the boundary, so only the price sensors were rebuilt",
            entry.entry_id,
            start_utc.isoformat(),
            end_utc.isoformat(),
            this_year_anchor_utc.isoformat(),
        )
    # Days no archive kept a card of their own for are imported on the
    # stand-in the live sensor bills them on, and named in the response. A
    # read that failed just now is not a stand-in but a retry: the live sensor
    # prices those days on their own cards again once they can be read, and
    # keeps an earlier contract's last such pricing meanwhile, so they are
    # left out of the price series for a later run to write. The cost series
    # is one running total, and a day missing from it would carry every later
    # hour short, so it is written whole and the next run writes it again.
    # The price window alone where the cost is not written.
    first_utc = start_utc if prices_only else min(start_utc, cost_anchor_utc)
    skip_cost = skip_cost or prices_only
    # The cost is a running total: rows written up to an ``end`` before now
    # left every later one on its old total, and the first hour after took the
    # whole correction back, 8,46 EUR below zero on a month settled dearer. It
    # is written through the newest compiled hour, which is where a run with
    # no ``end`` stops.
    cost_end_utc = end_utc if skip_cost else compiled_utc
    first_day = dt_util.as_local(first_utc).date()
    last_day = dt_util.as_local(cost_end_utc - timedelta(hours=1)).date()
    spans = await _stand_in_spans(
        hass, entry, coordinator, first_day, last_day, give_up=retry_later
    )
    retry = [span for span in spans if span[3]]
    retry_from = min((first for first, _last, _why, _failed in retry), default=None)
    if retry_later and retry_from is not None:
        # Kept before anything is written, since a tick stores it with the
        # rest of the coordinator's state and Home Assistant can stop mid-run.
        # Until the rows below are imported it never moves past a day an
        # earlier run left out, which a stop before then leaves unwritten.
        pending = coordinator._backfill_retry_from
        coordinator._backfill_retry_from = (
            retry_from if pending is None else min(pending, retry_from)
        )
    if clear and not skip_cost and start_utc > cost_anchor_utc:
        # clear=True wipes the WHOLE series (the recorder's delete is
        # series-scoped), but a sub-year window only repopulates
        # [start, end]; everything outside it, including the
        # Jan 1..start head of the current year, would be gone for
        # good. Refuse the narrow-window + clear combination, so a wipe
        # cannot take the head of the cost's window, which it does not
        # write back.
        #
        # Only when the cost leg is in play. Refusing a window that ends in a
        # finished year denied the price rebuild the user asked for, with a
        # message that was false for exactly that window (a start in the year
        # BEFORE the one they typed as `end` is not "after 1 January of the
        # end year", and the remedy it suggests is already satisfied). Such a
        # clear does take this year's price rows, as any takes those after
        # its window, which the action's description says.
        anchor = dt_util.as_local(cost_anchor_utc).date().isoformat()
        raise ServiceValidationError(
            "clear=True deletes the entire statistics series, but this "
            f"window starts after {anchor}, where the cost sensor starts "
            "accumulating, so the cleared rows before the start would not be "
            f"re-imported. Re-run with a window starting on or before {anchor}, "
            "or leave clear off (a re-import already overwrites the requested "
            "hours)."
        )
    # Fetch spots over the union of the price window and the cost window
    # so the dynamic price rows AND the cost sensor's pre-start
    # accumulation both have spots (a no-op for non-dynamic suppliers).
    spots, quarters = await _ensure_dynamic_spots(
        coordinator, entry, first_utc, cost_end_utc
    )
    # Into that same cache, on the source an earlier contract kept where the
    # entry holds none any more.
    if earlier := _earlier_periods(entry, first_day, last_day):
        await coordinator._ensure_previous_spots(earlier, first_day, last_day)
    window = list(_hour_iter(start_utc, end_utc))
    hours = [
        hour
        for hour in window
        if not any(
            first <= dt_util.as_local(hour).date() <= last
            for first, last, _why, _failed in retry
        )
    ]
    cost_hours = _hour_iter(cost_anchor_utc, cost_end_utc)
    # The automatic backfill starts a retry at the first day left out, but the
    # cost walk is priced on today's card and settings from the anchor again.
    # Rows written only from that day put whatever changed since the earlier
    # run into one hour's step there, so it writes the whole running total.
    cost_emit_from = cost_anchor_utc if retry_later else max(start_utc, cost_anchor_utc)

    def _wiped(sids: list[str]) -> None:
        # Home Assistant's own task: a reload would stop one of the entry's,
        # and a service call stopped on the way still has its rows deleted.
        hass.async_create_background_task(
            _write_back_since(hass, entry, end_utc, sids),
            f"{DOMAIN} write back after a clear {entry.entry_id}",
        )

    # The cost series is never wiped: its hours are overwritten where they
    # stand, and a run that cannot price it (``held``) writes none of them,
    # which would leave nothing of the years it held.
    counts = await _backfill_price_sensors(
        hass,
        entry,
        coordinator,
        hours,
        spots,
        quarters,
        wipe_at=len(window) if clear else None,
        # A window that ends earlier gives up what is after it.
        on_wiped=_wiped if end_utc == compiled_utc else None,
    )
    kept = [
        f"{sid}: {len(window) - rows} of its {len(window)} hours could not be priced"
        for sid, rows in counts.items()
        if clear and rows < len(window)
    ]
    gaps: dict[str, int] = {}
    # Why the cost series was left as it was, with the sensors each reason
    # names. The price series read none of it.
    held: dict[str, set[str]] = {}
    if not skip_cost:
        counts.update(
            await _backfill_cost_sensor(
                hass,
                entry,
                coordinator,
                cost_hours,
                spots,
                quarters,
                emit_from=cost_emit_from,
                gaps=gaps,
                held=held,
            )
        )
    if retry_later:
        if held and retry_from is None:
            # Every retry writes the running cost whole, and the price series
            # wants none of its days again.
            retry_from = dt_util.as_local(end_utc - timedelta(hours=1)).date()
        coordinator._backfill_retry_from = retry_from
    total = sum(counts.values())
    _LOGGER.info(
        "backfill wrote %d statistic rows for %s over %s..%s",
        total,
        entry.entry_id,
        start_utc.isoformat(),
        end_utc.isoformat(),
    )
    result: dict[str, Any] = {
        "rows_written": total,
        "sensors": counts,
        "range": [start_utc.isoformat(), end_utc.isoformat()],
        # The hours the cost series could not price, when there were any.
        **gaps,
    }
    if skip_cost and not prices_only:
        anchor = dt_util.as_local(this_year_anchor_utc).date().isoformat()
        result["skipped"] = (
            f"cost: a window ending on or before {anchor}, where the cost "
            "sensor starts accumulating, would paint a large negative cost at "
            "that boundary, because the recorder ignores last_reset on "
            "imported statistics"
        )
    elif held:
        why = "; ".join(
            f"{reason} {', '.join(sorted(sids))}"
            for reason, sids in sorted(held.items())
        )
        if retry_later:
            result["skipped"] = f"cost: {why}, written when the backfill runs again"
            _LOGGER.info(
                "backfill for %s left the cost series out until it runs again: %s",
                entry.entry_id,
                why,
            )
        else:
            result["skipped"] = f"cost: {why}, call the service again once it does"
            _LOGGER.warning(
                "backfill for %s left the cost series as it was: %s",
                entry.entry_id,
                why,
            )
    if retry and (retry_later or prices_only):
        result["retry"] = [f"{first}..{last}: {why}" for first, last, why, _ in retry]
        _LOGGER.info(
            "backfill for %s left out %s until it runs again",
            entry.entry_id,
            "; ".join(result["retry"]),
        )
    elif retry:
        result["retry"] = [
            f"{first}..{last}: {why}, call the service again once it can be read"
            for first, last, why, _ in retry
        ]
        _LOGGER.warning(
            "backfill for %s left out %s",
            entry.entry_id,
            "; ".join(result["retry"]),
        )
    if kept:
        result["not_cleared"] = kept
        _LOGGER.warning(
            "backfill for %s did not clear these series, only overwrote the "
            "hours it could price: %s",
            entry.entry_id,
            "; ".join(kept),
        )
    stand_ins = [span for span in spans if not span[3]]
    if stand_ins:
        result["stand_in"] = [
            f"{first}..{last}: {why}, billed on today's card"
            for first, last, why, _failed in stand_ins
        ]
        # Said once, by the run a person or setup started.
        (_LOGGER.info if prices_only else _LOGGER.warning)(
            "backfill for %s billed on today's card the days no archive kept a"
            " card of their own for: %s",
            entry.entry_id,
            "; ".join(result["stand_in"]),
        )
    return result


async def backfill_if_missing(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any] | None:
    """Run :func:`backfill_range` only when a price sensor or the running
    cost has no statistics at Jan 1, or when a run that left days out is
    still to be retried.

    Probe is intentionally narrow (the two days from the year anchor,
    :func:`backfill_window._existing_stat_window`) so a user who deletes
    their HA database mid-year still triggers a fresh backfill on next
    restart, while the steady-state restart path adds zero work. The running
    cost is probed besides the prices because a run imports it last, in one
    piece from the anchor: a reload or a restart during its walk, which takes
    minutes on a small host, or an error in it, left the price rows and no
    cost, and the next setup runs the year again. The probe
    finds the rows a run that left days out did write, so the retry is kept
    in the coordinator's store (``_backfill_retry_from``) rather than only in
    the task waiting for it, which a restart or a reload cancels. It runs
    until those days are written: the live sensor prices them on their own
    cards again once those can be read, and a stand-in written here would stay
    in the recorder. A running cost the recorder did not answer for, or held
    no live row of the sensor to join to, is retried the same way: a new
    sensor's first is compiled within five minutes, so the hour's wait covers
    a backfill that finished before it. A probe it did not answer is asked
    again after the same waits rather than taken for no statistics: on a busy
    database at setup that rewrote the year's running cost at its fees alone.

    Tolerates entry removal mid-flight: this runs as a fire-and-forget
    background task, and the user can delete the entry between scheduling
    and execution. ``hass.config_entries.async_get_entry`` returns None
    when the entry is gone; ``runtime_data`` is deleted on unload.
    Bail in either case so the background task never writes statistics
    for an entry the user has removed.
    """
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        _LOGGER.debug(
            "backfill skipped: entry %s was removed before the task ran",
            entry.entry_id,
        )
        return None
    runtime = getattr(entry, "runtime_data", None)
    if not isinstance(runtime, BePricesCoordinator):
        _LOGGER.debug(
            "backfill skipped: coordinator not ready for %s",
            entry.entry_id,
        )
        return None
    if runtime._snapshot is None:
        # An entry can now be LOADED with no snapshot at all, because a
        # supplier publishing page images is not worth retrying setup over.
        # backfill_range raises for that, which is right for the service call
        # a user asked for and wrong for this fire-and-forget task: the
        # exception is never retrieved and lands in the log as a traceback on
        # every restart.
        _LOGGER.debug(
            "backfill skipped: no supplier snapshot for %s",
            entry.entry_id,
        )
        return None
    if not energy_meters.recorder_loaded(hass):
        # Nothing to write to, and a probe it cannot answer would otherwise
        # be asked again for as long as Home Assistant runs.
        _LOGGER.debug("backfill skipped: the recorder is not loaded")
        return None
    # Probed on a series the backfill writes: a sensor the recorder does not
    # compile gets no rows, and probed on one the whole year ran again at
    # every start.
    sid = next(
        (
            written
            for key in (*_PRICE_SENSOR_KEYS, _COST_SENSOR_KEY)
            if (written := _stat_id(hass, entry, key)) is not None
            and _compiled(hass, written)
        ),
        None,
    )
    if sid is None:
        _LOGGER.debug(
            "backfill skipped: no sensor registered and recorded for %s",
            entry.entry_id,
        )
        return None
    # And on the running cost, which a run imports after the prices, in one
    # piece from the anchor: a reload, a restart or an error during its walk
    # left the price rows the first probe finds and no cost, which was then
    # never written. A pending retry writes it whole anyway.
    cost_sid = _stat_id(hass, entry, _COST_SENSOR_KEY)
    if cost_sid == sid or (cost_sid is not None and not _compiled(hass, cost_sid)):
        cost_sid = None
    wait = _RETRY_AFTER
    while True:
        anchor_local = ytd_window_reset(entry, dt_util.now())
        anchor_utc = anchor_local.astimezone(UTC)
        probed = sid
        found = await _existing_stat_window(hass, probed, anchor_utc)
        if found and cost_sid is not None and runtime._backfill_retry_from is None:
            probed = cost_sid
            found = await _existing_stat_window(hass, probed, anchor_utc)
        if found is not None:
            break
        # Asked again, never taken for nothing recorded (_existing_stat_window).
        _LOGGER.debug("backfill waits: the recorder did not answer for %s", probed)
        runtime = await _still_loaded_after(entry, wait)
        if runtime is None:
            return None
        wait = min(wait * 2, _RETRY_AT_MOST)
    kept = runtime._backfill_retry_from
    if found and kept is None:
        _LOGGER.debug(
            "backfill skipped: statistics already present at %s for %s",
            anchor_utc.isoformat(),
            sid,
        )
        return None
    start: date | datetime = anchor_local
    # A day left out before the anchor is still owed when the new window
    # holds nothing, as after a New Year with Home Assistant down.
    if kept is not None and (found or kept < anchor_local.date()):
        start = kept
    while True:
        pending = runtime._backfill_retry_from
        result = await backfill_range(
            hass, entry, start, dt_util.now(), retry_later=True
        )
        # Stored before the wait, so a restart or a reload during it still
        # runs the retry, and cleared once nothing is left out.
        if runtime._backfill_retry_from != pending:
            await runtime._save_persistent()
        if runtime._backfill_retry_from is None:
            return result
        start = runtime._backfill_retry_from
        # A blip on the card archive or on the old supplier's site, or a busy
        # recorder, is usually over within the hour.
        runtime = await _still_loaded_after(entry, wait)
        if runtime is None:
            return result
        wait = min(wait * 2, _RETRY_AT_MOST)


async def _still_loaded_after(
    entry: ConfigEntry, wait: timedelta
) -> BePricesCoordinator | None:
    """The entry's coordinator once ``wait`` is over, or None when the entry
    was unloaded or lost its card meanwhile."""
    await asyncio.sleep(wait.total_seconds())
    runtime = getattr(entry, "runtime_data", None)
    if not isinstance(runtime, BePricesCoordinator) or runtime._snapshot is None:
        return None
    return runtime
