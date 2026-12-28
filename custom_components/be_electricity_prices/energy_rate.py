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

"""What a kWh of the contract's energy costs, month by month and register
by register.

For the energy_rate action, which a supplier's coming bill is projected
with: the energy leg each register is billed on, on the entry's VAT basis
(VAT included unless a professional entry bills without it), each month on
its own card, the signing cohort spliced in, as the year-to-date walk
prices it. A rate that moves within a register, hour by
hour or with an index, is the mean of the register's hours weighted on the
load profile: the same for every household, as a bill priced on it would be.

A month after this one is priced on the card in hand. An hour still to come
with no day-ahead price, or a later month whose index is not out yet, takes the
last closed month's price of its register: such a month, and one on a card that
may still change, is marked provisional. So is a closed month of a leg priced
by the hour whose day-ahead is not all held, priced on the hours that are, and
one of a quarter still running for a leg on its index. Network, levies,
the green energy cost and fixed fees are left out: the bill being projected
prices those itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonValueType

from .backfill import _ensure_dynamic_spots
from .backfill_window import _BACKFILL_FIRST_MONTH
from .bill_check import _months, has_own_card
from .bill_cost import (
    Curve,
    YearCurve,
    _hours,
    _invalid,
    _local_key,
    _month_end,
    _profile,
)
from .cohort import _cohort_legs, _month_snapshot_cache
from .cohort_legs import _typed_every_billed_rate, prices_later_months
from .const import (
    CONF_CONTRACT,
    CONF_DSO,
    CONF_DSO_TARIFF_MODE,
    CONF_METER,
    CONF_REGION,
    CONF_SUPPLIER,
    DOMAIN,
    DSO_MODE_BI_HORAIRE,
    METER_MONO,
)
from .contract_periods import recorded_contracts
from .coordinator_profiles import month_rlp_blend
from .day_night import day_start_for
from .month_registers import (
    RegisterSource,
    ahead_of,
    on_month_registers,
    resolving_on,
    walk_registers,
)
from .pricing import DsoTariffMode, MeterType, compute_breakdown
from .providers import bands_are_fixed, takes_signing_rate
from .providers import get as get_extractor
from .providers._pdf import shown_text
from .providers._rates import (
    DynamicRates,
    EnergyRates,
    FixedRates,
    ImpactRates,
    SpotMonthlyRates,
    TimeOfUseRates,
)
from .signing_card import signing_card_not_read
from .spot_stats import (
    _bucket_by_local_month,
    _energy_is_rlp_indexed,
    _energy_needs_spot,
    _hour_spot,
    _register_for,
    _rlp_blend_for,
    _rlp_hour_weight,
    own_day_ahead,
    quarter_start,
)

if TYPE_CHECKING:
    from .coordinator import BePricesCoordinator
    from .providers.base import SupplierSnapshot

# How far past this month a projection may reach: a yearly bill's period
# runs a year and a few days from its last reading.
MONTHS_AHEAD = 14


def _months_after(month: date, count: int) -> date:
    number = month.month - 1 + count
    return date(month.year + number // 12, number % 12 + 1, 1)


def earliest_month(today: date) -> date:
    """The first month asked can be: 1 January two years back, so a yearly
    bill is priced until the next one comes, and none before the cards this
    integration reads."""
    return max(_BACKFILL_FIRST_MONTH, date(today.year - 2, 1, 1))


def check_months(data: Mapping[str, Any], start: date, end: date, today: date) -> None:
    """Refuse months the cards do not reach back to, too far ahead, or of
    an earlier contract."""
    if end < start:
        raise _invalid("window_reversed")
    earliest = earliest_month(today)
    if start < earliest:
        raise _invalid("bill_start_too_early", earliest=earliest.isoformat())
    latest = _months_after(today.replace(day=1), MONTHS_AHEAD)
    if end.replace(day=1) > latest:
        raise _invalid("rate_end_too_late", latest=f"{latest:%Y-%m}")
    records = recorded_contracts(data)
    if records and start < records[-1][0]:
        raise _invalid("window_before_switch", switched=records[-1][0].isoformat())


def _not_priced(error: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="window_not_priced",
        translation_placeholders={"error": shown_text(error)},
    )


def _varies(energy: EnergyRates) -> bool:
    """Whether a register's rate moves within its month on ``energy``: by
    the hour, the slot or the band, a month-indexed time-of-use or Impact
    leg included, or with an index weighted on the profile. Only then is
    the profile worth reading."""
    if isinstance(energy, SpotMonthlyRates) and any(
        factor is not None
        for factor in (
            energy.factor_transition,
            energy.factor_sunday,
            energy.factor_pic,
            energy.factor_medium,
            energy.factor_eco,
        )
    ):
        return True
    return isinstance(
        energy, (DynamicRates, TimeOfUseRates, ImpactRates)
    ) or _energy_is_rlp_indexed(energy)


def _index_open(energy: EnergyRates, month: date, running: date) -> bool:
    """Whether ``month``'s index is not settled yet: its month, or for a
    quarter-indexed leg its quarter, has not ended, and the card carries no
    value it settled at. So for a leg billed at its printed price too, on an
    entry with no day-ahead source: that price is at an earlier index."""
    by_quarter = getattr(energy, "quarter_indexed", False)
    if not (
        isinstance(energy, SpotMonthlyRates)
        or by_quarter
        or getattr(energy, "month_indexed", False)
    ):
        return False
    if getattr(energy, "index_realised", None) is not None:
        return False
    if by_quarter:
        month = _months_after(quarter_start(month), 2)
    return month >= running


def _year_curve(
    coordinator: BePricesCoordinator, blend: str, year_now: int
) -> YearCurve:
    """Each year's load curve of ``blend``. The one the entry's own walks
    weight on where its tick holds it; else read from the curves held for
    the installation, which the entry's own state is not changed by, a
    year not published yet standing on this one's."""
    held = coordinator._rlp_blend == blend and bool(coordinator._rlp_weights)

    async def curve_of(year: int) -> tuple[Curve | None, bool]:
        if held:
            return await coordinator.rlp_year_curve(year, blend)
        curves, _stamps = await coordinator._shared_rlp_blends(min(year, year_now))
        curve = curves.get(blend)
        return curve, curve is not None and year <= year_now

    return curve_of


