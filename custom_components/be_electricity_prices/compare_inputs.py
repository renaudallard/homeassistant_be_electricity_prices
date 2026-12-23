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

"""What the comparison reads off a household, and what it calls things.

The volumes, the regime, the load profile the spots are weighted by and the
welcome credit still running, plus the names the registry gives a supplier
and a contract. The flow collects them, the engine prices against them, and
the result page prints them; none of it decides anything on its own.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.util import dt as dt_util

from .annual_volume import (
    QUOTED_ANNUAL_INJECTION_KWH,
    QUOTED_ANNUAL_NETTED_KWH,
    entry_annual_injection_kwh,
    entry_annual_kwh,
    measured_export_kwh,
)
from .cohort_legs import month_index_leg
from .compare_table import _row_label
from .const import (
    CONF_ANNUAL_CONSUMPTION_KWH,
    CONF_DIRECT_DEBIT,
    CONF_DSO_TARIFF_MODE,
    CONF_METER,
    CONF_QUARTER_HOURLY,
    CONF_SOLAR_KVA,
    CONF_SOLAR_REGIME,
    DEFAULT_DIRECT_DEBIT,
    DSO_MODE_BI_HORAIRE,
    DSO_MODE_IMPACT,
    MEASURED_FULL_YEAR_DAYS,
    METER_MONO,
    SOLAR_REGIME_COMPENSATION,
    SOLAR_REGIME_NONE,
)
from .injection import _injection_bakes_to_month_mean, _injection_needs_spot
from .providers import effective_kind
from .providers import get as get_extractor
from .providers._rates import SpotMonthlyRates
from .providers._settle import credits_registers
from .providers.base import SupplierSnapshot
from .spot_stats import (
    _energy_is_rlp_indexed,
    _injection_is_spp_indexed,
    _rlp_blend_for,
    _spp_weighting_enabled,
    index_window_start,
    spots_available,
)
from .synergrid import RLP_BLENDS, RlpWeights, SppWeights


def _label_for_supplier(supplier_id: str) -> str:
    try:
        return get_extractor(supplier_id).label
    except Exception:  # stale id
        return supplier_id


def _label_for_contract(supplier_id: str, contract_id: str) -> str:
    try:
        for c in get_extractor(supplier_id).contracts:
            if c.id == contract_id:
                return c.label
    except Exception:  # stale id
        pass
    return contract_id


def _candidate_label(supplier_id: str, contract_id: str, quarter_hourly: bool) -> str:
    """One ranking row's name, settlement included where it separates rows.

    A card whose settlement changes its KIND is two rows off one document, and
    they are two different bills. Without the marker they would render
    identically, collide in the label -> candidate map the year-to-date pass
    reads back through, and leave the user unable to tell which row is which.

    Marked on exactly the condition ``_sweep_candidates`` expands on, so a
    marker always distinguishes two rows that can appear together. Frank's
    settlement leaves the kind alone and is never expanded, and its rows are
    all priced on the hourly grid the annual figure uses anyway, so marking
    one would advertise a difference this column does not carry.
    """
    label = _label_for_contract(supplier_id, contract_id)
    if quarter_hourly and effective_kind(
        supplier_id, contract_id, quarter_hourly=True
    ) != effective_kind(supplier_id, contract_id):
        label = f"{label} (quarter-hourly)"
    return _row_label(_label_for_supplier(supplier_id), label)


@dataclass(frozen=True)
class _QuoteEntry:
    """Read-only stand-in for the ConfigEntry, carrying a what-if regime.

    Every helper the quote reaches (the annual bill, the fee legs, the
    injection price, the year-to-date walk) reads the solar regime off
    ``entry.data`` and touches nothing else on the entry, so swapping the
    mapping is enough to price a what-if.

    The alternative, threading a regime override down as a parameter,
    would change signatures the live coordinator and the backfill share.
    A defaulted override falling back to ``entry.data`` in one of those
    three paths and not the others is exactly how the cost legs have
    drifted apart before, and none of that risk buys anything here: the
    compare branch is the only caller that needs a hypothetical regime.

    Purpose-built rather than a copy of the real entry: HA's ConfigEntry
    refuses to rebind ``data``, and a copy would carry the same entry id
    into anything that later looked at it.

    ``runtime_data`` is the one thing a contract the household held earlier in
    the year (``contract_periods.py``) adds: its coordinator, so the card is
    split against the household's measured yearly volume as the live one is.
    The compare page leaves it ``None`` and quotes against the volumes
    :func:`_quote_entry` freezes into the mapping.
    """

    data: Mapping[str, Any]
    runtime_data: Any = None


def _coordinator_rlp_weights(entry: ConfigEntry) -> RlpWeights | None:
    """The RLP profile the entry's coordinator holds, or ``None``.

    The year-to-date figures on the compare page have to allocate a
    compensation entry's net and weight an RLP-indexed leg exactly as the
    sensor beside them does, so they read the same profile. Never downloaded
    from the dialog."""
    coord = getattr(entry, "runtime_data", None)
    weights = getattr(coord, "_rlp_weights", None)
    return weights or None


def _own_rlp_index_weights(entry: ConfigEntry) -> RlpWeights | None:
    """The RLP curve the entry's own months are indexed on, for the own row of
    a comparison: what the walk behind ``current_year_cost`` takes
    (``walk_index_weights``), which an earlier month's card can name where the
    one priced today names none."""
    getter = getattr(getattr(entry, "runtime_data", None), "walk_index_weights", None)
    weights: RlpWeights | None = None if getter is None else getter()
    return weights


def _coordinator_rlp_index_weights(
    entry: ConfigEntry, snapshot: SupplierSnapshot | None, *, own: bool = False
) -> RlpWeights | None:
    """The RLP curve the quoted card's own index names, or ``None``.

    Its sibling above carries the household's load shape, which is what a
    compensation net is spread over and a bi-hourly day split by whichever card
    is being priced. This one carries the INDEX, and that belongs to the card:
    Eneco's Belpex-RLP-M is the equal mean of the three regional curves,
    energie.be's Belpex_RLP the column-weighted one, Energy Knights' and
    Trevion's the Fluvius curve alone. All three sit in one Flanders ranking, so
    reading the entry's own for every row prices most of them on an index their
    card never mentions.

    ``None`` for a card that names no RLP index, and for one whose blend is not
    held; the walk then keeps the plain arithmetic mean, the same fallback an
    entry with no profile at all gets. Held by the entry, else by the
    installation (``quoted_rlp_weights``). Never downloaded from here.

    ``own`` is the entry's own contract quoted against itself, whose months are
    the own row's: they take its curve, not the one today's card names.

    Reads the leg with ``getattr`` rather than an attribute, like its sibling
    reads the coordinator: the caller wraps the whole year-to-date in
    ``suppress(Exception)``, so anything raised here does not surface as a fault
    but as the entire column quietly going blank.
    """
    if own:
        return _own_rlp_index_weights(entry)
    energy = getattr(snapshot, "energy", None)
    if not _energy_is_rlp_indexed(energy):
        return None
    getter = getattr(getattr(entry, "runtime_data", None), "quoted_rlp_weights", None)
    if getter is None:
        return None
    weights: RlpWeights | None = getter(_rlp_blend_for(energy))
    return weights or None


def _coordinator_spp_weights(
    entry: ConfigEntry,
    snapshot: SupplierSnapshot | None,
    *,
    own_entry: ConfigEntry | None,
) -> SppWeights | None:
    """The Synergrid solar profile the entry's coordinator holds, or ``None``.

    Its sibling above carries the load profile; this one carries the solar
    weighting an SPP-indexed feed-in formula settles on. The year-to-date
    column has to resolve that credit exactly as the sensor beside it does,
    and it was the one input never passed: with no profile
    ``_spp_injection_spot`` is strict and answers nothing, so the walk
    credited the card's printed indicative and the household's own row
    contradicted its own current_year_cost.

    ``own_entry`` splits the gate the same way ``_credit_month_spot_for``
    does, and for the same reason: the entry-side opt-in belongs to the side
    it was made on, while a foreign card is judged only by what it prints.
    Handing a target's formula a weighting its card never names inverts the
    credit. It is the entry the household's own side is walked under, the
    quote proxy on a what-if, since only that one carries the regime the walk
    credits on; ``None`` for a card that is not the household's. The
    coordinator is read off ``entry``, the real one: the proxy carries none.

    The curve is the entry's own, else what the installation holds
    (``quoted_spp_weights``). Never downloaded from here; with neither, the walk
    keeps the printed figure as it always did. A foreign card crediting its
    feed-in at figures per register (Bolt's variable settlement) takes it too
    where the entry has a day-ahead source: each month's figures are its own
    solar-weighted means (``month_registers``), as on the household's row.
    """
    if not (
        _spp_weighting_enabled(own_entry, snapshot)
        if own_entry is not None
        else (
            _injection_is_spp_indexed(snapshot)
            or (spots_available(entry.data) and credits_registers(snapshot))
        )
    ):
        return None
    coord = getattr(entry, "runtime_data", None)
    getter = getattr(coord, "quoted_spp_weights", None)
    if getter is None:
        return None
    weights: SppWeights | None = getter()
    return weights or None


def _credit_index_for(
    entry: ConfigEntry,
    snapshot: SupplierSnapshot | None,
    *,
    own: bool,
    raw: SupplierSnapshot | None = None,
) -> str | None:
    """Which delivery-month index this side's feed-in credit settles on.

    ``"spp"`` for the solar-weighted mean, ``"plain"`` for the arithmetic one,
    ``None`` when the credit settles on something that is not a month at all
    and must keep its per-slot rate.

    Three shapes reach ``"plain"`` or ``None`` and the distinction is not
    obvious from the leg alone:

    - a card that names the month itself (Eneco's Belpex-injectie, the EPEXDAM
      cards) carries ``month_indexed`` and is plain.
    - a card that names no index because its ENERGY already does (the expert
      custom monthly contract's formula injection) carries no flag at all,
      and is still plain. Reading only the flag dropped it onto the two-day
      day-ahead window mean, which is not what such a contract bills and moves
      with the day the dialog was opened.
    - Cociter Tarif Variable indexes its two legs on different periods,
      consumption monthly and injection per hour, and a signing cohort splices
      a month-priced energy leg onto it. That one is ``None``, which is why
      the question is asked of the RAW card: on the spliced one it would look
      exactly like the second shape.

    The SPP half is per side. The entry's own opt-in belongs to the side it was
    made on; a contract that is not this entry's is judged only by what its
    card prints, or a custom monthly entry that ticked the box would re-price
    every candidate's formula onto an index its card never names.
    """
    spp = (
        _spp_weighting_enabled(entry, snapshot)
        if own
        else _injection_is_spp_indexed(snapshot)
    )
    if spp:
        return "spp"
    if _injection_bakes_to_month_mean(
        snapshot, raw if raw is not None else snapshot, entry
    ):
        return "plain"
    return None


def _needs_month_mean(snapshot: SupplierSnapshot | None) -> bool:
    """True when this side's energy bills the delivery month's mean spot.

    A ``SpotMonthlyRates`` leg is flat for the whole month, so quoting it at a
    day-ahead window mean is not an approximation of what it bills, it is a
    different number - and one that moves day to day while the contract's does
    not.
    """
    return snapshot is not None and isinstance(snapshot.energy, SpotMonthlyRates)


def _effective_regime(current: Mapping[str, Any], compare: Mapping[str, Any]) -> str:
    """The solar regime this quote prices on: the what-if pick when the
    compare_solar step ran, else the entry's own."""
    stored = current.get(CONF_SOLAR_REGIME, SOLAR_REGIME_NONE)
    return str(compare.get(CONF_SOLAR_REGIME, stored))


def _months_billed(start: date, today: date) -> float:
    """Months' worth of a MONTHLY fee billed over ``[start, today]``.

    Each month contributes the fraction of itself that falls inside the
    window, which is what ``_ytd_prosumer`` sums per month for the compare
    page's prosumer leg. Counting whole elapsed months instead was equivalent
    while every window began on 1 January; it is not once a window can begin
    mid-month.
    """
    return sum(days / length for _, days, length in _window_months(start, today))


def _window_peak_kw(
    monthly_peaks: Mapping[str, float], peak_kw: float, start: date, today: date
) -> float:
    """The billed peak over ``[start, today]`` as one figure, each day on its
    month's own (``monthly_peaks``, ``peak_kw`` where it holds none): what
    the own row's walk bills the window on, for a year-to-date quote that
    takes a single peak to sit beside it."""
    if not monthly_peaks or start > today:
        return peak_kw
    weighted = sum(
        days * monthly_peaks.get(first.isoformat(), peak_kw)
        for first, days, _ in _window_months(start, today)
    )
    return weighted / ((today - start).days + 1)


def _window_months(start: date, today: date) -> Iterator[tuple[date, int, int]]:
    """Each month ``[start, today]`` touches: its first day, its days inside
    the window and its length."""
    cur = start
    while cur <= today:
        first = date(cur.year, cur.month, 1)
        next_first = (
            date(cur.year + 1, 1, 1)
            if cur.month == 12
            else date(cur.year, cur.month + 1, 1)
        )
        billed_to = min(next_first - timedelta(days=1), today)
        yield first, (billed_to - cur).days + 1, (next_first - first).days
        cur = next_first


def _target_dso_mode(kind: str, dso_mode: str) -> str:
    """The DSO billing mode a compare TARGET is quoted on.

    A Tarif Impact product is sold only on the CWaPE incitative configuration:
    its energy carries three band rates and no mono/bi structure at all, so the
    band schedule prices it whatever the household is on, while the network leg
    and the Walloon terme fixe both follow the mode. Quoting the target on the
    household's own mode therefore banded its energy, billed its network off
    the standard jour/nuit columns and charged it a fixed term the tariff does
    not have. The install flow forces the mode for exactly this reason; this
    mirrors it, for the target only, the same way the meter override applies
    to the target only.

    Gated on the registered kind, which deliberately leaves
    totalenergies_impact out: it is registered "variable" and its impact bands
    are read only in impact mode, so a household on the standard configuration
    quoting it still bills the target's network leg on the jour/nuit columns,
    worth about EUR 29/yr on a bi meter and EUR 113 on a mono one. Not forced,
    for the reason the comment on _IMPACT_DEFAULT_CONTRACTS in flow_schemas.py
    gives: the TE card states only that a communicating digital meter is
    required, so a holder on the standard configuration genuinely exists and
    forcing would under-bill them by the same amount in the other direction.
    The install flow pre-selects the mode for that card and lets the user say
    otherwise, which is the decision the compare flow has no step to ask about.
    """
    return DSO_MODE_IMPACT if kind == "tou_impact" else dso_mode


def _quote_entry(
    entry: ConfigEntry,
    regime: str,
    dso_mode: str | None = None,
    *,
    quarter_hourly: bool | None = None,
    meter: str | None,
    direct_debit: bool | None = None,
    volumes: tuple[float, float] | None = None,
) -> ConfigEntry:
    """``entry`` itself when the what-if matches it, else a proxy holding
    the overridden regime, DSO tariff mode and settlement.

    Returning the real entry unchanged on the common path keeps every
    quote that does not use the what-if on exactly the code it ran
    before, proxy included.

    ``dso_mode`` is the target side's billing configuration, which is not
    always the household's: a Tarif Impact product is only sold on the
    incitative one. It rides the proxy rather than a parameter for the same
    reason the regime does, and it reaches further, because the fee leg and
    the year-to-date engine both read it straight off ``entry.data``.

    ``quarter_hourly`` is the TARGET's settlement, and it has to be stated
    rather than inherited. ``_resolve_snapshot`` reads the answer off the
    entry it is handed, so a proxy carrying the household's own would settle
    a Bolt card per quarter-hour because the user happens to be on Frank's
    quarter-hourly tariff. ``None`` leaves the household's answer in place,
    which is what the own side wants.

    ``meter`` has no default, so every call site has to name it. Its sibling
    ``regime`` is positional-and-required and mypy refuses a site that drops
    it; this one shipped defaulted, and a site that stopped passing it would
    have reverted the target to the household's meter in silence, which is the
    exact defect the argument was added to fix. Mutation found the asymmetry:
    removing ``regime=`` failed type checking, removing ``meter=`` left 155
    tests green. ``None`` still means "the household's own", and the own side
    now says that out loud.

    ``meter`` is the TARGET's, for the same reason and with the same reach: a
    dynamic or TOU product is only sold on a digital meter, and ``_target_side``
    already prices the rate and the volume on that one. Two resolvers read the
    meter straight off ``entry.data`` instead, so the credit a card denies an
    exclusive-night connection and the volume tranche an energie.be card bands
    were both settled on the HOUSEHOLD's meter while everything else on the row
    used the target's. ``None`` leaves the household's answer in place, which
    is what the own side wants.

    Direct debit rides along inherited by default. It is the one of these
    that is a fact about the household rather than about the product: someone
    who pays by direct debit would still do so at the supplier being quoted.
    ``_resolve_snapshot`` gates it on the TARGET card's own registry flag, so
    it reaches the reduction only where that card states one and is identity
    everywhere else. The entry holds an answer only where its own card asks
    the question, though, so the one-to-one page asks when the target prices
    it and the entry has none, and ``direct_debit`` carries that answer.
    ``None`` leaves the household's own.

    ``volumes`` is the yearly draw and export typed on the what-if step, which
    the page bills: the card is resolved against them too. Split over the
    register the page asked to replace, 838 kWh where 3.912 were typed,
    EnergyVision's fixed block covered the whole quoted year, 353 EUR too low.
    """
    overrides: dict[str, Any] = {}
    if regime != entry.data.get(CONF_SOLAR_REGIME, SOLAR_REGIME_NONE):
        overrides[CONF_SOLAR_REGIME] = regime
    if dso_mode is not None and dso_mode != entry.data.get(
        CONF_DSO_TARIFF_MODE, DSO_MODE_BI_HORAIRE
    ):
        overrides[CONF_DSO_TARIFF_MODE] = dso_mode
    if quarter_hourly is not None and quarter_hourly != bool(
        entry.data.get(CONF_QUARTER_HOURLY, False)
    ):
        overrides[CONF_QUARTER_HOURLY] = quarter_hourly
    if meter is not None and meter != entry.data.get(CONF_METER, METER_MONO):
        overrides[CONF_METER] = meter
    if direct_debit is not None and direct_debit != bool(
        entry.data.get(CONF_DIRECT_DEBIT, DEFAULT_DIRECT_DEBIT)
    ):
        overrides[CONF_DIRECT_DEBIT] = direct_debit
    if not overrides and volumes is None:
        return entry
    # The yearly volume is the one site fact that does NOT live in entry.data:
    # entry_annual_kwh prefers the coordinator's measured figure, and a proxy
    # carries no coordinator. Freezing the resolved answer into the mapping is
    # what keeps a what-if row splitting a volume tranche and measuring the
    # network ceiling against the same volume as the row above it, instead of
    # silently dropping back to the 3.500 kWh default.
    #
    # It lands under the TYPED key, which is the mapping's own vocabulary for
    # "this entry states this volume" and true of a what-if by construction.
    # The one thing that must not read a proxy is ``_annual_volume``: it treats
    # that key as a figure the user typed and would label a measured or default
    # volume "entered on the entry". Every call site passes the real entry: the
    # compare page's household volume, the coordinator's daily measurement and
    # the projection, which only the coordinator's tick runs.
    drawn, exported = volumes or (
        entry_annual_kwh(entry),
        measured_export_kwh(entry) or 0.0,
    )
    overrides[CONF_ANNUAL_CONSUMPTION_KWH] = drawn
    # The measured export is the other one, and the year-to-date engine
    # multiplies a first-year feed-in bonus by it. Read off the proxy it was
    # 0.0, so a target quoted on another meter, settlement or direct-debit
    # answer lost Mega's bonus in its year-to-date while its annual row kept
    # it. Frozen as the real entry answers it, so a regime the household is
    # not on still gets none.
    overrides[QUOTED_ANNUAL_INJECTION_KWH] = entry_annual_injection_kwh(entry)
    # And what a meter on compensation nets away, which fills no tranche: read
    # only where the quoted regime is that one, whichever the household is on.
    overrides[QUOTED_ANNUAL_NETTED_KWH] = exported
    # Only entry.data is ever read through this (audited across the quote,
    # fee, injection and year-to-date helpers), so the mapping is a
    # complete stand-in; the cast is what tells mypy that.
    return cast(ConfigEntry, _QuoteEntry({**entry.data, **overrides}))


def _needs_missing_spots(
    snapshot: SupplierSnapshot,
    entry: ConfigEntry,
    spots: Mapping[datetime, float],
) -> bool:
    """Whether this card's feed-in needs spots the caller does not have.

    A static-energy card whose INJECTION is spot-indexed is not caught by
    the contract-kind test, which describes the energy leg only. The
    year-to-date engine drops such a credit whole rather than approximating
    it (``_ytd_spot_injection_credit`` returns 0.0 on an empty cache), so a
    row priced without spots is a solar household's bill with no solar in
    it, printed beside rows that have theirs.

    Judged on the SNAPSHOT's own energy kind through
    ``_injection_needs_spot``, never on the effective one: a
    cohort-respliced contract whose injection genuinely is month-indexed
    would otherwise be swept in and lose a figure it could have carried.
    """
    return not spots and _injection_needs_spot(snapshot, entry)


def _spots_cover(spots: Mapping[datetime, float], start: date, today: date) -> bool:
    """Whether ``spots`` holds some hour of every local day from ``start`` to
    the day before ``today``: a cache kept for the window, not one that
    happens to hold a few days of it. Today is still being filled in.

    A window that is today alone (1 January, or a contract's first day) has
    no closed day to check, and an empty cache passed it: it is covered only
    by today's own hours."""

    def held(day: date) -> bool:
        midnight = dt_util.start_of_local_day(day).astimezone(UTC)
        # Every local day has at least these, the shortest one 23.
        return any(midnight + timedelta(hours=hour) in spots for hour in range(23))

    if start >= today:
        return held(today)
    return all(
        held(start + timedelta(days=past)) for past in range((today - start).days)
    )


def _on_running_index(
    card: SupplierSnapshot, today: date
) -> tuple[SupplierSnapshot, date] | None:
    """``card``, a candidate's, with its energy billed on the running month's
    index, or the quarter's, and the first day that index reads, or ``None``
    for a card that prints no rate of an earlier one.

    Such a card prints its rate at an index gone by: the month before's on
    most, up to three back on some, the quarter before's on Luminus
    ComfyFlex. The household's own contract is priced on the running one
    (``cohort_legs._month_indexed_leg``), so a table keeping the printed rate
    of the others ranked the card with the oldest index first whenever prices
    rose: in December 2026 ComfyFlex+ stood 220 to 313 EUR a year too low. A
    Bolt card already rebuilt on the running month (``register_months``) is on
    it.

    For the caller to use only where it holds every day of that index so far
    (``_spots_cover``): a mean over some of them is not the index.
    """
    if getattr(card.energy, "register_months", False):
        return None
    leg = month_index_leg(card)
    if leg is None:
        return None
    priced = replace(card, energy=leg)
    return priced, index_window_start(today, priced, {})


def _keyless_stale_spots(
    data: Mapping[str, Any],
    spots: Mapping[datetime, float],
    start: date,
    today: date,
) -> bool:
    """Whether this entry holds day-ahead it can no longer bring up to date.

    An entry with no source of its own restores no day-ahead, but it still
    fetches the year of a contract it held earlier with that contract's key,
    and nothing refreshes those days past the switch. The compare pages read
    such a cache as present: the quote then never borrows the key typed on
    the page, and the ranking credits its candidates' spot-indexed feed-in
    only up to that day. Read as no cache at all, it is the state a
    never-keyed entry is already priced in. The household's own row reads
    none of it whatever this answers: it is priced on the entry's own
    day-ahead (``own_day_ahead``), as its current_year_cost sensor is, and
    that is nothing for an entry with no source. Stale means it misses some
    day of the window.

    Only an entry with no day-ahead source. One with a key or the keyless
    setting keeps its cache current, and a day or two that was never
    published must not cost it its figures.
    """
    return (
        not spots_available(data)
        and bool(spots)
        and not _spots_cover(spots, start, today)
    )


@dataclass(frozen=True)
class CreditYear:
    """The past year's day-ahead, and the household's export in each hour of it.

    ``export`` holds only hours ``spots`` prices, so the two are one window.
    :func:`_draw_year_spot` builds one on the household's draw instead.
    """

    spots: dict[datetime, float]
    export: dict[datetime, float]


def _credit_year(
    history: Mapping[datetime, float],
    export: Mapping[datetime, float] | None,
    today: date,
) -> CreditYear | None:
    """What a whole year's spot-indexed feed-in credit is priced on, or ``None``.

    The closed days of the year before ``today``, never the day or two the live
    table reads: priced on those, a figure multiplying a year of export moved by
    tens of euro a day and again when tomorrow's curve arrived. And only once a
    full year of both the day-ahead and the household's export is held. Each
    hour is weighted by what was exported in it, and a part of the year prices
    the credit on that part's season: six winter months of a curve dear in
    winter credited about 5 c/kWh more than the year.
    """
    from .compare_quote import _covers_a_year

    first = today - timedelta(days=MEASURED_FULL_YEAR_DAYS)
    spots: dict[datetime, float] = {}
    spot_days: set[date] = set()
    for when, price in history.items():
        day = dt_util.as_local(when).date()
        if first <= day < today:
            spots[when] = price
            spot_days.add(day)
    if not _covers_a_year(len(spot_days)):
        return None
    kwh = {when: value for when, value in (export or {}).items() if when in spots}
    export_days = {dt_util.as_local(when).date() for when in kwh}
    if not _covers_a_year(len(export_days)) or sum(kwh.values()) <= 0:
        return None
    return CreditYear(spots, kwh)


def _spots_cover_a_year(history: Mapping[datetime, float], today: date) -> bool:
    """Whether ``history`` holds a full year of the closed days before
    ``today``, the first half of what :func:`_credit_year` asks."""
    from .compare_quote import _covers_a_year

    first = today - timedelta(days=MEASURED_FULL_YEAR_DAYS)
    days = {dt_util.as_local(when).date() for when in history}
    return _covers_a_year(sum(1 for day in days if first <= day < today))


def _draw_year_spot(
    history: Mapping[datetime, float],
    drawn: Mapping[datetime, float] | None,
    today: date,
) -> float | None:
    """The day-ahead a per-slot energy leg's year is quoted at, or ``None``.

    Linear in the spot, such a leg bills each hour's kWh at that hour's
    price, so its year is the price of the year weighted by what was drawn in
    each hour. On the closed days of the year before ``today`` and only once a
    full year of both is held, the rule :func:`_credit_year` sets for export:
    the day or two of the live table moved a year's figure by hundreds of euro
    from one day to the next, and part of a year prices it on that part's
    season.
    """
    year = _credit_year(history, drawn, today)
    if year is None:
        return None
    total = 0.0
    priced = 0.0
    for when, kwh in year.export.items():
        if kwh > 0.0:
            priced += kwh * year.spots[when]
            total += kwh
    return priced / total if total > 0.0 else None


def _kva(data: Mapping[str, Any]) -> float:
    """Configured inverter capacity, 0.0 when unset or unparseable."""
    try:
        return float(data.get(CONF_SOLAR_KVA, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class _HouseholdQuote:
    """The half of a quote that belongs to the household rather than to any
    contract it is being compared against.

    Wide on purpose: these are the values the compare arithmetic reads, and
    naming them here is what lets a ranking resolve them once for a whole
    cell instead of once per row. Three of the fields are callables closed
    over the rest: the spot, SPP and export-rate resolvers, because each
    memoises a fetch that must happen at most once per page.
    """

    region: str
    # The hour the household's day register starts (day_night.day_start_for).
    day_start: int
    dso: str
    current_meter: str
    dso_mode: str
    peak_kw: float
    # Each closed month's own billed peak (``_billed_peaks_by_month``), which
    # the year-to-date walks bill, and their mean over the window's days,
    # which the year-to-date quote takes, so every row bills the sensor's.
    monthly_peaks: Mapping[str, float]
    ytd_peak_kw: float
    stored_regime: str
    regime: str
    quote_entry: Any
    overridden: bool
    now_utc: datetime
    today_local: date
    # First day the year-to-date covers: 1 January, or the contract start
    # date on an entry that bills its year-to-date from there.
    ytd_from: date
    fee_proration: float
    month_proration: float
    spot_dict: dict[datetime, float]
    current_kind: str
    avg_spot: float | None
    compare_spot_injection: bool
    ytd_kwh: float | None
    rolling_inj_kwh: float
    ytd_inj_kwh: float
    annual_kwh: float
    volumes_typed: bool
    placeholders: dict[str, str]
    current_snapshot: Any
    raw_snapshot: Any
    # The contract as configured, on the volumes typed for the quote, and its
    # card before the signed legs and after.
    baseline_entry: Any
    baseline_raw: Any
    baseline_snapshot: Any
    hour_weights: Any
    inj_hour_weights: Any
    # (day, night) of consumption and of export, for the per-register
    # clamp a reversing meter is billed on. Computed once because every
    # annual row on this page needs the same pair.
    register_weights: Any
    current_per_kwh: float | None
    current_export_per_kwh: float | None
    # The same on ``baseline_snapshot``, the contract as configured.
    baseline_per_kwh: float | None
    baseline_export_per_kwh: float | None
    # The card the household's welcome credit is read off (the signing
    # month's where the supplier keeps an archive), and what is left of that
    # credit over the coming year. A candidate's is priced per row instead,
    # since it depends on the card being ranked.
    signing_snapshot: Any
    own_welcome_credit: float
    spot_for: Any
    # The index a side's card names that the page could not resolve, by cause
    # (an ``IndexGaps``, ``_resolve_household``), which the page and the
    # ranking then say.
    index_gaps: Any
    credit_month_spot_for: Any
    export_rate_for: Any
    # The past year of day-ahead and of the household's export, on which a
    # static card's spot-indexed feed-in credit is quoted (_credit_year); None
    # short of a full year of either, where that credit is left out.
    credit_year: CreditYear | None = None
    # The same on the entry's own day-ahead (``own_day_ahead``), which the own
    # contract is credited on, as its sensor and projection credit it: None
    # for an entry with no source, whose cache can only be a year an earlier
    # contract fetched.
    own_credit_year: CreditYear | None = None
    # The past year's day-ahead weighted by the household's draw, on which the
    # one-off quote prices a per-slot energy leg (``_draw_year_spot``); None
    # on the ranking, and short of a full year of either, where the window
    # stands and the page says so.
    year_spot: float | None = None
    # The month the contract was signed in, where the read of its card failed
    # just now (``signing_card_not_read``): the own side is on the card in hand.
    signing_unread: date | None = None
    # The entry's card as parsed, which ``raw_snapshot`` was resolved from:
    # the own row's walk bills a month no archive holds on it, with that
    # month's federal levies (``_snapshot_for_month``).
    parsed_snapshot: Any = None

    def register_weights_for(self, meter: str, dso_mode: str) -> Any:
        """``register_weights`` for a candidate on ``meter`` and ``dso_mode``.

        The pair above splits the year the household's own meter does, and a
        Tarif Impact candidate splits it in three where a bi-hourly meter
        splits it in two. Handed the household's pair, a candidate's
        per-register sums fell back to the clock, which spread midday export
        over the evening peak and quoted its article 81 rebate up to 178 EUR
        a year short.
        """
        if (meter, dso_mode) == (self.current_meter, self.dso_mode):
            return self.register_weights
        from .compare_weighting import _register_weights

        return tuple(
            _register_weights(
                self.region,
                weights,
                meter=meter,
                dso_mode=dso_mode,
                day_start=self.day_start,
            )
            for weights in (self.hour_weights, self.inj_hour_weights)
        )

    async def register_rates_for(self, snapshot: Any, meter: str, dso_mode: str) -> Any:
        """Each register's own rates on ``snapshot``, on the consumption and
        the export shape, for the per-register clamp a compensation quote
        settles on (:func:`compare_quote._annual_bill`). ``None`` off that
        regime, on a single register, or without a card, where the clamp
        does not read them. Either regime counts, the what-if or the stored
        one, since the what-if note prices the entry as configured too."""
        if SOLAR_REGIME_COMPENSATION not in (self.regime, self.stored_regime):
            return None
        if snapshot is None:
            return None
        from .compare_weighting import _register_names, _register_rates

        if (
            len(_register_names(meter, dso_mode, self.region, day_start=self.day_start))
            < 2
        ):
            return None
        spot = await self.spot_for(snapshot)
        first_day = dt_util.as_local(self.now_utc).date()
        return tuple(
            _register_rates(
                snapshot,
                self.dso,
                self.region,
                first_day,
                spot,
                meter,
                dso_mode,
                weights,
                day_start=self.day_start,
            )
            for weights in (self.hour_weights, self.inj_hour_weights)
        )


def _detached_spot_view(coord: Any, *, isolate: bool) -> Any:
    """A copy of the coordinator that a compare-only fetch walks into.

    The compare page borrows ``_ensure_historical_spots`` to price a target.
    Walked on the coordinator itself, the fetch wrote into the caches the tick
    keeps reading and saving: an isolated borrow emptied them for the length
    of a year of requests, so a tick in that window billed current_year_cost
    without its per-slot feed-in credit and a save could persist the borrowed
    year, and putting the saved copies back afterwards threw away the days the
    coordinator's own walk had added meanwhile. A household with no stored key
    could also seed its persistent cache by typing one into this dialog, and
    then never refresh it.

    The view is a shallow copy holding its own copy of every cache the walk
    reads and writes, so nothing it fetches reaches the coordinator and
    nothing needs putting back. The rest is shared, ``_spot_fetch_lock``
    included, so the page still waits for a walk the coordinator has in
    progress. Five caches, because the walk decides what to fetch from all of
    them: the hour and slot dicts, ``_complete_spot_days`` (a day listed there
    is present without the dicts being consulted), ``_quarter_grid_days`` (the
    product a day came from) and ``_spot_day_retry_at`` (a failed day's
    back-off, which one dialog's outage must not hand the next).

    ``isolate`` starts the view empty, for a caller that wants only the hours
    it fetched itself; without it the view starts from what the coordinator
    holds, which is what a month mean wants.
    """
    view = copy.copy(coord)
    view._historical_spots = {} if isolate else dict(coord._historical_spots)
    view._historical_spot_quarters = (
        {} if isolate else dict(coord._historical_spot_quarters)
    )
    view._complete_spot_days = set() if isolate else set(coord._complete_spot_days)
    view._quarter_grid_days = set() if isolate else set(coord._quarter_grid_days)
    view._spot_day_retry_at = {} if isolate else dict(coord._spot_day_retry_at)
    # The curves a card's own index is weighted by, as a quote reads them: the
    # entry's own, else what the installation holds. Laid on the copy, so the
    # means taken through it weigh every card on its own curve while the
    # coordinator's own pricing still reads only what it loaded.
    quoted = getattr(coord, "quoted_rlp_weights", None)
    if quoted is not None:
        view._rlp_blend_weights = {
            blend: weights for blend in RLP_BLENDS if (weights := quoted(blend))
        }
        view._spp_weights = coord.quoted_spp_weights() or {}
    return view
