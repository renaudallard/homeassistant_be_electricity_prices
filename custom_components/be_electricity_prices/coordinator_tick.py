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

"""One update tick, start to finish.

Fetches the card, resolves the signing cohort, then hands the day's prices to
``coordinator_prices`` and the bills to ``coordinator_costs``, and assembles
the CoordinatorData every sensor reads from what they return. What only the
tick decides stays here: the repairs it raises and the static band rates.
"""

from __future__ import annotations

import asyncio
import logging
from calendar import monthrange
from collections.abc import Iterable
from contextlib import suppress
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from . import energy_meters
from .brugel import ensure_power_term
from .cohort import _cohort_legs, _CohortLegs, ytd_window_start
from .const import (
    CONF_CARD_ARCHIVE,
    CONF_CONTRACT,
    CONF_DSO,
    CONF_DSO_TARIFF_MODE,
    CONF_EV_HOME_CHARGING_RATE,
    CONF_METER,
    CONF_REGION,
    CONF_SUPPLIER,
    DEFAULT_CARD_ARCHIVE,
    DEFAULT_EV_HOME_CHARGING_RATE,
    DOMAIN,
    DSO_MODE_BI_HORAIRE,
    MEASURED_FULL_YEAR_DAYS,
    METER_MONO,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    RESOLUTION_HOURLY,
    RESOLUTION_QUARTER,
    SUPPLIER_CUSTOM,
)
from .contract_periods import (
    PricedPeriods,
    previous_rows,
    reads_energy_fund_table,
)
from .coordinator_costs import TickCosts, held_costs_blob
from .coordinator_data import (
    CoordinatorData,
    month_window_reset,
    ytd_window_reset,
)
from .coordinator_persist import settings_digest
from .creg_ev import (
    ensure_rates as ensure_ev_rates,
)
from .creg_ev import (
    quarter_start as ev_quarter_start,
)
from .creg_ev import (
    rate_for as ev_rate_for,
)
from .energy_fund import ensure_energy_fund, ensure_energy_fund_archive
from .energy_meters import noting_failed_reads
from .excise_law import ensure_excise_law
from .fees import (
    _capacity_rate,
    _compute_capacity,
    _compute_prosumer,
    bills_capacity,
    days_in_year,
)
from .fluvius import ensure_analog_surcharge, ensure_tariff_sheet
from .injection import (
    _compute_injection_price,
    _injection_follows_spot,
    _static_injection_bands,
)
from .law_archive import ensure_law_archive
from .meter_outages import LEAD_DAYS
from .meter_warm import KeptRows, warm_meter_reads
from .network_archive import ensure_network_archive
from .pricing import (
    PriceBreakdown,
    static_breakdown,
    yearly_fixed_fee_for_meter,
)
from .providers import (
    SupplierExtractor,
    SupplierSnapshot,
)
from .providers import (
    get as get_extractor,
)
from .providers._rates import DynamicRates, EnergyRates, SpotMonthlyRates
from .signing_card import (
    billed_signing_card,
    signing_card_cached,
    signing_day_card,
)
from .signing_month import _tariff_card_month
from .snapshot_resolve import (
    analog_meter,
    ensure_custom_network,
    ensure_delivery_year_sheet,
    reads_network_sheet,
)
from .spot_stats import _injection_is_quarter_hourly
from .vat_rates import ensure_vat_rates

_LOGGER = logging.getLogger(__name__)

# How long setup's own refresh may spend on what the regulators and the law
# publish. Read one after another on a network that swallows packets, they and
# the card and the day-ahead sources after them passed the 300 s Home Assistant
# gives the start-up stage setup runs in, and an entry cancelled there is not
# retried.
_SETUP_READ_BUDGET = 45.0