@dataclass
class _Month:
    """What a month's hours added up to, register by register."""

    cost: dict[str, float] = field(default_factory=dict)
    weight: dict[str, float] = field(default_factory=dict)
    # The day-ahead price of each register's hours, weighted the same, for
    # the months after it.
    spot: dict[str, float] = field(default_factory=dict)
    spot_weight: dict[str, float] = field(default_factory=dict)
    provisional: bool = False

    def add(self, register: str, weight: float, rate: float) -> None:
        self.cost[register] = self.cost.get(register, 0.0) + weight * rate
        self.weight[register] = self.weight.get(register, 0.0) + weight


def _later_spot(
    months: dict[date, _Month], register: str, running: date
) -> float | None:
    """The day-ahead price of ``register`` in the last closed month that has
    one, else in the running month: a whole month's, which a few days into
    the next would otherwise stand in for, every month ahead swinging with
    them."""
    closed = sorted((month for month in months if month < running), reverse=True)
    for month in [*closed, *sorted(set(months) - set(closed), reverse=True)]:
        weight = months[month].spot_weight.get(register)
        if weight:
            return months[month].spot[register] / weight
    return None


def _dropped(month: date, dso: str, err: Exception) -> HomeAssistantError:
    if isinstance(err, KeyError):
        return _not_priced(f"the {month:%Y-%m} card has no row for DSO {dso}")
    return _not_priced(f"the {month:%Y-%m} card cannot price it: {err}")


async def _on_signed_rates(
    coordinator: BePricesCoordinator, snapshot: SupplierSnapshot, month: date
) -> bool:
    """Whether ``month``'s energy is billed at the rate the contract locked
    when it was signed, or on its formula at an index still open, which
    ``provisional`` says: no card of the month's own moves either."""
    entry = coordinator.entry
    supplier, contract, region = coordinator._supplier_tuple
    legs = await _cohort_legs(
        coordinator.hass,
        coordinator._session,
        get_extractor(supplier),
        contract,
        region,
        entry,
        snapshot,
        year_month=month,
    )
    energy = legs.energy
    if energy is None or not (
        (legs.signed is not None and prices_later_months(legs.signed))
        or (takes_signing_rate(entry.data) and _typed_every_billed_rate(entry, energy))
    ):
        return False
    if isinstance(energy, SpotMonthlyRates):
        return _index_open(energy, month, dt_util.now().date().replace(day=1))
    return isinstance(energy, (FixedRates, DynamicRates)) or bands_are_fixed(
        supplier, contract
    )


