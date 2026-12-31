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

"""Data coordinator for the Belgian Electricity Prices integration.

Caches the latest supplier snapshot from disk so an offline boot can still
serve last-known prices. The coordinator ticks hourly
(UPDATE_INTERVAL_MINUTES): each tick runs the supplier's cheap freshness
probe and only re-fetches the full card when the probe key changes, while
probe-less suppliers fall back to the SNAPSHOT_REFRESH_HOURS (24h) TTL. Per
the project's fail policy, if a refresh fails the coordinator keeps serving
the cached snapshot and surfaces a repair issue.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CONTRACT,
    CONF_REGION,
    CONF_SUPPLIER,
    COSTS_STORAGE_VERSION,
    DOMAIN,
    STORAGE_VERSION,
    UPDATE_INTERVAL_MINUTES,
)
from .contract_periods import PricedPeriods
from .coordinator_costs import _CostsMixin
from .coordinator_data import (
    CoordinatorData,
)
from .coordinator_issues import _IssuesMixin
from .coordinator_meters import _MeterReadsMixin
from .coordinator_peak import _PeakMixin
from .coordinator_persist import _PersistMixin, settings_digest
from .coordinator_prices import _PricesMixin
from .coordinator_snapshot import _SnapshotMixin
from .coordinator_spots import _SpotsMixin
from .coordinator_tick import _TickMixin
from .energy_meters import memoise_meter_reads
from .meter_warm import KeptRows
from .migrating_store import _MigratingStore
from .month_registers import RegisterSource
from .period_cards import KeptCards
from .providers import (
    ExtractorError,
    SupplierSnapshot,
)
from .providers import (
    get as get_extractor,
)
from .providers._pdf import shown_text
from .snapshot_codec import _SNAPSHOT_SCHEMA_VERSION
from .snapshot_store import (
    _bump_tuple_generation,
    _shared_failed_fetches,
    _shared_snapshots,
    recall_monthly_rows,
)
from .synergrid import RlpWeights, SppWeights
from .welcome_credit import (
    FirstYearVolume,
)

_LOGGER = logging.getLogger(__name__)

# The shortest time between two ticks that ask the supplier, ENTSO-E and the
# rest. Home Assistant's update_entity lets any user who may control an
# entity ask for a refresh every ten seconds, and every refresh was a full
# tick: the supplier's probe each time, the card whenever it is due or a
# failure's backoff has run out, and the day-ahead prices from 11:00 until
# tomorrow's are out. A refresh within this time of the start of the last
# full tick publishes what it holds and asks nobody. The hourly tick goes
# through the same check and is never held: Home Assistant arms it an hour
# after the end of the last refresh, on the loop clock this is counted on.
# A tick the integration asks for itself (async_request_reprice) and a
# forced one (the refresh action, the Repairs card's retry) are not held.
MIN_FETCH_INTERVAL = timedelta(minutes=15)


def _supplier_label(supplier_id: str | None) -> str:
    """The supplier's human-facing label, falling back to its raw id.

    Anything user-facing should name a supplier the way the config flow's
    dropdown does; the fallback keeps an entry on an unknown or renamed
    supplier readable instead of blank.
    """
    try:
        return get_extractor(str(supplier_id)).label
    except ExtractorError:
        return str(supplier_id or "") or "Belgian Electricity"


def supplier_device_info(coordinator: BePricesCoordinator) -> DeviceInfo:
    """Build the HA DeviceInfo block shared by every entity on this entry.

    Both platforms (sensor + binary_sensor) anchor every entity onto the
    same per-entry device, identified by (DOMAIN, entry.entry_id), with
    the supplier label as ``manufacturer``. Centralising it here keeps
    the device-info shape consistent and saves the ~10 lines that used
    to live in each platform's ``__init__``. Falls back to the raw
    supplier id (or a generic label) when the registry lookup fails so
    the entity still surfaces in HA's UI.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.entry.entry_id)},
        name=coordinator.entry.title,
        manufacturer=_supplier_label(coordinator.entry.data.get(CONF_SUPPLIER, "")),
        entry_type=None,
    )


async def _ended(task: asyncio.Task[None]) -> None:
    """Wait for a task to end, whichever way, at once if it has."""
    if not task.done():
        await asyncio.wait({task})


