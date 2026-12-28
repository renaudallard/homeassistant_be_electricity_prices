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

"""Reading consumed and injected kWh out of the recorder.

Split out of coordinator.py. A true leaf, and the layer the other meter
modules read through: ``meter_faults`` judges the registers,
``meter_hourly`` builds the hourly series and ``meter_daily`` the per-day
and measured volumes. One rule is encoded here rather than at the call
sites: read change and never sum. The other, prefer a wired day/night
register pair over the totals sensor so the hourly and the per-day paths
bill off the same meter, is ``meter_faults``'s."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any, TypeVar

from homeassistant.components.sensor import (
    ATTR_LAST_RESET,
    ATTR_STATE_CLASS,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfEnergy,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import (
    CONF_CAPACITY_PEAK_SENSOR,
    CONF_CONSUMPTION_KWH,
    CONF_DAY_CONSUMPTION_KWH,
    CONF_DAY_INJECTION_KWH,
    CONF_INJECTION_KWH,
    CONF_NIGHT_CONSUMPTION_KWH,
    CONF_NIGHT_INJECTION_KWH,
    CONF_PREVIOUS_CONTRACTS,
    CONF_SOLAR_REGIME,
    DOMAIN,
    METER_SENSOR_KEYS,
    SOLAR_REGIME_NONE,
)
from .meter_held import _held_rows
from .meter_outages import (
    LEAD_DAYS,
    carries_outages,
    drop_level,
    note_restart,
    noting_restarts,
    past_end,
    reading_for_window,
    spread_outages,
    window_days,
)
from .year_ahead import YEAR_AHEAD, YearAhead, last_year

_LOGGER = logging.getLogger(__name__)

_K = TypeVar("_K")
_P = TypeVar("_P", date, datetime)


# A total_increasing reading below this share of the previous one is a reset,
# anything above it a dip: the line Home Assistant's own statistics draw
# (sensor/recorder.py, reset_detected).
_RESET_BELOW = 0.9

# Float noise of a change, one sum less another, on a bucket that did not move
# (2**-39 kWh near 5000 kWh, issue #205): a thousandth of a meter's 1 Wh step.
SUM_NOISE_KWH = 1e-6

# What a meter read asks the recorder for: ``state`` only to tell a first row
# that is a register imported as its sum (_read_deltas).
METER_FIELDS = frozenset({"change", "sum", "state"})


# The settings that hold one of the household's own sensors: the entity ids
# diagnostics redact (diagnostics.py), and what a log line names a meter by.
METER_SETTINGS: tuple[str, ...] = (*METER_SENSOR_KEYS, CONF_CAPACITY_PEAK_SENSOR)


def meter_setting(hass: HomeAssistant, entity_id: str) -> str:
    """The setting that holds ``entity_id``, which a log line names the meter
    by.

    The meters are the household's own entity ids. Diagnostics redact them
    (``diagnostics.py``) so they do not travel with an issue report, and a log
    is what gets pasted into one; the setting says which meter it is just as
    well. An earlier contract's copy of the settings is searched too, since
    its days are read off the meters kept with it. "unnamed" for an id no
    setting holds, which is never the id itself.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        settings: list[Mapping[str, Any]] = [entry.data]
        for record in entry.data.get(CONF_PREVIOUS_CONTRACTS) or ():
            if isinstance(record, Mapping) and isinstance(record.get("data"), Mapping):
                settings.append(record["data"])
        for data in settings:
            for key in METER_SETTINGS:
                if data.get(key) == entity_id:
                    return key
    return "unnamed"


def meter_settings(hass: HomeAssistant, entity_ids: Iterable[str]) -> str:
    """The settings holding ``entity_ids`` (``meter_setting``), sorted and
    comma-separated, for a log line listing the meters a read failed for."""
    return ", ".join(sorted(meter_setting(hass, entity_id) for entity_id in entity_ids))


def _read_ahead(day: date) -> bool:
    """Whether ``day`` is read off last year (:mod:`year_ahead`)."""
    ahead = YEAR_AHEAD.get()
    return ahead is not None and day >= ahead.pivot


