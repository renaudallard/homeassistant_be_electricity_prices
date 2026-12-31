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

"""What the coordinator keeps on disk between restarts.

The entry's Store holds the parsed card, the archived month cards the
year-to-date walk bills each past month with, the historical spots, the
capacity peaks and the last ranking. Loading it back is not a plain
deserialisation: every row is re-checked against the schema version and the
clock before it is trusted, because a row that no longer parses or is no
longer settled has to be re-fetched rather than believed.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .cohort import ytd_window_start
from .cohort_green import green_cost_months
from .const import CONF_CAPACITY_FIXED_KW, CONF_CONTRACT, CONF_REGION, CONF_SUPPLIER
from .contract_periods import (
    PricedPeriods,
    priced_from_dict,
    priced_to_dict,
    reads_energy_fund_table,
)
from .coordinator_profiles import (
    _load_profile_cache,
    _save_profile_cache,
    _seed_profile_cache,
)
from .coordinator_spots import _spot_is_sane, _spots_for_local_days
from .energy_fund import held_table as held_energy_fund_table
from .energy_fund import restore as restore_energy_fund
from .excise_law import held_table as held_excise_table
from .excise_law import restore as restore_excise_law
from .fluvius import held_table as held_fluvius_table
from .fluvius import restore as restore_fluvius_table
from .law_archive import held_table as held_law_table
from .law_archive import restore as restore_law_table
from .migrating_store import _MigratingStore
from .network_archive import held_table as held_network_table
from .network_archive import restore as restore_network_table
from .period_cards import KeptCards, kept_cards_from_store, kept_cards_to_store
from .providers.base import SupplierSnapshot
from .signing_card import restore_signing_rows, signing_rows_to_store
from .signing_month import _tariff_card_month
from .snapshot_codec import _snapshot_from_dict, _snapshot_to_dict
from .snapshot_feed_in import reference_rows_to_store, restore_reference_rows
from .snapshot_month_rows import (
    held_months,
    monthly_rows_to_store,
    restore_monthly_rows,
)
from .snapshot_resolve import reads_network_sheet
from .spot_stats import spots_available
from .vat_rates import held_table as held_vat_table
from .vat_rates import restore as restore_vat_rates

_LOGGER = logging.getLogger(__name__)

# How far a probe's restamp has to move the card's fetch time before the blob
# is written for it alone. See _keep_written_stamp.
_RESTAMP_WRITE_STEP = timedelta(days=1)


def _keep_written_stamp(
    snap: dict[str, Any], written: dict[str, Any] | None
) -> dict[str, Any]:
    """The card to store, with the fetch time already on disk while only a
    probe has moved it.

    A probe that finds the card unchanged restamps it on every tick, which is
    what keeps snapshot_age honest in memory. Written through, that one
    timestamp made every blob differ from the last, so the whole of it, spots
    and month cards included, was written again each hour on every supplier
    with a probe. On disk the stamp only has to place the card within a day:
    it seeds the age, the TTL and the stale check after a restart, and the
    first probe after it restamps the card in memory again.
    """
    if written is None:
        return snap
    try:
        moved = datetime.fromisoformat(snap["_cached_at"]) - datetime.fromisoformat(
            written["_cached_at"]
        )
    except (KeyError, TypeError, ValueError):
        return snap
    if not timedelta(0) <= moved < _RESTAMP_WRITE_STEP:
        return snap
    if {**snap, "_cached_at": None} != {**written, "_cached_at": None}:
        return snap
    return {**snap, "_cached_at": written["_cached_at"]}


class _PersistMixin:
    """Mixed into BePricesCoordinator."""

    # State the concrete class owns, declared as BARE annotations with no
    # value: a valued class attribute would change hasattr() and instance-dict
    # behaviour. __init__ over there is what actually creates these.
    _annual_injection_kwh: float | None
    _annual_kwh: float | None
    _annual_kwh_day: date | None
    _annual_kwh_full_year: bool
    _backfill_retry_from: date | None
    _price_history: dict[str, str]
    _price_history_day: date | None
    _price_history_since: date | None
    _price_history_indexed: date | None
    _price_history_settings: str
    _held_costs: dict[str, Any] | None
    _historical_spot_quarters: dict[datetime, list[float]]
    _historical_spots: dict[datetime, float]
    _meter_results_day: date | None
    _meter_results_inputs: str | None
    _peak_history: dict[str, float]
    _peak_kw: float
    _peak_month: date | None
    _previous_priced: PricedPeriods | None
    _previous_cards: KeptCards
    _quarter_grid_days: set[date]
    _register_pair_covered: bool
    _register_pair_fault: str
    _saved_payload: dict[str, Any] | None
    _snapshot: SupplierSnapshot | None
    _snapshot_fetched_at: datetime | None
    _snapshot_probe_key: str | None
    _snapshot_read_on: str | None
    _snapshot_raw: SupplierSnapshot | None
    _spot_cache: dict[datetime, float]
    _stale_snapshot: dict[str, Any] | None
    _store: _MigratingStore
    _costs_store: _MigratingStore
    _saved_costs: dict[str, Any] | None
    _supplier_tuple: tuple[str, str, str]
    daily_compare: Any
    entry: ConfigEntry
    _card_read_by_ocr: bool
    _snapshot_schema_version: int
    _unloaded: bool
    hass: HomeAssistant

    if TYPE_CHECKING:
        # Provided by DataUpdateCoordinator and the sibling mixins. Declared
        # for the type checker rather than inherited, so each mixin is checked
        # on its own and BePricesCoordinator's bases say how they compose. The
        # one mixin composed anywhere else is the profiles mixin, which the
        # spots mixin extends.
        def _prune_historical_spots(self) -> None: ...
        def _restore_origin(self, blob: dict[str, Any]) -> None: ...
        def _set_snapshot(self, snap: SupplierSnapshot | None) -> None: ...

    async def async_load_persistent(self) -> None:
        """Restore the latest snapshot + monthly peak from HA Store."""
        # Before the entry's own blob is even looked at, and whether or not it
        # has one: the Synergrid curves live in a store shared by the whole
        # installation, so a new entry, or one whose blob was discarded, still
        # finds what another entry already downloaded rather than fetching the
        # file again.
        await _load_profile_cache(self.hass)
        # The costs the last refresh published, from their own store: they
        # move every hour, and in the entry's blob every tick would rewrite
        # the whole of it. _held_tick_costs checks what they cover.
        held_costs = await self._costs_store.async_load()
        if isinstance(held_costs, dict):
            self._held_costs = held_costs
        stored = await self._store.async_load()
        if not stored:
            return
        # Before the card below is resolved, which reads the yearly volume.
        self._restore_meter_day(stored.get("meter_day"))
        # Before the stored card is resolved below, which reads it.
        vat_table = stored.get("vat_rates")
        if isinstance(vat_table, dict):
            restore_vat_rates(vat_table)
        excise_table = stored.get("excise_law")
        if isinstance(excise_table, dict):
            restore_excise_law(excise_table)
        restore_law_table(stored.get("law_archive"))
        restore_energy_fund(stored.get("energy_fund"))
        restore_network_table(stored.get("network_archive"))
        fluvius_table = stored.get("fluvius_sheets")
        if isinstance(fluvius_table, dict):
            restore_fluvius_table(fluvius_table)
        # If the persisted blob was written under a different supplier
        # tuple (typical case: OptionsFlow swap landed while a tick was
        # still in flight, and the slow tick saved over the file after
        # the reload), discard the snapshot so the next refresh
        # repopulates from the correct supplier. The peak/month is
        # supplier-agnostic and stays.
        persisted_tuple = (
            stored.get("entry_supplier"),
            stored.get("entry_contract"),
            stored.get("entry_region"),
        )
        current_tuple = (
            self.entry.data.get(CONF_SUPPLIER),
            self.entry.data.get(CONF_CONTRACT),
            self.entry.data.get(CONF_REGION),
        )
        # A persisted file that predates the entry-tuple keys was likely
        # written for a different supplier/contract/region: better to drop
        # it and let the next refresh repopulate than to serve stale wrong
        # prices on first boot after an OptionsFlow change.
        tuple_mismatch = persisted_tuple != current_tuple
        snap = stored.get("snapshot")
        if isinstance(snap, dict) and not tuple_mismatch:
            try:
                self._set_snapshot(_snapshot_from_dict(snap))
                self._snapshot_fetched_at = datetime.fromisoformat(snap["_cached_at"])
                cached_probe = snap.get("_probe_key")
                self._snapshot_probe_key = (
                    cached_probe if isinstance(cached_probe, str) else None
                )
                self._restore_origin(snap)
            except (KeyError, ValueError, TypeError) as err:
                _LOGGER.warning(
                    "discarding cached snapshot for %s: %s",
                    self.entry.entry_id,
                    err,
                )
                self._set_snapshot(None)
                self._snapshot_fetched_at = None
                self._snapshot_probe_key = None
                # Hold on to the rejected blob. For a supplier whose card can
                # still be fetched the next _set_snapshot drops it again and
                # this costs one dict; for one publishing page images there is
                # no next fetch, and dropping it here is what took every
                # Ecofix entry off the air on the first restart after 0.11.32.
                self._stale_snapshot = snap
        elif tuple_mismatch:
            _LOGGER.info(
                "discarding cached snapshot for %s: stored %s differs from "
                "current %s (entry was reconfigured); next refresh will "
                "repopulate",
                self.entry.entry_id,
                persisted_tuple,
                current_tuple,
            )
        peak = stored.get("peak")
        if isinstance(peak, dict):
            value = peak.get("kw")
            month = peak.get("month")
            if isinstance(value, (int, float)) and isinstance(month, str):
                self._peak_kw = float(value)
                try:
                    self._peak_month = date.fromisoformat(month)
                except ValueError:
                    self._peak_month = None
            # Absent on a blob written before the rolling average shipped, in
            # which case the entry simply starts its twelve-month window over.
            history = peak.get("history")
            if isinstance(history, dict):
                self._peak_history = {
                    key: float(kw)
                    for key, kw in history.items()
                    if isinstance(key, str) and isinstance(kw, (int, float))
                }
            # 0.28.5 and earlier wrote the fixed kW into the running month on
            # every tick in fixed mode and banked it at each rollover, so an
            # entry that has since moved to the peak sensor is still billed on
            # it as if measured. Those months, the running one included, are
            # dropped once, from a blob written before this rule; every blob
            # written since says so with measured_only. An entry still in
            # fixed mode is cleaned up too, for its return to the sensor.
            #
            # They are told by value: exactly the configured kW, which is what
            # that code stored, and JSON gives a float back unchanged. A
            # measured month landing on it exactly is rare, as a meter reads to
            # the watt, and dropping one costs little: the gap counts as the
            # mean of the other months, as Fluvius estimates a month it could
            # not read, and it would age out within a year anyway. A fixed kW
            # changed since leaves the older value behind, which the options
            # flow's "Reset the monthly peak" step clears.
            fixed = self.entry.data.get(CONF_CAPACITY_FIXED_KW)
            if peak.get("measured_only") is not True and isinstance(
                fixed, (int, float)
            ):
                fixed_kw = float(fixed)
                self._peak_history = {
                    key: kw for key, kw in self._peak_history.items() if kw != fixed_kw
                }
                if self._peak_kw == fixed_kw:
                    self._peak_kw = 0.0
        # The archived per-month cards, behind the same tuple gate as the
        # snapshot: they are one contract's published rates, and serving them
        # for another one would bill the year-to-date off a card the household
        # never had. Restoring them is what keeps a restart from re-fetching a
        # PDF per elapsed month: 226 s of it on a Raspberry Pi with Frank
        # Energie, which is what cancelled setup in issue #88.
        stored_months = stored.get("monthly_cards")
        if isinstance(stored_months, dict) and not tuple_mismatch:
            restored = restore_monthly_rows(
                self.hass, *self._supplier_tuple, stored_months
            )
            if restored:
                _LOGGER.debug(
                    "restored %d archived month card(s) for %s",
                    restored,
                    self.entry.entry_id,
                )
        # The card of the day the contract was signed on or by
        # (``signing_card``), behind the same gate.
        stored_days = stored.get("signing_cards")
        if isinstance(stored_days, dict) and not tuple_mismatch:
            restore_signing_rows(self.hass, *self._supplier_tuple, stored_days)
        # And the other contract's cards its stand-in months settle their
        # feed-in on (``snapshot_feed_in``), behind the same gate.
        stored_references = stored.get("reference_cards")
        if isinstance(stored_references, dict) and not tuple_mismatch:
            restore_reference_rows(
                self.hass,
                self._supplier_tuple[0],
                self._supplier_tuple[2],
                stored_references,
            )
        # Same tuple_mismatch gate as the snapshot above: ENTSO-E spots
        # were collected while the entry was on a *dynamic* contract on
        # the previous tuple. After an OptionsFlow swap to a static
        # supplier they're never queried again but would otherwise be
        # re-saved for a year (the prune keeps a trailing year), wasting
        # up to ~0,4 MB of disk and memory.
        #
        # And none at all for an entry left with no day-ahead source, its key
        # removed or the keyless setting unticked. Nothing refreshes the cache
        # it built while it had one, and the month means read off it priced a
        # month-indexed feed-in on the days cached before the source went,
        # where such an entry bills the figure its card prints. Dropped, it is
        # priced on every path exactly as an entry that never had a source.
        keep_spots = not tuple_mismatch and spots_available(self.entry.data)
        hist = stored.get("historical_spots")
        dropped_spots = 0
        if isinstance(hist, dict) and keep_spots:
            for k, v in hist.items():
                if not isinstance(k, str) or not isinstance(v, (int, float)):
                    continue
                try:
                    when = datetime.fromisoformat(k)
                except ValueError:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                if not _spot_is_sane(float(v)):
                    # Dropped rather than kept: leaving it makes the day look
                    # complete, and a complete day is never refetched, so the
                    # bad value would price that hour for the life of the
                    # entry. Dropping it costs the hour its energy leg, which
                    # is the cheaper mistake; a day that loses five of its
                    # hours falls under the refetch threshold and is replaced
                    # from ENTSO-E, a day that loses one does not.
                    dropped_spots += 1
                    continue
                self._historical_spots[when] = float(v)
        quarters = stored.get("historical_spot_quarters")
        if isinstance(quarters, dict) and keep_spots:
            for k, v in quarters.items():
                if not isinstance(k, str) or not isinstance(v, list) or not v:
                    continue
                try:
                    when = datetime.fromisoformat(k)
                except ValueError:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                if not all(
                    isinstance(q, (int, float)) and _spot_is_sane(float(q)) for q in v
                ):
                    # The whole list goes, not the offending slot, because a
                    # short list would silently re-weight the hour's mean. The
                    # hourly value stays if it passed its own check above: the
                    # hour then prices its energy as it always did and credits
                    # feed-in off the mean, which is the answer this cache
                    # refines rather than the one it replaces. Taking it out
                    # too would forfeit a sane energy price over a feed-in
                    # refinement, and a day short of one hour is not re-fetched
                    # anyway.
                    dropped_spots += 1
                    continue
                self._historical_spot_quarters[when] = [float(q) for q in v]
        grid_days = stored.get("historical_spot_quarter_days")
        if isinstance(grid_days, list) and keep_spots:
            for k in grid_days:
                if isinstance(k, str):
                    try:
                        self._quarter_grid_days.add(date.fromisoformat(k))
                    except ValueError:
                        continue
        # Today's (and tomorrow's) day-ahead curve, so an ENTSO-E outage that
        # spans a restart still has something to price with. _historical_spots
        # above cannot stand in for it: it is only ever filled up to today, so
        # it never holds tomorrow, and it is bucketed to the hour, so it cannot
        # give a quarter-hourly contract its own slots back.
        #
        # Restored with _spot_cache_day deliberately left None, so the first
        # tick still fetches from ENTSO-E as it always did and a partially
        # written curve is never taken as the day's answer on its own. That
        # fetch's answer wins for every hour it covers and this fills the
        # rest when it is on the same grid (_fetch_spot_prices); served whole
        # only when the fetch fails.
        cached_curve = stored.get("spot_cache")
        if isinstance(cached_curve, dict) and keep_spots:
            for k, v in cached_curve.items():
                if not isinstance(k, str) or not isinstance(v, (int, float)):
                    continue
                try:
                    when = datetime.fromisoformat(k)
                except ValueError:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                if not _spot_is_sane(float(v)):
                    dropped_spots += 1
                    continue
                self._spot_cache[when] = float(v)
            # Drop whatever the blob outlived. Gating on load rather than on
            # save keeps the rule in one place, and the cache is two days of
            # slots at most either way.
            local_today = dt_util.now().date()
            self._spot_cache = _spots_for_local_days(
                self._spot_cache, {local_today, local_today + timedelta(days=1)}
            )
        if dropped_spots:
            _LOGGER.warning(
                "Discarded %d cached day-ahead price(s) outside the publishable "
                "range for %s; a day missing several of them is re-fetched from "
                "ENTSO-E",
                dropped_spots,
                self.entry.title,
            )
        # Same tuple gate as the snapshot and the spots: a ranking is priced
        # against the household's own contract, so one computed before an
        # OptionsFlow swap compares them to a contract they no longer hold.
        # That is worse than showing nothing, because the sensor reads as a
        # live figure either way. The tuple is not the whole of it: a
        # settlement, meter, regime or DSO mode edited since re-prices both
        # sides, or moves the household to another group of candidates, so
        # the ranking is kept only under the settings it was priced on. A blob
        # written before the digest was stored is kept once and stamped.
        stored_compare = stored.get("daily_compare")
        if isinstance(stored_compare, dict) and not tuple_mismatch:
            ranking = _daily_compare_from_dict(stored_compare)
            digest = settings_digest(self.entry)
            if ranking is not None and ranking.inputs in ("", digest):
                self.daily_compare = replace(ranking, inputs=digest)
        # The earlier contracts' pricing, outside the tuple gate: it carries
        # the periods it was priced for, and the tick serves it only for those,
        # so a switch recorded since simply leaves it unused.
        stored_previous = stored.get("previous_contracts")
        if isinstance(stored_previous, dict):
            self._previous_priced = priced_from_dict(stored_previous)
        self._previous_cards = kept_cards_from_store(stored.get("previous_cards"))
        # The automatic backfill's pending retry, outside the tuple gate too:
        # it names days missing from the recorder, whatever card they are
        # then priced on.
        retry_from = stored.get("backfill_retry_from")
        if isinstance(retry_from, str):
            try:
                self._backfill_retry_from = date.fromisoformat(retry_from)
            except ValueError:
                self._backfill_retry_from = None
        # The price history check, outside the tuple gate as well, since it
        # minds the settings itself: stored under others, its months were
        # priced under them, so the watch begins with the first month the
        # present ones cover whole rather than write them again on these.
        history = stored.get("price_history")
        if isinstance(history, dict):
            self._restore_price_history(history)
        # A blob written before the profiles moved to the shared store carries
        # them still, and adopting those is what keeps an upgrade from
        # downloading again what this entry already had. Irrespective of the
        # entry-tuple gate above, since a national curve does not depend on a
        # supplier. The store itself was read at the top of this method.
        seeded = False
        for kind in ("spp", "rlp"):
            legacy = stored.get(f"{kind}_weights")
            if isinstance(legacy, dict):
                seeded |= _seed_profile_cache(self.hass, kind, legacy)
        if seeded:
            # Write what the legacy blob gave us into the shared store now. The
            # blob is not rewritten with these keys, so without this the curve
            # would be gone by the next restart and downloaded again.
            await _save_profile_cache(self.hass)

    def _persisted_months(self, today: date) -> list[date]:
        """The months whose archived card is worth keeping on disk.

        The calendar year so far, plus the month of the card the entry is
        billed on when it names one, whether through its own tariff card month
        or through its start date. That one is not part of the walk, it can be
        years back, but ``_cohort_legs`` resolves it on every tick to freeze
        the rate the customer signed for, and it does so INSIDE config-entry
        setup, because the live price table is built from it. One row on disk
        is what keeps that from being a card fetch on every restart.

        The whole year rather than the year-to-date window, which can start at
        the contract's start date: a month whose card lacks the entry's
        network area is billed on another card of its year
        (``_with_nearest_area``), which may predate the window. Left off
        disk, the first tick after a restart dropped that month and the
        warm-up fetched the card again. Only rows the month cache holds are
        written, so a window from 1 January writes what it always did.

        And every month before the year the green energy cost look-back reads
        as the month cache holds it, back to the card printing the cost beside
        its energy row (``green_cost_months``): ``_cohort_legs`` reads them on
        every tick, inside setup too, for the same reason as the signing month.
        So are the cards held as their months ended (``held_months``).
        """
        months = self._year_months(today)
        signing = _tariff_card_month(self.entry)
        if signing is not None and signing not in months:
            months.append(signing)
        for month in (
            *green_cost_months(
                self.hass, *self._supplier_tuple, signing, date(today.year, 1, 1)
            ),
            *held_months(self.hass, *self._supplier_tuple, today),
        ):
            if month not in months:
                months.append(month)
        return months

    def _year_months(self, today: date) -> list[date]:
        """First of each month of ``today``'s calendar year, up to today."""
        return [date(today.year, month, 1) for month in range(1, today.month + 1)]

    def _ytd_months(self, today: date) -> list[date]:
        """First of each month the year-to-date walk covers, up to today."""
        months: list[date] = []
        cur = ytd_window_start(self.entry, today)
        while cur <= today:
            months.append(date(cur.year, cur.month, 1))
            cur = (
                date(cur.year + 1, 1, 1)
                if cur.month == 12
                else date(cur.year, cur.month + 1, 1)
            )
        return months

    def _restore_price_history(self, history: dict[str, Any]) -> None:
        """Adopt the stored price history check (``price_history.py``)."""

        def _date(value: Any) -> date | None:
            try:
                return date.fromisoformat(value) if isinstance(value, str) else None
            except ValueError:
                return None

        self._price_history_day = _date(history.get("day"))
        if self._price_history_day is None:
            return
        if history.get("settings") != self._price_history_settings:
            # An edit reloads the entry, and the running month was partly
            # priced on the settings before it.
            running = dt_util.now().date().replace(day=1)
            self._price_history_since = (running + timedelta(days=31)).replace(day=1)
            return
        self._price_history_since = _date(history.get("since"))
        self._price_history_indexed = _date(history.get("indexed"))
        months = history.get("months")
        if isinstance(months, dict):
            self._price_history = {
                str(k): v for k, v in months.items() if isinstance(v, str)
            }

    async def _save_persistent(self) -> None:
        # Removal/unload guard: a tick resuming after the entry was removed
        # would recreate the storage blob async_remove_entry just deleted;
        # the reload guards below don't fire on a removal (entry.data is
        # unchanged), so this explicit check is the one that catches it.
        if self._unloaded:
            return
        # Identity guard: a slow tick that started before the user
        # changed supplier/contract/region via OptionsFlow can finish
        # after the reload has already swapped runtime_data to a fresh
        # coordinator instance. If we wrote the file unconditionally,
        # the obsolete coord would clobber the new coord's saved state
        # and the next HA restart would serve the wrong supplier's
        # rates against the new entry. ``runtime_data`` can be absent
        # during the very first refresh that runs from
        # ``async_config_entry_first_refresh``: only
        # skip the save when it has been explicitly assigned to a
        # *different* coordinator.
        # Local: the concrete class mixes this one in, so importing it at the
        # top would close a cycle. The check is a real isinstance and needs the
        # class itself, not an annotation.
        from .coordinator import BePricesCoordinator

        runtime = getattr(self.entry, "runtime_data", None)
        if isinstance(runtime, BePricesCoordinator) and runtime is not self:
            _LOGGER.debug(
                "skipping _save_persistent for %s: coordinator was replaced",
                self.entry.entry_id,
            )
            return
        # Tuple guard: covers the window where ``runtime_data`` is
        # still absent (in-flight reload) but ``entry.data`` has
        # already been swapped to the new supplier/contract/region by
        # ``async_update_entry``. A late-finishing tick on the obsolete
        # coordinator would otherwise stamp this coord's old tuple over
        # whatever the new coord already wrote; the load path discards
        # mismatched blobs but only at the next HA boot, leaving a
        # window where a crash between writes loses the new state.
        live_tuple = (
            self.entry.data.get(CONF_SUPPLIER),
            self.entry.data.get(CONF_CONTRACT),
            self.entry.data.get(CONF_REGION),
        )
        if live_tuple != self._supplier_tuple:
            _LOGGER.debug(
                "skipping _save_persistent for %s: entry tuple drifted "
                "(coord=%s, entry=%s)",
                self.entry.entry_id,
                self._supplier_tuple,
                live_tuple,
            )
            return
        # A few hundred bytes an hour, in a store of their own so the entry's
        # blob is still written only when something in it moved.
        if (
            self._held_costs is not None
            and self._held_costs != self._saved_costs
            and await self._costs_store.async_save_checked(self._held_costs)
        ):
            self._saved_costs = self._held_costs
        payload: dict[str, Any] = {
            # Stamp the snapshot's actual provenance (the tuple this
            # coordinator was constructed under) so the load path can
            # refuse a blob written under a different supplier tuple.
            # Reading entry.data here would race with OptionsFlow:
            # async_update_entry mutates entry.data before the reload
            # listener swaps runtime_data, so a slow tick that resumes
            # in that window would stamp the new tuple over the old
            # snapshot and the next HA boot would adopt it as fresh.
            "entry_supplier": self._supplier_tuple[0],
            "entry_contract": self._supplier_tuple[1],
            "entry_region": self._supplier_tuple[2],
            "peak": {
                "kw": self._peak_kw,
                "month": self._peak_month.isoformat() if self._peak_month else "",
                "history": dict(self._peak_history),
                "measured_only": True,
            },
        }
        if self._snapshot_raw is not None and self._snapshot_fetched_at is not None:
            # Persist the card as parsed, not as priced: flipping the VAT
            # preference must re-resolve the cached card on the next load
            # rather than serve a snapshot baked for the old answer.
            payload["snapshot"] = _snapshot_to_dict(
                self._snapshot_raw,
                self._snapshot_fetched_at,
                self._snapshot_probe_key,
                schema_version=self._snapshot_schema_version,
            )
            if self._card_read_by_ocr:
                # Restored with the card, so a restart keeps saying where the
                # figures came from until a readable card lands.
                payload["snapshot"]["_read_by_ocr"] = True
            if self._snapshot_read_on is not None:
                # The day its supplier last confirmed the card, where that is
                # not the day it is dated (_card_read_on).
                payload["snapshot"]["_read_on"] = self._snapshot_read_on
            payload["snapshot"] = _keep_written_stamp(
                payload["snapshot"],
                None
                if self._saved_payload is None
                else self._saved_payload.get("snapshot"),
            )
        # Prune in memory (not just in the serialized copy) so a long-running
        # coordinator keeps a trailing year of hours and no more.
        self._prune_historical_spots()
        # The archived cards each past month is billed with. Written under
        # the tuple guard above like everything else, and only for the
        # months _persisted_months names, so the blob does not grow far past a
        # year of them (about 5 KB apiece).
        months = self._persisted_months(dt_util.now().date())
        monthly_cards = monthly_rows_to_store(self.hass, *self._supplier_tuple, months)
        if monthly_cards:
            payload["monthly_cards"] = monthly_cards
        reference_cards = reference_rows_to_store(
            self.hass, *self._supplier_tuple, months, self._snapshot, self.entry
        )
        if reference_cards:
            payload["reference_cards"] = reference_cards
        signing_cards = signing_rows_to_store(
            self.hass, *self._supplier_tuple, self.entry
        )
        if signing_cards:
            payload["signing_cards"] = signing_cards
        if self._historical_spots:
            payload["historical_spots"] = {
                h.isoformat(): v for h, v in self._historical_spots.items()
            }
        if self._historical_spot_quarters:
            payload["historical_spot_quarters"] = {
                h.isoformat(): v for h, v in self._historical_spot_quarters.items()
            }
        if self._quarter_grid_days:
            payload["historical_spot_quarter_days"] = sorted(
                d.isoformat() for d in self._quarter_grid_days
            )
        if self._spot_cache:
            payload["spot_cache"] = {
                h.isoformat(): v for h, v in self._spot_cache.items()
            }
        if self.daily_compare is not None:
            payload["daily_compare"] = _daily_compare_to_dict(self.daily_compare)
        if self._previous_priced is not None:
            payload["previous_contracts"] = priced_to_dict(self._previous_priced)
        if self._previous_cards:
            payload["previous_cards"] = kept_cards_to_store(self._previous_cards)
        if self._backfill_retry_from is not None:
            payload["backfill_retry_from"] = self._backfill_retry_from.isoformat()
        if self._price_history_day is not None:
            payload["price_history"] = {
                "day": self._price_history_day.isoformat(),
                "settings": self._price_history_settings,
                "since": (
                    None
                    if self._price_history_since is None
                    else self._price_history_since.isoformat()
                ),
                "indexed": (
                    None
                    if self._price_history_indexed is None
                    else self._price_history_indexed.isoformat()
                ),
                "months": dict(self._price_history),
            }
        meter_day = self._meter_day_to_store()
        if meter_day is not None:
            payload["meter_day"] = meter_day
        # The VAT table this process holds, so a restart without the network
        # still bills the last month the cards agreed on.
        payload["vat_rates"] = held_vat_table()
        # The excise the law sets, for the same reason, and what the card
        # archive kept of it.
        payload["excise_law"] = held_excise_table()
        payload["law_archive"] = held_law_table()
        # The energy fund rates, where the entry bills them.
        if reads_energy_fund_table(self.entry.data):
            payload["energy_fund"] = held_energy_fund_table()
        # What the card archive kept of the network sheets, where the entry
        # may take its network from one.
        if reads_network_sheet(self.entry.data):
            payload["network_archive"] = held_network_table()
        # And the figures read off Fluvius's tariff sheets: the VREG ceiling,
        # the minimum peak and an analog meter's kWh rate.
        payload["fluvius_sheets"] = held_fluvius_table()
        # Nothing to write when nothing moved. The blob is rebuilt whole on
        # every tick and is mostly slow-changing: the card, the peak history,
        # the spot cache and the compare rows are identical on 23 ticks out of
        # 24, so an hourly entry rewrote 342 KB an hour for one changed
        # timestamp and a quarter-hourly one 1 MB, which is 24 MB a day per
        # entry of disk and of HA's JSON encoder.
        #
        # Compared as the object, before ``async_save`` serialises it, so the
        # skip costs a dict comparison and saves the encode as well as the
        # write. The copy kept here is the payload itself, which nothing
        # mutates afterwards: it is rebuilt from scratch each time. Kept only
        # once it is on disk, so a write the Store failed is tried again.
        # Asked again too: the entry may have been removed, and its store with
        # it, while the costs before this were written.
        if payload == self._saved_payload or self._unloaded:
            return
        if await self._store.async_save_checked(payload):
            self._saved_payload = payload

    def _meter_day_to_store(self) -> dict[str, Any] | None:
        """The day's meter results, as ``_restore_meter_day`` reads them back.

        The yearly volume, the yearly feed-in and the register check each read
        a year of every meter, and a day's answer does not move within the
        day. Kept in memory only, they were read again inside the setup of
        every restart: on a MariaDB on a NAS that was most of a 287 s start
        (issue #107).

        Figures adopted from an earlier day go back under that day until the
        day's own read replaces them. Dropped instead, a second restart before
        that read, or a read that failed, started with no yearly volume and
        cleared the register card the figures named.
        """
        day = self._annual_kwh_day or self._meter_results_day
        if day is None:
            return None
        return {
            "day": day.isoformat(),
            "inputs": self._meter_results_inputs or settings_digest(self.entry),
            "annual_kwh": self._annual_kwh,
            "full_year": self._annual_kwh_full_year,
            "annual_injection_kwh": self._annual_injection_kwh,
            "pair_fault": self._register_pair_fault,
            "pair_covered": self._register_pair_covered,
        }

    def _restore_meter_day(self, blob: Any) -> None:
        """Adopt the day's meter results a run before the restart stored.

        Only for the settings they were measured under: a meter, a regime or
        a switch edited since reloads the entry, and the results of the old
        wiring would name the wrong registers and bill the wrong volume until
        the next day. A blob of another day is adopted too, as yesterday's
        figures are closer than the household default, but without its stamp,
        so the day's read still runs.
        """
        if not isinstance(blob, dict) or blob.get("inputs") != settings_digest(
            self.entry
        ):
            return
        try:
            day = date.fromisoformat(blob["day"])
            annual = blob.get("annual_kwh")
            injection = blob.get("annual_injection_kwh")
            fault = blob.get("pair_fault", "")
            if not (
                (annual is None or isinstance(annual, (int, float)))
                and (injection is None or isinstance(injection, (int, float)))
                and isinstance(fault, str)
            ):
                return
        except (KeyError, TypeError, ValueError):
            return
        self._annual_kwh = None if annual is None else float(annual)
        self._annual_kwh_full_year = blob.get("full_year") is True
        self._annual_injection_kwh = None if injection is None else float(injection)
        self._register_pair_fault = fault
        self._register_pair_covered = blob.get("pair_covered") is True
        self._meter_results_day = day
        self._meter_results_inputs = blob["inputs"]
        if day == dt_util.now().date():
            self._annual_kwh_day = day


