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

"""The pricing engine behind both comparison pages.

Loops over candidate contracts and bills each one against the household the
dialog resolved, whether a user is watching the progress bar or a schedule is
running it at night. Ranking only: the figures come from the shared pricing
code, and how they are shown is somebody else's job.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .compare_household import _HouseholdMixin, _meters_rewired
from .compare_inputs import (
    _candidate_label,
    _coordinator_rlp_weights,
    _coordinator_spp_weights,
    _effective_regime,
    _HouseholdQuote,
    _keyless_stale_spots,
    _needs_missing_spots,
    _own_rlp_index_weights,
    _spots_cover,
)
from .compare_quote import _annual_bill, _candidate_welcome_credit
from .compare_table import DailyCompare, RankedRow, _ranking_basis
from .compare_weighting import _compare_injection_credit, _tou_weighted_per_kwh
from .const import (
    CONF_CONTRACT,
    CONF_DIRECT_DEBIT,
    CONF_REGION,
    CONF_SUPPLIER,
    DOMAIN,
    SOLAR_REGIME_INJECTION,
    SPOT_PRICED_CONTRACT_KINDS,
)
from .coordinator_persist import settings_digest
from .coordinator_profiles import month_index_weights
from .energy_meters import memoise_meter_reads, meter_settings, noting_failed_reads
from .flow_contracts import (
    _contract_kind,
    _ranking_candidates,
)
from .providers import get as get_extractor
from .providers import settlement_answer
from .providers._pdf import memoise_text_fetches
from .providers._rates import DynamicRates, SpotMonthlyRates
from .providers._resolve import prices_direct_debit
from .providers._settle import has_unsettled_index
from .spot_stats import own_day_ahead, quarter_start, spots_available

_LOGGER = logging.getLogger(__name__)

# How recent a ranking stands in for a night whose own row would be priced on
# the wrong card (``run_full_sweep``): last night's, and none older.
_ONE_NIGHT = timedelta(hours=36)


class _SweepEngine(_HouseholdMixin):
    """The pricing engine behind both comparison pages.

    Holds only what pricing needs: the household's entry, the hass it reads
    its meters and recorder through, and the what-if overrides the dialog
    collects, so the same code prices a sweep the user is watching and one
    running on a schedule with nobody watching. It is deliberately not a flow:
    a scheduled sweep has no steps, no progress and no abort, and reaching
    into ``OptionsFlow`` for ``config_entry`` would tie a background job to
    flow-manager internals that move between releases.

    ``overrides`` is the dialog's ``_compare`` dict, shared by reference so a
    what-if picked on one step is seen by the pricing on the next. A scheduled
    sweep passes an empty one: there is no user to ask, so the entry's own
    settings are the only answer.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        overrides: dict[str, Any],
    ) -> None:
        self.hass = hass
        self.config_entry = config_entry
        self._compare = overrides
        self._quoted_months = {}

    async def fill_ytd_column(
        self, sweep: dict[str, Any], coord: Any
    ) -> list[RankedRow]:
        """Fill the year-to-date column, for rows that can honestly carry one.

        A row prints a figure only when it replayed the SAME real archived
        months the household's own side did. ``fetch_for_month is not None``
        is a property of the supplier and not of the contract: seventeen
        candidates pass it and then have no month-addressable card, and the
        year-to-date walk quietly substitutes the current one for every past
        month. That prints 8,5% to 23,3% high next to a real figure, in a
        column the user can sort, with nothing to tell the two apart.

        A candidate is abandoned at the first month it cannot supply, so a
        contract with no archive costs one month rather than eight.

        On the engine rather than in the dialog step because the scheduled
        sweep runs it too: the column was reachable only by clicking through
        the options page, and nothing stored the result, so the figure existed
        for as long as that page was open and nowhere afterwards.

        ``coord`` supplies the historical spot cache. The archive engine
        credits a spot-indexed feed-in per hour off it, so a pass without it
        prices those rows with NO credit at all rather than a slightly wrong
        one, and that includes the household's own row, which is where it
        stops agreeing with the current_year_cost sensor next to it.

        Returns the rows; never raises for one row's sake, and every row it
        cannot price honestly comes back exactly as it went in.
        """
        # One meter read for the whole pass. The household's metered kWh is
        # the same for every candidate: it depends on the entry and the
        # window, never on the supplier being priced, but
        # _compute_current_year_cost reads it afresh on every call, so the
        # pass was making N+1 identical recorder queries over the whole year,
        # nightly and unattended on hardware that is often a Pi.
        with memoise_meter_reads({}):
            return await self._fill_ytd_column(sweep, coord)

    async def _fill_ytd_column(
        self, sweep: dict[str, Any], coord: Any
    ) -> list[RankedRow]:
        """The pass itself; see :meth:`fill_ytd_column`, which memoises it."""
        from .contract_periods import current_period_start, with_previous_contracts
        from .snapshot_months import (
            _snapshot_for_month,
            archived_months_present,
        )
        from .ytd_cost import _compute_current_year_cost

        hh = sweep["household"]
        current = self.config_entry.data
        today = hh.today_local
        # The months the walk bills: from the entry's own year-to-date window,
        # not from January. A household billing from its contract start date
        # walks fewer months, and measuring coverage over January onwards
        # gave every candidate a month the baseline could never have, so the
        # column stayed empty for exactly the households the option exists
        # for.
        months = [
            date(today.year, m, 1) for m in range(hh.ytd_from.month, today.month + 1)
        ]
        # The household's own side sets the standard, so it is walked first -
        # again, before anything asks about coverage. Its own snapshot is the
        # fallback the walk needs, and _compute_current_year_cost is what
        # fills every month of the cache read below.
        session = async_get_clientsession(self.hass)
        # The spots the archive engine credits a per-hour feed-in off. Read
        # rather than fetched: the coordinator already maintains a year of
        # them for any entry whose own pricing needs them, they are the
        # Belgian day-ahead and so supplier-independent, and a year-long
        # ENTSO-E fetch does not belong in a timer job. A household that
        # needs none leaves this empty, and the gate below is what keeps
        # that from printing an uncredited figure.
        cache = dict(getattr(coord, "_historical_spots", {}) or {})
        cache_quarters = dict(getattr(coord, "_historical_spot_quarters", {}) or {})
        # The household's own row reads its own day-ahead, which is what its
        # current_year_cost sensor bills on: none at all for an entry with no
        # source, whose cache can only be an earlier contract's
        # (own_day_ahead). The candidates read the cache, the same Belgian
        # day-ahead whoever fetched it, unless it is stale: an entry with no
        # source cannot bring it up to date, and it would credit their
        # spot-indexed feed-in only up to the day it stops. Asked from the
        # first day of the window's quarter, which a candidate indexed on the
        # month or the quarter the window opens in reads from.
        own_spots = own_day_ahead(current, cache)
        own_quarters = own_day_ahead(current, cache_quarters)
        hist_spots, hist_quarters = cache, cache_quarters
        if _keyless_stale_spots(current, cache, quarter_start(hh.ytd_from), today):
            hist_spots, hist_quarters = {}, {}
        spots_held = _spots_cover(hist_spots, hh.ytd_from, today)
        own_ytd: float | None = None
        own_start = current_period_start(current, hh.ytd_from)
        # Judged on the same raw card the walk below is handed, so the guard
        # and the thing it guards agree about whether a spot is needed: the
        # cohort splice can turn a spot-monthly leg into a variable one, which
        # answers "no spots needed" for a walk that still needs them.
        if hh.raw_snapshot is not None and not _needs_missing_spots(
            hh.raw_snapshot, hh.quote_entry, own_spots
        ):
            with contextlib.suppress(Exception):
                own_ytd = await _compute_current_year_cost(
                    self.hass,
                    session,
                    get_extractor(current[CONF_SUPPLIER]),
                    # The raw card, for the reason the other call site gives:
                    # the cohort splice is not idempotent through the month
                    # walk, and this figure sits beside the sensor's.
                    hh.raw_snapshot,
                    hh.quote_entry,
                    historical_spots=own_spots,
                    spot_quarters=own_quarters,
                    billed_peak_kw=hh.peak_kw,
                    monthly_peaks=hh.monthly_peaks,
                    rlp_weights=_coordinator_rlp_weights(self.config_entry),
                    # As the sensor's walk takes it, an earlier month's card
                    # included (month_rlp_blend).
                    rlp_index_weights=_own_rlp_index_weights(self.config_entry),
                    spp_weights=_coordinator_spp_weights(
                        self.config_entry, hh.current_snapshot, own_entry=hh.quote_entry
                    ),
                    # From the day the entry's contract started when it recorded
                    # a switch; the contracts before it are added below.
                    window_start_override=(
                        own_start if own_start != hh.ytd_from else None
                    ),
                    # The day the household was read on, for every row: past
                    # midnight on 31 December the own row counted the new year
                    # beside candidates counting the old one.
                    today=today,
                    snapshot_raw=hh.parsed_snapshot,
                )
                own_ytd = await with_previous_contracts(
                    self.hass,
                    session,
                    coord,
                    self.config_entry,
                    hh.quote_entry,
                    own_ytd,
                    window_start=hh.ytd_from,
                    today=today,
                )
        # The own contract's cards only from the month it started in: the walk
        # above starts there after a recorded switch, so the months before it
        # were never fetched for this contract. They are the earlier
        # contracts', priced on their own cards, and a candidate replaying the
        # year from January is asked to hold a real card for every one of
        # them. Held to the own contract's months alone, no candidate could
        # ever match and a switch emptied the whole column.
        #
        # The running month is left out of every coverage question. The walk
        # prices it on the current card whether or not the month cache holds
        # a row for it, and that is the running month's card on every side, so
        # it is like for like. Whether a supplier also answers it by date only
        # says how that supplier addresses its cards: Mega never does, Eneco
        # does from the first, Cociter once it publishes. Counted, it split the
        # column on that alone, for good between a Mega and an Eneco household.
        closed = [month for month in months if month < today.replace(day=1)]
        own_first = own_start.replace(day=1)
        own_closed = [month for month in closed if month >= own_first]
        baseline = archived_months_present(
            self.hass,
            current[CONF_SUPPLIER],
            current[CONF_CONTRACT],
            sweep["region"],
            own_closed,
        )
        # The own row billed every closed month of its contract on a stand-in,
        # so nothing a candidate replays can be held against it. A contract
        # with no closed month yet has nothing to fail.
        proxied = bool(own_closed) and not baseline
        # A candidate replays the window on the entry's sensors, which hold
        # nothing for an earlier contract's days when they were rewired at the
        # switch, and on the entry's meter, analog or digital: it would bill
        # those days at its fees alone, or on a meter they did not run on.
        rewired = _meters_rewired(self.config_entry, today)
        if not proxied:
            baseline |= {
                (month.year, month.month) for month in closed if month < own_first
            }
        rows: list[RankedRow] = []
        for row in sweep["rows"]:
            # With the months' cards cached nothing below waits, and a year is
            # walked per row: the event loop gets its turn between them.
            await asyncio.sleep(0)
            if row.is_own:
                # The own row is the column's whole point: every other figure
                # is only readable against it. It never carried one, because
                # the candidate list drops the household's own contract by
                # design ("a ranking is a list of alternatives"), so its label
                # is absent from the label map and the lookup below skipped
                # it. The number was being computed right above and discarded.
                #
                # No coverage gate on this one: the baseline IS its coverage,
                # so there is nothing for it to disagree with.
                rows.append(row if own_ytd is None else replace(row, ytd=own_ytd))
                continue
            pair = sweep["labels"].get(row.label)
            if row.annual is None or pair is None or proxied or rewired:
                rows.append(row)
                continue
            supplier, contract, quarter_hourly = pair
            # The card the row was ranked on, or read again where another
            # page's sweep, the nightly run, a reload or a restart dropped it:
            # the column was lost whole then, and nothing said why.
            try:
                snap = (await self._sweep_card(sweep, supplier, contract))[0]
            except Exception:  # one row loses its history
                snap = None
            if snap is None:
                rows.append(row)
                continue
            meter, _dso_mode, target_entry, resolved = await self._target_side(
                hh, supplier, contract, quarter_hourly, snap
            )
            # A spot-priced kind only where the cache covers the window, as
            # the one-to-one page asks: the archive engine bills each past
            # hour at factor*spot+base. Called without its spot the energy leg
            # silently vanishes, measured 33,7% low on a dynamic card: in a
            # column the table sorts.
            if not spots_held and (
                _contract_kind(supplier, contract, quarter_hourly=quarter_hourly)
                in SPOT_PRICED_CONTRACT_KINDS
            ):
                rows.append(row)
                continue
            # A static card can still carry a spot-indexed FEED-IN, which the
            # kind above does not describe: the energy is fixed and only the
            # injection is indexed. Without spots that credit is not
            # approximated, it is dropped whole, so the row would print a
            # solar household's bill with no solar in it.
            if _needs_missing_spots(resolved, target_entry, hist_spots):
                rows.append(row)
                continue
            # The window's first month first, and BEFORE asking about
            # coverage. The coverage cache is only ever written by this walk,
            # so checking it up front answers "nothing is covered" for every
            # candidate and the whole pass becomes a no-op that hides its own
            # checkbox. One month is also the cheap reject: a contract with no
            # month-addressable card costs one fetch here rather than a full
            # year of them.
            try:
                await _snapshot_for_month(
                    self.hass,
                    session,
                    get_extractor(supplier),
                    contract,
                    sweep["region"],
                    months[0],
                    resolved,
                    target_entry,
                )
            except Exception:  # one row loses its history
                rows.append(row)
                continue
            if closed and not archived_months_present(
                self.hass, supplier, contract, sweep["region"], closed[:1]
            ):
                rows.append(row)
                continue
            try:
                value = await _compute_current_year_cost(
                    self.hass,
                    session,
                    get_extractor(supplier),
                    resolved,
                    target_entry,
                    contract_override=contract,
                    meter_override=meter,
                    historical_spots=hist_spots,
                    spot_quarters=hist_quarters,
                    billed_peak_kw=hh.peak_kw,
                    monthly_peaks=hh.monthly_peaks,
                    rlp_weights=_coordinator_rlp_weights(self.config_entry),
                    rlp_index_weights=await month_index_weights(
                        self.hass,
                        session,
                        get_extractor(supplier),
                        contract,
                        target_entry,
                        resolved,
                        hh.ytd_from,
                        today,
                        coord.quoted_rlp_weights,
                    ),
                    # On the card the walk bills, resolved for the row: a Bolt
                    # variable card credits figures per register only once its
                    # settlement is resolved.
                    spp_weights=_coordinator_spp_weights(
                        self.config_entry, resolved, own_entry=None
                    ),
                    # The own row's days, which after a recorded switch the
                    # entry's settings no longer give.
                    window_start_override=hh.ytd_from,
                    today=today,
                    snapshot_raw=snap,
                )
            except Exception:  # one row loses its history
                rows.append(row)
                continue
            # Coverage is judged AFTER the walk, which is what filled the
            # cache. Equal to the baseline's, not merely non-empty: a row
            # replaying nine of the baseline's twelve months is not a smaller
            # figure in the same column, it is a different question answered
            # in it, and the walk quietly proxies the current card for the
            # months it could not fetch.
            covered = archived_months_present(
                self.hass, supplier, contract, sweep["region"], closed
            )
            if covered != baseline:
                rows.append(row)
                continue
            rows.append(replace(row, ytd=value))
        return rows

    async def run_full_sweep(self, coord: Any) -> DailyCompare | str:
        """Price the whole cell with nobody watching, or say why not.

        No budget and no skipping, unlike the dialog. The wall-clock budget
        exists because somebody is staring at a progress bar; a scheduled run
        has all night, and stopping early would publish a ranking whose
        cheapest row is merely the cheapest one that fitted.

        Sequential rather than gathered, deliberately. Sixteen suppliers
        fetched at once is a burst on sixteen servers to save a couple of
        minutes nobody is waiting through, and the listing memo below only
        pays off when candidates sharing a listing page run one after another.
        """
        sweep = self.build_sweep()
        if isinstance(sweep, str):
            return sweep
        # Read before anything is priced: an edit landing during the sweep
        # reloads the entry, and the ranking belongs to the settings it ran on.
        inputs = settings_digest(self.config_entry)
        # And to the day it started, which every row's year runs to: stamped at
        # the end, one that went past midnight on 31 December showed last
        # year's figures as this year's so far.
        started = dt_util.utcnow()
        # Every night is a new sweep, so it starts from the shared cache and
        # its probe rather than from the cards an earlier night held.
        evict_sweep_rows(self.hass, self.config_entry.entry_id)
        # The Synergrid curves the cards' own indices are weighted by, which a
        # household whose own card names none never loads, so its alternatives
        # were ranked on the plain mean. Fetched here and not in the dialog:
        # this run has all night, and a curve it fetches serves every entry of
        # the installation until it is due again. Before the household, whose
        # month means are taken on the curves held when it is resolved. Only
        # with a day-ahead to weight, and the solar curve only where a feed-in
        # is credited at a price.
        data = self.config_entry.data
        if spots_available(data):
            await coord.fetch_quoted_profiles(
                spp=_effective_regime(data, {}) == SOLAR_REGIME_INJECTION
            )
        # The household's volumes and shapes are recorder reads, and a busy
        # recorder answers each one with nothing, which prices the year on the
        # 3.500 kWh default and the export on none. The ranking is kept until
        # the next night and across restarts, so a run that could not read the
        # meters publishes nothing and yesterday's stands, as after a fault.
        with noting_failed_reads() as failed:
            sweep["household"] = await self._resolve_household(
                coord,
                candidates=sweep["candidates"],
            )
            # The same where the card the contract was signed on could not be
            # read, which puts the own row on the month's, but for one night:
            # an archive out of reach for good would freeze the ranking, so
            # the next one goes out and says so.
            unread = sweep["household"].signing_unread
            if (
                unread is not None
                and coord.daily_compare is not None
                and dt_util.utcnow() - coord.daily_compare.ran_at < _ONE_NIGHT
            ):
                return f"the card of {unread:%Y-%m}, signed on, could not be read"
            rows: list[RankedRow] = []
            own = await self._sweep_own_row(sweep["household"])
            if own is not None:
                rows.append(own)
            for supplier, contract, quarter_hourly in sweep["candidates"]:
                # Between cards the shared cache answers without waiting too.
                await asyncio.sleep(0)
                try:
                    rows.append(
                        await self._sweep_one(sweep, supplier, contract, quarter_hourly)
                    )
                except Exception as err:  # one row, not the sweep
                    # Same rule as the dialog: a row that raised is still a
                    # row, because dropping it would read as "not competitive".
                    rows.append(
                        RankedRow(
                            label=_candidate_label(supplier, contract, quarter_hourly),
                            annual=None,
                            status=f"could not be priced: {err}",
                        )
                    )
        if failed:
            # The meters by their settings, since the scheduled run logs this.
            return (
                f"the recorder did not answer for {meter_settings(self.hass, failed)}"
            )
        # The year-to-date column, which used to be reachable only by clicking
        # through the options page and was stored nowhere afterwards. A
        # scheduled run is the right place for it: the pass replays a year per
        # candidate, and this is the run with all night and no progress bar.
        # Wrapped because it is an extra, not the ranking: a failure here must
        # leave the annual figures standing rather than cost the whole sweep.
        # That includes a read the recorder did not answer, in the own row's
        # walk or a candidate's: the column would set a year against part of
        # one, so the annual figures go out with no column at all.
        sweep["rows"] = rows
        with noting_failed_reads() as failed:
            try:
                ytd = await self.fill_ytd_column(sweep, coord)
            except Exception:  # the annual ranking still stands
                _LOGGER.exception(
                    "Year-to-date column failed for %s; publishing annual only",
                    self.config_entry.title,
                )
                ytd = rows
        if failed:
            _LOGGER.debug(
                "%s: year-to-date column left out, the recorder did not answer for %s",
                self.config_entry.entry_id,
                meter_settings(self.hass, failed),
            )
        else:
            rows = ytd
        return DailyCompare(
            rows=tuple(rows),
            own=own.annual if own is not None else None,
            priced=sum(1 for r in rows if r.annual is not None and not r.is_own),
            total=len(sweep["candidates"]),
            ran_at=started,
            inputs=inputs,
            basis=_ranking_basis(
                sweep["household"].placeholders,
                metered=sweep["household"].ytd_kwh is not None,
                unread=sweep["household"].signing_unread,
            ),
        )

    def build_sweep(self) -> dict[str, Any] | str:
        """The sweep state for this entry's cell, or why there is none.

        Returns the reason string rather than raising, because the dialog
        turns it into an abort and the scheduled run into a log line, and the
        two disagree about what a missing cell means to the user.
        """
        current = self.config_entry.data
        region = current[CONF_REGION]
        found = _ranking_candidates(current)
        if isinstance(found, str):
            # Saying so is more use than an empty table.
            return found
        group, candidates = found

        # Cheapest card first, so a budget buys many rows before few. Ties
        # broken on the label so the order is stable between opens and the
        # table does not reshuffle when a user reopens to finish it.
        candidates.sort(
            key=lambda cand: (
                get_extractor(cand[0]).sweep_cost_s,
                cand[0],
                cand[1].id,
                cand[2],
            )
        )
        return {
            "region": region,
            "group": group,
            "candidates": [(supplier, c.id, q) for supplier, c, q in candidates],
            "index": 0,
            "rows": [],
            # One listing memo for the whole sweep; see _sweep_one.
            "listings": {},
            # A row carries only its rendered label, so the year-to-date pass
            # needs a way back to the contract that produced it.
            "labels": {
                _candidate_label(supplier, c.id, q): (supplier, c.id, q)
                for supplier, c, q in candidates
            },
        }

    async def _sweep_own_row(self, hh: _HouseholdQuote) -> RankedRow | None:
        """The household's own contract, priced from the card it already has.

        Not a candidate and not re-fetched. ``_sweep_candidates`` drops it
        because a ranking is a list of alternatives, but the row still belongs
        in the table: it is what every gap is measured against, and it carries
        the signing-rate and cohort splice the household is actually billed
        on, which re-fetching it as though it were a stranger's card would
        silently discard.

        Returns None when the entry has no usable snapshot yet - a cold start
        - in which case the table ranks the alternatives against each other
        and simply has no "yours" row to point at.
        """
        current = self.config_entry.data
        if hh.current_snapshot is None or hh.current_per_kwh is None:
            return None
        # Named the way the candidates are, settlement included: on a card
        # sold both ways the alternatives beside it carry the marker, and a
        # bare name would read as the monthly settlement while the row below
        # it prices the same card per quarter-hour. Its label is never looked
        # up in the sweep's map: the own row is handled before that, so
        # sharing the helper costs nothing but keeps the column readable.
        label = _candidate_label(
            current[CONF_SUPPLIER],
            current[CONF_CONTRACT],
            settlement_answer(current),
        )
        try:
            credit = _compare_injection_credit(
                hh.current_snapshot,
                hh.quote_entry,
                hh.spot_dict,
                hh.avg_spot,
                await hh.credit_month_spot_for(
                    hh.current_snapshot,
                    entry=hh.quote_entry,
                    own=True,
                    raw=hh.raw_snapshot,
                ),
                hh.inj_hour_weights,
                raw_snapshot=hh.raw_snapshot,
                credit_year=hh.own_credit_year,
            )
            annual = _annual_bill(
                hh.current_snapshot,
                hh.quote_entry,
                hh.peak_kw,
                hh.current_per_kwh,
                hh.annual_kwh,
                hh.rolling_inj_kwh,
                credit,
                export_per_kwh=hh.current_export_per_kwh,
                register_weights=hh.register_weights,
                register_rates=await hh.register_rates_for(
                    hh.current_snapshot, hh.current_meter, hh.dso_mode
                ),
                meter=hh.current_meter,
                welcome_credit_eur=hh.own_welcome_credit,
            )
        except Exception:  # the alternatives are still useful
            return None
        gaps = hh.index_gaps(hh.current_snapshot, own=True)
        return RankedRow(
            label=label,
            annual=annual,
            is_own=True,
            provisional=hh.raw_snapshot is not None
            and _provisional(hh.raw_snapshot, hh),
            feed_in_uncredited=_feed_in_left_out(hh.current_snapshot, credit, hh),
            profile_missing=gaps.profile,
            day_ahead_missing=gaps.day_ahead,
            dynamic=isinstance(hh.current_snapshot.energy, DynamicRates),
        )

    async def _sweep_card(
        self, sweep: dict[str, Any], supplier: str, contract: str
    ) -> tuple[Any, bool, str]:
        """One candidate's card, whether it is an OCR reading, and why there is
        none where the card is ``None``."""
        from .snapshot_store import fetch_shared

        region = sweep["region"]
        cached = _sweep_rows(self.hass, self.config_entry.entry_id, region)
        held = cached.get((region, supplier, contract))
        if held is not None:
            return held[0], held[1], ""
        # Share one listing memo across every candidate in this sweep.
        # Nine providers resolve a per-supplier listing page inside
        # fetch() and pick one product out of it, so a Flanders static
        # sweep would otherwise pull Mega's listing nine times, Engie's
        # eight and Luminus's eight - about 3 MB and 25 round trips that
        # buy nothing, spent out of a wall-clock budget that is measured
        # in rows.
        with memoise_text_fetches(sweep["listings"]):
            fetched = await fetch_shared(
                self.hass,
                async_get_clientsession(self.hass),
                get_extractor(supplier),
                contract,
                region,
                supplier=supplier,
                # The sweep DOES adopt a cached card, unlike the one-off quote
                # above: it is pricing fifty rows against a wall-clock budget,
                # and re-downloading a card a sibling already holds is the
                # whole cost it is trying to avoid. Still read-only, so still
                # no negative-cache write.
                record_failure=False,
            )
        if fetched.row is not None:
            snap, read_by_ocr = fetched.row.snapshot, False
        else:
            # A card published as page images leaves a parser nothing to
            # work with, and the live tick answers that by serving the
            # archive's OCR reading. This page has to do the same or the
            # supplier shows up as an error on the one screen that says
            # whether to switch to it: Ecofix's four contracts read
            # "card has no text layer" where every rival showed a price.
            archived = await self._ocr_fallback(supplier, contract, region, fetched)
            if archived is None:
                return None, False, fetched.error_message or "supplier unreachable"
            snap, read_by_ocr = archived.snapshot, archived.read_by_ocr
        cached[(region, supplier, contract)] = (snap, read_by_ocr)
        return snap, read_by_ocr, ""

    async def _sweep_one(
        self,
        sweep: dict[str, Any],
        supplier: str,
        contract: str,
        quarter_hourly: bool = False,
    ) -> RankedRow:
        """Fetch and price one candidate on the settlement it was listed for.

        The sweep state is passed rather than held, so the same engine can
        price a dialog's sweep and a scheduled one without either owning it.

        A card sold on both settlements arrives here twice. The fetch is
        shared (``_sweep_card`` is keyed by the card, not by the settlement) and
        only the pricing differs, so the second row costs a dict lookup.
        """
        label = _candidate_label(supplier, contract, quarter_hourly)
        region = sweep["region"]
        snap, read_by_ocr, failure = await self._sweep_card(sweep, supplier, contract)
        if snap is None:
            return RankedRow(label=label, annual=None, status=failure)

        hh = sweep["household"]
        meter, dso_mode, target_entry, resolved = await self._target_side(
            hh, supplier, contract, quarter_hourly, snap
        )
        if hh.dso not in resolved.dsos:
            return RankedRow(
                label=label, annual=None, status=f"does not serve DSO {hh.dso}"
            )
        # A rate printed at an earlier month's index, billed on the running
        # one like the own row's; its feed-in is still read off the card, as
        # the own side's is off its raw one.
        card = await self._on_running_month(hh, resolved)
        per_kwh = _tou_weighted_per_kwh(
            card,
            hh.dso,
            region,
            dt_util.as_local(hh.now_utc),
            await hh.spot_for(card),
            meter,
            dso_mode,
            hour_weights=hh.hour_weights,
            day_start=hh.day_start,
        )
        if per_kwh is None:
            return RankedRow(label=label, annual=None, status="could not be priced")
        # WELCOME CREDIT: what a customer signing this card today is granted
        # over the coming year, off the card as it prints today. The own row
        # carries what is left of its own first year, so a tier that exists
        # for its cashback (Frank's Korting) ranks on the year it would cost,
        # not on the year it would cost someone the credit was never offered.
        welcome_credit = _candidate_welcome_credit(
            card,
            hh.today_local,
            dt_util.as_local(hh.now_utc),
            hh.dso,
            region,
            await hh.spot_for(card),
            meter,
            dso_mode,
            hh.hour_weights,
            hh.annual_kwh,
            hh.rolling_inj_kwh,
            regime=hh.regime,
            day_start=hh.day_start,
        )
        credit = _compare_injection_credit(
            card,
            target_entry,
            hh.spot_dict,
            hh.avg_spot,
            await hh.credit_month_spot_for(
                card, entry=target_entry, own=False, raw=resolved
            ),
            hh.inj_hour_weights,
            raw_snapshot=resolved,
            meter=meter,
            credit_year=hh.credit_year,
        )
        annual = _annual_bill(
            card,
            target_entry,
            hh.peak_kw,
            per_kwh,
            hh.annual_kwh,
            hh.rolling_inj_kwh,
            credit,
            # EXPORT RATE: under compensation the bill nets consumption
            # against injection, and each side has to be priced on its own
            # hour-of-day shape or the netting values exported kWh at the
            # hours the household draws them instead of the hours the panels
            # produce. Omitted, a compensation row came out 23% low.
            export_per_kwh=await hh.export_rate_for(card, meter, dso_mode),
            register_weights=hh.register_weights_for(meter, dso_mode),
            register_rates=await hh.register_rates_for(card, meter, dso_mode),
            meter=meter,
            welcome_credit_eur=welcome_credit,
        )
        gaps = hh.index_gaps(card)
        return RankedRow(
            label=label,
            annual=annual,
            read_by_ocr=read_by_ocr,
            provisional=_provisional(snap, hh),
            feed_in_uncredited=_feed_in_left_out(card, credit, hh),
            # The target inherits the household's answer, which the entry
            # holds only where its own card asks the question.
            direct_debit_assumed=prices_direct_debit(snap)
            and CONF_DIRECT_DEBIT not in self.config_entry.data,
            profile_missing=gaps.profile,
            day_ahead_missing=gaps.day_ahead,
            dynamic=isinstance(card.energy, DynamicRates),
        )