class BePricesCoordinator(
    _TickMixin,
    _PricesMixin,
    _CostsMixin,
    _PersistMixin,
    _SnapshotMixin,
    _MeterReadsMixin,
    _IssuesMixin,
    _SpotsMixin,
    _PeakMixin,
    DataUpdateCoordinator[CoordinatorData],
):
    """Pull supplier snapshot + ENTSO-E spot, build the hourly price table."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        defer_meter_reads: bool = False,
    ) -> None:
        self.entry = entry
        # Snapshot the (supplier, contract, region) tuple at construction
        # so async_unload_entry can target the *original* tuple even if
        # the user just changed it via OptionsFlow (HA mutates
        # entry.data before triggering the reload).
        self._supplier_tuple: tuple[str, str, str] = (
            entry.data.get(CONF_SUPPLIER, ""),
            entry.data.get(CONF_CONTRACT, ""),
            entry.data.get(CONF_REGION, ""),
        )
        # Frozen snapshot of every load-bearing entry.data field at
        # construction. Used by ``__init__._async_options_updated`` to
        # decide whether a finalize-time options write actually changed
        # anything that needs a reload, or was a no-op options-clear.
        self._entry_data_signature: frozenset[tuple[str, Any]] = (
            self._compute_data_signature(entry)
        )
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(minutes=UPDATE_INTERVAL_MINUTES),
        )
        self._session: aiohttp.ClientSession = async_get_clientsession(hass)
        # Older blobs (any STORAGE_VERSION < the current one) are
        # discarded rather than migrated: every field they hold is
        # re-derivable from a fresh extractor fetch on the next tick,
        # so silencing the auto-migrator's warning is the goal here.
        self._store = _MigratingStore(
            hass, STORAGE_VERSION, f"{DOMAIN}_cache_{entry.entry_id}"
        )
        # The costs the last refresh published (_held_costs below), apart
        # from the blob above: they move every tick and it should not.
        # Migrating for the same reason: an older blob is dropped rather
        # than failing setup, and the next refresh that reads the meters
        # writes it again.
        self._costs_store = _MigratingStore(
            hass, COSTS_STORAGE_VERSION, f"{DOMAIN}_costs_{entry.entry_id}"
        )
        self._saved_costs: dict[str, Any] | None = None
        # _snapshot is what this entry prices against: the card resolved
        # against its VAT preference. _snapshot_raw is the card exactly as
        # parsed, which is what gets shared with sibling entries and
        # persisted - they may answer the VAT question differently.
        self._snapshot: SupplierSnapshot | None = None
        # The cohort-spliced snapshot of the last tick; the spot layer reads
        # its grid off this (_billing_snapshot). Never persisted.
        self._priced: SupplierSnapshot | None = None
        # The last scheduled ranking, when the entry opted into one. Held on
        # the coordinator rather than in hass.data because the sensor that
        # publishes it is a CoordinatorEntity: setting this and asking for a
        # listener update is the whole delivery path, with no dispatcher.
        self.daily_compare: Any = None
        # The day the last tick that asked for the card and priced on it began,
        # which that ranking waits for (_priced_since, __init__.py).
        self.priced_day = date.min
        # What the contracts the household held earlier in the year cost
        # (contract_periods.py), priced once a day in the background because
        # it fetches the old supplier's cards, and kept with the periods it was
        # priced for. Persisted, so a restart the same day serves it.
        self._previous_priced: PricedPeriods | None = None
        # The card of the month each of them ended in (period_cards.py).
        self._previous_cards: KeptCards = {}
        self._previous_pricing: asyncio.Task[None] | None = None
        # Which periods the last pricing was started for, and when, so one
        # that could not price them waits for the next hourly tick.
        self._previous_tried: tuple[str, datetime] | None = None
        # The last year-end cost and the inputs it was computed from, reused
        # by the tick while they hold (coordinator_tick.py).
        self._year_end_memo: (
            tuple[tuple[Any, ...], float | None, dict[str, Any]] | None
        ) = None
        # What a closed first contract year charged for the components a
        # welcome credit may come off, per contract, meter and year, with the
        # inputs it was walked on (first_year.first_year_charges).
        self._first_year_memo: dict[
            tuple[str, str | None, date, date],
            tuple[tuple[Any, ...], float | None],
        ] = {}
        # And what that year metered, per solar regime and start date, for a
        # credit measured over it (first_year.first_year_volume).
        self._first_year_volumes: dict[tuple[str, date], FirstYearVolume] = {}
        self._snapshot_raw: SupplierSnapshot | None = None
        # The household's measured yearly consumption, and the day it was
        # measured on. ``None`` until the recorder holds enough of it to be
        # worth trusting, which is what makes entry_annual_kwh fall back to
        # the typed estimate. _snapshot_annual_kwh is the figure _snapshot was
        # resolved against, so a card already in hand can be re-resolved when
        # the measurement lands or moves.
        self._annual_kwh: float | None = None
        # Whether that figure covers a full year of meter or is a quarter
        # scaled up to one. Only the first outranks a volume a business typed.
        self._annual_kwh_full_year: bool = False
        self._annual_kwh_day: date | None = None
        # The day the figures in hand were read, which is an earlier one than
        # _annual_kwh_day after a restart adopted them from the store: what is
        # stored again until the day's own read replaces them.
        self._meter_results_day: date | None = None
        # The settings those figures were read under, taken when the read
        # started: an edit saved while it ran must not be stored with them.
        self._meter_results_inputs: str | None = None
        # Each meter's hourly rows from the last full read, so a tick reads
        # only the last days again (meter_warm). Kept in memory only: the first
        # tick after a restart or a reload reads the whole year.
        self._meter_rows: dict[str, KeptRows] = {}
        # A full trailing year of the export on the injection regime, read the
        # same day; None otherwise. A first-year feed-in bonus multiplies it.
        self._annual_injection_kwh: float | None = None
        # The day/night register(s) the daily measurement found silent or
        # stopped, which the Repairs card names; empty while every pair is
        # whole.
        self._register_pair_fault: str = ""
        # True when every register named there sits on a side its totals
        # sensor bills in full, so the card says the cost is unaffected.
        self._register_pair_covered = False
        self._snapshot_annual_kwh: float | None = None
        self._snapshot_netted_kwh: float | None = None
        # The last blob written to the Store, so a tick that changed nothing
        # writes nothing. Not loaded from disk on startup: the first tick
        # should write once, both to prove the file is writable and because a
        # blob this version wrote differs from the one it read.
        self._saved_payload: dict[str, Any] | None = None
        # The Brugel power term the snapshot was resolved against, stamped for
        # the same reason the volume is: the cache is a module global and so is
        # empty after a restart, the persisted card is resolved before the
        # first refresh can fill it, and the arm of the tick that keeps a card
        # it already has does not resolve anything. Without this an entry in
        # Brussels billed 50,07 EUR a year less until the yearly volume next
        # moved, and never at all on an entry with no meter configured.
        self._snapshot_power_term: tuple[float, float] | None = None
        # The same for the VREG ceiling read off Fluvius's sheet (fluvius.py),
        # and an analog meter's kWh rate read off its area's.
        self._snapshot_ceiling: float | None = None
        self._snapshot_analog: float | None = None
        # And what a network sheet gives the entry's area, where it reads one:
        # a withdrawn product past its card's year bills the sheet, which
        # arrives after the stored card is resolved on a restart.
        self._snapshot_network: dict[str, float | None] = {}
        # The VAT rates the snapshot was resolved at (coordinator_snapshot.py).
        self._snapshot_vat: tuple[float, float] = (0.0, 0.0)
        self._snapshot_excise: tuple[float | None, float | None] = (None, None)
        # And the non-residential energy fund of the running year (energy_fund.py).
        self._snapshot_energy_fund: float | None = None
        # And the month, which the resolver reads for the VREG ceiling's
        # year and the federal contribution's gate.
        self._snapshot_month: tuple[int, int] | None = None
        self._snapshot_registers: RegisterSource | None = None
        self._snapshot_fetched_at: datetime | None = None
        self._snapshot_read_on: str | None = None
        # The card last filed under its month once that was over, and the month
        # (_file_ended_card).
        self._filed_card: tuple[str, SupplierSnapshot] | None = None
        self._snapshot_probe_key: str | None = None
        # Which schema the snapshot in hand was parsed under, and what
        # _save_persistent stamps back. Only a replayed blob ever moves it off
        # the running version; see _replay_stale_snapshot.
        self._snapshot_schema_version = _SNAPSHOT_SCHEMA_VERSION
        # The blob async_load_persistent had to reject, kept rather than
        # dropped so _replay_stale_snapshot can fall back on it.
        self._stale_snapshot: dict[str, Any] | None = None
        # Whether the last fetch this coordinator ran itself came back with a
        # card that carries no text layer. Set per fetch, never per supplier:
        # it stops being true the moment readable cards return.
        self._card_unreadable = False
        # Whether this refresh has already asked the card archive for a
        # stand-in, so a card it just adopted is not looked up again.
        self._archive_asked = False
        # Whether this refresh fetched a card from the supplier itself, for
        # the stale card's retry: a card the archive stood in, or a
        # sibling's, says nothing of whether the supplier answered.
        self._card_fetched = False
        # Whether the prices being served were read off a picture of the
        # card rather than out of it: the archive walk's OCR reading,
        # adopted because the supplier publishes page images. Set when
        # that row is adopted and cleared by any readable card.
        self._card_read_by_ocr = False
        # Set by async_force_refresh; cleared by the next extractor fetch
        # unless it fails on the network. Acts as an out-of-band signal to bypass both
        # the probe-based and TTL-based freshness paths in
        # fetch_shared without having to lie about fetched_at: the
        # latter would block _save_persistent from writing the cached
        # snapshot until the next successful fetch lands.
        self._force_refresh = False
        # When the last full tick began, on the event loop's clock, and
        # whether the next refresh was asked for by the integration itself
        # or forced: MIN_FETCH_INTERVAL holds every other one.
        self._last_fetch_at: float | None = None
        # The last refresh begun (_async_refresh).
        self._refreshing: asyncio.Task[None] | None = None
        self._tick_asked = False
        self._spot_cache: dict[datetime, float] = {}
        # Which source last supplied the live curve: "entsoe" normally,
        # "energy-charts" when the keyless fallback answered for it,
        # "entsoe+energy-charts" when it filled a day ENTSO-E left out.
        # Surfaced on current_price so a user can tell a fallback price from
        # a source-of-record one rather than having to trust it blindly.
        # Empty until a curve is fetched: an entry that fetches none has no
        # source to name.
        self._spot_source = ""
        self._spot_cache_day: date | None = None
        self._spot_cache_includes_tomorrow = False
        # UTC-hour -> EUR/kWh spot prices for past hours, used to
        # replay dynamic energy costs in current_year_cost. Persisted
        # to Store so a fresh restart doesn't lose the YTD window.
        self._historical_spots: dict[datetime, float] = {}
        # The curve the last tick fetched, which it bills the running month's
        # index on beside the cache (``_tick_month_means``, ``month_register_source``).
        self._tick_spots: dict[datetime, float] = {}
        # The hours the tick bills the running month's index on, the spots
        # above with the tick's curve, and what they were merged from
        # (``month_register_source``).
        self._register_merged: tuple[tuple[Any, ...], dict[datetime, float]] | None = (
            None
        )
        # The same hours' individual 15-minute slots, kept only for an entry
        # whose feed-in formula is floored: that formula is convex, so its
        # hour is not priced by the mean above. See
        # _injection_needs_spot_quarters. Empty for every other entry, which
        # is what keeps the persisted blob the size it always was.
        self._historical_spot_quarters: dict[datetime, list[float]] = {}
        # Bumped by every change to either cache, so a reader keyed on it (the
        # year-end memo) sees a refetched or repaired hour that left the
        # number of hours unchanged.
        self._spot_generation = 0
        # Serialises the historical spot walk. Two callers reach it from
        # outside the tick: the statistics backfill and the compare page,
        # and on a fresh install the deferred year-fill below runs beside
        # them. Without this they walk the same empty cache at the same time
        # and each fetches what the other is already fetching, which is how a
        # rate-limited source gets asked twice for one window.
        self._spot_fetch_lock = asyncio.Lock()
        # True until the year's spots have been fetched once, off the setup
        # path. See _update_body: the first tick fetches only the month it
        # cannot do without, because that tick is what the config flow's final
        # step is waiting on.
        self._year_spots_deferred = True
        # And for the card of the day the entry signed on or by.
        # See _schedule_signing_day.
        self._signing_day_deferred = True
        # Same deal for the archived tariff cards the year-to-date walk bills
        # each past month with. See _fill_month_cards. Only where the costs can
        # run inside setup: a setup that defers its meter reads publishes the
        # held costs and computes none (issue #107), so the first walk is the
        # background refresh, which nothing waits on, and deferring the cards
        # there only published a year billed on the current card first.
        self._month_cards_deferred = not defer_meter_reads
        # And for the Synergrid load / production profiles. See _fill_profiles.
        self._profiles_deferred = True
        # Whether the next refresh leaves the recorder alone: asked for by
        # setup only, whose first refresh Home Assistant waits on. Each meter
        # read covers a year of hours, and on a MariaDB on a NAS the reads
        # took most of a 287 s start (issue #107). See _update_body.
        self._meter_reads_deferred = defer_meter_reads
        # Set by a refresh that left them out, for setup to ask for the one
        # that reads them; cleared by that one.
        self.meter_reads_pending = False
        # The costs the last refresh that read the meters published, as they
        # are kept with the entry (coordinator_costs.py, _held_tick_costs).
        self._held_costs: dict[str, Any] | None = None
        # Synergrid solar production profile: hourly weights keyed by UTC
        # (month, day, hour), for SPP-weighted custom injection. Persisted so a
        # restart doesn't force a fresh 52 MB download; refreshed monthly (the
        # ex-ante file is revised in-year).
        self._spp_weights: SppWeights = {}
        self._spp_weights_year: int | None = None
        self._spp_fetched_at: datetime | None = None
        self._spp_failed_at: datetime | None = None
        # Synergrid residential load profile: hourly weights keyed by LOCAL
        # (month, day, hour), for an energy leg indexed on the RLP-weighted
        # month mean (Eneco Flex). Same lifecycle as the SPP profile.
        self._rlp_weights: RlpWeights = {}
        self._rlp_weights_year: int | None = None
        self._rlp_blend: str = "distinct"
        self._walk_rlp_blend: str | None = None
        # Every blend this process holds, the entry's own included. The
        # compare page prices foreign cards and each is billed on the index
        # its own card names, so one reduction is not enough.
        self._rlp_blend_weights: dict[str, RlpWeights] = {}
        self._rlp_fetched_at: datetime | None = None
        self._rlp_failed_at: datetime | None = None
        # Stable past days the spot walk should not ask for again yet, each
        # holding the instant it may be retried at. Written when a fetch left
        # the day short of 20 hours (_SHORT_SPOT_DAY_TTL) and when both
        # sources refused the window outright (_SPOT_OUTAGE_TTL, shorter,
        # the data exists, the servers were down).
        self._spot_day_retry_at: dict[date, datetime] = {}
        # Local days already confirmed to hold >= 20 cached spot hours. Within
        # a calendar year spots are only ever added, so a complete day stays
        # complete; caching the set lets the per-tick coverage scan skip the
        # timezone conversion and 24 dict lookups for every settled day. Days
        # older than the trailing year go with their spots in
        # _prune_historical_spots.
        self._complete_spot_days: set[date] = set()
        # Backfills running right now. The backfill reads _historical_spots
        # itself, and a window older than the trailing year needs exactly the
        # hours the prune drops, so the prune waits while this is non-zero.
        self._spot_prune_holds = 0
        # The first day the automatic backfill left out of the price series
        # for want of a card read that failed, or the last day it ran over
        # when the recorder did not answer for the running cost, while its
        # retry is pending. Persisted, so a restart during the wait still
        # runs it.
        self._backfill_retry_from: date | None = None
        # What each watched closed month settled at when its price history was
        # last written, the day it was last checked, persisted
        # (``price_history``); the check running, if one is.
        self._price_history: dict[str, str] = {}
        self._price_history_day: date | None = None
        # The first month watched: the running one when the check first ran,
        # the next one after the supplier, contract or region changed. The
        # months before are never written again, but those a backfill wrote
        # without their Synergrid curve.
        self._price_history_since: date | None = None
        # The last month the leg the tick prices was indexed, so a card that
        # stops being so leaves the months before it watched.
        self._price_history_indexed: date | None = None
        # The settings this coordinator prices under, as the check is stored
        # with them: read live at a save, an edit that has not reloaded the
        # entry yet would be stored with the watch of the settings before it.
        self._price_history_settings = settings_digest(entry)
        self._price_history_task: asyncio.Task[int] | None = None
        # The unique_ids each platform's setup is about to add, by platform,
        # recorded before it adds them. What the settings create, as opposed
        # to what got added: Home Assistant swallows a platform that fails to
        # set up, and that must not read as the settings dropping its
        # entities (_remove_unprovided_entities).
        self.intended_unique_ids: dict[str, set[str]] = {}
        # Which cache the days above were measured against: the hourly one or
        # the quarter one; the set is dropped when that flips.
        self._complete_spot_days_quarters = False
        # Local days whose cached spots came from ENTSO-E's 15-minute product,
        # for an entry billed hourly whose archived month card bills per
        # quarter-hour: the walk fetches such a month on that product, and a
        # day of it fetched on the hourly one before the card was known is
        # fetched again once the card says otherwise.
        self._quarter_grid_days: set[date] = set()
        self._peak_kw: float = 0.0
        self._peak_month: date | None = None
        # Completed months' peaks, keyed by their ISO first-of-month, as far
        # back as coordinator_peak keeps them. The eleven most recent and the
        # running _peak_kw are the twelve Fluvius averages to bill this month.
        self._peak_history: dict[str, float] = {}
        self._last_error: str = ""
        # Set by async_unload_entry. A slow in-flight tick can resume after
        # the entry was unloaded or removed; without this flag it would
        # resurrect a just-deleted Repairs issue or rewrite the removed
        # storage blob (the reload guards in _save_persistent don't fire on
        # a removal, which leaves entry.data unchanged), or contradict the
        # successor coordinator after a reload.
        self._unloaded = False

    @property
    def card_read_by_ocr(self) -> bool:
        """Whether these prices come from an OCR reading of the card.

        True from the moment such a row is adopted until a readable card
        replaces it. A fact about the last card resolved, like
        ``card_unreadable`` beside it, never a property of the supplier.
        """
        return self._card_read_by_ocr

    @property
    def card_unreadable(self) -> bool:
        """Whether this entry's supplier publishes its card as page images.

        Read by ``async_setup_entry`` to decide that a failed first refresh is
        not worth retrying. Derived from the last fetch this coordinator ran,
        so it clears by itself the moment the supplier publishes text again.
        """
        return self._card_unreadable

    def fetch_held_for(self) -> timedelta:
        """How long a refresh nobody asked a tick of would still ask nobody
        for (``MIN_FETCH_INTERVAL``), zero once the next one asks."""
        if self._last_fetch_at is None:
            return timedelta(0)
        left = (
            self._last_fetch_at
            + MIN_FETCH_INTERVAL.total_seconds()
            - self.hass.loop.time()
        )
        return timedelta(seconds=max(left, 0.0))

    async def async_request_reprice(self) -> None:
        """Request a full tick that MIN_FETCH_INTERVAL does not hold: what
        the integration asks for itself, when something it prices with has
        landed or the day or the month turns."""
        self._tick_asked = True
        await self.async_request_refresh()

    async def _async_update_data(self) -> CoordinatorData:
        if not self._tick_asked and self.fetch_held_for():
            # Nothing is priced again either: the slot boundaries push the
            # current price without a tick, and the next tick, at most an
            # hour away, reads the meters. A tick that failed still stands,
            # or the held refresh would mark the entry recovered with
            # nothing tried, and so does an entry with nothing to publish,
            # one set up on a card it cannot read: holding only entries
            # with data let every update of theirs probe the supplier. The
            # first refresh is never held, since no tick has begun.
            _LOGGER.debug(
                "tick less than %s after the last one, held", MIN_FETCH_INTERVAL
            )
            if self.data is None or not self.last_update_success:
                raise UpdateFailed(self._last_error or "the last tick failed")
            return self.data
        self._tick_asked = False
        self._last_fetch_at = self.hass.loop.time()
        began = dt_util.now().date()
        # Lifecycle note: a slow tick that started before an OptionsFlow
        # change of supplier / contract / region / meter sensors can
        # finish *after* HA's reload swapped self.entry.runtime_data to
        # a fresh coordinator. Any inconsistent intermediate state this
        # tick computes from the now-mutated self.entry.data is
        # contained: _save_persistent skips when runtime_data is no
        # longer this coord, the platforms have been torn down so no
        # entity reads our self.data after the swap, and the
        # async_load_persistent guard discards a blob whose stamped
        # tuple disagrees with the current entry.
        try:
            # One recorder read per meter for the whole tick, each window the
            # tick asks for answered from it (energy_meters._recorder_rows).
            with memoise_meter_reads({}):
                data = await self._update_body()
        except UpdateFailed as err:
            # Snapshot age is independent of the current tick's
            # success: if the snapshot was already stale and *this*
            # tick fails for an unrelated reason (ENTSO-E auth,
            # missing DSO, ENTSO-E transient), refresh the
            # stale-snapshot Repairs placeholder with the latest
            # last_error so the user sees the current error rather
            # than whatever failure first raised the issue. Without
            # this the placeholder freezes until the next *clean*
            # tick reaches the bottom of _update_body.
            #
            # When _maybe_refresh_snapshot succeeded (``_last_error``
            # empty) but a downstream step like _build_hourly raised
            # UpdateFailed, fall back to the UpdateFailed message so
            # the placeholder doesn't render as the "unknown" sentinel
            # from _sync_stale_issue.
            if self._snapshot is not None and self._snapshot_fetched_at is not None:
                if not self._last_error:
                    self._last_error = shown_text(str(err))
                self._sync_stale_issue(self._snapshot_overdue())
            raise
        self.priced_day = began
        return data

    async def _async_refresh(self, *args: Any, **kwargs: Any) -> None:
        """A refresh, to its end even when whoever asked for it is cancelled.

        An automation turned off, reloaded or started over cancels the update
        it waits for. Home Assistant marks the entry failed for that, every
        sensor unavailable until the next hourly tick, and arms that tick
        anew. So a refresh is a task of the entry's own, which only an
        unload, a setup that fails or a stop cancels. Here and not in
        async_refresh, which the hourly tick and a requested refresh do not
        go through."""
        await self._last_one_ended()
        self._refreshing = task = self.entry.async_create_background_task(
            self.hass, super()._async_refresh(*args, **kwargs), f"{DOMAIN} refresh"
        )
        await _ended(task)
        # One cancelled with its entry does not cancel the caller.
        if not task.cancelled():
            task.result()

    async def _last_one_ended(self) -> None:
        """Wait for the refresh a cancelled caller left running, which no lock
        holds any more."""
        if self._refreshing is not None:
            await _ended(self._refreshing)

    async def async_request_refresh_after_tick(self) -> None:
        """Request a refresh that a tick still running cannot swallow.

        The debouncer drops a call made while a refresh holds its lock if
        the lock is still held when the cooldown ends, since any call would
        do. Not for the midnight rebuild: the tick still running is the
        month's 23:59 close, built on the old day, so the rebuild has to
        follow it rather than merge into it. Nor for a background fill, whose
        result the tick still running was not priced with. Wait for that
        tick, then ask. Never from inside a tick, which would wait for itself.
        """
        async with self._debounced_refresh.async_lock():
            await self._last_one_ended()
        if (
            self.meter_reads_pending
            and self.entry.state is ConfigEntryState.SETUP_IN_PROGRESS
        ):
            # Setup asks for a tick itself as it ends, and must not share its
            # time with one that reads the meters (issue #107).
            return
        await self.async_request_reprice()

    def async_tick_in_background(self, why: str) -> None:
        """The same for a caller that must not wait for the tick, a form or a
        button among them."""
        self.entry.async_create_background_task(
            self.hass,
            self.async_request_refresh_after_tick(),
            f"{DOMAIN} {why} {self.entry.entry_id}",
        )

    def async_refetch_card(self) -> None:
        """Fetch the card again, past its age, on a tick asked now: what the
        refresh button does. Not the month cards and day-ahead prices the
        refresh action reads again, which stays with administrators, since any
        user may press a button. Counted as a fetch from the press, so presses
        arriving before the tick begins are held as well."""
        self._last_fetch_at = self.hass.loop.time()
        self._force_refresh = True
        self.async_tick_in_background("card refetch")

    async def async_force_refresh(
        self, clear_history: bool = False, *, wait: bool = False
    ) -> None:
        """Force the next coordinator tick to re-fetch the supplier, or with
        ``wait`` run that tick now, once a tick still running has finished,
        and return when it is done.

        Invoked by the be_electricity_prices.refresh service when the user
        wants the integration to pick up a new tariff card or correct an
        error without waiting for the 24h refresh tick. Sets the
        ``_force_refresh`` flag that ``fetch_shared`` honours for one fetch
        (a network failure keeps it for the next tick), clears
        the spot cache, the shared snapshot row, and the negative-fetch
        marker so a sibling coordinator on the same (supplier, contract,
        region) tuple also re-fetches on its next refresh. The current
        ``self._snapshot`` and ``_snapshot_fetched_at`` are intentionally
        kept: a transient fetch failure during the forced refresh
        doesn't blank the entry, and ``_save_persistent`` keeps writing
        the cached snapshot so an HA restart between the forced
        refresh and the next successful tick recovers from disk.

        ``clear_history`` additionally drops ``_historical_spots``, the cache of
        past hourly prices that the year-to-date walk replays. That one is NOT
        cleared by default and deliberately so: refilling it costs a fetch of
        every day since 1 January, in week-sized chunks against a rate-limited
        endpoint, which is far too much to spend on an ordinary refresh.

        It exists because nothing else can repair a bad value in there.
        ``_ensure_historical_spots`` only fetches a day holding fewer than 20 of
        its 24 hours, so a day that is complete but wrong is never revisited,
        and the only other thing that touches the dict is the year-end prune. A
        wrong price therefore skewed its hour of the running bill for the life
        of the entry, and the only escape was deleting and re-adding the entry,
        losing every setting with it.
        """
        if not wait:
            self._ask_for_fetch(clear_history)
            # Behind a tick still holding the lock, the debouncer drops a
            # request whose cooldown ends first, and the service then did
            # nothing until the next hourly tick. Wait for that tick in the
            # background so the service call itself returns at once.
            self.async_tick_in_background("forced refresh")
            return
        # Asked for once a tick still running has ended: it would make the
        # fetch itself, and the one run here then report that none was made
        # (_card_fetched).
        async with self._debounced_refresh.async_lock():
            await self._last_one_ended()
            self._ask_for_fetch(clear_history)
            await self._async_refresh(log_failures=True)

    def _ask_for_fetch(self, clear_history: bool) -> None:
        """Have the next tick fetch the card and the day-ahead again
        (``async_force_refresh``)."""
        self._force_refresh = True
        self._tick_asked = True
        if clear_history:
            # Both caches come off the same fetch, so a service that exists to
            # repair a bad cached price has to drop both or it leaves half the
            # bad hour behind. New dicts rather than emptied ones: a backfill
            # or a bill walk under way prices on the ones it was handed, and
            # wrote the hours it had left at no energy at all.
            self._historical_spots = {}
            self._historical_spot_quarters = {}
            self._complete_spot_days.clear()
            self._spot_day_retry_at.clear()
            self._quarter_grid_days.clear()
            self._spot_generation += 1
        self._spot_cache = {}
        self._spot_cache_day = None
        self._spot_cache_includes_tomorrow = False
        key = self._shared_key()
        _shared_snapshots(self.hass).pop(key, None)
        # Clear the negative-fetch marker too, otherwise the next
        # coordinator tick short-circuits inside _SHARED_FAILURE_TTL
        # and the service appears to do nothing.
        _shared_failed_fetches(self.hass).pop(key, None)
        # And the per-month archive rows. The year-to-date walk runs Jan 1
        # through today INCLUSIVE, so the CURRENT delivery month is cached
        # there too, with no TTL: a supplier that re-issues this month's card
        # (Eneco reissues a corrected volume under the same month) would go on
        # being billed from the first card fetched for the life of the HA
        # process, and this service, which exists precisely to pick up a
        # corrected card, could not clear it. Asked for again rather than
        # dropped, so a month bills on its card until the answer is in.
        for month_key in recall_monthly_rows(self.hass, key):
            _bump_tuple_generation(self.hass, month_key)

    @staticmethod
    def _compute_data_signature(entry: ConfigEntry) -> frozenset[tuple[str, Any]]:
        """Frozen snapshot of every load-bearing entry.data field.

        Used by ``__init__._async_options_updated`` to skip a needless
        reload when the OptionsFlow's no-op finalize wrote
        ``options = {}`` on top of an already-empty options dict (the
        listener fires whenever options changes, even if entry.data
        didn't). Every meaningful field on this integration lives in
        entry.data, so an entry.options change without entry.data
        change can be ignored.

        Each value is compared by its JSON form. A recorded supplier switch
        stores a list of the earlier contracts' settings, and a frozenset
        cannot hold one: built from the values themselves, this would raise in
        the constructor of any entry that had recorded a switch.
        """
        return frozenset(
            (key, json.dumps(value, sort_keys=True, default=str))
            for key, value in entry.data.items()
        )


# ---- snapshot serialization for the HA Store ----------------------------------


# ---- daily-comparison serialization -------------------------------------------