async def _recorder_deltas(
    hass: HomeAssistant, entity_id: str, start: date, end: date, period: str
) -> list[tuple[datetime, float]]:
    """:func:`_read_deltas`, with the days from the year-ahead pivot on read
    off last year's same days (:mod:`year_ahead`).

    Each slot keeps its local wall time on the day it lands on. A slot that
    lands twice, the repeated hour of an autumn change or 28 February read
    for a 29th, is summed rather than dropped, so a day keeps its energy.

    Read by the day, a meter that carries its count across an outage has
    last year's outages shared out over their days, as the measured volumes
    do (:mod:`meter_outages`): a reading weeks after the last, or one that
    closes a gap after last year's 31 December, held the energy of days the
    walk then billed none for. So last year is read from ``LEAD_DAYS``
    before its first day to ``LEAD_DAYS`` after its last, yesterday bounding.
    """
    ahead = YEAR_AHEAD.get()
    if ahead is None or not _read_ahead(end):
        return await _read_deltas(hass, entity_id, start, end, period)
    first = max(start, ahead.pivot)
    rows = (
        await _read_deltas(hass, entity_id, start, first - timedelta(days=1), period)
        if start < first
        else []
    )
    by_day: dict[date, list[date]] = {}
    day = first
    while day <= end:
        by_day.setdefault(last_year(day), []).append(day)
        day += timedelta(days=1)
    moved: dict[datetime, float] = {}
    # What last year's days drop is logged against them.
    ahead_first, ahead_end = last_year(first), last_year(end)
    read_first, read_end = ahead_first, ahead_end
    spread = period == "day" and carries_outages(hass, entity_id)
    if spread:
        read_first -= timedelta(days=LEAD_DAYS)
        read_end = past_end(ahead_end)
    with noting_restarts() as restarts, reading_for_window((ahead_first, ahead_end)):
        deltas = await _read_deltas(hass, entity_id, read_first, read_end, period)
    if spread:
        days = {_local_day(when.timestamp()): kwh for when, kwh in deltas}
        deltas = [
            (dt_util.start_of_local_day(day).astimezone(UTC), kwh)
            for day, kwh in sorted(spread_outages(days, restarts).items())
            if ahead_first <= day <= ahead_end
        ]
    for when, delta in deltas:
        local = dt_util.as_local(when)
        for target in by_day.get(local.date(), ()):
            slot = datetime.combine(target, local.timetz()).astimezone(UTC)
            moved[slot] = moved.get(slot, 0.0) + delta
    # A sum started over on last year's day starts it over on the day read
    # off it.
    for day in restarts:
        for target in by_day.get(day, ()):
            note_restart(target)
    return rows + sorted(moved.items())


def _local_day(ts: float) -> date:
    """The local day a recorder row starting at ``ts`` belongs to."""
    return dt_util.as_local(datetime.fromtimestamp(ts, tz=UTC)).date()


