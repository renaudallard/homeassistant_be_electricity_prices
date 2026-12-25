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

"""Spot-price statistics: monthly means, the SPP weighting and the slot lookup.

Split out of coordinator.py. A true leaf. The future-drop rule lives with the
means it protects: a mean that includes tomorrow's published curve is pulled
toward a day that has not been billed."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from statistics import fmean
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.util import dt as dt_util

from .const import (
    CONF_API_KEY,
    CONF_CONTRACT,
    CONF_CUSTOM_INJECTION_MODE,
    CONF_CUSTOM_INJECTION_SPP_WEIGHTED,
    CONF_KEYLESS_SPOTS,
    CONF_SOLAR_REGIME,
    CONF_SUPPLIER,
    CUSTOM_CONTRACT_FIXED,
    CUSTOM_CONTRACT_MONTHLY,
    CUSTOM_INJECTION_MODE_FORMULA,
    DAY_START,
    RESOLUTION_HOURLY,
    RESOLUTION_QUARTER,
    SOLAR_REGIME_INJECTION,
    SUPPLIER_CUSTOM,
)
from .day_night import is_offpeak
from .pricing import (
    DsoTariffMode,
    MeterType,
    _tariff_mode_at,
    dso_impact_band,
    slot_start,
)
from .providers._rates import (
    DynamicRates,
    EnergyRates,
    ImpactRates,
    SpotMonthlyRates,
    TimeOfUseRates,
    VariableRates,
)
from .providers._settle import credits_registers
from .providers.base import SupplierSnapshot
from .synergrid import RlpWeights, SppWeights, spp_hour_weight


def spots_available(data: Mapping[str, Any]) -> bool:
    """Whether the entry's settings can fetch the day-ahead at all.

    An ENTSO-E key, or the keyless setting. Every branch that bills the
    card's printed figure "without a key" asks this rather than the key,
    so an entry on the keyless sources is priced as one with a key.
    """
    return bool(data.get(CONF_API_KEY) or data.get(CONF_KEYLESS_SPOTS))


def own_day_ahead[Slot](
    data: Mapping[str, Any], cache: dict[datetime, Slot]
) -> dict[datetime, Slot]:
    """``cache`` as the entry's own contract is priced on it: all of it, or
    nothing for an entry with no day-ahead source (:func:`spots_available`).

    Such an entry restores none, but pricing a contract it switched away
    from fetches that contract's year with that contract's key into the same
    cache, and the days of the switch month before the switch then read as
    this contract's month mean: an Eneco Power Flex feed-in credited 0,12392
    EUR/kWh on two cached days of October where its card prints 0,0904. The
    contracts held earlier read the cache itself, on their own key.
    """
    return cache if spots_available(data) else {}


def _energy_is_quarter_hourly(energy: EnergyRates) -> bool:
    """True when the energy model bills on the native 15-minute grid.

    Engie, Cociter, EBEM, Ecofix, OCTA+, Ecopower (Dynamische
    Burgerstroom), Bolt (Dynamisch), energie.be, EnergyVision, Energy Knights
    (Agilior Online), Dots Energy, Belvus (Dynamisch) and Wase Wind (Vol
    dynamisch, Vol dynamisch energiedelen, Vast-dynamisch) dynamic contracts set
    ``quarter_hourly`` (their cards price on the 15-minute Belpex / eSpot_15 /
    Epex 15 / EPEX DA / Belpex_15M spot);
    every other contract (static, TOU, hourly-billed dynamic such as
    Eneco, Frank, Luminus, Mega, TotalEnergies) stays hourly.
    """
    return isinstance(energy, DynamicRates) and energy.quarter_hourly


def _injection_is_quarter_hourly(
    snapshot: SupplierSnapshot, data: Mapping[str, Any]
) -> bool:
    """True when the feed-in credit settles per quarter-hour whatever the
    energy leg does.

    Bolt's credit per settlement slot (``InjectionRates.slot_indexed``), the
    only one there is: its fixed cards say "l'injection par quart d'heure est
    multipliee par la valeur Belpex pour ce quart d'heure", and a variable
    card says the same of its dynamic settlement. A fixed card prices its
    energy on no spot at all, so asking the energy leg alone fetched the
    hourly curve for it, and the feed-in sensor and its arrays showed each
    hour's mean of the four quarters the card credits. Only on the injection
    regime, the one the credit is paid on.
    """
    inj = snapshot.injection
    return (
        data.get(CONF_SOLAR_REGIME) == SOLAR_REGIME_INJECTION
        and inj is not None
        and inj.slot_indexed
        and inj.factor is not None
        and inj.base is not None
    )


def _group_spot_quarters_by_hour(
    spots: dict[datetime, float],
) -> dict[datetime, list[float]]:
    """Group a fetched spot curve by clock hour, keeping each slot's own price.

    The hour is the key because that is what every reader asks for: the
    recorder keeps hourly consumption, so a replay can only ever ask what a
    whole hour cost. Keying the slots by hour rather than by slot is also what
    makes the quarter cache affordable to persist, since the ISO timestamp
    costs more than the four numbers it carries.

    An hour holds between one and four values. ENTSO-E answers a PT15M request
    with the PT60M series where no 15-minute one was published
    (``parse_day_ahead_xml`` in ``api.py``), a week-chunk can stop mid-hour,
    and the carry-forward rule can leave a slot
    unspecified. Nothing here requires four: the mean of whatever the hour
    holds is still the best answer about that hour, and a single value
    degenerates to the plain hourly price.

    Iteration follows ``spots`` rather than sorting it, so the grouped means
    are bit-identical to the ones this package has always computed.
    """
    out: dict[datetime, list[float]] = {}
    for when, value in spots.items():
        out.setdefault(when.replace(minute=0, second=0, microsecond=0), []).append(
            value
        )
    return out


def _bucket_spots_by_hour(spots: dict[datetime, float]) -> dict[datetime, float]:
    """Collapse a fetched spot curve onto one price per clock hour, by mean.

    A quarter-hourly contract settles on the 15-minute series, so that is what
    its replay has to be priced off. The recorder only keeps hourly
    consumption, though, so the replay can only ever ask what a whole hour
    cost. The mean of that hour's quarters is the exact answer to that question
    for a formula that is LINEAR in the spot, which every energy formula and
    every unfloored injection formula is: pricing the hour's mean is then
    identical to replaying each quarter against a quarter of the hour's kWh.

    Collapsing at the fetch keeps the historical cache hourly, which is what
    its 20-of-24 completeness test, its persisted form and every reader in the
    year-to-date walk and the backfill already assume.

    One formula is not linear. ``floor_at_zero`` makes the injection rate
    convex, so the mean of the floored quarters is at least the floored mean,
    and flooring once at the hour credits less than the live per-slot array
    whenever the spot crosses the floor inside the hour. That entry keeps the
    hour's own quarters alongside this mean, in
    ``coordinator._historical_spot_quarters``, and replays the credit off them;
    see :func:`~.injection._injection_needs_spot_quarters`.
    """
    return {
        hour: fmean(values)
        for hour, values in _group_spot_quarters_by_hour(spots).items()
    }


# A spot cache grouped by local (year, month) so several months' means can be
# read without rescanning the whole year (and re-localising every hour) once
# per month. Each bucket keeps (utc_ts, value) pairs so the SPP-weighted mean
# can still resolve each hour's Synergrid weight.
_SpotMonthBucket = dict[tuple[int, int], list[tuple[datetime, float]]]


def _bucket_by_local_month(spots: dict[datetime, float]) -> _SpotMonthBucket:
    """Group ``spots`` by their local ``(year, month)``, doing the timezone
    conversion once per entry.

    The YTD walk reads up to twelve months' means from the same year long
    cache; without bucketing each month rescans the whole dict and calls
    ``dt_util.as_local`` on every hour. Bucketing once turns each month into a
    dict lookup. Insertion order follows ``spots`` so a mean over a bucket
    matches the pre-bucket scan bit for bit.
    """
    buckets: _SpotMonthBucket = {}
    for ts, value in spots.items():
        local = dt_util.as_local(ts)
        buckets.setdefault((local.year, local.month), []).append((ts, value))
    return buckets


def _month_mean(bucket: _SpotMonthBucket, year: int, month: int) -> float | None:
    """Arithmetic mean of the (year, month) bucket, or ``None`` if empty."""
    entries = bucket.get((year, month))
    return fmean([value for _, value in entries]) if entries else None


# A closed month must be this well covered before its mean is billable. The
# mean of a sparsely cached month is applied to EVERY hour of it, so a thin
# sample is not a slightly noisier number: it is a confident wrong one. The
# threshold mirrors the day-level rule in _ensure_historical_spots (20 of 24
# hours present); a month fetched in week-sized chunks is either nearly whole
# or missing whole weeks, and missing weeks are seasonally biased.
# Fewest cached hours a CLOSED month needs before its mean is billed. This is
# an absolute count, not a fraction of the month, because the question is not
# "how complete is the cache" but "is this sample big enough to average".
#
# Refusing costs the WHOLE commodity leg for that month, about 40% of the
# all-in rate, so the mean only has to beat a 100% error to be worth billing.
# Measured against real Belgian day-ahead prices (Jan, Feb, Apr and Jul 2026,
# via energy-charts.info), sampling the shape the fetch actually produces:
#
#   whole days missing   21 of 28 days  p95 6,6%   worst 14,3%
#                         7 of 28 days  p95 19,8%  worst 43,1%
#                         1 of 28 days  p95 53,8%  worst 93,9%
#   scattered hours              24 h   p95 22,8%  worst 61,7%
#                                12 h   p95 32,1%  worst 109,7%
#                                 1 h   p95 100,9% worst 612,1%
#
# So the mean beats dropping the leg everywhere down to about a day's worth of
# hours, and only the handful-of-hours tail can exceed what refusing costs.
# The previous rule required 80% of the month, which refused where the error
# was around 5% and forfeited 40% of the bill instead.
_MIN_MONTH_HOURS = 24


def _covered_month_mean(
    bucket: _SpotMonthBucket, year: int, month: int, today: date
) -> float | None:
    """Month mean, or ``None`` when a CLOSED month is too sparse to trust.

    ``_month_mean`` averages whatever hours happen to be cached and the caller
    applies that to every hour of the month. For the running month that is
    correct: it is partial by definition and the cached hours are the best
    estimate of it that exists. For a month that has already closed, a thin
    cache means the average is drawn from an unrepresentative slice: one
    cached hour priced a whole January in testing, and the result is a wrong
    rate rather than a missing one.

    Returning ``None`` hands the hour to the network-and-taxes path, which
    bills what is known and forfeits only the commodity.
    """
    mean = _month_mean(bucket, year, month)
    if mean is None:
        return None
    return None if _month_is_thinly_cached(bucket, year, month, today) else mean


def _month_is_thinly_cached(
    bucket: _SpotMonthBucket, year: int, month: int, today: date
) -> bool:
    """Whether a CLOSED month holds too few hours to average honestly.

    The running month is partial by definition and never counts as thin: the
    hours cached so far are the best estimate of it that exists. Shared by the
    energy leg's gate and the SPP-weighted injection one, which were applied
    to the same bucket in the same loop iteration and disagreed, so an hour
    could bill no commodity and still credit feed-in off the unrepresentative
    sample the gate exists to refuse.
    """
    if (year, month) >= (today.year, today.month):
        return False
    return len(bucket.get((year, month), ())) < _MIN_MONTH_HOURS


def _mean_of_month(spots: dict[datetime, float], year: int, month: int) -> float | None:
    """Arithmetic mean of the spot values whose local timestamp falls in
    (year, month). Returns ``None`` when that month has no cached hours.

    Convenience wrapper for callers holding a raw spot dict; the per-tick hot
    paths bucket once up front and call :func:`_month_mean` directly.
    """
    return _month_mean(_bucket_by_local_month(spots), year, month)


def _drop_future_spots(
    spots: dict[datetime, float], today: date
) -> dict[datetime, float]:
    """Keep only spots whose local date is ``today`` or earlier.

    The live monthly mean must average the same [Jan 1 .. today] window the
    YTD path bills on. Tomorrow's day-ahead curve is present in the fetched
    ``spot_prices`` after ~13:00 CET; leaving it in would nudge the flat
    spot-monthly rate and the mean-baked injection above what
    ``current_year_cost`` charges for the same month."""
    return {ts: v for ts, v in spots.items() if dt_util.as_local(ts).date() <= today}


def _spp_month_mean(
    bucket: _SpotMonthBucket,
    weights: SppWeights,
    year: int,
    month: int,
) -> float | None:
    """SPP-weighted mean of the (year, month) bucket's prices, or ``None``.

    Weights each price by the Synergrid profile weight for its UTC hour. The
    weights span the whole year, so a boundary hour (local month != UTC month)
    still finds its weight. Returns ``None`` when no weighted hour is available.

    Hourly, and deliberately so, but it is NOT the only definition in the
    market and must not be "corrected" to quarters. Measured over January to
    August 2026, this reproduces the Belpex-SPP-M Energy Knights publishes to
    0,007%, while EBEM's SPP0 and Trevion's Belpex_SPP_BE weight each quarter
    by its own share and sit about 0,9 EUR/MWh below this in every month.
    Computing at quarter resolution just swaps which family is wrong. Those two
    publish their settled value on the following card, as Elegant does for its
    EPEXDAMSPP (the same series from May 2026 on) in a series on its own site,
    and are settled on it outright (``InjectionRates.index_realised``), which is why this stays
    hourly for the suppliers that have no published series to settle against.
    """
    num = 0.0
    den = 0.0
    for ts, price in bucket.get((year, month), ()):
        weight = spp_hour_weight(weights, ts)
        if weight is None:
            continue
        num += price * weight
        den += weight
    return num / den if den else None


def _rlp_month_mean(
    bucket: _SpotMonthBucket,
    weights: RlpWeights,
    year: int,
    month: int,
) -> float | None:
    """RLP-weighted mean of the (year, month) bucket's prices, or ``None``.

    Weights each hourly price by the residential load profile's share for its
    LOCAL clock hour, which is how Synergrid keys the profile and how Eneco
    defines Belpex-RLP-M: checked against the seven values Eneco published for
    January to July 2026, this reproduces every one to the cent, while the same
    weights on UTC hours miss by up to 0,7 EUR/MWh once summer time starts.
    Hourly prices, not quarters: Eneco weights the Belpex hourly quotation, and
    the cache is hourly by construction. ``None`` when no weighted hour exists.
    """
    num = 0.0
    den = 0.0
    for ts, price in bucket.get((year, month), ()):
        weight = _rlp_hour_weight(weights, dt_util.as_local(ts))
        if weight is None:
            continue
        num += price * weight
        den += weight
    return num / den if den else None


def _rlp_hour_weight(weights: RlpWeights | None, local: datetime) -> float | None:
    """The profile's weight for one local hour, or ``None`` without a profile
    or a row for it.

    Synergrid keys the workbook by local clock time. The spring changeover
    day has no 02:00 row, and no instant reads as that hour, so nothing asks
    for it; the autumn one holds both 02:00 instants' quarters under a single
    key (0,000173 against 0,000086 for its neighbours in the 2026 file). Each
    of the two UTC hours that read as 02:00 therefore gets half of that key,
    so the hour weighs as the two hours it is rather than four. A wall time
    is ambiguous when its two folds carry different offsets.
    """
    if not weights:
        return None
    weight = weights.get((local.month, local.day, local.hour))
    if weight is None:
        return None
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        return weight / 2.0
    return weight


def _rlp_weighted_month_mean(
    spots: dict[datetime, float],
    weights: RlpWeights,
    year: int,
    month: int,
) -> float | None:
    """RLP-weighted mean of the spots whose local timestamp falls in
    (year, month), or ``None``. Convenience wrapper over :func:`_rlp_month_mean`
    for callers holding a raw spot dict."""
    return _rlp_month_mean(_bucket_by_local_month(spots), weights, year, month)


def _energy_month_spot(
    energy: EnergyRates,
    bucket: _SpotMonthBucket,
    year: int,
    month: int,
    today: date,
    rlp_weights: RlpWeights | None,
    cache: dict[tuple[int, int], float | None],
) -> float | None:
    """The spot a month-priced ENERGY leg bills (year, month) at.

    Three sources, in order of how much they know. The supplier's own
    published value of the index for that month (``index_realised``, spliced
    onto the leg from the month's archived card) settles a closed month
    exactly and short-circuits everything else. Failing that, the RLP-weighted
    mean when the card indexes on one and the profile is loaded, else the
    plain arithmetic mean; both go through the thin-month guard, and a
    weighted mean that comes back empty falls to the plain one rather than to
    nothing. Memoised per month, since a month's leg is one object across a
    walk; the realised value is a field read and is not cached.

    Shared by the year-to-date walk, the backfill and the live tick so all
    three resolve a month-indexed energy leg against the same number.

    A quarter-indexed leg takes its quarter's mean, keyed ``(year, -quarter)``
    apart from the months', or the month's own where the quarter is thin.
    """
    realised = getattr(energy, "index_realised", None)
    if realised is not None:
        return float(realised)
    if getattr(energy, "quarter_indexed", False):
        quarter_key = (year, -((month - 1) // 3 + 1))
        if quarter_key not in cache:
            cache[quarter_key] = _quarter_mean(
                bucket,
                rlp_weights if getattr(energy, "rlp_indexed", False) else None,
                year,
                month,
                today,
            )
        if cache[quarter_key] is not None:
            return cache[quarter_key]
    key = (year, month)
    if key not in cache:
        mean: float | None = None
        if rlp_weights and getattr(energy, "rlp_indexed", False):
            mean = (
                None
                if _month_is_thinly_cached(bucket, year, month, today)
                else _rlp_month_mean(bucket, rlp_weights, year, month)
            )
        if mean is None:
            mean = _covered_month_mean(bucket, year, month, today)
        cache[key] = mean
    return cache[key]


def quarter_start(day: date) -> date:
    """The first day of ``day``'s quarter, which a quarter index reads from."""
    return day.replace(month=(day.month - 1) // 3 * 3 + 1, day=1)


def index_window_start(
    start: date, snapshot: SupplierSnapshot | None, data: Mapping[str, Any]
) -> date:
    """The first day the day-ahead history has to cover for a walk opening on
    ``start`` and priced on ``snapshot`` alone, with the entry settings
    ``data``: ``start`` itself where each hour reads its own spot (issue #84),
    the first day of its quarter for an energy leg billed on the quarter's
    index (Luminus ComfyFlex), and of its month for one billed on the month's index or a
    credited feed-in that is (``_injection_on_month_mean``). From the start
    date alone an entry signed on 22 October 2026 was billed the month on
    0,129 instead of 0,164 EUR/kWh. The earlier days are read for the index
    only. The snapshot is the priced one, where a month-indexed variable,
    time-of-use or Impact card is already the ``SpotMonthlyRates`` leg
    ``_hour_spot`` hands the month's mean (``_month_indexed_leg``). The
    tick's cache prices the other cards too, and reads the whole quarter.
    """
    energy = getattr(snapshot, "energy", None)
    if getattr(energy, "quarter_indexed", False):
        return quarter_start(start)
    if isinstance(energy, SpotMonthlyRates) or (
        data.get(CONF_SOLAR_REGIME) == SOLAR_REGIME_INJECTION
        and _injection_on_month_mean(snapshot)
    ):
        return start.replace(day=1)
    return start


def _quarter_mean(
    bucket: _SpotMonthBucket,
    rlp_weights: RlpWeights | None,
    year: int,
    month: int,
    today: date,
) -> float | None:
    """The mean of the quarter holding (year, month), to date while it runs.

    RLP-weighted when ``rlp_weights`` is given, else plain: Luminus
    ComfyFlex, and a Bolt month its own indices cannot be taken for
    (``month_registers``), whose Walloon curve gives 139,14 for the printed
    139,36 of the third quarter of 2026 from the hourly cache.

    ``None`` when a month of the quarter that has closed is thinly cached,
    the same guard the month mean applies, and the caller falls back to the
    month's own mean.
    """
    first = (month - 1) // 3 * 3 + 1
    months = [
        (year, m)
        for m in range(first, first + 3)
        if (year, m) <= (today.year, today.month)
    ]
    if any(_month_is_thinly_cached(bucket, y, m, today) for y, m in months):
        return None
    entries = [entry for ym in months for entry in bucket.get(ym, ())]
    if not entries:
        return None
    if rlp_weights:
        num = den = 0.0
        for ts, price in entries:
            weight = _rlp_hour_weight(rlp_weights, dt_util.as_local(ts))
            if weight is None:
                continue
            num += price * weight
            den += weight
        if den:
            return num / den
    return fmean([price for _, price in entries])


def _energy_needs_spot(energy: EnergyRates) -> bool:
    """True when this energy leg cannot be priced without a spot value.

    The two formula kinds: a dynamic leg needs the hour's own price, a
    spot-monthly one the delivery month's index. Every other kind carries a
    resolved rate and is priced with no spot at all, so an empty cache costs
    it nothing.

    Asked of the HOUR's own leg rather than of the walk's, because an archived
    month can carry a different kind from the one the caller dispatched on, and
    because the walks used to infer it from whether a spot cache had been
    handed over. That inference is what let the year-to-date drop its cache on
    the branches whose energy needs none, and with it the feed-in credit and
    the load profile that ride on the same arguments.
    """
    return isinstance(energy, (DynamicRates, SpotMonthlyRates))


def _hour_spot(
    energy: EnergyRates,
    local: datetime,
    utc_hour: datetime,
    spots: dict[datetime, float],
    bucket: _SpotMonthBucket,
    mean_cache: dict[tuple[int, int], float | None],
    today: date,
    rlp_weights: RlpWeights | None = None,
) -> float | None:
    """The spot value to price ``energy`` at for one hour.

    A ``SpotMonthlyRates`` leg (a variable contract re-priced at its signing
    cohort's coefficients, or a month-indexed card re-priced on the delivery
    month) bills the month's index, which ``_energy_month_spot`` resolves the
    same way for the live price table (``_build_hourly``), the year-to-date
    walk and the backfill: the supplier's published realised value when the
    month's card carries one, else the RLP-weighted or plain mean of the
    cached hours. Every other kind uses the per-hour spot. The month mean is
    memoised so a 365-day window computes at most 12 means.

    The mean goes through the thin-month guard for the same reason the live
    walk does: a CLOSED month with only a handful of cached hours averages an
    unrepresentative slice, and applying that to all 744 of them is a wrong
    rate rather than a missing one. It matters more on the backfill than on
    the year-to-date, because that one is recomputed every tick and heals
    itself while these rows are written into the recorder and stay until
    someone re-runs the service.
    """
    if isinstance(energy, SpotMonthlyRates):
        # Straight to the resolver even with an empty cache: its FIRST answer
        # is the value the supplier published for that month, spliced onto the
        # leg from the month's own card, and that one needs no spots at all.
        # Short-circuiting on the cache threw it away and forfeited the
        # commodity leg of a month whose index is known exactly. It answers
        # None on its own when there is nothing left to average.
        return _energy_month_spot(
            energy, bucket, local.year, local.month, today, rlp_weights, mean_cache
        )
    return spots.get(utc_hour) if spots else None


def _energy_is_rlp_indexed(energy: EnergyRates | None) -> bool:
    """True when this energy leg resolves against the RLP-weighted month mean:
    a month-indexed variable or banded card that names one, or the
    SpotMonthlyRates leg it is re-priced through. What decides whether the
    Synergrid RLP profile is worth fetching for an entry."""
    if isinstance(energy, VariableRates):
        return (energy.month_indexed or energy.quarter_indexed) and energy.rlp_indexed
    if isinstance(energy, (ImpactRates, TimeOfUseRates)):
        return energy.month_indexed and energy.rlp_indexed
    if isinstance(energy, SpotMonthlyRates):
        return energy.rlp_indexed
    return False


def _rlp_blend_for(energy: EnergyRates | None) -> str:
    """Which RLP blend this entry's profile should be fetched as: the leg's own
    when it is RLP-indexed, else the distinct-curve mean, which is the blend a
    compensation entry with no RLP energy leg allocates its net on."""
    if _energy_is_rlp_indexed(energy):
        return getattr(energy, "rlp_blend", "distinct") or "distinct"
    return "distinct"


def _spp_weighted_month_mean(
    spots: dict[datetime, float],
    weights: SppWeights,
    year: int,
    month: int,
) -> float | None:
    """SPP-weighted mean of the (year, month)'s prices, or ``None``.

    Convenience wrapper over :func:`_spp_month_mean` for callers holding a raw
    spot dict; selects the same local-delivery-month hours as
    :func:`_mean_of_month`. The per-tick hot path buckets once and calls
    :func:`_spp_month_mean` directly.
    """
    return _spp_month_mean(_bucket_by_local_month(spots), weights, year, month)


def _injection_is_spp_indexed(snapshot: SupplierSnapshot | None) -> bool:
    """True when the CARD says its injection formula indexes on Belpex_SPP.

    A property of the published card, not of a user preference: energie.be
    Variabel prices consumption on Belpex_RLP and injection on the
    solar-weighted Belpex_SPP, so its formula may only ever be resolved
    against an SPP-weighted mean.
    """
    inj = getattr(snapshot, "injection", None)
    return bool(getattr(inj, "spp_indexed", False))


def _injection_on_month_mean(snapshot: SupplierSnapshot | None) -> bool:
    """True when the injection formula resolves against a MONTH mean.

    Three ways in: the energy leg is itself month-mean priced, so the credit
    rides the same mean; the card indexes the credit on the monthly Belpex_SPP
    while pricing energy some other way (energie.be Vast, a flat rate with a
    monthly-indexed feed-in credit); or it indexes it on the month's plain
    arithmetic mean (Eneco's Belpex-injectie). Shared by the live tick, the YTD
    walk and the backfill so all three resolve the credit identically.
    """
    if isinstance(getattr(snapshot, "energy", None), SpotMonthlyRates):
        return True
    inj = getattr(snapshot, "injection", None)
    if bool(getattr(inj, "month_indexed", False)):
        return True
    return _injection_is_spp_indexed(snapshot)


def _spp_weighting_enabled(
    entry: ConfigEntry, snapshot: SupplierSnapshot | None = None
) -> bool:
    """True when this entry actually uses SPP-weighted injection.

    Three ways in, all requiring the injection regime (nothing else reads the
    credit, and the profile is a 52 MB download):

      * the CARD indexes its injection on Belpex_SPP (energie.be Variabel).
        Not optional: resolving that formula against any other mean roughly
        doubles the credit in a sunny month.
      * the expert custom monthly-average or fixed contract opted in by hand.
      * Bolt's feed-in per register on its variable settlement, with spots.

    For the custom route the contract + injection-mode conditions matter:
    without them a stale flag left after switching a monthly or fixed entry
    to dynamic (the options flow reseeds it), or an entry on flat-rate
    injection, would trigger the download even though the weights are then
    discarded."""
    if entry.data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_INJECTION:
        return False
    if _injection_is_spp_indexed(snapshot) or (
        spots_available(entry.data) and credits_registers(snapshot)
    ):
        return True
    return (
        entry.data.get(CONF_SUPPLIER) == SUPPLIER_CUSTOM
        and entry.data.get(CONF_CONTRACT)
        in (CUSTOM_CONTRACT_MONTHLY, CUSTOM_CONTRACT_FIXED)
        and bool(entry.data.get(CONF_CUSTOM_INJECTION_SPP_WEIGHTED))
        and entry.data.get(CONF_CUSTOM_INJECTION_MODE) == CUSTOM_INJECTION_MODE_FORMULA
    )


def _now_slot_spot(spot_prices: dict[datetime, float]) -> float | None:
    """ENTSO-E spot for the current slot of ``spot_prices``, on the grid the
    curve was fetched on, which is the one the contract settles on, so an
    Engie or a Bolt fixed injection price tracks the current quarter-hour,
    not the hourly mean. Read off the curve's own keys, the way the price
    table's resolution is, rather than off the energy leg: a fixed card's
    feed-in settles per quarter-hour on an energy leg that needs no spot.
    Falls back to the nearest cached spot within one slot (15 min on the
    quarter grid, 1 h otherwise); returns None when none are cached or none
    are within range."""
    if not spot_prices:
        return None
    resolution = (
        RESOLUTION_QUARTER
        if any(slot.minute for slot in spot_prices)
        else RESOLUTION_HOURLY
    )
    now_slot = slot_start(dt_util.utcnow(), resolution)
    spot = spot_prices.get(now_slot)
    if spot is None:
        nearest = min(
            spot_prices.keys(),
            key=lambda h: abs((h - now_slot).total_seconds()),
        )
        # A fixed 1 h window let a quarter-hourly injection price use a spot
        # up to four slots away.
        max_gap = 900.0 if resolution == RESOLUTION_QUARTER else 3600.0
        if abs((nearest - now_slot).total_seconds()) > max_gap:
            return None
        spot = spot_prices[nearest]
    return spot


def _spp_injection_spot(
    spot: float | None,
    *,
    monthly_mean: bool,
    spp_weights: SppWeights | None,
    historical_spots: dict[datetime, float] | None = None,
    bucket: _SpotMonthBucket | None = None,
    year: int,
    month: int,
    today: date,
    cache: dict[tuple[int, int, bool], float | None],
    hourly_spot: float | None = None,
    hourly: bool = False,
    strict: bool = False,
    index_realised: float | None = None,
) -> float | None:
    """The spot value to price mean-indexed injection at.

    ``hourly`` short-circuits the whole month-mean question and returns
    ``hourly_spot``: a card whose injection carries its own per-hour index
    keeps it even when the ENERGY leg was re-priced to a monthly signing
    cohort. Cociter Tarif Variable is the case - its card indexes the two
    legs on different periods, note (7) "indexe mensuellement ... (BELIX)
    durant le mois de fourniture" for consumption against note (9) "le prix
    de l'injection varie chaque heure". The cohort re-price freezes the
    commodity coefficients, not the feed-in formula, and because PV output
    peaks exactly when the day-ahead price troughs, pricing that credit off
    a flat month mean systematically over-pays. Deciding it here keeps the
    live tick, the YTD walk and the backfill on one rule.

    ``monthly_mean`` says the INJECTION settles on a month mean, and when it
    does this returns a month mean or nothing. It never returns ``spot``,
    because a caller's ``spot`` is the hour's own price whenever the ENERGY
    leg is not itself month-priced, which is the shape of every card that
    indexes only its credit monthly (Eneco Fix and Flex). Handing that to
    ``_historical_injection_rate`` resolves a month formula at one hour's
    spot: real backfilled August rows spanned -3,48 to +25,66 c/kWh for a
    month whose contractual credit is the single figure 8,06. The unweighted
    average of those rows is right, which is why it survived review.

    Which mean depends on the card. With SPP weighting wanted and the
    Synergrid profile available, the credit uses the SPP-weighted month-mean.
    When the profile is missing it depends on WHY it was wanted: the custom
    contract opted in as a refinement and falls back to the plain arithmetic
    month mean, which is also what a ``month_indexed`` card names outright. A
    card that INDEXES on Belpex_SPP cannot fall back at all: that mean is a
    different number, not a coarser one, so ``strict`` returns ``None`` and
    the caller credits the card's printed indicative instead.

    ``cache`` memoises both per-month means, keyed on whether it is the
    weighted one.

    Callers that already bucketed the spot cache for the tick pass ``bucket``;
    the rest pass the raw ``historical_spots`` and it is bucketed here on the
    first miss for a month. Shared by the live YTD credit and the backfill
    accrual so the two price mean-indexed injection identically.

    ``index_realised`` is the supplier's own published value of the index for
    this month, spliced onto the leg from the following month's card. It
    settles the month exactly, so it short-circuits everything else, the same
    way ``_energy_month_spot`` treats the energy leg's field of that name.
    Only a month-indexed credit ever carries one.
    """
    if index_realised is not None:
        return float(index_realised)
    if hourly:
        return hourly_spot
    if not monthly_mean:
        # ``strict`` means the formula indexes on Belpex_SPP and nothing else
        # will do, so answer "no spot" rather than the energy leg's mean and
        # let the caller fall back to the card's printed indicative.
        return None if strict else spot
    if bucket is None and historical_spots is not None:
        bucket = _bucket_by_local_month(historical_spots)
    if bucket is None:
        return None if strict else spot
    if spp_weights is not None:
        key = (year, month, True)
        if key not in cache:
            cache[key] = (
                None
                if _month_is_thinly_cached(bucket, year, month, today)
                else _spp_month_mean(bucket, spp_weights, year, month)
            )
        weighted = cache[key]
        if weighted is not None:
            return weighted
    if strict:
        return None
    # The plain arithmetic month mean, resolved here rather than taken from
    # the caller: ``spot`` is only a month mean when the ENERGY leg is one
    # too, and this branch exists precisely for the cards where it is not.
    plain_key = (year, month, False)
    if plain_key not in cache:
        cache[plain_key] = _covered_month_mean(bucket, year, month, today)
    return cache[plain_key]


def _register_for(
    local: datetime,
    meter: MeterType,
    dso_mode: DsoTariffMode,
    region: str,
    *,
    day_start: int = DAY_START,
) -> str:
    """The meter register a local hour's net kWh lands in under yearly net
    metering: the dedicated circuit for an exclusive-night meter, the CWaPE
    band under Impact comptage (an SMR3 meter counts per band), day or night
    for a bi-hourly or digital meter on the bi-hourly schedule, one register
    for a mono meter. Impact comptage only from the day the configuration
    took effect (``_tariff_mode_at``): an hour of 2025 lands in the register
    the bi-hourly configuration had."""
    if meter == "exclusive_night":
        return "night"
    if _tariff_mode_at(dso_mode, local) == "impact":
        return dso_impact_band(local)
    if meter in ("bi", "dynamic"):
        return "offpeak" if is_offpeak(local, region, day_start=day_start) else "peak"
    return "single"


def _day_register_weights(
    weights: RlpWeights | None,
    day: date,
    bi_capable: bool,
    region: str,
    *,
    day_start: int = DAY_START,
) -> dict[str, float]:
    """A day's RLP mass per register, for the static per-day walk: the sum of
    the day's hourly weights landing in ``peak`` / ``offpeak`` on a bi-hourly
    meter, or all of them under ``single``. Empty when no profile is loaded,
    which the allocation reads as "price the slices as metered"."""
    if not weights:
        return {}
    out: dict[str, float] = {}
    start = dt_util.start_of_local_day(day)
    for offset in range(25):
        local = start + timedelta(hours=offset)
        if local.date() != day:
            break
        weight = weights.get((day.month, day.day, local.hour))
        if weight is None:
            continue
        register = (
            ("offpeak" if is_offpeak(local, region, day_start=day_start) else "peak")
            if bi_capable
            else "single"
        )
        out[register] = out.get(register, 0.0) + weight
    return out


class _NetAllocation:
    """Yearly net metering priced the way a yearly-read meter is settled.

    Under the Walloon compensation regime the meter runs backwards and the DSO
    reports one net figure per register for the year. The supplier then spreads
    that volume over the year by the residential load profile and prices each
    slice at its month's tariff; Eneco's own worked example says so ("het
    gebruik van Synthetic Load Profiles om de spreiding van het verbruik over
    het jaar heen te simuleren"). Netting the metered hours as they happen
    instead priced a summer surplus at summer rates against a winter draw at
    winter rates, a different number whenever the tariff moves within the year
    and not the one on the bill.

    ``add`` takes one slice, an hour or a day, with the register it lands in,
    its metered net kWh, the all-in rate its month bills and its RLP weight.
    ``billed`` prices each register's clamped net at the weight-averaged rate
    of that register's slices when ``allocated``, else at the slices' own
    rates as metered, which is the pre-profile behaviour. Registers are clamped
    one by one: each is a counter, and one that ends the year below where it
    started is forfeited on its own. ``raw`` is the same sum unclamped, for the
    diagnostics that tell the zero floor from a stalled meter.

    A slice may also carry its ``network`` rate (distribution and transport)
    and the ``gross_kwh`` drawn in it, for the article 81 cap on a double-flow
    meter (:func:`fees.gross_network_rebate`): ``net_network`` is the network
    share of what ``billed`` charges, allocated and clamped the same way, and
    ``gross_network`` the network charges on the gross draws as metered,
    which is how the DSO bills them. And the ``loyalty`` rate the card's
    discount takes off its energy, which ``loyalty`` sums over the same net.
    """

    def __init__(self) -> None:
        self._net: dict[str, float] = {}
        self._weight: dict[str, float] = {}
        # By register and rate: ``all_in``, ``network``, ``loyalty``.
        self._direct: dict[tuple[str, str], float] = {}
        self._weighted: dict[tuple[str, str], float] = {}
        self._gross_network = 0.0

    def add(
        self,
        register: str,
        net_kwh: float,
        all_in: float,
        weight: float | None,
        *,
        network: float = 0.0,
        gross_kwh: float = 0.0,
        loyalty: float = 0.0,
    ) -> None:
        self._net[register] = self._net.get(register, 0.0) + net_kwh
        self._gross_network += gross_kwh * network
        if weight:
            self._weight[register] = self._weight.get(register, 0.0) + weight
        for name, rate in (
            ("all_in", all_in),
            ("network", network),
            ("loyalty", loyalty),
        ):
            key = (register, name)
            self._direct[key] = self._direct.get(key, 0.0) + net_kwh * rate
            if weight:
                self._weighted[key] = self._weighted.get(key, 0.0) + weight * rate

    def _priced(self, register: str, allocated: bool, rate: str = "all_in") -> float:
        weight = self._weight.get(register, 0.0)
        if allocated and weight > 0.0:
            return self._net[register] * self._weighted[register, rate] / weight
        return self._direct[register, rate]

    def raw(self, *, allocated: bool) -> float:
        return sum(self._priced(register, allocated) for register in self._net)

    def billed(self, *, allocated: bool) -> float:
        return sum(
            max(0.0, self._priced(register, allocated)) for register in self._net
        )

    def net_network(self, *, allocated: bool) -> float:
        # A register billed nothing carries no network charge either: it was
        # forfeited whole, network included.
        return sum(
            self._priced(register, allocated, "network")
            for register in self._net
            if self._priced(register, allocated) > 0.0
        )

    def loyalty(self, *, allocated: bool) -> float:
        # Priced as metered, the days since the discount began can have fed
        # back more than they drew, and a discount adds to no bill.
        return sum(
            max(0.0, self._priced(register, allocated, "loyalty"))
            for register in self._net
            if self._priced(register, allocated) > 0.0
        )

    def gross_network(self) -> float:
        return self._gross_network