def _sells_export(hh: Any) -> bool:
    """Whether the household sells its export at the card's feed-in price:
    on the injection tariff and with some measured. Netted under
    compensation, or with none, no feed-in figure moves its bill."""
    return bool(hh.regime == SOLAR_REGIME_INJECTION and hh.rolling_inj_kwh > 0)


def _provisional(snapshot: Any, hh: Any) -> bool:
    """Whether a row's figure is priced on a value its month or quarter may
    still move: an index the card names that has not settled yet, the
    printed rate standing in for it, or a month mean of the day-ahead price
    while the month runs. Asked of the card as fetched, since the cohort
    splice turns a month-indexed leg into a month mean. A feed-in index
    counts only for a household that sells its export."""
    if not _sells_export(hh):
        snapshot = replace(snapshot, injection=None)
    energy = snapshot.energy
    return has_unsettled_index(snapshot) or (
        isinstance(energy, SpotMonthlyRates) and energy.index_realised is None
    )


def _feed_in_left_out(snapshot: Any, credit: float | None, hh: Any) -> bool:
    """Whether a row's figure leaves out a feed-in credit its card grants.

    ``_compare_injection_credit`` answers None for a card that pays nothing
    for feed-in, which is the true bill with that supplier, and for a
    spot-indexed credit it could not price, which is not. Only the second is
    a figure short of a credit, and only a household that sells its export
    and measured some has one to be short of.
    """
    return (
        credit is None
        and _sells_export(hh)
        and getattr(snapshot, "injection", None) is not None
    )