async def _read_deltas(
    hass: HomeAssistant, entity_id: str, start: date, end: date, period: str
) -> list[tuple[datetime, float]]:
    """Recorder rows as (UTC slot start, delta) pairs, skipping unusable ones.

    Three callers unpacked the same five lines. What they share is the rule,
    not the loop: read ``change``, never ``sum``. ``sum`` is the cumulative
    total of a TOTAL sensor, so using it here would bill a whole meter reading
    for one slot. A row missing either field is skipped rather than treated as
    zero, because a zero is a real measurement.

    Callers keep their own bucketing: one wants the local DAY, one the UTC
    hour, one the local hour so it can split on the off-peak schedule.
    """
    # Fetched from a day earlier than asked so the bucket immediately before
    # the window is visible. Home Assistant seeds the first bucket's change
    # from the last statistic strictly EARLIER than the window, with no
    # lookback limit (_statistics_at_time), so when the run-up to the window is
    # missing that first bucket absorbs everything consumed during the gap. On
    # a year-to-date window anchored at 1 January that means last year's energy
    # billed to this year: measured at 536 kWh charged to a day that used 24.
    # It over-bills, it never self-corrects, and hours_seen reads full coverage
    # while it happens.
    window_start = dt_util.start_of_local_day(start).astimezone(UTC)
    # And cut at the midnight after ``end``. Home Assistant runs a daily query
    # a day further than the end it is handed, so the last row is the day
    # after ``end``: an earlier contract read up to the day before a switch
    # got the switch day as well, which the gap rule then took for its last
    # reported day, leaving the contract's own last day out of the bill.
    window_stop = dt_util.start_of_local_day(end + timedelta(days=1)).timestamp()
    rows = await _recorder_rows(
        hass, entity_id, start - timedelta(days=1), end, period, set(METER_FIELDS)
    )
    # By the hour, only the hour right before the window is its run-up. Any
    # earlier one of the day read ahead let a gap ending inside the first hour
    # through, which then carried the gap's energy, measured at 28 kWh billed
    # to a day that used 24, and every hour read, so the window read whole.
    # By the day, the one day read ahead is the day before.
    opens = window_start.timestamp()
    run_up = opens - 3600.0 if period == "hour" else float("-inf")
    before = [r for r in rows if run_up <= (r.get("start") or 0) < opens]
    out: list[tuple[datetime, float]] = []
    negative = 0.0
    fell: set[date] = set()
    skip_first = not before
    # A read wider than its window logs only what it drops of the window,
    # under the window's days (meter_outages.reading_for_window): a first
    # bucket from its first day on, which carries some of it, and a restart
    # inside it. Without one, every bucket read is in the window.
    shown = window_days() or (start, end)
    for row in rows:
        ts = row.get("start")
        if ts is None or ts < window_start.timestamp() or ts >= window_stop:
            continue
        if skip_first:
            skip_first = False
            # Only suspect when a cumulative total already existed and moved:
            # a sensor whose statistics begin inside the window is seeded from
            # zero, and a first change of float noise carried nothing over.
            total = row.get("sum")
            change = row.get("change")
            state = row.get("state")
            if (
                total is not None
                and change is not None
                and float(change) == float(total)
                and (
                    float(total) < -SUM_NOISE_KWH
                    or (
                        state is not None
                        and float(total) > SUM_NOISE_KWH
                        and abs(float(state) - float(total)) <= SUM_NOISE_KWH
                    )
                )
            ):
                # The statistic's first row: Home Assistant counts its change
                # from zero. An import worked back from a later row starts it
                # below, and one given the meter's reading as its sum holds the
                # whole register: a compiled first hour's sum is the use since
                # the first reading seen, never the reading, unless the sensor
                # counted from zero, whose first hour goes with it. Not a
                # restart, and what it holds is not known: by the day, the
                # hours of the history's first day with it.
                if period == "day":
                    note_restart(_local_day(ts))
                continue
            if (
                total is not None
                and change is not None
                and abs(float(change)) > SUM_NOISE_KWH
                and float(change) != float(total)
            ):
                # Counted from an earlier row, above zero or, imported as
                # deltas, below it: from none, it is the sum to the bit.
                if _local_day(ts) >= shown[0]:
                    _LOGGER.log(
                        drop_level(entity_id, "first", {_local_day(ts)}),
                        "the %s meter has no statistics immediately before %s, "
                        "so its first bucket carries %.1f kWh accumulated "
                        "before the window; that bucket is ignored rather than "
                        "billed to this period",
                        meter_setting(hass, entity_id),
                        shown[0],
                        float(change),
                    )
                if period == "day":
                    # Nothing of it is known of the days before it either.
                    note_restart(_local_day(ts))
                continue
        delta = row.get("change")
        if ts is None or delta is None:
            continue
        value = float(delta)
        if abs(value) <= SUM_NOISE_KWH:
            value = 0.0
        if value < 0.0:
            if period == "day":
                note_restart(_local_day(ts))
            # A consumption or injection meter cannot run backwards over a
            # bucket, so this is an artefact rather than a measurement. Home
            # Assistant restarts its cumulative sum chain when the short-term
            # anchor is purged (an outage longer than purge_keep_days), and the
            # restart lands as one large negative bucket that cancels real
            # energy elsewhere in the window and drags the whole bill down.
            # Measured on a real chain restart: 57% of what the meter moved.
            # Dropping it bills the rest honestly; billing it bills a fiction.
            if shown[0] <= _local_day(ts) <= shown[1]:
                negative += value
                fell.add(_local_day(ts))
            continue
        out.append((datetime.fromtimestamp(ts, tz=UTC), value))
    if negative:
        # Said out loud, because every path downstream of here would otherwise
        # render this as an ordinary small bill with nothing to distinguish it
        # from genuinely low consumption.
        _LOGGER.log(
            drop_level(entity_id, "negative", fell),
            "the %s meter reported %.1f kWh of negative change between %s and "
            "%s, which a meter cannot do; those buckets are ignored. This "
            "usually means the recorder restarted its running total after an "
            "outage, and the affected period will read low until the "
            "statistics are rebuilt",
            meter_setting(hass, entity_id),
            negative,
            shown[0],
            shown[1],
        )
    return out