async def energy_rates(
    coordinator: BePricesCoordinator, start: date, end: date
) -> dict[str, JsonValueType]:
    """The energy price of every month from ``start``'s to ``end``'s, per
    register, in EUR per kWh, with whether it may still move, whether the
    month was priced on the card in hand rather than its own (last month's,
    while the running month's is not out), the years
    whose own load profile could not be read just now, and the month the
    contract was signed in whose card could not be read just now."""
    entry = coordinator.entry
    data = entry.data
    now = dt_util.now()
    today = now.date()
    check_months(data, start, end, today)
    snapshot = coordinator._snapshot
    if snapshot is None:
        raise _invalid("snapshot_not_loaded")
    # The leg the last tick priced, whose blend the tick holds the profile in.
    priced = coordinator._priced or snapshot
    hass, session = coordinator.hass, coordinator._session
    extractor = get_extractor(data[CONF_SUPPLIER])
    region = data.get(CONF_REGION, "")
    dso = data.get(CONF_DSO, "")
    meter = data.get(CONF_METER, METER_MONO)
    dso_mode = data.get(CONF_DSO_TARIFF_MODE, DSO_MODE_BI_HORAIRE)
    day_start = day_start_for(data)
    running = today.replace(day=1)
    first, last = start.replace(day=1), _month_end(end)
    # The last closed month is walked too where the window starts later: the
    # months ahead are given its prices (``_later_spot``).
    walk_first = min(first, _months_after(running, -1))

    def month_cards() -> Callable[[date], Awaitable[SupplierSnapshot]]:
        return _month_snapshot_cache(
            hass,
            session,
            extractor,
            data[CONF_CONTRACT],
            region,
            snapshot,
            entry,
            current_raw=coordinator._snapshot_raw,
        )

    # Each month's card, a Bolt variable month resolved on the source of its
    # year (``walk_registers``), set once the day-ahead is fetched; and for
    # the months ahead, the source they are resolved on (``ahead_of``).
    sources: dict[int, RegisterSource | None] = {}
    ahead: dict[int, RegisterSource | None] = {}
    card_for = resolving_on(lambda day: sources.get(day.year), month_cards())
    ahead_for = resolving_on(lambda day: ahead.get(day.year), month_cards())

    async def card_of(day: date) -> SupplierSnapshot:
        if day < _months_after(running, 1):
            return await card_for(day)
        # A month after this one bills on the card in hand: none of its own
        # is out, and asking the supplier for one would only find an early
        # card or nothing. A Bolt variable card at the last closed month's
        # register indices, as its single index is (``_later_spot``), not at
        # the running month's so far.
        return await (ahead_for if rebuilt else card_for)(today)

    # A Bolt variable card follows the load profile in every month, and its
    # months are read only once the hours and curves they are rebuilt on are.
    rebuilt = on_month_registers(entry, snapshot)
    cards = [] if rebuilt else [await card_of(month) for month in _months(first, last)]
    profiles: list[JsonValueType] = []
    # Each year's months on that year's own curve: one curve is keyed by
    # (month, day, hour), so a window over a year would weight the earlier
    # year's hours on the later one's weekdays.
    curves: dict[int, Curve | None] = {}
    coordinator._spot_prune_holds += 1
    try:
        if rebuilt or any(_varies(card.energy) for card in cards):
            # An earlier month's card may name a profile the leg priced today
            # does not, as the year-to-date walk takes it.
            blend = month_rlp_blend(hass, data, snapshot, priced.energy, first, last)
            curve_of = _year_curve(
                coordinator, blend or _rlp_blend_for(priced.energy), today.year
            )
            for year in range(walk_first.year, last.year + 1):
                curves[year] = await _profile(
                    curve_of,
                    max(walk_first, date(year, 1, 1)),
                    min(last, date(year, 12, 31)),
                    _local_key,
                    "load",
                    profiles,
                )
                # A year of hours at a time, then the event loop's turn.
                await asyncio.sleep(0)
        spots, _quarters = await _ensure_dynamic_spots(
            coordinator,
            entry,
            dt_util.as_utc(dt_util.start_of_local_day(walk_first)),
            dt_util.as_utc(dt_util.start_of_local_day(today)),
        )
        hours_held = own_day_ahead(data, spots)
        if rebuilt:
            # On the hours and each year's curve its single index is taken
            # on below, as the year-to-date walk rebuilds it.
            # The solar curve held goes with it, so that a month credited its
            # own feed-in reads no reference card for it (``bills_own_month``).
            solar = coordinator._spp_weights or None
            for year, curve in curves.items():
                sources[year] = walk_registers(
                    entry, snapshot, hours_held, today, curve, solar
                )
                await asyncio.sleep(0)
            closed = _months_after(running, -1)
            ahead[today.year] = ahead_of(
                sources.get(today.year), running, sources.get(closed.year), closed
            )
        months = await _walk(
            card_of,
            hours_held,
            curves,
            _hours(walk_first, last),
            now,
            first,
            dso=dso,
            region=region,
            meter=meter,
            dso_mode=dso_mode,
            day_start=day_start,
        )
    finally:
        coordinator._spot_prune_holds -= 1
    rates: list[JsonValueType] = []
    for month in _months(first, last):
        held = months.get(month) or _Month()
        registers: dict[str, JsonValueType] = {
            register: round(held.cost[register] / weight, 6)
            for register, weight in sorted(held.weight.items())
            if weight
        }
        if not registers:
            raise _not_priced(f"no hour of {month:%Y-%m} could be priced")
        card = await card_of(month)
        rates.append(
            {
                "month": f"{month:%Y-%m}",
                "registers": registers,
                "provisional": held.provisional
                or (
                    month > running
                    and not isinstance(card.energy, FixedRates)
                    and not bands_are_fixed(card.supplier, card.contract)
                ),
                "stand_in_card": month <= running
                and not await has_own_card(coordinator, month)
                and not await _on_signed_rates(coordinator, snapshot, month),
            }
        )
    signing = await signing_card_not_read(hass, session, extractor, entry, end)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "signing_month_not_read": None if signing is None else f"{signing:%Y-%m}",
        "profiles_not_read": profiles,
        "months": rates,
    }


