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

"""The legs of the running bill that are charged per day, not per kWh.

The subscription and network standing charges, the Walloon prosumer fee and
the Flemish capacity term. Each is pro-rated over the days the contract
actually covered inside the year-to-date window, which is why they all walk
the same month list rather than each deciding what a year is.
"""

from __future__ import annotations

import calendar
from collections.abc import AsyncIterator, Collection, Mapping
from datetime import date, timedelta
from typing import NamedTuple

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .cohort import _effective_snapshot_for_month
from .const import (
    CONF_CONTRACT,
    CONF_DSO,
    CONF_METER,
    CONF_REGION,
    METER_MONO,
    REGION_FLANDERS,
)
from .fees import (
    _annual_static_fees,
    _capped_capacity_year_eur,
    _compensation_kva,
    _dso_prosumer_monthly_fee,
    _prosumer_monthly_fee,
    billed_peak_on,
    days_in_year,
)
from .pricing import MeterType, yearly_fixed_fee_for_meter
from .providers.base import SupplierExtractor, SupplierSnapshot
from .snapshot_resolve import analog_replaced_on, meter_segment


def _days_through(start: date, end: date) -> list[date]:
    """Inclusive list of dates from ``start`` to ``end`` (local calendar)."""
    days: list[date] = []
    cur = start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


async def _walk_ytd_months(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    snapshot: SupplierSnapshot,
    entry: ConfigEntry,
    today: date,
    *,
    window_start: date,
    contract: str | None = None,
    cached_only: bool = False,
    snapshot_raw: SupplierSnapshot | None = None,
) -> AsyncIterator[tuple[SupplierSnapshot, date, int, int]]:
    """Yield ``(snap_m, month_first, days_in_full_month, days_in_ytd)``
    for each month from the year-to-date window start up through today.

    Centralises the per-month walk shared by every YTD accumulator so
    the proration formula and the per-month archive lookup stay in one
    place. ``snap_m`` falls back to the current snapshot for months
    with no archive (see :func:`_snapshot_for_month`).

    The window starts at 1 January unless the entry bills from its contract
    start date, and the walk starts at whichever it is: ``days_in_ytd`` for
    the first month then counts from that day rather than from the 1st, so
    every fee this feeds (the annual standing charges, the Walloon prosumer
    fee, the Flemish capacity term) prorates over the days the contract
    actually covers. Without that a contract signed on 30 June still billed
    twelve months of standing charges against six months of energy, which is
    a worse number than the one the option was turned on to fix.

    ``month_first`` and ``days_in_full_month`` stay the calendar month's, not
    the window's: they address the month's archived card and divide a MONTHLY
    fee, and neither of those is about how much of the month was billed.

    A month the analog meter was replaced in is yielded twice, the days
    before the replacement and the days from it, each on the meter it was on:
    ``month_first`` is then the replacement day for the second part
    (``meter_segment``), and ``days_in_ytd`` counts each part's days.

    ``contract`` overrides the entry's stored contract id; the
    OptionsFlow compare path uses this to walk months for an
    alternative supplier without mutating the live entry.

    ``cached_only`` walks the same months without fetching any of them: every
    month the cache does not already hold falls back to the current card. The
    first coordinator tick uses it to stay off the network while it is running
    inside config-entry setup.

    ``snapshot_raw`` is the card ``snapshot`` was resolved from. With it, a
    month no archive holds bills the network and the federal levies of its
    own year on the current card (``_proxy_for_month``), as the energy walk
    bills its kWh: without it, December of a card held into January billed
    its capacity term on the new year's sheet and its kWh on the card's table.
    """
    region = entry.data.get(CONF_REGION, "")
    contract = contract or entry.data[CONF_CONTRACT]
    replaced = analog_replaced_on(entry.data)
    cur = window_start
    while cur <= today:
        month_first = meter_segment(entry.data, cur)
        snap_m = await _effective_snapshot_for_month(
            hass,
            session,
            extractor,
            contract,
            region,
            month_first,
            snapshot,
            entry,
            cached_only=cached_only,
            current_raw=snapshot_raw,
        )
        if cur.month == 12:
            next_first = date(cur.year + 1, 1, 1)
        else:
            next_first = date(cur.year, cur.month + 1, 1)
        days_in_full_month = (next_first - cur.replace(day=1)).days
        end = min(next_first - timedelta(days=1), today)
        if replaced is not None and cur < replaced <= end:
            end = replaced - timedelta(days=1)
        days_in_ytd = (end - cur).days + 1
        yield snap_m, month_first, days_in_full_month, days_in_ytd
        cur = end + timedelta(days=1)


