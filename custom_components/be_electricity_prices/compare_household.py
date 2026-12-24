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

"""Turning the dialog's answers into one priced household.

The sweep prices every candidate against a single picture of the home: its
meter, its regime, its volumes and the spot curves those volumes are settled
on. Building that picture is most of the work and none of the ranking, so it
sits apart from the engine that loops over candidates.
"""

from __future__ import annotations

import contextlib
import logging
from collections import ChainMap
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .cohort import signing_month_snapshot, ytd_window_start
from .cohort_legs import month_index_leg
from .compare_inputs import (
    _credit_year,
    _detached_spot_view,
    _draw_year_spot,
    _effective_regime,
    _HouseholdQuote,
    _keyless_stale_spots,
    _label_for_contract,
    _label_for_supplier,
    _months_billed,
    _on_running_index,
    _quote_entry,
    _spots_cover,
    _spots_cover_a_year,
    _target_dso_mode,
    _window_peak_kw,
)
from .compare_quote import (
    _annual_volume,
    _covers_a_year,
    _full_year_kwh,
    _own_welcome_credit,
    _read_total_kwh,
)
from .compare_spots import _household_spots
from .compare_table import _solar_note
from .compare_weighting import (
    _register_weights,
    _tou_weighted_per_kwh,
)
from .const import (
    CONF_API_KEY,
    CONF_CONTRACT,
    CONF_DSO,
    CONF_DSO_TARIFF_MODE,
    CONF_KEYLESS_SPOTS,
    CONF_METER,
    CONF_REGION,
    CONF_SOLAR_REGIME,
    CONF_SUPPLIER,
    CONF_WHATIF_CONSUMPTION_KWH,
    CONF_WHATIF_INJECTION_KWH,
    DSO_MODE_BI_HORAIRE,
    MEASURED_FULL_YEAR_DAYS,
    METER_DYNAMIC,
    METER_MONO,
    METER_SENSOR_KEYS,
    SMART_METER_CONTRACT_KINDS,
    SOLAR_REGIME_COMPENSATION,
    SOLAR_REGIME_INJECTION,
    SOLAR_REGIME_NONE,
    SPOT_PRICED_CONTRACT_KINDS,
    SUPPLIER_CUSTOM,
)
from .contract_periods import billed_from, previous_periods
from .day_night import day_start_for
from .energy_meters import _kwh_sensor_ids, memoise_meter_reads
from .flow_contracts import _contract_has_spot_injection, _contract_kind
from .meter_daily import _measured_kwh
from .meter_hourly import (
    _hour_of_day_shares,
    _measured_hour_weights,
    _measured_hourly,
)
from .month_registers import (
    RegisterSource,
    register_stamp,
    registers_for,
    registers_from,
    wants_month_registers,
)
from .pricing import MeterType
from .providers import get as get_extractor
from .providers import settlement_answer
from .providers.base import SupplierSnapshot
from .signing_card import signing_card_not_read
from .snapshot_resolve import analog_meter, ensure_delivery_year_sheet
from .spot_stats import own_day_ahead, spots_available
from .ytd_legs import _days_through

_LOGGER = logging.getLogger(__name__)


def _meters_rewired(entry: ConfigEntry, today: date) -> bool:
    """Whether an earlier contract in this year's window read other meter
    sensors than the entry does now, or ran on a meter of the other kind.

    The own row prices each earlier contract on the sensors kept with it, and
    a quoted contract can only be replayed on the entry's own. When those were
    rewired at the switch they hold nothing for the earlier contract's days,
    so the alternative billed them at its fees alone and the page printed a
    saving of most of those days' bill. The same when the meter was analog on
    one side of the switch and digital on the other: the own row bills the
    earlier days on the meter they ran on (the flat capacity charge, the
    analog kWh rate) and a quoted contract replays them on today's, 21 to 71
    EUR apart over half a year on the same card. The year-to-date of a quoted
    side is left out instead.

    The meter's kind is asked of each side for each of the earlier contract's
    days (``analog_meter``), the social tariff's included, so a household
    moving between it and a commercial contract on the same analog meter
    answers alike on both. A copy kept before a question was asked takes the
    entry's answer (``_UNASKED_FACTS``), a social entry never asked the copy's
    (``analog_answer``). A replacement day on the entry is no reason on its
    own: the quote replays the days before it on the analog meter too.
    """
    data = entry.data
    return any(
        any(
            analog_meter(period.data, day) != analog_meter(data, day)
            for day in _days_through(period.start, period.end)
        )
        or any(
            (period.data.get(key) or None) != (data.get(key) or None)
            for key in METER_SENSOR_KEYS
        )
        for period in previous_periods(data, ytd_window_start(entry, today), today)
    )