class _TickMixin:
    """Mixed into BePricesCoordinator."""

    # State the concrete class owns, declared as BARE annotations with no
    # value: a valued class attribute would change hasattr() and instance-dict
    # behaviour. __init__ over there is what actually creates these.
    _held_costs: dict[str, Any] | None
    _last_error: str
    _meter_reads_deferred: bool
    _meter_rows: dict[str, KeptRows]
    _peak_kw: float
    _peak_month: date | None
    _previous_priced: PricedPeriods | None
    _priced: SupplierSnapshot | None
    _tick_spots: dict[datetime, float]
    _session: aiohttp.ClientSession
    _signing_day_deferred: bool
    _supplier_tuple: tuple[str, str, str]
    _unloaded: bool
    _snapshot: SupplierSnapshot | None
    _snapshot_raw: SupplierSnapshot | None
    _spot_source: str
    entry: ConfigEntry
    _card_read_by_ocr: bool
    hass: HomeAssistant
    meter_reads_pending: bool

    if TYPE_CHECKING:
        # Provided by DataUpdateCoordinator and the sibling mixins. Declared
        # for the type checker rather than inherited, so each mixin is checked
        # on its own and BePricesCoordinator's bases say how they compose. The
        # one mixin composed anywhere else is the profiles mixin, which the
        # spots mixin extends.
        async def _ensure_annual_volume(self) -> None: ...
        async def async_request_refresh_after_tick(self) -> None: ...
        async def _maybe_refresh_snapshot(self) -> None: ...
        async def _save_persistent(self) -> None: ...
        async def _track_monthly_peak(self) -> None: ...
        def _billed_peak_kw(self) -> float: ...
        def _peak_window(self) -> dict[str, float]: ...
        def _refresh_custom_snapshot(self) -> None: ...
        def _reresolve_snapshot(self) -> None: ...
        def _snapshot_age_hours(self) -> float: ...
        def _snapshot_overdue(
            self, unread_hours: int = ..., ended_days: int = ...
        ) -> bool: ...
        def _sync_brussels_power_term_issue(self) -> None: ...
        def _sync_connection_fee_issue(self) -> None: ...
        def _sync_excise_law_issue(self) -> bool: ...
        def _sync_deprecated_supplier_issue(self) -> None: ...
        def _sync_withdrawn_contract_issue(self) -> None: ...
        def _card_is_final(self) -> bool: ...
        def _sync_direct_debit_unanswered_issue(
            self, signing: SupplierSnapshot | None
        ) -> None: ...
        def _sync_recorder_issue(self) -> None: ...
        def _sync_time_zone_issue(self) -> None: ...
        def _sync_exclusive_night_gap_issue(self) -> None: ...
        def _sync_impact_gap_issue(self) -> None: ...
        def _sync_prosumer_gap_issue(self) -> None: ...
        def _sync_feed_in_uncredited_issue(self) -> None: ...
        def _sync_compensation_kva_issue(self) -> None: ...
        def _sync_register_pair_issue(self) -> None: ...
        def _sync_stale_issue(self, stale: bool) -> None: ...
        def _build_hourly(
            self,
            snap: SupplierSnapshot,
            spot_prices: dict[datetime, float],
            monthly_mean: float | None = None,
        ) -> dict[datetime, PriceBreakdown]: ...
        def _build_injection_hourly(
            self,
            injection_snapshot: SupplierSnapshot,
            energy: EnergyRates,
            spot_prices: dict[datetime, float],
            grid_keys: Iterable[datetime],
        ) -> dict[datetime, float]: ...
        async def _held_tick_costs(self) -> TickCosts: ...
        async def _tick_costs(
            self,
            priced: SupplierSnapshot,
            injection_snapshot: SupplierSnapshot,
            energy_mean: float | None,
            spp_weighted: bool,
            rlp_weighted: bool,
            allocating: bool,
            billed_peak: float,
        ) -> TickCosts: ...
        def _tick_injection_leg(
            self,
            priced: SupplierSnapshot,
            spot_prices: dict[datetime, float],
            plain_mean: float | None,
            spp_weighted: bool,
        ) -> SupplierSnapshot: ...
        def _tick_month_means(
            self,
            priced: SupplierSnapshot,
            spot_prices: dict[datetime, float],
            rlp_weighted: bool,
        ) -> tuple[float | None, float | None]: ...
        async def _tick_profiles(
            self, priced: SupplierSnapshot, spot_prices: dict[datetime, float]
        ) -> tuple[bool, bool, bool]: ...
        async def _tick_spot_prices(
            self, priced: SupplierSnapshot
        ) -> dict[datetime, float]: ...

    def _schedule_signing_day(self) -> None:
        """Read the card of the day the entry signed off the setup path,
        where the first tick found it not held, and price again once it is
        in (``signing_day_card``)."""
        supplier, contract, region = self._supplier_tuple
        extractor = get_extractor(supplier)
        month = _tariff_card_month(self.entry)
        if month is None or signing_card_cached(
            self.hass, extractor, contract, region, month, self.entry
        ):
            return
        self.entry.async_create_background_task(
            self.hass,
            self._fill_signing_day(extractor, month),
            f"{DOMAIN}_signing_day_{self.entry.entry_id}",
        )

    async def _fill_signing_day(
        self, extractor: SupplierExtractor, month: date
    ) -> None:
        """The background half of ``_schedule_signing_day``."""
        _supplier, contract, region = self._supplier_tuple
        card = await signing_day_card(
            self.hass, self._session, extractor, contract, region, month, self.entry
        )
        if card is not None and not self._unloaded:
            await self.async_request_refresh_after_tick()

    async def _ensure_published_rates(self) -> None:
        """Read the network sheets, the VAT rate, the excise and the energy
        fund this entry bills, each once a day at most."""
        # The excise the law sets, read before the card is resolved, which
        # cannot await, and for every entry, since every residential card's
        # excise is resolved against it. First, since a social tariff entry
        # publishes nothing without it and setup's budget may run out below.
        await ensure_excise_law(self._session)
        await self._ensure_network_sheets(dt_util.now().year)
        # The month's VAT rate, read before the card is resolved like the sheets
        # above, and from the card archive, so only where the entry reads it;
        # with it what the law billed each month the law no longer gives.
        if self.entry.data.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE):
            await ensure_vat_rates(self._session)
            await ensure_law_archive(self._session)
            # And what it kept of the network sheets, for an entry that may
            # take its network from one: a month its own reading does not cover.
            if reads_network_sheet(self.entry.data):
                await ensure_network_archive(self._session)
        # The energy fund of a connection nobody is domiciled at, where this
        # one says so, read before the card is resolved for the same reason.
        if reads_energy_fund_table(self.entry.data):
            await ensure_energy_fund(self._session)
            # And the years the card archive kept, for one the page dropped.
            if self.entry.data.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE):
                await ensure_energy_fund_archive(self._session)

    async def _ensure_network_sheets(self, year: int) -> None:
        """Read what the regulators publish of ``year``'s network and this
        entry bills."""
        # Sibelga's power term, for a Brussels entry whose card prints only the
        # metering half of the fixed charge. One small PDF a year, cached for
        # the life of the process, and the resolver leaves the card alone
        # until it is there, so a slow or blocked Brugel costs nothing but the
        # gap the entry already had.
        #
        # Before the snapshot for the same reason the volume is: _resolve_snapshot
        # reads it out of the cache synchronously and cannot await, so fetching
        # afterwards left the card resolved without the term for the whole tick
        # that fetched it, 50,07 EUR/year short on a Brussels Bolt entry and
        # disagreeing with what the next tick would say.
        if self.entry.data.get(CONF_REGION) == REGION_BRUSSELS:
            await ensure_power_term(self._session, year)
        # The VREG network ceiling, off Fluvius's tariff sheet, for a Flemish
        # entry and for the same reason, and on an analog meter its own area's
        # kWh rate, the year before standing in until Fluvius publishes one,
        # which a meter replaced this year still bills its first days on.
        if self.entry.data.get(CONF_REGION) == REGION_FLANDERS:
            await ensure_tariff_sheet(self._session, year)
            if analog_meter(self.entry.data, date(year, 1, 1)):
                await ensure_analog_surcharge(
                    self._session, year, str(self.entry.data.get(CONF_DSO, ""))
                )
        # An entry taking its network off its region's sheet: a custom one
        # that asks for it, a withdrawn product past its card's year, and one
        # whose cards may print an earlier year's table.
        await ensure_custom_network(self._session, self.entry.data, year)
        # And any other entry holding a card of another year, which bills the
        # year's months off the year's own sheet once it is out.
        await ensure_delivery_year_sheet(
            self._session, self.entry.data, self._snapshot_raw, year
        )

    async def _update_body(self) -> CoordinatorData:
        # Setup's own refresh reads no meter: the day's results and the costs
        # come back from the store, and setup asks for the refresh that reads
        # them once Home Assistant is no longer waiting (issue #107).
        deferred = self._meter_reads_deferred
        self._meter_reads_deferred = False
        # The settings the costs are priced under, stored with them.
        inputs = settings_digest(self.entry)
        self._sync_deprecated_supplier_issue()
        self._sync_withdrawn_contract_issue()
        # Before the snapshot, because _set_snapshot resolves the volume
        # tranche and the network ceiling against it; _reresolve_snapshot
        # below catches the card that was already in hand.
        if not deferred:
            # The widest window any read below asks for: the trailing year of
            # the volume, last year's same days for the projection and the
            # year to date, each read a day before its first, and from the
            # days a measured volume looks ahead of its window for an outage
            # the window begins in (meter_outages.LEAD_DAYS).
            today = dt_util.now().date()
            await warm_meter_reads(
                self.hass,
                self.entry,
                min(
                    today - timedelta(days=MEASURED_FULL_YEAR_DAYS + 3 + LEAD_DAYS),
                    ytd_window_start(self.entry, today) - timedelta(days=2 + LEAD_DAYS),
                ),
                today,
                self._meter_rows,
            )
            await self._ensure_annual_volume()
        # What the regulators and the law publish, each read in turn. Setup's own
        # refresh gives them one budget between them and goes on with what the
        # store holds: the refresh setup asks for next reads the rest.
        deadline = self.hass.loop.time() + _SETUP_READ_BUDGET if deferred else None
        with suppress(TimeoutError):
            async with asyncio.timeout_at(deadline):
                await self._ensure_published_rates()
        if self.entry.data.get(CONF_SUPPLIER) == SUPPLIER_CUSTOM:
            self._refresh_custom_snapshot()
        else:
            await self._maybe_refresh_snapshot()
        self._reresolve_snapshot()
        # On 31 December the table holds the hours of 1 January, billed off the
        # new year's sheets once they are out (``_proxy_for_month``). Setup's
        # own refresh leaves them to the one it asks for next.
        today = dt_util.now().date()
        tomorrow = today + timedelta(days=1)
        if tomorrow.year != today.year and not deferred:
            await self._ensure_network_sheets(tomorrow.year)
        # A social tariff card whose month the law has not been read for has
        # no excise to bill, nor has a card printing no federal levy. Nothing
        # is published until it has: the excise is the law's rate, the
        # protected customer's own on the social tariff, and leaving it out
        # would not be the bill.
        if self._sync_excise_law_issue():
            raise UpdateFailed(
                "the excise is not known yet: the law could not be read from Justel"
            )
        await self._track_monthly_peak()
        # Only for an entry that ticked the box, which is the one thing that
        # lets it contact creg.be. Independent of the card: a failure only
        # leaves its own sensor as is. One date for the fetch, the rate and its
        # quarter, so the record can never name one quarter and carry another's
        # rate.
        ev_rate: float | None = None
        ev_quarter: date | None = None
        if self.entry.data.get(
            CONF_EV_HOME_CHARGING_RATE, DEFAULT_EV_HOME_CHARGING_RATE
        ):
            ev_today = dt_util.now().date()
            with suppress(TimeoutError):
                async with asyncio.timeout_at(deadline):
                    await ensure_ev_rates(self.hass, self._session, ev_today)
            ev_rate = ev_rate_for(self.entry.data.get(CONF_REGION, ""), ev_today)
            ev_quarter = ev_quarter_start(ev_today)

        if self._snapshot is None:
            raise UpdateFailed(
                f"no supplier snapshot available: {self._last_error or 'cold start'}"
            )

        # Resolve the signing-cohort energy leg for a contract that names a
        # cohort month: a fixed / dynamic contract signed months ago bills at
        # the rate it locked in, not today's card. ``priced`` splices that leg
        # onto the current delivery-month DSO / tax / injection overlays and is
        # read at every energy-pricing site below. ``self._snapshot`` is never
        # mutated: it is persisted and seeds the shared (supplier, contract,
        # region) cache row that sibling entries on a different cohort month
        # adopt, so baking cohort energy into it would mis-price co-tenants;
        # ``priced`` is a per-tick local. A no-op (``priced is self._snapshot``)
        # only when the entry names neither a tariff card month nor a start
        # date: the card month decides and the start date is its fallback
        # (_tariff_card_month), so an entry carrying just the card month is on
        # a cohort like any other (issue #96).
        #
        # Not cached_only on the first tick, unlike the month cards the walk
        # below defers: the price table this tick publishes is built from the
        # signing card, so deferring it would serve a cohort entry the current
        # card's rate until the fill came back. _persisted_months keeps that
        # one row on disk, so a setup fetches it the first time, again after a
        # schema bump drops the stored rows, and once the row kept is a day old
        # where it is provisional or says that the month had no card.
        #
        # The card of the day the entry signed is another matter: finding it
        # can mean reading several of the supplier's PDFs, so the first tick
        # takes it off the cache alone, its month's card standing in, and it
        # is read in the background (``_schedule_signing_day``).
        day_deferred = self._signing_day_deferred
        self._signing_day_deferred = False

        async def priced_on(
            snapshot: SupplierSnapshot,
        ) -> tuple[_CohortLegs, SupplierSnapshot]:
            cohort = await _cohort_legs(
                self.hass,
                self._session,
                get_extractor(self.entry.data[CONF_SUPPLIER]),
                self.entry.data[CONF_CONTRACT],
                self.entry.data.get(CONF_REGION, ""),
                self.entry,
                snapshot,
                day_cached_only=day_deferred,
            )
            # A contract that locks its offtake formula locks the feed-in one
            # with it, so the credit follows the signing card too (issue #85).
            return cohort, cohort.splice(snapshot)

        cohort, priced = await priced_on(self._snapshot)
        if day_deferred:
            self._schedule_signing_day()
        # The spot fetch and the historical walk decide their grid off the
        # leg that is priced, so it has to be on the coordinator before either
        # runs.
        self._priced = priced

        spot_prices = await self._tick_spot_prices(priced)
        # The hours the running month's index is billed on, beside the cache,
        # which a Bolt variable card's registers are rebuilt on too.
        self._tick_spots = spot_prices
        spp_weighted, rlp_weighted, allocating = await self._tick_profiles(
            priced, spot_prices
        )
        # A Bolt variable card is rebuilt on the running month's day-ahead
        # (``month_registers``), which the two steps above may just have
        # fetched or weighted, the first of a month included: resolved again
        # where that moved its stamp, and priced again with it. Nothing is
        # resolved where it did not.
        held = self._snapshot
        self._reresolve_snapshot()
        if self._snapshot is not held and self._snapshot is not None:
            cohort, priced = await priced_on(self._snapshot)
            self._priced = priced
        plain_mean, energy_mean = self._tick_month_means(
            priced, spot_prices, rlp_weighted
        )

        try:
            hourly = self._build_hourly(priced, spot_prices, energy_mean)
        except KeyError as err:
            # The fresh snapshot does not contain the user's configured
            # DSO: typically a regex drift on a new card. Surface a
            # clean UpdateFailed instead of bubbling KeyError through HA
            # core; the coordinator keeps serving the last good data.
            # Read CONF_DSO defensively: a corrupt entry that lost the
            # key would otherwise re-raise KeyError on the format
            # string and mask the original error.
            raise UpdateFailed(
                f"snapshot missing DSO {self.entry.data.get(CONF_DSO)!r}: {err}"
            ) from err

        capacity_cost = 0.0
        capacity_rate = None
        billed_peak = 0.0
        if bills_capacity(self.entry.data):
            billed_peak = self._billed_peak_kw()
            capacity_rate = _capacity_rate(self._snapshot, self.entry)
            # The running month's charge, its days' share of the year's, as
            # the bill and the year-to-date walk count it.
            today = dt_util.now().date()
            capacity_cost = (
                _compute_capacity(self._snapshot, self.entry, billed_peak)
                * monthrange(today.year, today.month)[1]
                / days_in_year(today.year)
            )

        peak_window = self._peak_window()
        # The supplier's part held at the card signed on, as the bill counts it.
        prosumer_cost = _compute_prosumer(priced, self.entry)
        injection_snapshot = self._tick_injection_leg(
            priced, spot_prices, plain_mean, spp_weighted
        )
        injection_price = _compute_injection_price(
            injection_snapshot, self.entry, spot_prices
        )
        if deferred or not energy_meters.recorder_loaded(self.hass):
            # Without the recorder no meter can be read, now or later.
            costs = await self._held_tick_costs()
        else:
            with noting_failed_reads() as failed:
                costs = await self._tick_costs(
                    priced,
                    injection_snapshot,
                    energy_mean,
                    spp_weighted,
                    rlp_weighted,
                    allocating,
                    billed_peak,
                )
            if failed:
                # A busy recorder answers a read with nothing, which prices
                # the year as fees alone, and the cost sensors are TOTAL: a
                # short figure for one hour is a dip and a jump kept in the
                # long-term statistics for good. The last costs published
                # stand in, or unknown where they no longer cover the window,
                # and the next tick reads again.
                _LOGGER.debug(
                    "Recorder did not answer for %s; keeping the last costs",
                    energy_meters.meter_settings(self.hass, failed),
                )
                costs = await self._held_tick_costs()
            else:
                self._held_costs = held_costs_blob(self.entry, costs, inputs)
        self.meter_reads_pending = deferred
        # Setup's own tick stays light; the next one starts the day's check,
        # before the save below, which keeps the month its first run begins
        # the watch with.
        if not deferred:
            # Local: the backfill it runs imports the coordinator this mixin
            # is part of.
            from .price_history import schedule_price_history

            schedule_price_history(self)  # type: ignore[arg-type]

        await self._save_persistent()

        age = self._snapshot_age_hours()
        stale = self._snapshot_overdue()
        self._sync_stale_issue(stale)
        self._sync_recorder_issue()
        self._sync_time_zone_issue()
        self._sync_exclusive_night_gap_issue()
        self._sync_impact_gap_issue()
        self._sync_connection_fee_issue()
        self._sync_prosumer_gap_issue()
        self._sync_feed_in_uncredited_issue()
        self._sync_compensation_kva_issue()
        self._sync_register_pair_issue()
        # The signing card as parsed: the resolved one has the unanswered
        # question settled as no, which clears a credit granted only to a
        # direct-debit payer. None while the month's card is not in yet, when
        # the credit is withheld anyway, and today's where no archive has it.
        signed_on = self._snapshot_raw
        month = _tariff_card_month(self.entry)
        if costs.signing is not self._snapshot and month is not None:
            signed_on = billed_signing_card(
                self.hass,
                get_extractor(self.entry.data[CONF_SUPPLIER]),
                self.entry.data[CONF_CONTRACT],
                self.entry.data.get(CONF_REGION, ""),
                month,
                self.entry,
                self._snapshot_raw,
            )
        self._sync_direct_debit_unanswered_issue(signed_on)
        self._sync_brussels_power_term_issue()

        # Compute static peak/offpeak breakdowns for the Energy Dashboard.
        # These are the constant all-in rates for day and night, independent
        # of the current time. None for dynamic/TOU contracts or impact tariff.
        # A monthly leg is constant for the month, so it takes the mean its
        # price table was built on; without it every card priced on the
        # month's index left both sensors unavailable.
        dso_key = self.entry.data.get(CONF_DSO, "")
        region = self.entry.data.get(CONF_REGION, "")
        dso_mode = self.entry.data.get(CONF_DSO_TARIFF_MODE, DSO_MODE_BI_HORAIRE)
        try:
            static_peak = static_breakdown(
                priced, dso_key, region, "peak", dso_mode, energy_mean
            )
            static_offpeak = static_breakdown(
                priced, dso_key, region, "offpeak", dso_mode, energy_mean
            )
        except KeyError:
            # DSO not in snapshot, which happens for custom entries or incomplete
            # cards. The sensors will be unavailable, which is correct.
            static_peak = None
            static_offpeak = None

        # Static injection (feed-in) rates for bi-hourly meters. None when the
        # contract has a single injection rate, is spot-indexed, or has TOU slots.
        # Trevion Vast and similar cards print separate day/night injection rates.
        # Read off the leg the feed-in is credited on, so a pair indexed on the
        # month (Engie's social card) shows the delivery month's rates rather
        # than the printed ones.
        static_inj_peak, static_inj_offpeak = _static_injection_bands(
            injection_snapshot.injection
        )
        # On the curve's own slots where the card credits the feed-in per
        # quarter-hour: a Bolt fixed card's price table is hourly, its feed-in
        # is not.
        injection_hourly = self._build_injection_hourly(
            injection_snapshot,
            priced.energy,
            spot_prices,
            spot_prices.keys()
            if _injection_is_quarter_hourly(priced, self.entry.data)
            else hourly.keys(),
        )

        return CoordinatorData(
            hourly=hourly,
            # Read off the table, not the leg: a quarter-hour leg priced on an
            # hourly stand-in (the persisted cache during an outage, or a
            # PT60M answer) carries hourly keys, and slot lookups on the
            # 15-minute grid over them read unknown or the next hour's price.
            resolution=(
                RESOLUTION_QUARTER
                if any(slot.minute for slot in hourly)
                else RESOLUTION_HOURLY
            ),
            snapshot_publication=self._snapshot.publication_label,
            signing_card=cohort.card,
            snapshot_age_hours=age,
            snapshot_stale=stale,
            snapshot_valid_until=self._snapshot.valid_until,
            card_is_final=self._card_is_final(),
            energy_follows_spot=isinstance(priced.energy, DynamicRates),
            injection_follows_spot=_injection_follows_spot(
                injection_snapshot.injection, priced.energy
            ),
            last_error=self._last_error,
            card_read_by_ocr=self._card_read_by_ocr,
            spot_source=self._spot_source,
            # The mean the price table was built on, and only where it is a
            # month's: a quarter-indexed leg bills its quarter's.
            energy_index_mtd=(
                energy_mean
                if isinstance(priced.energy, SpotMonthlyRates)
                and not priced.energy.quarter_indexed
                else None
            ),
            monthly_peak_kw=self._peak_kw,
            monthly_peak_month=self._peak_month,
            capacity_billed_peak_kw=billed_peak,
            capacity_peak_months=len(peak_window),
            capacity_peak_window=peak_window,
            capacity_rate_eur_per_kw_year=capacity_rate,
            capacity_cost_eur=capacity_cost,
            prosumer_cost_eur=prosumer_cost,
            injection_price_eur_per_kwh=injection_price,
            injection_hourly=injection_hourly,
            injection_resolution=(
                RESOLUTION_QUARTER
                if any(slot.minute for slot in injection_hourly)
                else RESOLUTION_HOURLY
            ),
            yearly_fixed_fee_eur=yearly_fixed_fee_for_meter(
                priced.energy,
                self.entry.data.get(CONF_METER, METER_MONO),
            ),
            energy_fund_eur_per_month=self._snapshot.taxes.energy_fund_eur_per_month,
            ev_home_charging_rate_eur_per_kwh=ev_rate,
            ev_home_charging_quarter_start=ev_quarter,
            current_year_cost_eur=costs.current_year_cost,
            previous_contracts=previous_rows(self._previous_priced, costs.periods),
            current_month_cost_eur=costs.month_cost,
            current_year_cost_reset=ytd_window_reset(self.entry, costs.window_now),
            current_month_cost_reset=month_window_reset(self.entry, costs.window_now),
            ytd_diagnostics=costs.ytd_breakdown or None,
            month_diagnostics=costs.month_breakdown or None,
            projected_year_cost_eur=costs.projected_year_cost,
            projection_diagnostics=costs.projection_breakdown or None,
            projected_year_consumption_kwh=costs.projected_consumption,
            projected_year_injection_kwh=costs.projected_injection,
            volume_projection_diagnostics=costs.volume_breakdown,
            rolling_year_consumption_kwh=costs.rolling_consumption,
            rolling_year_injection_kwh=costs.rolling_injection,
            rolling_volume_diagnostics=costs.rolling_breakdown,
            year_end_cost_eur=costs.year_end_cost,
            year_end_diagnostics=costs.year_end_breakdown,
            static_peak_price=static_peak,
            static_offpeak_price=static_offpeak,
            static_injection_peak=static_inj_peak,
            static_injection_offpeak=static_inj_offpeak,
        )