async def _recorder_rows(
    hass: HomeAssistant,
    entity_id: str,
    start: date,
    end: date,
    period: str,
    fields: set[str] | None = None,
) -> list[Any]:
    """Fetch HA recorder ``change`` rows for ``entity_id`` over ``[start, end]``.

    Wraps ``statistics_during_period`` via the recorder's executor so a
    SQLite query never runs on the event loop. Returns a (possibly
    empty) list: every failure mode (recorder not ready, no
    statistics, transient DB error) collapses to ``[]`` so callers can
    fall back to the fees-only floor without raising.

    Reads the ``change`` field, which the recorder defines as the delta
    of the cumulative ``sum`` between the bucket's first and last
    sample. Reading ``sum`` directly would yield the all-time running
    total: summing those would multiply the bill by however many
    years of statistics the meter has accumulated.

    Requests the ``change`` in kWh via ``units={"energy": "kWh"}`` so a
    meter sensor that stores its statistics in Wh or MWh is normalised by
    HA's EnergyConverter rather than read as raw kWh, which would bill the
    user 1000x too much (Wh) or too little (MWh). The OptionsFlow picker
    restricts the choice to device_class=energy but not the unit, so a
    Wh / MWh sensor is a legitimate, reachable selection.

    Pass the date directly: HA's start_of_local_day treats a naive
    datetime as UTC, which round-trips correctly only for tz east of
    the prime meridian. Hand it the date so the function takes its
    date-typed branch and produces the unambiguous local midnight.

    Inside a ``memoise_meter_reads`` block a window an earlier read of the
    same meter covers is answered from that read, exactly as the recorder
    would answer it (:func:`_held_rows`), so a tick asks the recorder once
    per meter rather than once per window: a refresh read every meter 32
    times, each read a year of hours, and on a MariaDB on a NAS the reads
    were most of a 287 s start (issue #107).
    """
    wanted = frozenset(fields or {"change"})
    memo = _METER_MEMO.get()
    key = ("rows", entity_id, wanted)
    if memo is not None:
        held = _held_rows(memo.get(key, ()), start, end, period, wanted)
        if held is not None:
            return held
    rows = await _query_rows(hass, entity_id, start, end, period, wanted)
    if rows is None:
        _note_failed_read(entity_id)
        return []
    if memo is not None:
        memo.setdefault(key, []).append((period, start, end, rows))
    return rows


async def _query_rows(
    hass: HomeAssistant,
    entity_id: str,
    start: date,
    end: date,
    period: str,
    fields: frozenset[str],
    units: Mapping[str, str] | None = None,
) -> list[Any] | None:
    """:func:`_recorder_rows` without the memo: ``None`` when the recorder
    could not answer, so a failure is not kept as an answer.

    ``units`` names the unit each unit class is converted to, energy in kWh
    by default; the monthly peaks read power in kW."""
    try:
        # mypy --strict flags both names because the recorder module
        # does not re-export them via __all__; they're public per HA's
        # docs and import-time errors degrade gracefully via the
        # ImportError handler below.
        from homeassistant.components.recorder import (  # type: ignore[attr-defined]
            get_instance,
        )
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )
    except ImportError:
        return None
    start_dt = dt_util.start_of_local_day(start).astimezone(UTC)
    # Anchor end_dt on the next local midnight so the bucket containing
    # ``end`` is included. ``start_of_local_day(end).astimezone(UTC) +
    # timedelta(days=1)`` would be exactly 24 UTC hours later, which
    # mis-aligns by one hour on Brussels DST seam days (the next local
    # midnight is 23 or 25 UTC hours away). Computing
    # start_of_local_day(end + 1 day) keeps the cap on the right local
    # boundary year-round.
    end_dt = dt_util.start_of_local_day(end + timedelta(days=1)).astimezone(UTC)
    try:
        stats = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            start_dt,
            end_dt,
            {entity_id},
            period,
            dict(units or {"energy": "kWh"}),
            set(fields),
        )
    except Exception:  # recorder may surface anything
        return None
    rows: list[Any] = list(stats.get(entity_id, []))
    return rows


def _last_reset(attributes: Any) -> datetime | None:
    """The ``last_reset`` a meter published, in UTC, or ``None``.

    ``last_reset`` is what a cycling meter publishes to say "my total went
    back to zero at this instant", and it is the only signal that survives
    both state classes: HA's ``utility_meter`` reports ``TOTAL`` when
    ``net_consumption`` is set and ``TOTAL_INCREASING`` otherwise, and cycles
    either way. Anything unparseable reads as no reset.
    """
    raw = attributes.get(ATTR_LAST_RESET) if attributes else None
    if raw is None:
        return None
    parsed = raw if isinstance(raw, datetime) else dt_util.parse_datetime(str(raw))
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _cycled_by_reset(
    readings: list[tuple[float, datetime | None]], midnight: datetime
) -> float:
    """What a meter that publishes ``last_reset`` counted over ``readings``.

    Home Assistant's statistics start a new cycle from zero on every change of
    ``last_reset`` (sensor/recorder.py), and the cycle it ends keeps what it
    counted up to its last reading. Only a reset after ``midnight`` starts a
    cycle here: the one in force at midnight is the opening reading's, whatever
    the rows carry. The first reading is the opening one.
    """
    start = prev = readings[0][0]
    cycle: datetime | None = None
    total = 0.0
    for value, reset in readings[1:]:
        if reset is not None and reset >= midnight and reset != cycle:
            total += prev - start
            start = 0.0
            cycle = reset
        prev = value
    return total + prev - start