class _StaticFees(NamedTuple):
    """The pro-rated year-to-date static fees, and the supplier's share of them."""

    total: float
    supplier_fee: float


async def _ytd_static_fees(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    snapshot: SupplierSnapshot,
    entry: ConfigEntry,
    today: date,
    *,
    window_start: date,
    contract: str | None = None,
    meter: MeterType | None = None,
    cached_only: bool = False,
    snapshot_raw: SupplierSnapshot | None = None,
    owed_share: float = 0.0,
) -> _StaticFees:
    """Pro-rated YTD total of yearly_fixed_fee + 12*energy_fund using each
    month's archived snapshot.

    ``meter`` defaults to the entry's meter; the compare flow passes a
    meter override so the fixed fee is billed at the same meter the energy
    is billed at (e.g. an exclusive-night override).

    Prorates each month's days over the length of its own year, and reads
    the rate from the archived snapshot for each past month, so a supplier
    indexation that lands mid-year is honoured for the months it applies
    to. Falls back to the current snapshot for months with no archive. A
    window across 1 January (the bill_cost action's) bills each year's days
    as that year billed apart would.

    The second figure is the SUPPLIER's standing charge alone, out of a total
    that also carries the energy fund, the data-management charge and the
    Brussels OSP fee. A welcome credit may come off the standing charge and
    off none of the other three, so it needs them told apart; the same walk
    answers both rather than a second one drifting from this.

    ``owed_share`` is the part of a year of that charge a contract left early
    owes beside its days (``fees.minimum_fee_share``), at its last month's.
    """
    total = 0.0
    supplier_fee = 0.0
    yearly = 0.0
    for_meter = meter or entry.data.get(CONF_METER, METER_MONO)
    async for snap_m, month_first, _, days_in_ytd in _walk_ytd_months(
        hass,
        session,
        extractor,
        snapshot,
        entry,
        today,
        window_start=window_start,
        contract=contract,
        cached_only=cached_only,
        snapshot_raw=snapshot_raw,
    ):
        share = days_in_ytd / days_in_year(month_first.year)
        total += _annual_static_fees(snap_m, for_meter, entry, day=month_first) * share
        yearly = float(yearly_fixed_fee_for_meter(snap_m.energy, for_meter) or 0.0)
        supplier_fee += yearly * share
    owed = yearly * owed_share
    return _StaticFees(total + owed, supplier_fee + owed)


async def _ytd_prosumer(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    snapshot: SupplierSnapshot,
    entry: ConfigEntry,
    today: date,
    *,
    window_start: date,
    contract: str | None = None,
    cached_only: bool = False,
    snapshot_raw: SupplierSnapshot | None = None,
) -> float:
    """Sum the monthly prosumer fee across YTD using each month's archived
    snapshot's DSO overlay, so a CWaPE indexation that lands mid-year is
    honoured for the months it applies to."""
    kva = _compensation_kva(entry)
    if not kva:
        return 0.0
    dso = entry.data.get(CONF_DSO, "")

    total = 0.0
    async for snap_m, _, days_in_full_month, days_in_ytd in _walk_ytd_months(
        hass,
        session,
        extractor,
        snapshot,
        entry,
        today,
        window_start=window_start,
        contract=contract,
        cached_only=cached_only,
        snapshot_raw=snapshot_raw,
    ):
        monthly_fee = _prosumer_monthly_fee(snap_m.dsos.get(dso), snap_m, kva)
        if monthly_fee == 0.0:
            continue
        total += monthly_fee * (days_in_ytd / days_in_full_month)
    return total


def metered_span(days: Collection[date]) -> set[date]:
    """The days the meter counted: every one from the first with a reading to
    the last. What was drawn on a day without one inside them, Home Assistant
    or the reader being down, stands on the next reading's row."""
    if not days:
        return set()
    first, last = min(days), max(days)
    return {first + timedelta(days=n) for n in range((last - first).days + 1)}