class _HouseholdMixin:
    """Mixed into _SweepEngine."""

    # State the concrete class owns, declared as BARE annotations with no
    # value: a valued class attribute would change hasattr() and instance-dict
    # behaviour. __init__ over there is what actually creates these.
    _compare: dict[str, Any]
    # The page's running month, and its quarter, by their first day, each
    # fetched once (_page_month).
    _quoted_months: dict[date, tuple[tuple[Any, ...], Any]]
    config_entry: ConfigEntry
    hass: HomeAssistant

    async def _resolve_quoted(
        self,
        entry: ConfigEntry,
        snap: SupplierSnapshot,
        window: dict[datetime, float],
    ) -> SupplierSnapshot:
        """``snap`` resolved for ``entry``, a quote's proxy, once this year's
        network sheet is read for a card that prices another year.

        A December card still quoted in January bills the new year's network
        off that sheet (``network_year``), as the entry's own card does on the
        tick, which reads it for its own card alone. Unread here, a supplier
        late with its January card was quoted and ranked on the old year's
        network. Each reader keeps the sheet per area and year, so a sweep
        reads it once however many of its rows ask.
        """
        from .snapshot_resolve import _resolve_snapshot

        await ensure_delivery_year_sheet(
            async_get_clientsession(self.hass), entry.data, snap, dt_util.now().year
        )
        if not wants_month_registers(entry, snap):
            return _resolve_snapshot(entry, snap)
        # A Bolt variable card is billed on the running month's own register
        # indices, as the entry on it is, which the quote's proxy has no
        # coordinator to read: they are taken from the month fetched into a
        # copy of the household's, as the month mean below is. Once a day per
        # page, as a sweep quotes every Bolt variable card on the same month.
        with registers_from(await self._quote_registers(snap, window)):
            return _resolve_snapshot(entry, snap)

    async def _quote_registers(
        self, snap: SupplierSnapshot, window: dict[datetime, float]
    ) -> RegisterSource | None:
        """The running month a quote of ``snap`` takes its register indices
        on, or ``None`` while the household's entry is not set up: the page's
        month (:meth:`_page_month`) with ``window``, the page's day-ahead, the
        hours the month mean is taken on, and the curves it weighs them on,
        the installation's where the household holds none (``quoted_*``)."""
        coord = getattr(self.config_entry, "runtime_data", None)
        if coord is None:
            return None
        view = await self._page_month(coord, window)
        spots, today = view._register_hours()
        blend = str(getattr(snap.energy, "rlp_blend", ""))
        return registers_for(
            spots,
            today,
            view.quoted_rlp_weights(blend),
            view.quoted_spp_weights(),
            blend,
        )

    def _page_day_ahead(self) -> tuple[str | None, bool]:
        """The key typed on the page or the entry's, and the keyless setting
        ticked on either: every day-ahead read of the page goes through
        them."""
        current = self.config_entry.data
        return (
            self._compare.get(CONF_API_KEY) or current.get(CONF_API_KEY),
            bool(
                self._compare.get(CONF_KEYLESS_SPOTS) or current.get(CONF_KEYLESS_SPOTS)
            ),
        )

    async def _page_month(
        self, coord: Any, window: dict[datetime, float], first: date | None = None
    ) -> Any:
        """The running month fetched once for the page and the day, with the
        key typed on the page or the entry's, into a copy of the household's
        day-ahead, or into an empty one where that is stale
        (``_keyless_stale_spots``): the month mean the household's sides bill
        (``compare_spots._household_spots``), the register indices a quote is
        rebuilt on and the days a candidate's index is read off, one fetch for
        all, so they cannot part. From ``first`` where given, the first day of
        the quarter for a card indexed on it.

        Beside ``window``, the page's day-ahead, the hours its month mean
        merges in (``_billable_spots``), which every caller hands in."""
        current = self.config_entry.data
        today = dt_util.now().date()
        first = first or today.replace(day=1)
        key = (today, *self._page_day_ahead())
        held = self._quoted_months.get(first)
        if held is not None and held[0] == key:
            held[1]._tick_spots = window
            return held[1]
        view = _detached_spot_view(
            coord,
            isolate=_keyless_stale_spots(
                current, coord._historical_spots, first, today
            ),
        )
        # A failed fetch leaves the hours held: the day-ahead mean or the
        # card's rates then stand, and the next ask fetches again.
        with contextlib.suppress(Exception):
            await view._ensure_historical_spots(first, today, key[1], keyless=key[2])
            self._quoted_months[first] = (key, view)
        view._tick_spots = window
        return view

    async def _on_running_month(
        self, hh: Any, card: SupplierSnapshot
    ) -> SupplierSnapshot:
        """``card``, a candidate's, with its energy on the running month's
        index, or the quarter's, as the household's own contract bills it
        (:func:`_on_running_index`).

        As printed where the page does not hold every day of that index so
        far, and where the own side bills a rate printed the same way, its
        entry having no day-ahead source: a key typed on the page moves the
        candidates alone, and two rates of last month compare better than one
        of last month and one of this."""
        coord = getattr(self.config_entry, "runtime_data", None)
        priced = _on_running_index(card, hh.today_local)
        if coord is None or priced is None or not any(self._page_day_ahead()):
            return card
        own = hh.raw_snapshot
        if (
            own is not None
            and month_index_leg(own) is not None
            and not spots_available(self.config_entry.data)
        ):
            return card
        moved, first = priced
        view = await self._page_month(coord, hh.spot_dict, first)
        # Looked up in both rather than merged, which copies a year per row.
        held = ChainMap(hh.spot_dict, view._historical_spots)
        return moved if _spots_cover(held, first, hh.today_local) else card

    async def _target_side(
        self,
        hh: Any,
        supplier: str,
        contract: str,
        quarter_hourly: bool,
        snap: SupplierSnapshot,
    ) -> tuple[MeterType, str, ConfigEntry, SupplierSnapshot]:
        """The meter, DSO mode, entry and resolved card a candidate is priced on.

        The three target-side adjustments the one-to-one page makes, which a
        ranking needs for exactly the same reasons, and which its annual row
        and its year-to-date row have to make alike: left out of one of them,
        the column is a second pricing path that quietly disagrees with the
        first (the year-to-date pass billed a Tarif Impact card on the
        household's bi-horaire columns and an ex-VAT card's running month off
        the raw card).

        METER: the household's own meter is the right default, because a
        ranking has no step to ask a what-if and the physical meter is a
        fact. But where the target's KIND forces one, that is not an override
        at all, it is the only meter the product is sold on, and quoting a
        dynamic card on a mono meter routes distribution through the
        bi-horaire split while the supplier bills energy by slot.

        DSO MODE: a Tarif Impact card carries three CWaPE band rates and no
        mono/bi structure, so the band schedule prices its energy whatever the
        household is on while the network leg and the Walloon terme fixe
        follow the mode. Quoting it on the household's own mode bands the
        energy and then bills the network off the standard columns.

        The card is resolved per entry (VAT, excise band, volume tranche,
        settlement grid, and the network of this year for a card of another,
        :meth:`_resolve_quoted`) the way every other quote path resolves it.
        """
        kind = _contract_kind(supplier, contract, quarter_hourly=quarter_hourly)
        meter: MeterType = (
            METER_DYNAMIC if kind in SMART_METER_CONTRACT_KINDS else hh.current_meter
        )
        dso_mode = _target_dso_mode(kind, hh.dso_mode)
        target_entry = _quote_entry(
            self.config_entry,
            hh.regime,
            dso_mode,
            quarter_hourly=quarter_hourly,
            meter=meter,
        )
        resolved = await self._resolve_quoted(target_entry, snap, hh.spot_dict)
        return meter, dso_mode, target_entry, resolved

    def _typed_volumes(self) -> tuple[float, float] | None:
        """The yearly draw and export typed on the what-if step, or None."""
        drawn = self._compare.get(CONF_WHATIF_CONSUMPTION_KWH)
        exported = self._compare.get(CONF_WHATIF_INJECTION_KWH)
        if drawn is None or exported is None:
            return None
        return float(drawn), float(exported)

    def _own_card(
        self, coord: Any, entry: ConfigEntry
    ) -> tuple[SupplierSnapshot | None, SupplierSnapshot | None]:
        """The household's own card as parsed, and resolved for ``entry``, a
        what-if's proxy.

        Its regime and volumes decide what a volume tranche covers: on the
        coordinator's card, resolved on a netted register, EnergyVision's fixed
        block covered every kWh of a year typed at 3.500, 284 EUR too low. The
        custom supplier has no card to read again and drops its feed-in unless
        ``entry.data`` says injection, so its is rebuilt from the proxy, or a
        what-if credits nothing whatever the user picks. A failure keeps the
        card as configured.
        """
        from .providers.custom import build_snapshot
        from .snapshot_resolve import _resolve_snapshot

        data = entry.data
        try:
            card = (
                build_snapshot(data, data[CONF_REGION], data[CONF_DSO])
                if data[CONF_SUPPLIER] == SUPPLIER_CUSTOM
                else coord._snapshot_raw
            )
            if card is not None:
                # A Bolt month is billed on the coordinator's own registers,
                # which the proxy has no coordinator to read.
                with registers_from(register_stamp(coord)):
                    return card, _resolve_snapshot(entry, card)
        except Exception as err:  # a quote is still owed on the card in hand
            _LOGGER.debug("own card not resolved for a what-if: %s", err)
        return coord._snapshot_raw, coord._snapshot

    async def _on_signed_legs(
        self, entry: ConfigEntry, card: SupplierSnapshot
    ) -> SupplierSnapshot:
        """``card``, the household's own, on the legs its contract signed."""
        from .cohort import _cohort_legs

        data = entry.data
        legs = await _cohort_legs(
            self.hass,
            async_get_clientsession(self.hass),
            get_extractor(data[CONF_SUPPLIER]),
            data[CONF_CONTRACT],
            data[CONF_REGION],
            entry,
            card,
        )
        return legs.splice(card)

    async def _resolve_household(
        self,
        coord: Any,
        *,
        candidates: Sequence[tuple[str, str, bool]],
        year_basis: bool = False,
    ) -> _HouseholdQuote:
        """Everything a quote needs that does not depend on which contract is
        being quoted.

        Resolved once, whatever the page above it is doing. The one-to-one
        compare passes a single candidate; a ranking passes the whole cell and
        pays for this exactly once rather than once per row, which is what
        makes a sweep affordable at all: the meter reads, the recorder walk,
        the measured hour shapes and the day-ahead window are all O(1) in the
        number of contracts being compared.

        ``candidates`` is read for one decision only: whether any row will
        need day-ahead spots, because that window is fetched here and shared.

        ``year_basis`` prices a per-slot energy leg on the past year of
        day-ahead held, each hour weighted by what the household drew in it
        (``_draw_year_spot``), where a full year of both is held: the one-off
        quote asks it. The ranking keeps the window, the period its
        month-indexed rows are priced on (the running month), so rows of one
        table stay on comparable prices.

        Only the household's own meter is resolved here, on
        ``current_meter``: the target's is the quote's, so a mono household's
        own bill is never quoted at the target's rates.
        """
        current = self.config_entry.data
        region = current[CONF_REGION]
        day_start = day_start_for(current)
        dso = current[CONF_DSO]
        # Comparison may override the meter type for static contracts;
        # falls back to the current entry's setting.
        # The comparison may override the meter for the TARGET only (a
        # dynamic/TOU target forces METER_DYNAMIC). The user's current side
        # must keep its real meter, else a mono user's current bill gets
        # quoted at bi-horaire / dynamic rates and biases the decision.
        current_meter = current.get(CONF_METER, METER_MONO)
        dso_mode = current.get(CONF_DSO_TARIFF_MODE, DSO_MODE_BI_HORAIRE)
        # The quantity the capacity tariff is charged on, not this month's
        # reading: _billed_peak_kw applies the regulated floor per month and
        # means the rolling twelve, so the comparison quotes the same kW the
        # live sensor bills. Flooring _peak_kw here instead would quote a
        # seasonal household its winter peak against the year.
        peak_kw = coord._billed_peak_kw()
        monthly_peaks = coord._billed_peaks_by_month() if peak_kw else {}
        # The what-if regime, if the compare_solar step ran, and a proxy
        # entry carrying it. Everything downstream that prices money takes
        # the proxy; the real entry stays for runtime_data and for reading
        # the household's own meters, which are facts, not hypotheses.
        stored_regime = current.get(CONF_SOLAR_REGIME, SOLAR_REGIME_NONE)
        regime = _effective_regime(current, self._compare)
        # The household's own side: its meter is a fact, not a hypothesis.
        volumes = self._typed_volumes()
        quote_entry = _quote_entry(
            self.config_entry, regime, meter=None, volumes=volumes
        )
        overridden = regime != stored_regime

        now_utc = dt_util.utcnow()
        today_local = dt_util.now().date()
        # The same window current_year_cost accumulates over: 1 January, or the
        # contract start date on an entry that bills from it. The archive path
        # below runs _compute_current_year_cost, which resolves this itself off
        # entry.data, so reading it here is what keeps the simple model, and
        # the kWh figure printed beside both: telling the same story as the
        # sensor on the page rather than a January one. After a recorded switch
        # it opens where the earliest contract began billing, which the entry's
        # own settings no longer say, so the quoted side, the kWh read and every
        # ranking candidate cover the same days as the own row.
        ytd_from = billed_from(
            current, ytd_window_start(self.config_entry, today_local), today_local
        )
        # 364, not 365: energy_meters._recorder_rows anchors end_dt on the next
        # local midnight, so the window is end-inclusive and today counts. The
        # old arithmetic read 366 buckets under a "365 days" label.
        year_ago = today_local - timedelta(days=MEASURED_FULL_YEAR_DAYS - 1)
        # Inclusive of today: leap years -> 366. Computed off 1 January whatever
        # the window is: it is the denominator of an ANNUAL fee, so it stays a
        # year even when only part of one has been billed.
        days_in_year = (
            date(today_local.year + 1, 1, 1) - date(today_local.year, 1, 1)
        ).days
        days_elapsed = (today_local - ytd_from).days + 1
        fee_proration = days_elapsed / days_in_year
        # The prosumer fee is billed per month in the live sensor and
        # backfill (each month's charge prorated by its OWN days), not by the
        # uniform days_in_year fraction, so mirror that: sum each month's
        # billed days over its own length. _ytd_prosumer sums exactly this,
        # and summing it rather than counting whole months is what carries a
        # window that starts mid-month. The capacity tariff is billed per day
        # of the year (#203), which fee_proration already counts.
        month_proration = _months_billed(ytd_from, today_local)
        ytd_peak_kw = _window_peak_kw(monthly_peaks, peak_kw, ytd_from, today_local)
        spot_dict: dict[datetime, float] = (
            dict(coord._spot_cache) if coord._spot_cache else {}
        )
        # Cross-kind comparisons (static <-> spot-priced) need spot data
        # for the spot-priced side. The user's coordinator already has
        # spots when they're on one; otherwise borrow the api key
        # they just typed in compare_api_key (or the one already on
        # their entry) and fetch the day-ahead window for today.
        # A spot-monthly side counts: without a spot its energy leg cannot be
        # priced at all and the quote renders a bare "-" for a contract the
        # user explicitly asked about.
        current_kind = _contract_kind(
            current[CONF_SUPPLIER],
            current[CONF_CONTRACT],
            quarter_hourly=settlement_answer(self.config_entry.data),
        )
        # A spot-indexed-injection side (Cociter Variable) prices its feed-in
        # credit off the hourly day-ahead even though its energy kind is
        # "variable", so it needs spots just like a dynamic side. Asked across
        # every candidate rather than one, because the day-ahead window is
        # fetched once and shared by every row that reads it. For the
        # one-to-one page ``candidates`` is a list of one and the answer is
        # exactly what it was; for a ranking this is why the key is collected
        # once for the whole sweep rather than per row.
        compare_spot_injection = regime == SOLAR_REGIME_INJECTION and (
            _contract_has_spot_injection(current[CONF_SUPPLIER], current[CONF_CONTRACT])
            or any(
                _contract_has_spot_injection(supplier, contract)
                for supplier, contract, _q in candidates
            )
        )
        need_spot = (
            current_kind in SPOT_PRICED_CONTRACT_KINDS
            or any(
                _contract_kind(supplier, contract, quarter_hourly=q)
                in SPOT_PRICED_CONTRACT_KINDS
                for supplier, contract, q in candidates
            )
            or compare_spot_injection
        )
        spot_key, spot_keyless = self._page_day_ahead()
        if need_spot and not spot_dict and (spot_key or spot_keyless):
            from .api import fetch_day_ahead_or_fallback

            try:
                # Today's local day, as the live fetch and the auction cut it:
                # a window from UTC midnight started at 01:00 or 02:00 local
                # and returned a day short of its first hours.
                local_midnight = dt_util.start_of_local_day(today_local)
                spot_dict, _source = await fetch_day_ahead_or_fallback(
                    spot_key,
                    async_get_clientsession(self.hass),
                    local_midnight.astimezone(UTC),
                    dt_util.start_of_local_day(
                        today_local + timedelta(days=1)
                    ).astimezone(UTC),
                )
            except Exception:  # degrade to '-' for the dynamic side
                pass
        # A dynamic contract's all-in is factor*spot + base, linear in spot,
        # so its year bills the year's spot weighted by consumption. The
        # one-off quote prices it on the past year held (``year_spot`` below);
        # this window's mean stands in short of a full year and on the
        # ranking, and the page says which (``_day_ahead_note``). A mean
        # rather than an instantaneous spot, so
        # the figure does not follow whichever minute the dialog opened in
        # (Belgian day-ahead swings from negative to >0.30 EUR/kWh intraday).
        avg_spot = sum(spot_dict.values()) / len(spot_dict) if spot_dict else None

        # Measured consumption / injection from the user's kWh sensors.
        # Injection is only relevant when a solar regime is configured; for
        # the "none" regime it stays 0 even if a sensor is wired. Read it
        # when EITHER regime has solar, not just the quoted one: a what-if
        # into "none" still prices the baseline leg on the entry's own
        # regime, and zeroing the volume there would un-net a compensation
        # baseline (or drop an injection credit) and quote the user's own
        # contract as costing more than it does.
        ytd_kwh = await _read_total_kwh(
            self.hass, self.config_entry, ytd_from, today_local
        )
        rolling_inj_kwh = 0.0
        ytd_inj_kwh = 0.0
        inj_full_year = False
        if regime != SOLAR_REGIME_NONE or stored_regime != SOLAR_REGIME_NONE:
            # Short of a full year, injection stays on the raw window sum.
            # Putting it through _annual_volume looked symmetric and is wrong in
            # both bands: below the floor it discards a real feed-in
            # measurement, and _solar_note reads that zero as "no injection
            # sensor wired" while the same page prints the YTD injected kWh;
            # above it, PV is far more seasonal than consumption, so a 365/days
            # factor on a spring window can over-credit enough to drive the
            # compensation net to its zero clamp and quote both sides at fees
            # only. Annualising a partial window needs a production profile,
            # not a day count.
            #
            # A window that counts as a full year is another matter: it is
            # scaled across the few days the recorder missed, as consumption
            # is and as the rolling-year cost sensor scales this leg. Left raw,
            # 14 missing days netted a scaled year of draw against 96% of a
            # year of feed-in, and the own row stood 54 EUR above the sensor.
            measured_inj = await _measured_kwh(
                self.hass, self.config_entry, year_ago, today_local, side="injection"
            )
            y = await _read_total_kwh(
                self.hass, self.config_entry, ytd_from, today_local, side="injection"
            )
            year_inj = _full_year_kwh(measured_inj)
            rolling_inj_kwh = (
                year_inj if year_inj is not None else max(measured_inj.kwh, 0.0)
            )
            inj_full_year = _covers_a_year(measured_inj.days_with_data)
            ytd_inj_kwh = y or 0.0
        annual = await _annual_volume(
            self.hass, self.config_entry, year_ago, today_local
        )
        annual_kwh = annual.kwh
        consumption_source = annual.source
        # Under the netting regime the two legs are SUBTRACTED, so they have to
        # be on one basis. Annualising consumption while injection stays on the
        # raw window nets a whole year of draw against a fraction of a year of
        # feed-in: measured on a seasonal prosumer with 300 days of history that
        # quoted 434 EUR against a true 186, and the page printed its own
        # contradiction ("annual_kwh 3706" beside "netted, consumption -= 2625").
        # Scaling the feed-in leg to match is not the answer either, since PV is
        # seasonal enough that a summer window over-credits into the zero clamp.
        # So when the feed-in side cannot be annualised honestly, neither side
        # is, and the quote is the measured window on both legs, which is what
        # this page did before the volume resolver existed. With no feed-in
        # meter wired there is no leg to keep on that basis: the year is
        # billed gross on the scaled volume, as the projection bills it.
        if (
            (
                regime == SOLAR_REGIME_COMPENSATION
                or stored_regime == SOLAR_REGIME_COMPENSATION
            )
            and not inj_full_year
            and any(_kwh_sensor_ids(self.config_entry, "injection"))
        ):
            raw = await _read_total_kwh(
                self.hass, self.config_entry, year_ago, today_local
            )
            if raw is not None:
                annual_kwh = raw
                consumption_source = (
                    f"{annual.days_with_data} days measured, netted against the same "
                    "window's injection rather than annualised"
                )
        # Volumes typed on the what-if step replace the measured pair. The
        # step only offers them when no injection sensor is wired, which is
        # the wiring whose consumption register may already be netted, so
        # the typed figures are the only gross ones available.
        volumes_typed = volumes is not None
        if volumes is not None:
            annual_kwh, rolling_inj_kwh = volumes
            consumption_source = "entered for the what-if"

        placeholders: dict[str, str] = {
            "current_supplier": _label_for_supplier(current[CONF_SUPPLIER]),
            "current_contract": _label_for_contract(
                current[CONF_SUPPLIER], current[CONF_CONTRACT]
            ),
            # The compare side is looked up leniently because the ranking
            # resolves the same household context with no single target: it
            # has a whole cell of them and never reads this dict. Keyed access
            # here would make the sweep fail on a placeholder it discards.
            "compare_supplier": _label_for_supplier(
                self._compare.get(CONF_SUPPLIER, "")
            ),
            "compare_contract": _label_for_contract(
                self._compare.get(CONF_SUPPLIER, ""),
                self._compare.get(CONF_CONTRACT, ""),
            ),
            "current_per_kwh": "-",
            "compare_per_kwh": "-",
            "current_annual": "-",
            "compare_annual": "-",
            "delta_annual": "-",
            "current_ytd": "-",
            "compare_ytd": "-",
            "delta_ytd": "-",
            "annual_kwh": f"{annual_kwh:.0f}",
            # Typed volumes describe a full year, not the elapsed part of
            # this one, and the year-to-date legs replay meter history that
            # was recorded under the configured regime, so both are left
            # blank rather than mixing the two.
            "ytd_from": ytd_from.strftime("%d/%m/%Y"),
            # Not on rewired meters either: the entry's sensors hold none of
            # an earlier contract's days, so the window's kWh would be short.
            "ytd_kwh": (
                "-"
                if volumes_typed
                or ytd_kwh is None
                or _meters_rewired(self.config_entry, today_local)
                else f"{ytd_kwh:.0f}"
            ),
            "annual_chart": "",
            "ytd_chart": "",
            "ytd_injection_kwh": (
                f"{ytd_inj_kwh:.0f}"
                if regime != SOLAR_REGIME_NONE and not volumes_typed
                else "-"
            ),
            "solar_note": _solar_note(regime, rolling_inj_kwh),
            "consumption_source": consumption_source,
            "card_note": "",
            "error": "",
        }

        # Price the user's CURRENT side off the legs the live sensors bill, not
        # the raw card. A contract with a signing start date is billed at the
        # rates it locked in, energy and feed-in both, which _cohort_legs
        # resolves and the coordinator splices on every tick. Reading
        # coord._snapshot here compared the alternative against today's
        # published card instead, so the quoted delta was wrong for exactly the
        # users the start-date feature exists for. _cohort_legs overrides
        # nothing for a contract that is not the entry's own, so it can never
        # touch the other side.
        #
        # Kept before the cohort splice, for two readers. The feed-in credit
        # asks the raw card's energy kind whether the CREDIT rides a month
        # mean, since the splice can put a month-priced leg on a card whose
        # feed-in varies per hour. The own row's year to date walks it as the
        # current_year_cost sensor does: that walk resolves the cohort per
        # month itself, and a month before the cohort's first bills on its own
        # card, or on this one where no archive holds it, never on a leg
        # spliced on here. It resolves each month for the entry quoted, so the
        # card it starts from is too: on the one configured, a home netting
        # 2.000 of its 3.500 kWh quoted for the injection tariff started from
        # EnergyVision's fixed block and lost every month billed on the
        # formula, 237 EUR for 1.183.
        parsed_snapshot, raw_snapshot = coord._snapshot_raw, coord._snapshot
        # The card the entry is actually configured on, which the baseline
        # leg prices, on the volumes the page bills.
        baseline_raw = raw_snapshot
        baseline_entry = self.config_entry
        if volumes is not None:
            baseline_entry = _quote_entry(
                self.config_entry, stored_regime, meter=None, volumes=volumes
            )
            _, baseline_raw = self._own_card(coord, baseline_entry)
        if quote_entry is not self.config_entry:
            parsed_snapshot, raw_snapshot = self._own_card(coord, quote_entry)
        current_snapshot, baseline_snapshot = raw_snapshot, baseline_raw
        signing_unread = None
        if current_snapshot is not None and baseline_snapshot is not None:
            current_snapshot = await self._on_signed_legs(quote_entry, current_snapshot)
            baseline_snapshot = (
                current_snapshot
                if quote_entry is self.config_entry
                else await self._on_signed_legs(baseline_entry, baseline_snapshot)
            )
            # The card those legs come from, where its read failed just now:
            # the own side is then on the month's card, and the page says so.
            signing_unread = await signing_card_not_read(
                self.hass,
                async_get_clientsession(self.hass),
                get_extractor(current[CONF_SUPPLIER]),
                self.config_entry,
                today_local,
            )

        # The household's own hour-of-day consumption shape, so a time-of-use
        # card is quoted on the kWh it actually bills rather than on clock
        # hours. Reads only entry.data, so the _QuoteEntry proxy is safe here.
        history = getattr(coord, "_historical_spots", None) or {}
        drawn = None
        with memoise_meter_reads({}):
            hour_weights = await _measured_hour_weights(
                self.hass, self.config_entry, year_ago, today_local
            )
            # The hours behind that shape, read off the same rows, for the
            # year a per-slot leg is quoted on; only where it can be priced.
            if year_basis and need_spot and _spots_cover_a_year(history, today_local):
                drawn = await _measured_hourly(
                    self.hass, self.config_entry, year_ago, today_local
                )
        year_spot = _draw_year_spot(history, drawn, today_local) if drawn else None
        # And the export shape, for a per-slot feed-in credit. Averaging those
        # slots by duration credits the overnight block, which is a third of
        # the clock and produces nothing. Kept per hour too: a static card's
        # spot-indexed credit weighs each hour of the year by its own export.
        export = await _measured_hourly(
            self.hass, self.config_entry, year_ago, today_local, side="injection"
        )
        inj_hour_weights = _hour_of_day_shares(export)
        spots = _household_spots(
            coord,
            current,
            today_local=today_local,
            now_utc=now_utc,
            region=region,
            dso=dso,
            day_start=day_start,
            regime=regime,
            stored_regime=stored_regime,
            spot_dict=spot_dict,
            avg_spot=avg_spot,
            year_spot=year_spot,
            spot_key=spot_key,
            spot_keyless=spot_keyless,
            hour_weights=hour_weights,
            inj_hour_weights=inj_hour_weights,
            rolling_inj_kwh=rolling_inj_kwh,
            month_view_for=partial(self._page_month, coord, spot_dict),
        )

        async def own_rates(card: Any) -> tuple[float | None, float | None]:
            if card is None:
                return None, None
            drawn_rate = _tou_weighted_per_kwh(
                card,
                dso,
                region,
                dt_util.as_local(now_utc),
                await spots.spot_for(card),
                current_meter,
                dso_mode,
                hour_weights,
                day_start=day_start,
            )
            return drawn_rate, await spots.export_rate_for(
                card, current_meter, dso_mode
            )

        current_per_kwh, current_export_per_kwh = await own_rates(current_snapshot)
        baseline_per_kwh, baseline_export_per_kwh = (
            (current_per_kwh, current_export_per_kwh)
            if baseline_snapshot is current_snapshot
            else await own_rates(baseline_snapshot)
        )
        signing_snapshot = current_snapshot
        own_welcome_credit = 0.0
        if current_snapshot is not None:
            # What the household's own first year still has to give over the
            # coming one, read off the card it signed: the live tick resolves
            # the same row every hour, so this is a cache hit.
            signing_snapshot = await signing_month_snapshot(
                self.hass,
                async_get_clientsession(self.hass),
                get_extractor(current[CONF_SUPPLIER]),
                current[CONF_CONTRACT],
                region,
                quote_entry,
                current_snapshot,
            )
            own_welcome_credit = await _own_welcome_credit(
                self.hass,
                quote_entry,
                current_snapshot,
                signing_snapshot,
                dt_util.as_local(now_utc),
                dso,
                region,
                await spots.spot_for(current_snapshot),
                current_meter,
                dso_mode,
                hour_weights,
                annual_kwh,
                rolling_inj_kwh,
                regime=regime,
                day_start=day_start,
            )
        credit_year = _credit_year(history, export, today_local)
        return _HouseholdQuote(
            region=region,
            day_start=day_start,
            dso=dso,
            current_meter=current_meter,
            dso_mode=dso_mode,
            peak_kw=peak_kw,
            monthly_peaks=monthly_peaks,
            ytd_peak_kw=ytd_peak_kw,
            stored_regime=stored_regime,
            regime=regime,
            quote_entry=quote_entry,
            overridden=overridden,
            now_utc=now_utc,
            today_local=today_local,
            ytd_from=ytd_from,
            fee_proration=fee_proration,
            month_proration=month_proration,
            spot_dict=spot_dict,
            current_kind=current_kind,
            avg_spot=avg_spot,
            compare_spot_injection=compare_spot_injection,
            ytd_kwh=ytd_kwh,
            rolling_inj_kwh=rolling_inj_kwh,
            ytd_inj_kwh=ytd_inj_kwh,
            annual_kwh=annual_kwh,
            volumes_typed=volumes_typed,
            placeholders=placeholders,
            current_snapshot=current_snapshot,
            raw_snapshot=raw_snapshot,
            parsed_snapshot=parsed_snapshot,
            baseline_entry=baseline_entry,
            baseline_raw=baseline_raw,
            baseline_snapshot=baseline_snapshot,
            hour_weights=hour_weights,
            inj_hour_weights=inj_hour_weights,
            register_weights=(
                _register_weights(
                    region,
                    hour_weights,
                    meter=current_meter,
                    dso_mode=dso_mode,
                    day_start=day_start,
                ),
                _register_weights(
                    region,
                    inj_hour_weights,
                    meter=current_meter,
                    dso_mode=dso_mode,
                    day_start=day_start,
                ),
            ),
            current_per_kwh=current_per_kwh,
            current_export_per_kwh=current_export_per_kwh,
            baseline_per_kwh=baseline_per_kwh,
            baseline_export_per_kwh=baseline_export_per_kwh,
            signing_snapshot=signing_snapshot,
            own_welcome_credit=own_welcome_credit,
            spot_for=spots.spot_for,
            index_gaps=spots.index_gaps,
            credit_month_spot_for=spots.credit_month_spot_for,
            export_rate_for=spots.export_rate_for,
            credit_year=credit_year,
            own_credit_year=credit_year if own_day_ahead(current, history) else None,
            year_spot=year_spot,
            signing_unread=signing_unread,
        )

    async def _ocr_fallback(
        self,
        supplier: str,
        contract: str,
        region: str,
        fetched: Any,
    ) -> Any:
        """The archive's OCR reading, for a card no parser can read.

        Only for a card that downloaded fine and carries no text layer, which
        is what ``CardNotReadableError`` means and why this tests the exception
        rather than its message. Every other failure is a supplier that is
        unreachable or broken, and a stale reading would be the wrong answer
        for those.

        The helper the live tick asks first, which honours the entry's
        card-archive box. An earlier month's card, which prices an entry until
        this month's is filed, is quoted for its own contract alone, as held.
        """
        from .providers.base import CardNotReadableError
        from .snapshot_stand_ins import card_for_unreadable_month

        if not isinstance(fetched.error, CardNotReadableError):
            return None
        try:
            return await card_for_unreadable_month(
                async_get_clientsession(self.hass),
                supplier,
                contract,
                region,
                dt_util.now().date(),
                self.config_entry,
            )
        except Exception as err:  # a blip on the archive is not this row's problem
            _LOGGER.debug(
                "card archive read failed for %s/%s: %s", supplier, contract, err
            )
            return None