def _cycled_total(readings: list[float]) -> float:
    """What a ``total_increasing`` meter counted over ``readings``, in order.

    Home Assistant's statistics walk the states one by one: a reading below
    0.9 x the one before it starts a new cycle counted from zero, and the
    cycle it ends keeps what it counted up to its last reading. A smaller fall
    is a dip and nets against the cycle it happens in. A negative reading is
    skipped, as the statistics skip it. The first reading is the opening one.
    """
    start = prev = readings[0]
    total = 0.0
    for value in readings[1:]:
        if value < 0.0:
            continue
        if value < _RESET_BELOW * prev:
            total += prev - start
            start = 0.0
        prev = value
    return total + prev - start


def _readings_kwh(states: list[State]) -> list[tuple[float, datetime | None]]:
    """``states``, a meter's today and the one it has now, as readings in kWh
    with their ``last_reset``. Empty when the first, the one in force at
    midnight, or the last is no energy reading; one between them is skipped.

    Each is converted from the unit it was written in, as the statistics do:
    read in the unit the meter has now, a unit changed during the day billed
    the whole register. One that names no unit is taken in the present one.
    """
    out: list[tuple[float, datetime | None]] = []
    now_unit = states[-1].attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    for state in states:
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or now_unit
        try:
            kwh = float(state.state)
            if unit != UnitOfEnergy.KILO_WATT_HOUR:
                kwh = EnergyConverter.convert(kwh, unit, UnitOfEnergy.KILO_WATT_HOUR)
        except (ValueError, HomeAssistantError):
            if not out or state is states[-1]:
                return []
            continue
        out.append((kwh, _last_reset(state.attributes)))
    return out


async def _live_today_kwh(
    hass: HomeAssistant, entity_id: str, today: date
) -> float | None:
    """Today's kWh for ``entity_id`` from the live meter, or ``None``.

    Reads ``current cumulative total - total at local midnight`` from the
    state machine and the recorder's state history, bypassing the long-term
    daily statistics the past-day path relies on. This keeps the running year
    cost tracking today's consumption in real time and, crucially, keeps it
    moving when statistics compilation lags or stalls: states are still
    recorded regardless. ``None`` means "no reliable live reading": the meter
    is unavailable / non-numeric, has no reading at midnight yet, or carries a
    unit that can't be converted to kWh; the caller then keeps the daily
    statistic as a fallback rather than risk a wrong figure.

    A ``total_increasing`` meter is walked through today's states the way
    Home Assistant's statistics walk them (:func:`_cycled_total`): a reading
    below 0.9 x the one before it is a reset, a smaller fall a dip. A meter
    publishing ``last_reset`` is walked on it (:func:`_cycled_by_reset`), each
    cycle started today counted from zero. Any other meter reads ``current -
    midnight``. A day that nets below zero reads as zero, the same answer the
    past days get: :func:`_recorder_deltas` drops a negative ``change``,
    because a sum-chain restart looks exactly like one. A register netting
    export against consumption is therefore not supported, and today must not
    bill it signed only to have midnight take the figure back.

    Served from the memo inside a ``memoise_meter_reads`` block, keyed on the
    meter and the day: the walk reads every state since midnight, and the
    comparison sweep asked it again for each candidate billed per hour.
    """
    memo = _METER_MEMO.get()
    key = ("live_today", entity_id, today)
    if memo is not None and key in memo:
        cached: float | None = memo[key]
        return cached
    kwh = await _read_live_today_kwh(hass, entity_id, today)
    if memo is not None:
        memo[key] = kwh
    return kwh


