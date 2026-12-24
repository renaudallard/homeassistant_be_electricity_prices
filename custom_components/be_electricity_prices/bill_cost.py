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

"""What the meters recorded over a closed run of days cost, priced here.

For the bill_cost action, which a supplier's bill is held against. The days
are one window of the year-to-date bill (``_compute_current_year_cost``), so
each month bills on its own card and a compensation net is settled over the
whole window, as the meter readout that closes a bill settles it. A month no
card of its own is found for bills on the current card, as the walk has it,
and is named in the answer, which is then not covered, as is a card or a
network sheet the walk could not read just now and billed on another
meanwhile, which the statistics backfill leaves out for a later run. So is a
meter that went silent while the other side carried on: the walk bills a
feed-in meter's missing days without their feed-in and counts them as seen.
A cut at 1 January, as the first contract year's walk makes, would net each
side on its own.

What the walk is handed is what the live tick hands it, for the days asked:
the day-ahead those days need, held from the tick's prune while it runs, the
sheets of each year they fall in, and the load and solar profiles. Those are
keyed by (month, day, hour) without the year, so the window's are put
together hour by hour, each from the curve of the year the hour falls in. A
year whose own curve could not be had just now is weighted on the one held
for another year, and named, not covered.

Only the current contract is priced: days before the last recorded switch
are refused rather than billed on the wrong supplier.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonValueType

from .backfill import _ensure_dynamic_spots
from .backfill_window import (
    _BACKFILL_FIRST_MONTH,
    ensure_year_sheets,
    network_months_not_read,
)
from .bill_check import _months, has_own_card
from .cohort import _cohort_legs
from .const import CONF_SOLAR_REGIME, CONF_SUPPLIER, DOMAIN, SOLAR_REGIME_COMPENSATION
from .contract_periods import recorded_contracts
from .coordinator_profiles import month_rlp_blend
from .energy_meters import memoise_meter_reads, noting_failed_reads
from .fees import (
    bills_capacity,
)
from .meter_daily import _resolve_daily_kwh
from .meter_hourly import _metered_sides
from .providers import get as get_extractor
from .signing_card import signed_terms, signing_card_not_read
from .snapshot_months import month_card
from .spot_stats import (
    _energy_is_rlp_indexed,
    _rlp_blend_for,
    _spp_weighting_enabled,
    own_day_ahead,
    quarter_start,
    spots_available,
)
from .ytd_cost import _compute_current_year_cost

if TYPE_CHECKING:
    from .coordinator import BePricesCoordinator

# The longest window priced: a bill of an intermediary and a yearly reading
# together. Every hour of it is walked on the event loop, and past a year a
# profile key names two hours, both weighted on the later one's curve.
MAX_DAYS = 731

type Curve = dict[tuple[int, int, int], float]
# A year's curve, and whether it is that year's own (``rlp_year_curve``).
type YearCurve = Callable[[int], Awaitable[tuple[Curve | None, bool]]]


def _invalid(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


def check_window(data: Any, start: date, end: date, today: date) -> None:
    """Refuse a window that is not a closed run of days of the current
    contract the cards and the law reach back to."""
    if end < start:
        raise _invalid("window_reversed")
    if end >= today:
        raise _invalid("window_not_closed")
    if start < _BACKFILL_FIRST_MONTH:
        raise _invalid("window_too_early", earliest=_BACKFILL_FIRST_MONTH.isoformat())
    if (end - start).days + 1 > MAX_DAYS:
        raise _invalid("window_too_long", days=str(MAX_DAYS))
    records = recorded_contracts(data)
    if records and start < records[-1][0]:
        raise _invalid("window_before_switch", switched=records[-1][0].isoformat())


def _hours(first: date, last: date) -> list[datetime]:
    """Every UTC hour of the local days ``first`` to ``last``."""
    hour = dt_util.as_utc(dt_util.start_of_local_day(first))
    stop = dt_util.as_utc(dt_util.start_of_local_day(last + timedelta(days=1)))
    out: list[datetime] = []
    while hour < stop:
        out.append(hour)
        hour += timedelta(hours=1)
    return out


def _month_end(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def _quarter_end(day: date) -> date:
    return _month_end(quarter_start(day) + timedelta(days=62))


async def window_curve(
    curve_for: Callable[[int], Awaitable[Curve | None]],
    start: date,
    end: date,
    key_of: Callable[[datetime], tuple[int, int, int]],
) -> Curve | None:
    """A profile for the days ``start`` to ``end``, each hour weighted on
    the curve of its own local year (``curve_for``), or None where a year
    has none. The rest of the quarters the days fall in are filled first,
    from their own year's curve, for a month's or a quarter's mean weighted
    on it; the window's hours then take their keys over."""
    window = _hours(start, end)
    quarters = _hours(quarter_start(start), _quarter_end(end))
    curves: dict[int, Curve | None] = {}
    for year in sorted({dt_util.as_local(hour).year for hour in quarters}):
        curves[year] = await curve_for(year)
    if any(curve is None for curve in curves.values()):
        return None
    out: Curve = {}
    for hour in (*quarters, *window):
        curve = curves[dt_util.as_local(hour).year]
        key = key_of(hour)
        if curve is not None and key in curve:
            out[key] = curve[key]
    return out