def _dso_prosumer_day(
    snapshot: SupplierSnapshot, entry: ConfigEntry, day: date
) -> float:
    """``day``'s share of the DSO's half of the prosumer fee on ``snapshot``,
    the half article 81 caps (fees.gross_network_rebate), prorated by the
    month's own days as :func:`_ytd_prosumer` prorates the whole fee.

    Every walk compares it against the network of the days its meter counted
    (:func:`metered_span`) and those alone: summed over the whole window it
    took the fee of the days no meter read off the bill without billing any
    network on them, the fees-only floor of a household that set Home
    Assistant up in June."""
    overlay = snapshot.dsos.get(entry.data.get(CONF_DSO, ""))
    monthly = _dso_prosumer_monthly_fee(overlay, _compensation_kva(entry))
    return monthly / calendar.monthrange(day.year, day.month)[1]


async def _ytd_capacity(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    snapshot: SupplierSnapshot,
    entry: ConfigEntry,
    today: date,
    billed_peak_kw: float,
    *,
    window_start: date,
    contract: str | None = None,
    meter: MeterType | None = None,
    cached_only: bool = False,
    snapshot_raw: SupplierSnapshot | None = None,
    monthly_peaks: Mapping[str, float] | None = None,
    breakdown: dict[str, float] | None = None,
) -> float:
    """Sum the Flemish capacity charge across YTD, reading each month's
    archived DSO overlay so a VREG indexation landing mid-year is honoured
    for the months it applies to.

    Each day bills its year's charge over the days of that year, as the
    supplier bills it (#203), so a 30-day month is 30/365 of the year rather
    than a twelfth.

    Each month's charge is held under the VREG network ceiling the Flemish
    cards print as ``maximumtarief``, which caps the capacity term plus the
    per-kWh network term together against the household's yearly volume. The
    ceiling used to be applied on the quote paths only, so the compare page
    and the projection honoured a cap this sensor billed straight through.

    ``meter`` defaults to the entry's, and the comparison page overrides it for
    the same reason it overrides the supplier fee: the VREG ceiling is measured
    against the per-kWh network term, and an exclusive-night circuit has its
    own. Quoting a meter the household need not have has to cap it on the meter
    the rest of the quote is priced on.

    ``monthly_peaks`` holds the kW each closed month was billed on, keyed by
    its first day (``_billed_peaks_by_month``): the gemiddelde maandpiek at
    that month's end, as Fluvius billed it (#203). A month it does not hold,
    the running one and those before the history, bills on
    ``billed_peak_kw``, the CURRENT mean: an entry installed mid-year has no
    history for the months before it, and a twelve-month mean moves slowly.
    The days before a recorded replacement of an analog meter are billed the
    minimum instead (``billed_peak_on``), and ``billed_peak_kw`` is then the
    new meter's mean, counted from the day the box was unticked.

    ``breakdown`` is given the kW the days were billed on, their mean, as
    ``billed_peak_kw``: a past month's own (#240), not the current one.
    """
    if entry.data.get(CONF_REGION) != REGION_FLANDERS:
        return 0.0
    dso = entry.data.get(CONF_DSO)
    if dso is None:
        return 0.0

    total = kw_days = 0.0
    days = 0
    async for snap_m, first, _, days_in_ytd in _walk_ytd_months(
        hass,
        session,
        extractor,
        snapshot,
        entry,
        today,
        window_start=window_start,
        contract=contract,
        cached_only=cached_only,
        snapshot_raw=snapshot_raw,
    ):
        peak = billed_peak_kw
        if monthly_peaks:
            peak = monthly_peaks.get(first.replace(day=1).isoformat(), peak)
        peak = billed_peak_on(entry.data, peak, first)
        annual = _capped_capacity_year_eur(
            snap_m.dsos.get(dso),
            entry,
            peak,
            meter,
            snap_m.taxes.vat_rate,
            first.year,
        )
        total += annual * days_in_ytd / days_in_year(first.year)
        kw_days += peak * days_in_ytd
        days += days_in_ytd
    if breakdown is not None and days:
        breakdown["billed_peak_kw"] = kw_days / days
    return total