async def _read_live_today_kwh(
    hass: HomeAssistant, entity_id: str, today: date
) -> float | None:
    """:func:`_live_today_kwh` without the memo."""
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        float(state.state)
    except (TypeError, ValueError):
        return None
    state_class = state.attributes.get(ATTR_STATE_CLASS)

    midnight = dt_util.start_of_local_day(today).astimezone(UTC)
    try:
        from homeassistant.components.recorder import (  # type: ignore[attr-defined]
            get_instance,
        )
        from homeassistant.components.recorder.history import (
            get_significant_states,
        )
    except ImportError:
        return None
    # The whole day, not only the midnight reading: a reset is judged against
    # the reading before it, so it can only be found by walking the states.
    # With their attributes, for the unit and the last_reset of each.
    try:
        history = await get_instance(hass).async_add_executor_job(
            partial(
                get_significant_states,
                hass,
                midnight,
                None,
                [entity_id],
                include_start_time_state=True,
                significant_changes_only=False,
                minimal_response=False,
                no_attributes=False,
            )
        )
    except Exception:  # recorder may surface anything
        _note_failed_read(entity_id)
        return None
    states = [row for row in history.get(entity_id, []) if isinstance(row, State)]
    if not states:
        return None
    # Off the event loop: a busy meter writes some ten thousand states a day.
    readings = await hass.async_add_executor_job(_readings_kwh, [*states, state])
    if not readings:
        return None
    if state_class == SensorStateClass.TOTAL_INCREASING:
        # Walked state by state as the statistics walk it, so a reset that
        # climbed back to within 10% of the midnight reading, or past it, reads
        # today what it reads after midnight. Comparing the current reading
        # with the midnight one alone read the first as a dip and the second
        # as the difference. The class promises the meter cannot fall, so only
        # this class is walked for falls.
        #
        # A ``total`` register that nets injection against consumption (a
        # utility_meter with net_consumption, a bidirectional meter) can be
        # wired, since the picker accepts any device_class=energy sensor, and
        # it falls whenever the site exports more than it draws. Walking it for
        # falls would bill its whole lifetime total as one day.
        delta = _cycled_total([value for value, _ in readings])
    elif _last_reset(state.attributes) is not None:
        # A utility_meter with net_consumption reports TOTAL and still cycles.
        # Each cycle that started today counts from zero, as the statistics
        # count it. Comparing the current reading with the midnight one read a
        # daily cycle that had passed yesterday's total as the difference, and
        # a cycle shorter than a day as its last one alone.
        delta = _cycled_by_reset(readings, midnight)
    else:
        delta = readings[-1][0] - readings[0][0]
    # A day that nets below zero reads as zero, a dip included, as the past
    # days drop a negative change. A net_consumption cycle can stand below
    # zero after a day of export.
    return max(delta, 0.0)


async def _recorder_daily_kwh(
    hass: HomeAssistant, entity_id: str, start: date, end: date
) -> dict[date, float]:
    """Per-day kWh deltas for ``entity_id`` keyed by local-day date.

    Past days come from the recorder's long-term daily statistics. When
    ``end`` is today, that day is overridden with a live meter reading (see
    :func:`_live_today_kwh`) so the running year cost tracks today's usage in
    real time and does not freeze if statistics compilation lags or stalls;
    it falls back to the daily statistic when no live reading is available.
    """
    out: dict[date, float] = {}
    for when, delta in await _recorder_deltas(hass, entity_id, start, end, "day"):
        out[dt_util.as_local(when).date()] = delta
    # Not on a 31 December read ahead, whose day is last year's like the rest.
    if end == dt_util.now().date() and not _read_ahead(end):
        live_today = await _live_today_kwh(hass, entity_id, end)
        if live_today is not None:
            out[end] = live_today
    return out


async def _recorder_hourly_kwh(
    hass: HomeAssistant, entity_id: str, start: date, end: date
) -> dict[datetime, float]:
    """Per-hour kWh deltas for ``entity_id`` keyed by UTC hour.

    Used by the TOU year-cost path: TOU contracts have a different
    energy rate per hour-of-day, so day-level granularity is too coarse.
    """
    out: dict[datetime, float] = {}
    for when, delta in await _recorder_deltas(hass, entity_id, start, end, "hour"):
        out[when.replace(minute=0, second=0, microsecond=0)] = delta
    return out


# Repeat reads of the SAME meter window inside one block. Opt-in and scoped,
# never a global TTL cache: the coordinator tick and the one-off quote both
# want a live read, and guessing a TTL for them is how a stale meter reaches
# a bill.
# Every entry key that changes what _resolve_daily_kwh reads, which is the
# same six the meters step renders. Shared from const, where flow_schemas takes
# them from too, rather than spelled out twice.
_MEMO_METER_KEYS: tuple[str, ...] = METER_SENSOR_KEYS

_METER_MEMO: ContextVar[dict[Any, Any] | None] = ContextVar("_METER_MEMO", default=None)

# The meters the recorder could not answer for inside a noting_failed_reads
# block. Every read collapses a failure to "no rows", which a bill can stand
# but a result kept for the rest of the day cannot.
_FAILED_READS: ContextVar[set[str] | None] = ContextVar("_FAILED_READS", default=None)


@contextmanager
def noting_failed_reads() -> Iterator[set[str]]:
    """Collect the meters whose recorder read failed inside this block.

    A busy or locked database answers every read with nothing, which reads
    exactly like a meter that measured nothing. The day's meter results are
    kept, and stored, until the next day, so they must not be taken from such
    a read: the caller keeps what it had and asks again on the next tick.

    A block inside another hands what it collected on to the enclosing one,
    so a read failing there is not hidden from the caller that opened it.
    """
    enclosing = _FAILED_READS.get()
    failed: set[str] = set()
    token = _FAILED_READS.set(failed)
    try:
        yield failed
    finally:
        _FAILED_READS.reset(token)
        if enclosing is not None:
            enclosing.update(failed)