async def _profile(
    curve_of: YearCurve,
    start: date,
    end: date,
    key_of: Callable[[datetime], tuple[int, int, int]],
    name: str,
    stood_in: list[JsonValueType],
) -> Curve | None:
    """``window_curve`` on ``curve_of``, naming in ``stood_in`` each year the
    curve held for another year stood in for, its own not had just now: its
    hours were weighted on another calendar's weekdays. With no curve at all
    for a year the window is not weighted, and the years without one are
    named instead: what the walk needed it for was priced as metered."""
    years: list[int] = []
    missing: list[int] = []

    async def curve_for(year: int) -> Curve | None:
        curve, own = await curve_of(year)
        if curve is None:
            missing.append(year)
        elif not own:
            years.append(year)
        return curve

    out = await window_curve(curve_for, start, end, key_of)
    stood_in.extend(f"{name} {year}" for year in (missing if out is None else years))
    return out


def _local_key(hour: datetime) -> tuple[int, int, int]:
    local = dt_util.as_local(hour)
    return local.month, local.day, local.hour


def _utc_key(hour: datetime) -> tuple[int, int, int]:
    return hour.month, hour.day, hour.hour


def _covered(breakdown: dict[str, float]) -> bool:
    """Whether the walk read and priced every day or hour of the window:
    the meters reported each one, the cards priced each one, energy
    included, and every exported hour got its credit. The walk counts hours
    on its hourly branches and days on the daily one, and counts a day a
    silent feed-in meter left as seen (:func:`_silent_meters`)."""
    seen = breakdown.get("days_seen", breakdown.get("hours_seen"))
    priced = breakdown.get("days_priced", breakdown.get("hours_priced"))
    elapsed = breakdown.get("days_elapsed", breakdown.get("hours_elapsed"))
    return (
        seen is not None
        and seen == elapsed
        and priced == seen
        and not breakdown.get("injection_hours_uncredited")
    )


async def _silent_meters(
    hass: HomeAssistant,
    entry: ConfigEntry,
    start: date,
    end: date,
    breakdown: Mapping[str, float],
) -> dict[str, JsonValueType]:
    """The meters of a side the walk found silent under the other from
    ``start`` to ``end`` (``meter_faults._silent_periods``), each with how
    many of those days it did not report: a feed-in meter's are billed
    without their feed-in and still count as seen, a consumption meter's are
    left out of both sides. A feed-in meter whose first reading is later than
    consumption's is named too, with the days before it, though the walk calls
    it whole (``_before_feed_in``). Read as the walk read them: hour by hour where it
    counted hours, a day then counted whole or in part, and per day
    otherwise. That includes a walk that counted nothing, as either does when
    no day is left to bill, a consumption meter silent the whole window or a
    register pair with one half silent throughout, and takes the fees-only
    floor: every meter that recorded nothing is named then."""
    if not breakdown.get("hours_seen"):
        billed: dict[str, tuple[str, ...]] = {}
        days: set[date] = set()
        await _resolve_daily_kwh(
            hass, entry, end, start=start, billed=billed, silent_days=days
        )
        # With no consumption meter wired the silent side has none to name.
        named = billed["silent"] if "silent" in billed else billed.get("injection", ())
        return {sensor: len(days) for sensor in named} if days else {}
    sides = await _metered_sides(hass, entry, start, end)
    if sides is None:
        return {}
    count = len({dt_util.as_local(hour).date() for hour in sides.silent_hours})
    named = sides.silent or sides.injection.sensors
    return {sensor: count for sensor in named} if count else {}