def settings_digest(entry: ConfigEntry) -> str:
    """The entry's settings, as a figure stored with the entry was read under.

    All of them rather than the meter keys alone: the register check reads
    over the contract's own window and the switch records, and an edit of any
    setting reloads the entry anyway, so the next read is a day's at most.
    """
    blob = json.dumps(dict(entry.data), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _daily_compare_to_dict(result: Any) -> dict[str, Any]:
    """Flatten one scheduled ranking for the Store.

    Every ``RankedRow`` field is written, the ones the sensor never shows
    included: the options page re-serves these rows to skip a two-minute
    sweep, and a row restored short of a field it reads is the shape that
    crashed that page once already.
    """
    return {
        "ran_at": result.ran_at.isoformat(),
        "own": result.own,
        "priced": result.priced,
        "total": result.total,
        "inputs": result.inputs,
        "basis": result.basis,
        "rows": [
            {
                "label": row.label,
                "annual": row.annual,
                "ytd": row.ytd,
                "status": row.status,
                "is_own": row.is_own,
                "read_by_ocr": row.read_by_ocr,
                "provisional": row.provisional,
                "feed_in_uncredited": row.feed_in_uncredited,
                "direct_debit_assumed": row.direct_debit_assumed,
                "profile_missing": row.profile_missing,
                "day_ahead_missing": row.day_ahead_missing,
                "dynamic": row.dynamic,
                "ytd_gap": row.ytd_gap,
            }
            for row in result.rows
        ],
    }


def _daily_compare_from_dict(blob: dict[str, Any]) -> Any | None:
    """Rebuild a ranking from the Store, or ``None`` if it is not intact.

    All or nothing on purpose. A ranking is a comparison between its rows, so
    restoring the readable half would silently re-rank the household against a
    subset and name a "cheapest" that only won because its rivals were
    dropped. There is no partial answer worth publishing here.

    No age limit. The sweep already keeps serving yesterday's ranking when a
    run fails, the sensor states ``last_run`` beside the figure, and the next
    scheduled run replaces it, so an old ranking is a dated answer rather than
    a wrong one.
    """
    from .compare_table import (
        DailyCompare,
        RankedRow,
    )

    ran_at_raw = blob.get("ran_at")
    if not isinstance(ran_at_raw, str):
        return None
    try:
        ran_at = datetime.fromisoformat(ran_at_raw)
    except ValueError:
        return None
    if ran_at.tzinfo is None:
        ran_at = ran_at.replace(tzinfo=UTC)
    own = blob.get("own")
    if own is not None and not isinstance(own, (int, float)):
        return None
    priced, total = blob.get("priced"), blob.get("total")
    if not isinstance(priced, int) or not isinstance(total, int):
        return None
    inputs = blob.get("inputs", "")
    basis = blob.get("basis", "")
    if not isinstance(inputs, str) or not isinstance(basis, str):
        return None
    raw_rows = blob.get("rows")
    if not isinstance(raw_rows, list):
        return None
    rows: list[Any] = []
    for raw in raw_rows:
        if not isinstance(raw, dict):
            return None
        label, annual = raw.get("label"), raw.get("annual")
        gap = raw.get("ytd_gap")
        ytd, status, is_own = raw.get("ytd"), raw.get("status", ""), raw.get("is_own")
        if not isinstance(label, str) or not isinstance(status, str):
            return None
        if annual is not None and not isinstance(annual, (int, float)):
            return None
        if ytd is not None and not isinstance(ytd, (int, float)):
            return None
        if not isinstance(is_own, bool):
            return None
        if "ytd_gap" not in raw:
            # Stored by a version that billed a year on whatever card and
            # index it had and did not say so.
            ytd = None
        rows.append(
            RankedRow(
                label=label,
                annual=None if annual is None else float(annual),
                ytd=None if ytd is None else float(ytd),
                status=status,
                is_own=is_own,
                # Absent from every blob written before the tag existed, and
                # a ranking restored without it must still render.
                read_by_ocr=raw.get("read_by_ocr") is True,
                provisional=raw.get("provisional") is True,
                feed_in_uncredited=raw.get("feed_in_uncredited") is True,
                direct_debit_assumed=raw.get("direct_debit_assumed") is True,
                profile_missing=raw.get("profile_missing") is True,
                day_ahead_missing=raw.get("day_ahead_missing") is True,
                dynamic=raw.get("dynamic") is True,
                ytd_gap=gap if isinstance(gap, str) else "",
            )
        )
    return DailyCompare(
        rows=tuple(rows),
        own=None if own is None else float(own),
        priced=priced,
        total=total,
        ran_at=ran_at,
        inputs=inputs,
        basis=basis,
    )