def recorder_loaded(hass: HomeAssistant) -> bool:
    """Whether Home Assistant runs its recorder, which keeps the meters'
    history every cost is priced from.

    Without it every meter read fails the way a busy recorder's does, but
    asking again never helps, so the callers that wait out a busy recorder
    ask this first rather than wait for ever.
    """
    return "recorder" in hass.config.components


def unrecorded_meters(
    hass: HomeAssistant, entity_ids: Iterable[str | None]
) -> list[str]:
    """The meters of ``entity_ids`` Home Assistant records nothing for, so
    every read of one answers no rows, as for a meter that measured nothing,
    and none reads live today: one gone from both the entity registry and
    the state machine (removed, or renamed since it was picked, whose history
    the recorder moved to its new id), one disabled in the registry, or one
    the recorder's include and exclude filters keep out. The filter is the
    one ``is_entity_recorded`` reads, which newer releases only re-export
    from the recorder package, where strict mypy refuses the import."""
    if not recorder_loaded(hass):
        return []
    from homeassistant.components.recorder import (  # type: ignore[attr-defined]
        get_instance,
    )

    recorded = get_instance(hass).entity_filter
    registry = er.async_get(hass)
    out: list[str] = []
    for entity_id in entity_ids:
        if not entity_id:
            continue
        found = registry.async_get(entity_id)
        if (
            (found is None and hass.states.get(entity_id) is None)
            or (found is not None and found.disabled_by is not None)
            or (recorded is not None and not recorded(entity_id))
        ):
            out.append(entity_id)
    return out


def _note_failed_read(entity_id: str) -> None:
    failed = _FAILED_READS.get()
    if failed is not None:
        failed.add(entity_id)


def _bills_injection(entry: ConfigEntry) -> bool:
    """Whether the bill reads the injection meters at all.

    Not without a solar regime: nothing is credited or netted then, so an
    injection pair wired for the Energy dashboard must not be able to refuse
    or shorten the year. One of them compiling no statistics took a
    household with no panels to the fees floor (discussion #66). Read off
    ``entry.data``, so a compare what-if quoting a regime reads them for its
    own row.
    """
    return bool(
        entry.data.get(CONF_SOLAR_REGIME, SOLAR_REGIME_NONE) != SOLAR_REGIME_NONE
    )


@contextmanager
def memoise_meter_reads(store: dict[Any, Any]) -> Iterator[None]:
    """Serve repeat reads of one meter window from ``store`` inside this block.

    The comparison sweep prices N contracts against ONE household, and the
    household's metered kWh is the same for all of them: it depends on the
    entry and the window, never on the supplier being priced. Without this the
    year-to-date pass re-read the recorder over the whole window once per
    candidate, N+1 identical queries in a job that runs nightly and unattended
    on hardware that is often a Pi.

    ``store`` is passed in rather than created here for the same reason
    ``memoise_text_fetches`` does it: an ``asyncio.Task`` copies the context at
    creation, which copies the reference and not the dict, so tasks under one
    sweep share what the first of them read.
    """
    token = _METER_MEMO.set(store)
    try:
        yield
    finally:
        _METER_MEMO.reset(token)


@contextmanager
def reading_year_ahead(ahead: YearAhead) -> Iterator[None]:
    """Read the days from ``ahead.pivot`` off last year inside this block.

    The memo's day, hour and live entries key on the window, which a read
    ahead answers differently, so the block starts without them. Its raw
    recorder rows are real windows, the year to date and last year's same
    days among them (``warm_meter_reads``), and every window a read ahead
    asks the recorder for lies inside them: kept, they spare the year-end
    walk a second read of a year of hours per meter. A window the block
    reads that they do not cover is added to them, and is as true outside it.
    """
    ahead_token = YEAR_AHEAD.set(ahead)
    outer = _METER_MEMO.get()
    memo_token = _METER_MEMO.set(
        None
        if outer is None
        else {key: rows for key, rows in outer.items() if key[0] == "rows"}
    )
    try:
        yield
    finally:
        _METER_MEMO.reset(memo_token)
        YEAR_AHEAD.reset(ahead_token)