def _sweep_rows(
    hass: HomeAssistant, entry_id: str, region: str
) -> dict[tuple[str, str, str], Any]:
    """Snapshots this entry's latest sweep has fetched.

    Keyed by (supplier, contract) and holding the CARD rather than the priced
    row, so a card sold on both settlements is fetched once and the
    year-to-date pass re-prices from what was already downloaded instead of
    re-downloading it. The expensive half of a sweep is the fetch and the
    parse; the arithmetic on top is free.

    The value is ``(card, read_by_ocr)``: a supplier publishing page images is
    priced off the archive's OCR reading, and the row has to say so however
    many times it is re-priced from this cache, so the two travel together
    rather than in a second map that can drift from this one.

    Keyed by region as well as contract. A household that edits its region
    between two opens is asking about a different market with different DSOs,
    and a card fetched for the old one would be re-priced against the new one
    without being re-fetched.

    Deliberately not the shared snapshot cache: that one is keyed by tuple and
    shared between entries, and evicting it is the coordinator's business.
    This is scratch belonging to one sweep. It is dropped when a new sweep
    starts (the nightly run, a dialog sweep, the refresh box) and when the
    entry unloads (``evict_sweep_rows``). Held any longer, the nightly
    ranking kept pricing every alternative on the cards of its first run
    after a restart, past every monthly card change, because a row found
    here never reaches the shared cache and its probe. It is kept between
    sweeps only for the year-to-date pass, which prices the cards the
    ranking it extends was built on, and reads one dropped since again.
    """
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    store: dict[str, dict[tuple[str, str, str], Any]] = bucket.setdefault(
        "sweep_rows", {}
    )
    return store.setdefault(entry_id, {})


def evict_sweep_rows(hass: HomeAssistant, entry_id: str) -> None:
    """Drop an entry's ranking scratch when a sweep starts or the entry
    unloads.

    Without it the cards a sweep fetched outlive the entry that asked for
    them, for the life of the Home Assistant process.
    """
    bucket: dict[str, Any] = hass.data.get(DOMAIN, {})
    store: dict[str, Any] = bucket.get("sweep_rows", {})
    store.pop(entry_id, None)