async def _walk(
    card_of: Callable[[date], Awaitable[SupplierSnapshot]],
    spots: dict[datetime, float],
    curves: Mapping[int, Curve | None],
    hours: list[datetime],
    now: datetime,
    first: date,
    *,
    dso: str,
    region: str,
    meter: MeterType,
    dso_mode: DsoTariffMode,
    day_start: int,
) -> dict[date, _Month]:
    """Every hour's energy rate added to its month and register, weighted
    on its year's curve in ``curves`` or, with none, alike. A month before
    ``first`` only gives its day-ahead prices, for the months ahead."""
    today = now.date()
    running = today.replace(day=1)
    bucket = _bucket_by_local_month(spots) if spots else {}
    means: dict[tuple[int, int], float | None] = {}
    months: dict[date, _Month] = {}
    # The hours still to come with no price, priced once every month the
    # latest price is taken from has been walked.
    ahead: list[tuple[date, str, float, SupplierSnapshot, datetime]] = []
    for hour in hours:
        local = dt_util.as_local(hour)
        month = local.date().replace(day=1)
        if month not in months:
            # A month's hours at a time, then the event loop's turn: a
            # window of four years is two seconds of a Raspberry Pi.
            await asyncio.sleep(0)
        held = months.setdefault(month, _Month())
        curve = curves.get(local.year)
        weight = 1.0 if curve is None else _rlp_hour_weight(curve, local)
        if weight is None:
            continue
        card = await card_of(local.date())
        register = _register_for(local, meter, dso_mode, region, day_start=day_start)
        is_open = _index_open(card.energy, month, running)
        if is_open:
            held.provisional = True
        spot = _hour_spot(card.energy, local, hour, spots, bucket, means, today, curve)
        # The index the card itself states, over the hour's own price: a Mega
        # card bills its stated rates, and handed on the hours' prices of
        # each register, day too dear and night too cheap.
        settled = getattr(card.energy, "index_realised", None)
        if settled is not None:
            spot = settled
        elif is_open and month > running:
            # A later month of the running quarter: the quarter's first days
            # are no index for it.
            spot = None
        if spot is not None:
            held.spot[register] = held.spot.get(register, 0.0) + weight * spot
            held.spot_weight[register] = held.spot_weight.get(register, 0.0) + weight
        if month < first:
            continue
        if spot is None and _energy_needs_spot(card.energy):
            # A closed month's hour the day-ahead is missing for is left
            # out: the month is priced on the hours held.
            held.provisional = True
            if month >= running:
                ahead.append((month, register, weight, card, local))
            continue
        try:
            rate = compute_breakdown(
                card, dso, region, local, spot, meter, dso_mode, day_start=day_start
            ).energy
        except (KeyError, ValueError) as err:
            raise _dropped(month, dso, err) from err
        held.add(register, weight, rate)
    latest: dict[str, float | None] = {}
    for month, register, weight, card, local in ahead:
        if register not in latest:
            latest[register] = _later_spot(months, register, running)
        spot = latest[register]
        if spot is None:
            raise _not_priced(f"no day-ahead price is held to price {month:%Y-%m} on")
        try:
            rate = compute_breakdown(
                card, dso, region, local, spot, meter, dso_mode, day_start=day_start
            ).energy
        except (KeyError, ValueError) as err:
            raise _dropped(month, dso, err) from err
        months[month].add(register, weight, rate)
    return months