async def _sum_hourly_kwh(
    hass: HomeAssistant,
    entity_ids: Iterable[str],
    start: date,
    end: date,
) -> dict[datetime, float]:
    """Per-UTC-hour kWh summed across ``entity_ids`` into one dict.

    Served from the memo inside a ``memoise_meter_reads`` block, keyed on
    exactly the arguments that decide the answer.

    A house with several consumption (or injection) sensors totals them
    hour by hour; used by the live YTD cost, the injection-credit and the
    backfill accrual so the binning is written once.
    """
    ids = tuple(entity_ids)
    memo = _METER_MEMO.get()
    key = ("hourly", ids, start, end)
    if memo is not None and key in memo:
        # A copy: callers merge today's live top-up into what they get back,
        # and handing two of them the same dict would have the second read
        # the first one's additions.
        return dict(memo[key])
    entity_ids = ids
    out: dict[datetime, float] = {}
    for entity_id in entity_ids:
        for utc_hour, kwh in (
            await _recorder_hourly_kwh(hass, entity_id, start, end)
        ).items():
            out[utc_hour] = out.get(utc_hour, 0.0) + kwh
    if memo is not None:
        memo[key] = dict(out)
    return out


def _partial_register_pair(entry: ConfigEntry, side: str) -> bool:
    """True when exactly one half of ``side``'s day/night register pair is wired.

    A half-wired pair cannot be billed FROM THE REGISTERS: the missing band's
    kWh are simply absent, so every path must refuse rather than quietly bill
    the wired half. A totals sensor on the same side changes that: it covers
    both bands completely, and the band split is recovered from hourly
    statistics, so the half-wired pair is merely redundant and the computation
    should proceed. Refusing regardless threw away a fully wired totals sensor
    and floored the year cost at fees only. The static
    per-day path has always enforced this; the hourly path (TOU / Impact /
    dynamic / exclusive-night) resolved each side independently and only
    bailed when BOTH were empty, so a half-wired consumption pair collapsed to
    "no consumption sensors" while a wired injection sensor kept crediting.
    That billed the feed-in credit against zero consumption and drove the YTD
    negative. Shared here so the two paths cannot drift apart again.
    """
    day_id, night_id, total_id = _kwh_sensor_ids(entry, side)
    return bool(day_id) ^ bool(night_id) and not total_id


def _kwh_sensor_ids(
    entry: ConfigEntry, side: str
) -> tuple[str | None, str | None, str | None]:
    """The (day, night, total) recorder entity ids configured for ``side``
    ("injection" or "consumption"); any element may be ``None``."""
    if side == "injection":
        return (
            entry.data.get(CONF_DAY_INJECTION_KWH),
            entry.data.get(CONF_NIGHT_INJECTION_KWH),
            entry.data.get(CONF_INJECTION_KWH),
        )
    return (
        entry.data.get(CONF_DAY_CONSUMPTION_KWH),
        entry.data.get(CONF_NIGHT_CONSUMPTION_KWH),
        entry.data.get(CONF_CONSUMPTION_KWH),
    )


def _hourly_consumption_sensors(entry: ConfigEntry) -> list[str]:
    """Recorder entity ids whose hourly kWh sums add up to total
    consumption.

    Prefer the full day + night register pair when BOTH halves are wired,
    matching ``_resolve_daily_kwh`` and the diagnostics roll-up and the
    documented rule in ``const.py`` ("when both are configured, the
    day/night registers win"). This helper used to check the totals sensor
    first, so an entry with both wirings was billed off a different meter
    on the hourly path (TOU / Impact / dynamic / exclusive-night and the
    backfill) than on the static per-day path, and the two figures drifted
    against each other for the same user.

    Falls back to the single totals sensor. Returns an empty list when
    nothing is wired, or when only one register half is wired and no total
    covers it, so a partial wiring can't silently undercount the missing
    band (caller surfaces the fees-only floor).
    """
    return _hourly_kwh_sensors(entry, "consumption")


def _hourly_injection_sensors(entry: ConfigEntry) -> list[str]:
    """Mirror of ``_hourly_consumption_sensors`` for the injection side.

    Registers first when both halves are wired, then the totals sensor.
    Returns an empty list when neither is available, so a partial register
    wiring doesn't get counted as injection coverage."""
    return _hourly_kwh_sensors(entry, "injection")


def _hourly_kwh_sensors(entry: ConfigEntry, side: str) -> list[str]:
    """The registers-then-total preference, once, for either side.

    Both sides spelled this out separately while reading the same three keys
    ``_kwh_sensor_ids`` already returns, so the preference order existed in
    three places: here twice and in ``_side_is_half_wired``. The order is the
    load-bearing part: checking the total first bills the hourly path off a
    different meter than the static per-day path for a user who wired both,
    and the two figures then drift against each other.
    """
    day_id, night_id, total_id = _kwh_sensor_ids(entry, side)
    if day_id and night_id:
        return [day_id, night_id]
    if total_id:
        return [total_id]
    return []
