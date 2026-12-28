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

"""The costs half of an update tick.

The year and the month to date, the rolling-year and year-end projections and
the calendar year's volumes, handed back to the tick as one record. With them
the background fill of the archived month cards and the pricing of the
contracts held earlier in the year.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import energy_meters
from .cohort import (
    _cohort_legs,
    _effective_snapshot_for_month,
    signing_month_snapshot,
    ytd_window_start,
)
from .const import (
    CONF_API_KEY,
    CONF_CONTRACT,
    CONF_KEYLESS_SPOTS,
    CONF_REGION,
    CONF_SOLAR_REGIME,
    CONF_SUPPLIER,
    DOMAIN,
    SOLAR_REGIME_COMPENSATION,
    SOLAR_REGIME_INJECTION,
    WELCOME_CREDIT_ANNIVERSARY,
)
from .contract_periods import (
    ContractPeriod,
    PricedPeriods,
    current_period_start,
    ensure_period_analog_rates,
    keep_settled,
    periods_key,
    periods_need_rlp,
    periods_need_spots,
    previous_costs,
    previous_periods,
    price_previous_periods,
)
from .coordinator_data import (
    month_window_reset,
    month_window_start,
    ytd_window_reset,
)
from .coordinator_persist import settings_digest
from .energy_meters import noting_failed_reads
from .fees import (
    billed_peak_for,
    bills_capacity,
)
from .first_year import first_year_volume
from .period_cards import period_card
from .projected_cost import _compute_projected_year_cost
from .projected_volume import _compute_projected_year_kwh, _compute_rolling_year_kwh
from .providers import (
    ExtractorError,
    SupplierSnapshot,
)
from .providers import (
    get as get_extractor,
)
from .signing_month import credited_from
from .snapshot_months import archived_months_present
from .snapshot_resolve import analog_meter
from .snapshot_store import _monthly_snapshots
from .spot_stats import index_window_start, own_day_ahead, quarter_start
from .synergrid import RlpWeights, SppWeights
from .welcome_credit import (
    FirstYearVolume,
    grants_a_welcome_credit,
    last_credited_day,
)
from .year_end_cost import _compute_year_end_cost
from .ytd_cost import _compute_current_year_cost, window_welcome_credit

_LOGGER = logging.getLogger(__name__)

# How long an earlier contract's pricing that could not price a period waits
# before it is tried again. Just under the hourly tick, so the next one asks
# rather than the one after it, and well over the few seconds between the
# refresh a pricing asks for and the tick that answers it.
_PREVIOUS_RETRY = timedelta(minutes=50)

# The figures a refresh that read the meters published and the first refresh
# after a restart publishes again, before it reads any (_held_tick_costs).
_HELD_FIGURES = (
    "current_year_cost",
    "month_cost",
    "projected_year_cost",
    "projected_consumption",
    "projected_injection",
    "rolling_consumption",
    "rolling_injection",
    "year_end_cost",
)


@dataclass(frozen=True, slots=True)
class TickCosts:
    """What the costs half of a tick hands back to the tick that publishes it."""

    window_now: datetime
    periods: list[ContractPeriod]
    current_year_cost: float | None
    month_cost: float | None
    ytd_breakdown: dict[str, float]
    month_breakdown: dict[str, float]
    signing: SupplierSnapshot
    projected_year_cost: float | None
    projection_breakdown: dict[str, Any]
    projected_consumption: float | None
    projected_injection: float | None
    volume_breakdown: dict[str, dict[str, Any]]
    rolling_consumption: float | None
    rolling_injection: float | None
    rolling_breakdown: dict[str, dict[str, Any]]
    year_end_cost: float | None
    year_end_breakdown: dict[str, Any]


def credit_accrued_before(
    signing: SupplierSnapshot, start: date | None, year_from: date, month_from: date
) -> bool:
    """Whether a welcome credit can have reached the year's days before the
    month, which is when the month's share has to be told from the year's.

    A lump is credited on one day, so it counts only where that day fell
    among them; a pro-rata credit accrues on every first-year day that did.
    """
    if start is None or month_from <= max(start, year_from):
        return False
    if not grants_a_welcome_credit(signing):
        return False
    last = last_credited_day(signing, start)
    if signing.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY:
        return year_from <= last < month_from
    return last >= year_from


# What both walks leave as sums over their days, so the year's less the
# month's are the year's to the day before the month.
_SUMMED = (
    "welcome_credit_eligible_eur",
    "consumption_ytd_kwh",
    "injection_ytd_kwh",
    "energy_component_ytd_eur",
    "credit_energy_component_eur",
    "credit_consumption_kwh",
)


def credit_before_month(
    signing: SupplierSnapshot,
    entry: ConfigEntry,
    year_from: date,
    month_from: date,
    year: Mapping[str, float],
    month: Mapping[str, float],
    metered: FirstYearVolume | None = None,
) -> float:
    """The welcome credit the year to date had reached by the day before the
    month, off the two windows the tick has walked, and on the first contract
    year's own volume once it has closed, as the year's walk priced it.

    Nothing where the credit cannot have reached those days. A lump paid in
    them is the year's own, which keeps one value once paid. A pro-rata credit
    is priced on the year's figures less the month's: each walk leaves sums
    over its own days, so what is left is the year to the day before the month,
    which then needs no walk of its own. A third one over those days cost a
    year's walk on every tick: 0,26 s on a per-day walk and 0,81 s on a
    per-hour one, on a Raspberry Pi.
    """
    start = credited_from(entry)
    if not credit_accrued_before(signing, start, year_from, month_from):
        return 0.0
    if signing.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY:
        return year.get("welcome_credit_eur", 0.0)
    earlier = {key: year.get(key, 0.0) - month.get(key, 0.0) for key in _SUMMED}
    return window_welcome_credit(
        signing,
        entry,
        year_from,
        month_from - timedelta(days=1),
        earlier["welcome_credit_eligible_eur"],
        earlier,
        metered,
    )


def held_costs_blob(
    entry: ConfigEntry, costs: TickCosts, inputs: str
) -> dict[str, Any]:
    """``costs`` as the entry's store keeps them for ``_held_tick_costs``.

    With the windows they cover and the settings they were priced under,
    ``inputs``, the digest the tick took before it read anything: an edit
    saved while the tick runs reloads the entry, but the tick finishes
    first. A restart serves them only while both still hold.
    """
    blob: dict[str, Any] = {name: getattr(costs, name) for name in _HELD_FIGURES}
    blob["inputs"] = inputs
    blob["year_reset"] = ytd_window_reset(entry, costs.window_now).isoformat()
    blob["month_reset"] = month_window_reset(entry, costs.window_now).isoformat()
    return blob


class _CostsMixin:
    """Mixed into BePricesCoordinator."""

    # State the concrete class owns, declared as BARE annotations with no
    # value: a valued class attribute would change hasattr() and instance-dict
    # behaviour. __init__ over there is what actually creates these.
    _held_costs: dict[str, Any] | None
    _historical_spot_quarters: dict[datetime, list[float]]
    _historical_spots: dict[datetime, float]
    _spot_generation: int
    _previous_priced: PricedPeriods | None
    _previous_pricing: asyncio.Task[None] | None
    _previous_tried: tuple[str, datetime] | None
    _year_end_memo: tuple[tuple[Any, ...], float | None, dict[str, Any]] | None
    _rlp_blend: str
    _rlp_fetched_at: datetime | None
    _rlp_weights: RlpWeights
    _rlp_weights_year: int | None
    _walk_rlp_blend: str | None
    _session: aiohttp.ClientSession
    _snapshot: SupplierSnapshot | None
    _snapshot_raw: SupplierSnapshot | None
    _spp_fetched_at: datetime | None
    _spp_weights: SppWeights
    _spp_weights_year: int | None
    _supplier_tuple: tuple[str, str, str]
    entry: ConfigEntry
    _month_cards_deferred: bool
    _unloaded: bool
    hass: HomeAssistant

    if TYPE_CHECKING:
        # Provided by DataUpdateCoordinator and the sibling mixins. Declared
        # for the type checker rather than inherited, so each mixin is checked
        # on its own and BePricesCoordinator's bases say how they compose. The
        # one mixin composed anywhere else is the profiles mixin, which the
        # spots mixin extends.
        async def _ensure_historical_spots(
            self,
            start: date,
            end: date,
            api_key: str | None = None,
            *,
            keyless: bool = False,
        ) -> None: ...
        async def _ensure_rlp_weights(self, blend: str = "distinct") -> None: ...
        async def async_request_refresh_after_tick(self) -> None: ...
        def walk_index_weights(self) -> RlpWeights | None: ...
        def _billed_peak_kw(self) -> float: ...
        def _billed_peaks_by_month(self) -> dict[str, float]: ...
        def _ytd_months(self, today: date) -> list[date]: ...
        def _year_months(self, today: date) -> list[date]: ...

    async def _tick_costs(
        self,
        priced: SupplierSnapshot,
        injection_snapshot: SupplierSnapshot,
        energy_mean: float | None,
        spp_weighted: bool,
        rlp_weighted: bool,
        allocating: bool,
        billed_peak: float,
    ) -> TickCosts:
        """The bills: the year and the month to date, the projections and the year end."""
        # _update_body raised before calling this when there was no card.
        assert self._snapshot is not None
        ytd_breakdown: dict[str, float] = {}
        # FIRST tick only, and only when that tick runs inside config-entry
        # setup, for the same reason the year's spots are deferred above. The
        # year-to-date walk bills each past month with that month's own
        # archived card, one PDF apiece, and a Frank Energie card takes about
        # 25 s to lay out on a Raspberry Pi: 226 s for a September start,
        # against the 300 s Home Assistant allows the whole of bootstrap
        # stage 2. That is what cancelled setup in issue #88.
        #
        # So walk the months against whatever cards the process already holds
        # (after a restart, the ones restored from the store), and fetch the
        # rest in the background. What the deferral costs is the months still
        # missing: they bill their fees, network and tax legs off the current
        # card rather than their own, which is what a supplier with no archive
        # bills all year anyway, and the refresh the fill requests puts the
        # right ones back. Setup now defers its meter reads and computes no
        # costs (issue #107), so in practice this walk runs in the background
        # refresh that follows, and fetches its cards there.
        cached_months_only = self._month_cards_deferred
        # One reading of the clock for both windows, the day each runs to as
        # well as its start, and the resets published beside them, so a figure
        # and its last_reset always name one period. The month is walked after
        # the year, which a slow host can still be walking at midnight: with
        # its end read off the clock again, a month's closing tick billed the
        # new month's first day into the month it closed.
        window_now = dt_util.now()
        ytd_start = ytd_window_start(self.entry, window_now.date())
        # A recorded switch splits the window: this contract bills from the day
        # it started and the earlier ones are added from their own pricing
        # below. Without one this is the window's first day, as it always was.
        periods = previous_periods(self.entry.data, ytd_start, window_now.date())
        own_start = current_period_start(self.entry.data, ytd_start)
        # The day-ahead this contract is priced on, which is none at all for an
        # entry with no source of its own: the cache may hold the days an
        # earlier contract was priced on with its key.
        own_hours = own_day_ahead(self.entry.data, self._historical_spots)
        own_quarters = own_day_ahead(self.entry.data, self._historical_spot_quarters)
        # Each closed month's own mean, where the tick bills a capacity charge.
        monthly_peaks = self._billed_peaks_by_month() if billed_peak else {}
        # The load profile the months are indexed on, an earlier month's card's
        # where the leg priced today names none.
        walk_index = self.walk_index_weights()
        # The one bill, over each window this tick prices it on.
        bill = partial(
            _compute_current_year_cost,
            self.hass,
            self._session,
            get_extractor(self.entry.data[CONF_SUPPLIER]),
            self._snapshot,
            self.entry,
            historical_spots=own_hours,
            spot_quarters=own_quarters,
            spp_weights=self._spp_weights if spp_weighted else None,
            rlp_weights=(
                (self._rlp_weights or None) if (rlp_weighted or allocating) else None
            ),
            rlp_index_weights=walk_index,
            billed_peak_kw=billed_peak,
            monthly_peaks=monthly_peaks,
            cached_only=cached_months_only,
            snapshot_raw=self._snapshot_raw,
            today=window_now.date(),
        )
        year_override = own_start if own_start != ytd_start else None
        current_year_cost = await bill(
            breakdown=ytd_breakdown, window_start_override=year_override
        )
        # The same bill over the running month. A second pass rather than an
        # accumulator inside the first: the bill walks by the hour or by the
        # day, each with a fees-floor exit, and a month total threaded through
        # them all is the shape that drifts. A month is an eighth of a mid-year
        # window, and the month cards and spots the first pass resolved are all
        # cached, so what it costs is one short recorder read and the pricing
        # loop over ~30 days.
        month_start = month_window_start(self.entry, window_now.date())
        month_from = max(month_start, own_start)
        month_breakdown: dict[str, float] = {}
        month_cost = await bill(
            breakdown=month_breakdown, window_start_override=month_from
        )
        # The card the welcome credit is read off, the same row the
        # year-to-date walk just resolved, so a cache hit.
        signing = await signing_month_snapshot(
            self.hass,
            self._session,
            get_extractor(self.entry.data[CONF_SUPPLIER]),
            self.entry.data[CONF_CONTRACT],
            self.entry.data.get(CONF_REGION, ""),
            self.entry,
            self._snapshot,
            cached_only=cached_months_only,
        )
        # Except the welcome credit, which is the year's to date less the
        # year's to the day before the month. Capped on its own window, a
        # month whose charges fell under its share of the credit took less of
        # it than the year does over the same days, so the months stopped
        # adding up to the year: 0,77 EUR over July to September on a 2.500
        # kWh GS1800V contract signed on 10 July. Not under compensation,
        # where the month nets its own window and a per-kWh credit is valued
        # on that window's net share: a summer of export pulls the year's
        # share below what came before, which showed July and August a
        # negative credit, and such months do not add up to the year anyway.
        if (
            month_cost is not None
            and current_year_cost is not None
            and self.entry.data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_COMPENSATION
        ):
            credit = ytd_breakdown.get("welcome_credit_eur", 0.0) - credit_before_month(
                signing,
                self.entry,
                own_start,
                month_from,
                ytd_breakdown,
                month_breakdown,
                await first_year_volume(self.hass, self.entry, signing, own_start),
            )
            month_cost += month_breakdown.get("welcome_credit_eur", 0.0) - credit
            # The credit the published figure carries, not the one the month's
            # own window capped.
            month_breakdown["welcome_credit_eur"] = credit
        if periods:
            self._schedule_previous_pricing(periods, window_now.date())
        # Unknown rather than short while the earlier contracts are not priced
        # yet, which is only the minutes after a switch is recorded: a year
        # missing a whole contract lands on the recorder as a large negative
        # change and then the same positive one.
        prev_year, prev_month = previous_costs(
            self._previous_priced, periods, month_start
        )
        if current_year_cost is not None:
            current_year_cost = (
                None if prev_year is None else current_year_cost + prev_year
            )
        if month_cost is not None:
            month_cost = None if prev_month is None else month_cost + prev_month
        if periods and prev_year is not None:
            ytd_breakdown["previous_contracts_eur"] = prev_year
        if periods and prev_month is not None:
            month_breakdown["previous_contracts_eur"] = prev_month
        if cached_months_only:
            self._month_cards_deferred = False
            self.entry.async_create_background_task(
                self.hass,
                self._fill_month_cards(),
                f"{DOMAIN}_month_cards_{self.entry.entry_id}",
            )
        projection_breakdown: dict[str, Any] = {}
        projected_year_cost = await _compute_projected_year_cost(
            self.hass,
            self.entry,
            self._snapshot,
            priced,
            billed_peak_kw=billed_peak,
            today=dt_util.now().date(),
            # The month-baked leg, so the projection credits feed-in at the
            # rate the injection_price sensor shows rather than at the card's
            # printed figure, which is that formula on the previous month.
            credited=injection_snapshot,
            # The day-ahead history, for a feed-in credit that follows the
            # spot price per slot, on the year the compare page credits it
            # on. Not the live table's day or two, which moved this recorded
            # figure by tens of euro a day.
            spots=own_hours,
            signing=signing,
            # The running month's index, held for the year on a month-indexed
            # leg, as current_price bills this month.
            energy_index=energy_mean,
            breakdown=projection_breakdown,
        )
        # The calendar year's metered volume on each side. A profile is used
        # only where the pricing already loaded this year's: never fetched
        # for this.
        today = window_now.date()
        volume_breakdown: dict[str, dict[str, Any]] = {"consumption": {}}
        projected_consumption = await _compute_projected_year_kwh(
            self.hass,
            self.entry,
            today,
            side="consumption",
            profile=self._rlp_weights if self._rlp_weights_year == today.year else None,
            breakdown=volume_breakdown["consumption"],
        )
        # And what each side metered over the last 365 days.
        rolling_breakdown: dict[str, dict[str, Any]] = {"consumption": {}}
        rolling_consumption = await _compute_rolling_year_kwh(
            self.hass,
            self.entry,
            today,
            side="consumption",
            breakdown=rolling_breakdown["consumption"],
        )
        projected_injection = None
        rolling_injection = None
        if self.entry.data.get(CONF_SOLAR_REGIME) in (
            SOLAR_REGIME_COMPENSATION,
            SOLAR_REGIME_INJECTION,
        ):
            rolling_breakdown["injection"] = {}
            rolling_injection = await _compute_rolling_year_kwh(
                self.hass,
                self.entry,
                today,
                side="injection",
                breakdown=rolling_breakdown["injection"],
            )
            volume_breakdown["injection"] = {}
            projected_injection = await _compute_projected_year_kwh(
                self.hass,
                self.entry,
                today,
                side="injection",
                profile=(
                    self._spp_weights if self._spp_weights_year == today.year else None
                ),
                profile_utc=True,
                breakdown=volume_breakdown["injection"],
            )

        # And what the calendar year's bill will stand at on 31 December. It
        # walks the whole year, hour by hour on an hourly-billed contract, and
        # moves only with its inputs, so the last result is reused while none
        # of them changed: the day, once more from 01:00 when yesterday's last
        # hour has compiled, the cards and the month cards held, this month's
        # index, the day-ahead held, the profiles, the billed peak, the window
        # and the earlier contracts. A handful of walks a day instead of 24.
        year_end_key = (
            today,
            window_now.hour >= 1,
            self._snapshot,
            injection_snapshot,
            energy_mean,
            prev_year,
            billed_peak,
            tuple(sorted(monthly_peaks.items())),
            own_start,
            cached_months_only,
            self._spot_generation,
            (self._rlp_weights_year, self._rlp_blend, self._rlp_fetched_at),
            self._walk_rlp_blend,
            (self._spp_weights_year, self._spp_fetched_at),
            sorted(
                (key[3], card)
                for key, card in _monthly_snapshots(self.hass).items()
                if key[:3] == self._supplier_tuple
            ),
        )
        year_end_breakdown: dict[str, Any] = {}
        year_end_cost = None
        failed: set[str] = set()
        memo = self._year_end_memo
        if memo is not None and memo[0] == year_end_key:
            year_end_cost, year_end_breakdown = memo[1], dict(memo[2])
        elif prev_year is None:
            year_end_breakdown["energy_basis"] = (
                "not projected: the earlier contracts this year are still being priced"
            )
        else:
            with noting_failed_reads() as failed:
                year_end_cost = await _compute_year_end_cost(
                    self.hass,
                    self._session,
                    get_extractor(self.entry.data[CONF_SUPPLIER]),
                    self._snapshot,
                    self.entry,
                    injection_snapshot,
                    today,
                    energy_index=energy_mean,
                    previous_eur=prev_year,
                    breakdown=year_end_breakdown,
                    historical_spots=own_hours,
                    spot_quarters=own_quarters,
                    spp_weights=self._spp_weights if spp_weighted else None,
                    rlp_weights=(
                        (self._rlp_weights or None)
                        if (rlp_weighted or allocating)
                        else None
                    ),
                    rlp_index_weights=walk_index,
                    billed_peak_kw=billed_peak,
                    monthly_peaks=monthly_peaks,
                    cached_only=cached_months_only,
                    window_start_override=own_start if own_start != ytd_start else None,
                    snapshot_raw=self._snapshot_raw,
                )
        # Kept only from a walk every recorder read answered. The tick throws
        # away the costs of a read the recorder did not answer, but the memo
        # outlived it: the next tick took the short walk back unchanged, and
        # the held costs stored it, until the key turned the next night.
        self._year_end_memo = (
            None if failed else (year_end_key, year_end_cost, dict(year_end_breakdown))
        )
        return TickCosts(
            window_now=window_now,
            periods=periods,
            current_year_cost=current_year_cost,
            month_cost=month_cost,
            ytd_breakdown=ytd_breakdown,
            month_breakdown=month_breakdown,
            signing=signing,
            projected_year_cost=projected_year_cost,
            projection_breakdown=projection_breakdown,
            projected_consumption=projected_consumption,
            projected_injection=projected_injection,
            volume_breakdown=volume_breakdown,
            rolling_consumption=rolling_consumption,
            rolling_injection=rolling_injection,
            rolling_breakdown=rolling_breakdown,
            year_end_cost=year_end_cost,
            year_end_breakdown=year_end_breakdown,
        )

    async def _held_tick_costs(self) -> TickCosts:
        """The costs setup's own refresh publishes, without reading a meter.

        Every figure below reads a year of every meter from the recorder, and
        Home Assistant waits on that refresh: on a MariaDB on a NAS the reads
        took most of a 287 s start, close to the 300 s it allows the whole of
        startup (issue #107). So that refresh publishes what the last one
        before the restart did, and setup asks for the one that reads the
        meters once Home Assistant no longer waits on it. A figure is served
        only while it still covers the window the sensor publishes beside it
        and was priced under the entry's settings: a new year or month, or a
        setting edited since, leaves it unknown until that refresh lands
        rather than show a period it does not cover. No breakdown is kept:
        the attributes come back with the figures they explain. Without the
        recorder nothing is served: no meter can be read, so a figure kept
        from before would stay frozen while the year runs on.
        """
        assert self._snapshot is not None
        window_now = dt_util.now()
        today = window_now.date()
        held = (
            (self._held_costs or {}) if energy_meters.recorder_loaded(self.hass) else {}
        )
        priced_under = held.get("inputs") == settings_digest(self.entry)
        same_year = (
            priced_under
            and held.get("year_reset")
            == ytd_window_reset(self.entry, window_now).isoformat()
        )
        same_month = (
            same_year
            and held.get("month_reset")
            == month_window_reset(self.entry, window_now).isoformat()
        )

        def _figure(name: str, valid: bool) -> float | None:
            value = held.get(name)
            if not valid or not isinstance(value, (int, float)):
                return None
            return float(value)

        signing = await signing_month_snapshot(
            self.hass,
            self._session,
            get_extractor(self.entry.data[CONF_SUPPLIER]),
            self.entry.data[CONF_CONTRACT],
            self.entry.data.get(CONF_REGION, ""),
            self.entry,
            self._snapshot,
            cached_only=True,
        )
        return TickCosts(
            window_now=window_now,
            periods=previous_periods(
                self.entry.data, ytd_window_start(self.entry, today), today
            ),
            current_year_cost=_figure("current_year_cost", same_year),
            month_cost=_figure("month_cost", same_month),
            ytd_breakdown={},
            month_breakdown={},
            signing=signing,
            projected_year_cost=_figure("projected_year_cost", same_year),
            projection_breakdown={},
            projected_consumption=_figure("projected_consumption", same_year),
            projected_injection=_figure("projected_injection", same_year),
            volume_breakdown={},
            rolling_consumption=_figure("rolling_consumption", same_year),
            rolling_injection=_figure("rolling_injection", same_year),
            rolling_breakdown={},
            year_end_cost=_figure("year_end_cost", same_year),
            year_end_breakdown={},
        )

    async def _fill_month_cards(self) -> None:
        """Fetch the year's archived tariff cards, off the setup path.

        Scheduled by the first tick, which priced the year-to-date from the
        cards already in hand so that config-entry setup did not wait on one
        PDF per elapsed month (issue #88). Runs as an entry-tied background
        task, so unloading the entry cancels it.

        Failures need no handling here: _snapshot_for_month logs the month it
        could not fetch, leaves the row uncached and hands back the current
        card, which is the same proxy the deferred tick already billed with.

        The refresh is only asked for when the walk actually retrieved a card
        the tick did not have, counting the cards of the year a month short of
        the entry's network area reads, which can predate the window
        (``_with_nearest_area``). A restart on a supplier with no archive, or
        one whose months are all restored from the store, changes nothing, and
        an extra full tick per entry per restart would buy nothing.
        """
        if self._snapshot is None:
            return
        supplier, contract, region = self._supplier_tuple
        extractor = get_extractor(supplier)
        today = dt_util.now().date()
        months = self._ytd_months(today)
        year = self._year_months(today)
        before = archived_months_present(self.hass, supplier, contract, region, year)
        for month_first in months:
            if self._unloaded:
                return
            await _effective_snapshot_for_month(
                self.hass,
                self._session,
                extractor,
                contract,
                region,
                month_first,
                self._snapshot,
                self.entry,
            )
        after = archived_months_present(self.hass, supplier, contract, region, year)
        if self._unloaded or after == before:
            return
        await self.async_request_refresh_after_tick()

    def _schedule_previous_pricing(
        self, periods: list[ContractPeriod], today: date
    ) -> None:
        """Price the earlier contracts in the background, at most once a day.

        A contract the household has left is a closed window: its figure moves
        only when an archive publishes one of its months, the day-ahead cache
        fills an hour it lacked, or, in Flanders, the billed capacity peak
        moves. Pricing it means fetching the old supplier's cards, which
        neither the tick nor config-entry setup should wait on, so a day old
        stands for the first two, and a peak other than the one it was priced
        on is priced again at once, as the entry's own contract takes it on the
        tick. Stale pricing for the same periods keeps being served until the
        new one lands.

        A pricing that could not price one of the periods at all, or priced
        it on the entry's current card or off cards standing in for its
        signing card because a read failed just now, is not kept for the day:
        the year reads unknown, or bills those days on another card, while it
        stands, so the next hourly tick asks again rather than tomorrow's. A
        period no archive kept any card of is settled on that stand-in and
        asked again the next day, as its cards will not turn up within the
        hour. Not sooner: the pricing asks for a refresh when it lands, and
        that refresh is a tick, so without the wait a period that cannot be
        priced was fetched and walked again every few seconds.
        """
        key = periods_key(periods)
        peak = self._previous_peak_kw(periods)
        months = self._previous_monthly_peaks(periods)
        priced = self._previous_priced
        if (
            priced is not None
            and priced.key == key
            and priced.day == today
            and priced.peak_kw == peak
            and priced.monthly_peaks == months
            and all(row.settled for row in priced.rows)
        ):
            return
        if self._previous_pricing is not None and not self._previous_pricing.done():
            return
        # The wait is per peak: a new one is priced at once, and a pricing that
        # failed on this one waits like any other.
        attempt = f"{key} {peak!r} {months!r}"
        now = dt_util.utcnow()
        tried = self._previous_tried
        if (
            tried is not None
            and tried[0] == attempt
            and now - tried[1] < _PREVIOUS_RETRY
        ):
            return
        self._previous_tried = (attempt, now)
        self._previous_pricing = self.entry.async_create_background_task(
            self.hass,
            self._price_previous(periods, today),
            f"{DOMAIN}_previous_contracts_{self.entry.entry_id}",
        )

    def _previous_peak_kw(self, periods: list[ContractPeriod]) -> float:
        """The billed peak the earlier contracts are priced on, each asked of
        its own settings as ``price_previous_periods`` asks it: the household's
        own where one bills on it, else the analog minimum or none. One figure
        is enough to watch, since the household's is the only one that moves."""
        return max(
            (billed_peak_for(p.data, self._billed_peak_kw()) for p in periods),
            default=0.0,
        )

    def _previous_monthly_peaks(
        self, periods: list[ContractPeriod]
    ) -> tuple[tuple[str, float], ...]:
        """Each closed month's own peak the earlier contracts are priced on,
        watched beside ``_previous_peak_kw``, since a month rolling over or a
        reset moves it. None where no contract bills the household's own peak:
        a night circuit bills none and an analog meter the minimum whatever
        it is handed, so their pricing does not move with these and is not
        redone each time the running peak rises."""
        if not any(
            bills_capacity(p.data) and not analog_meter(p.data) for p in periods
        ):
            return ()
        return tuple(sorted(self._billed_peaks_by_month().items()))

    async def _previous_spots_from(self, period: ContractPeriod) -> date:
        """The first day the earlier contracts' day-ahead is fetched from:
        ``period``'s start, or the first day of the month or quarter whose
        mean its card bills that month on (``index_window_start`` on the card,
        its cohort spliced), the rule the backfill applies to its own.

        An entry holding a source of its own fetches the year from 1 January
        and covers that month; one holding none fetched it from the start
        date a contract billed its year from, and a card indexed on the month
        averaged that month from there. The comparison pages read another card
        on such an entry's cache only where it covers the quarter their window
        opens in (``_keyless_stale_spots``). A start on
        the first day of a quarter, 1 January included, is the answer either
        way and asks for no card.
        """
        start = period.start
        if start.day == 1 and start.month % 3 == 1:
            return start
        try:
            proxy, extractor, card, *_rest = await period_card(
                self.hass, self._session, self, period
            )
        except (ExtractorError, KeyError, ValueError):
            return start
        if card is None:
            return start
        cohort = await _cohort_legs(
            self.hass,
            self._session,
            extractor,
            str(proxy.data.get(CONF_CONTRACT, "")),
            str(proxy.data.get(CONF_REGION, "")),
            proxy,
            card,
        )
        return index_window_start(start, cohort.splice(card), proxy.data)

    async def _ensure_previous_spots(
        self, periods: list[ContractPeriod], first: date, last: date
    ) -> None:
        """Fetch the day-ahead the earlier contracts with days in
        ``[first, last]`` settle on, for their daily pricing and for the
        statistics backfill."""
        periods = [p for p in periods if p.start <= last and first <= p.end]
        if not periods_need_spots(periods):
            return
        # The entry's own key first. A household that left a dynamic contract
        # for a fixed one may hold none any more, and the settings kept with
        # the contract it left still carry the one it used: the day-ahead is
        # the same for every supplier, and the walk refuses to fetch at all
        # without one.
        api_key = self.entry.data.get(CONF_API_KEY) or next(
            (p.data[CONF_API_KEY] for p in periods if p.data.get(CONF_API_KEY)),
            None,
        )
        # The keyless setting likewise, from the entry or a contract left.
        keyless = any(
            d.get(CONF_KEYLESS_SPOTS)
            for d in (self.entry.data, *(p.data for p in periods))
        )
        # To the end of the quarter the last one was left in, or today: a
        # month or a quarter index is the mean of the whole of it, not of the
        # days up to the switch. An hourly contract reads its own days.
        following = quarter_start(periods[-1].end) + timedelta(days=95)
        try:
            await self._ensure_historical_spots(
                await self._previous_spots_from(periods[0]),
                min(quarter_start(following) - timedelta(days=1), dt_util.now().date()),
                api_key,
                keyless=keyless,
            )
        except Exception as err:  # priced on what is cached
            # An hour with no spot still bills its network and tax legs, as it
            # does for the entry's own contract, so price on what the cache
            # holds rather than not at all.
            _LOGGER.debug("Day-ahead history for earlier contracts: %s", err)

    async def _price_previous(self, periods: list[ContractPeriod], today: date) -> None:
        """Price the earlier contracts, keep the result and ask for a refresh.

        The year's day-ahead first when an old contract settles on it: on the
        day a switch is recorded the tick's own fill is still running in the
        background, and pricing an old dynamic contract before it lands would
        settle that contract without its energy for the whole day. The fill is
        behind the spot lock, so this waits for it rather than fetching twice.
        The load profile likewise, for an old contract settled on its weighted
        mean or netted over it, and the solar profile for one whose feed-in
        settles on it (decided on the card, in ``price_previous_periods``).

        Not kept from a pricing whose recorder reads failed. A busy database
        answers each read with nothing, which priced the earlier contract at
        its fees alone and passed for settled: kept for the day and in the
        store, over the good pricing before it, it put a contract left on 1
        July at 130,36 EUR where it cost 602,79, the whole year 472 EUR low
        until the next day. The pricing before it is served meanwhile, and
        the next tick asks again once ``_PREVIOUS_RETRY`` has passed.
        """
        await self._ensure_previous_spots(periods, periods[0].start, today)
        if periods_need_rlp(periods):
            # The profile too, which the first tick after a switch fills in the
            # background and could still be fetching. In the entry's own blend:
            # an old card's index is reduced from the same workbook read, and
            # asking for its blend here would move the live coordinator's.
            await self._ensure_rlp_weights(self._rlp_blend)
        # And the analog kWh rate of a contract held on an analog meter, which
        # the tick reads for the entry's own meter only.
        await ensure_period_analog_rates(self._session, periods)
        # Read before the pricing reads it, so a peak that moves meanwhile is
        # priced again on the next tick rather than taken as priced.
        peak = self._previous_peak_kw(periods)
        months = self._previous_monthly_peaks(periods)
        try:
            month_start = month_window_start(self.entry, today)
            with noting_failed_reads() as failed:
                rows = await price_previous_periods(
                    self.hass,
                    self._session,
                    self,
                    periods,
                    month_start=month_start,
                    load_profiles=True,
                )
        except Exception as err:  # the next tick asks again
            _LOGGER.warning(
                "Could not price the contracts %s held earlier this year: %s",
                self.entry.title,
                err,
            )
            return
        if failed:
            _LOGGER.debug(
                "%s: earlier contracts not priced, the recorder did not answer for %s",
                self.entry.entry_id,
                energy_meters.meter_settings(self.hass, failed),
            )
            return
        if self._unloaded:
            return
        key = periods_key(periods)
        self._previous_priced = PricedPeriods(
            key=key,
            day=today,
            month=month_start,
            rows=keep_settled(self._previous_priced, key, rows),
            peak_kw=peak,
            monthly_peaks=months,
        )
        await self.async_request_refresh_after_tick()