async def _figures_not_read(coordinator: BePricesCoordinator, month: date) -> bool:
    """Whether ``month``'s green energy cost look-back passed a card that
    could not be read just now (``_CohortLegs.green_unread``): a Luminus
    contract signed before November 2026, whose month was billed without that
    cost or on the card held behind it, and may move once the read works."""
    current = coordinator._snapshot
    if current is None:
        return False
    supplier, contract, region = coordinator._supplier_tuple
    running = dt_util.now().date().replace(day=1)
    extractor = get_extractor(supplier)
    hass, session, entry = coordinator.hass, coordinator._session, coordinator.entry
    card = None
    if month < running:
        # One with no card of its own is on a stand-in, listed as such.
        card = await month_card(
            hass, session, extractor, contract, region, month, entry
        )
        if card is None:
            return False
    legs = await _cohort_legs(
        hass,
        session,
        extractor,
        contract,
        region,
        entry,
        current,
        month_snapshot=card,
        year_month=None if card is None else month,
    )
    return legs.green_unread is not None


async def window_cost(
    coordinator: BePricesCoordinator, start: date, end: date
) -> dict[str, JsonValueType]:
    """What the meters recorded from ``start`` to ``end`` cost, on the
    entry's VAT basis (VAT included unless a professional entry bills
    without it), with what the walk reports of its days and kWh."""
    entry = coordinator.entry
    today = dt_util.now().date()
    check_window(entry.data, start, end, today)
    snapshot = coordinator._snapshot
    if snapshot is None:
        raise _invalid("snapshot_not_loaded")
    # The leg the last tick priced, the signing cohort's spliced onto the
    # card, which is what it decided the profiles on.
    priced = coordinator._priced or snapshot
    allocating = entry.data.get(CONF_SOLAR_REGIME) == SOLAR_REGIME_COMPENSATION
    extractor = get_extractor(entry.data[CONF_SUPPLIER])
    # The day-ahead of whole months, for a month mean the days are priced on,
    # and of whole quarters for a quarter's.
    quarterly = getattr(priced.energy, "quarter_indexed", False)
    fetched_to = min(_quarter_end(end) if quarterly else _month_end(end), today)
    # The years another year's profile curve stood in for (``_profile``).
    profiles: list[JsonValueType] = []
    # The months no card of their own was found for, which the walk bills on
    # the current card: what they cost is not known, as the bill check holds
    # it. Asked first, since it reads each month's card, which names the load
    # profile its index is weighted on: with that card not held yet, a month
    # was billed on the plain mean, and on the profile once asked again.
    stand_in: list[JsonValueType] = [
        f"{month:%Y-%m}"
        for month in _months(start, end)
        if not await has_own_card(coordinator, month)
    ]
    coordinator._spot_prune_holds += 1
    try:
        spots, quarters = await _ensure_dynamic_spots(
            coordinator,
            entry,
            dt_util.as_utc(dt_util.start_of_local_day(start)),
            dt_util.as_utc(dt_util.start_of_local_day(fetched_to)),
        )
        rlp = rlp_index = None

        async def load_profile(blend: str) -> Curve | None:
            async def rlp_of(year: int) -> tuple[Curve | None, bool]:
                return await coordinator.rlp_year_curve(year, blend)

            return await _profile(rlp_of, start, end, _local_key, "load", profiles)

        month_blend = month_rlp_blend(
            coordinator.hass, entry.data, snapshot, priced.energy, start, end
        )
        indexed = _energy_is_rlp_indexed(priced.energy)
        if indexed or allocating:
            blend = _rlp_blend_for(priced.energy)
            await coordinator._ensure_rlp_weights(blend)
            rlp = await load_profile(blend)
        elif month_blend is not None:
            await coordinator._ensure_rlp_weights(month_blend)
        if month_blend is not None and not indexed and spots_available(entry.data):
            rlp_index = await load_profile(month_blend)
        spp = None
        if _spp_weighting_enabled(entry, priced):
            await coordinator._ensure_spp_weights()
            spp = await _profile(
                coordinator.spp_year_curve, start, end, _utc_key, "solar", profiles
            )
        raw = coordinator._snapshot_raw
        await ensure_year_sheets(
            coordinator._session, entry, raw, list(range(start.year, end.year + 1))
        )
        breakdown: dict[str, float] = {}
        # A read the recorder failed reads as a meter that measured nothing,
        # which no bill is held against: the answer names it, not covered.
        # Each meter is read once, by the walk, and the side it found silent
        # is told again from those rows.
        with memoise_meter_reads({}), noting_failed_reads() as failed:
            cost = await _compute_current_year_cost(
                coordinator.hass,
                coordinator._session,
                extractor,
                snapshot,
                entry,
                historical_spots=own_day_ahead(entry.data, spots),
                spot_quarters=own_day_ahead(entry.data, quarters),
                spp_weights=spp,
                rlp_weights=rlp,
                rlp_index_weights=rlp_index,
                billed_peak_kw=(
                    coordinator._billed_peak_kw() if bills_capacity(entry.data) else 0.0
                ),
                # Each closed month on the mean Fluvius billed it on (#203).
                monthly_peaks=(
                    coordinator._billed_peaks_by_month()
                    if bills_capacity(entry.data)
                    else None
                ),
                breakdown=breakdown,
                window_start_override=start,
                window_end=end,
                snapshot_raw=raw,
            )
            silent = await _silent_meters(
                coordinator.hass, entry, start, end, breakdown
            )
    finally:
        coordinator._spot_prune_holds -= 1
    # The months billed on their own card whose green energy cost look-back
    # passed a card that could not be read just now.
    not_read: list[JsonValueType] = [
        f"{month:%Y-%m}"
        for month in _months(start, end)
        if await _figures_not_read(coordinator, month)
    ]
    # And those whose network sheet could not be read just now, billed on the
    # figures typed or the card's own table meanwhile.
    network: list[JsonValueType] = [
        f"{month:%Y-%m}"
        for month in await network_months_not_read(
            coordinator._session, entry, start, end
        )
    ]
    # And the month the contract was signed in, whose card every month bills
    # off, where its read failed just now: the walk billed each month on its
    # own card meanwhile, which the backfill leaves out for a later run.
    signing = await signing_card_not_read(
        coordinator.hass, coordinator._session, extractor, entry, end
    )
    # And those priced on their own card for good, since the terms they were
    # billed at are not known: before the card the contract was signed on, or
    # signed on one nothing holds.
    terms = await signed_terms(coordinator.hass, coordinator._session, extractor, entry)
    own_card: list[JsonValueType] = [
        f"{month:%Y-%m}"
        for month in _months(start, end)
        if terms is not None and not terms.bills(month)
    ]
    unread: list[JsonValueType] = [*sorted(failed)]
    # A meter whose read failed looks silent too, and is named as not read.
    silent = {sensor: days for sensor, days in silent.items() if sensor not in failed}
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "cost": None if cost is None else round(cost, 2),
        "covered": (
            _covered(breakdown)
            and not stand_in
            and not not_read
            and not network
            and signing is None
            and not own_card
            and not profiles
            and not failed
            and not silent
        ),
        "days": (end - start).days + 1,
        "months_on_stand_in_card": stand_in,
        "months_not_read": not_read,
        "network_months_not_read": network,
        "signing_month_not_read": None if signing is None else f"{signing:%Y-%m}",
        "months_on_own_card": own_card,
        "meters_not_read": unread,
        "meters_silent": silent,
        # Whether a compensation net was spread on the load profile, or an
        # RLP-indexed month weighted on it; else priced as metered.
        "load_profile": (rlp or rlp_index) is not None,
        "profiles_not_read": list(dict.fromkeys(profiles)),
        "breakdown": {key: round(value, 4) for key, value in sorted(breakdown.items())},
    }
