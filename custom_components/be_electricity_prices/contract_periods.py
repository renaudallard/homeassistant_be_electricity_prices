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

"""The contracts a household held earlier in the year, and what they cost.

Changing supplier during the year means two bills for it: the old supplier's
up to the switch and the new one's from it. An entry prices one contract at a
time, so the switch is recorded on it from the options menu, as a copy of the
settings as they stood and the first day the next contract supplied
(``CONF_PREVIOUS_CONTRACTS``). ``current_year_cost`` then prices each earlier
contract on its own supplier's cards for its own days, through the same walk
the entry's own contract goes through, closed on the day before the switch.

One window per contract is also what the Walloon compensation rule asks for:
a change of supplier splits the year and each part nets its own injection
(CWaPE communication CD-14d03, section 5.1.2).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from functools import partial
from typing import Any, cast

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .cohort import ytd_window_start
from .compare_inputs import _QuoteEntry, _what_if_load_shape
from .const import (
    CONF_ANALOG_METER,
    CONF_API_KEY,
    CONF_CARD_ARCHIVE,
    CONF_CONNECTION_KVA_TIER,
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_DAY_HOURS,
    CONF_DIRECT_DEBIT,
    CONF_DOMICILED,
    CONF_DOUBLE_FLOW_METER,
    CONF_DSO,
    CONF_KEYLESS_SPOTS,
    CONF_LEFT_FOR,
    CONF_LEFT_ON,
    CONF_PREVIOUS_CONTRACTS,
    CONF_REGION,
    CONF_SOLAR_KVA,
    CONF_SOLAR_REGIME,
    CONF_SUPPLIER,
    REGION_FLANDERS,
    SOLAR_REGIME_COMPENSATION,
    SOLAR_REGIME_INJECTION,
    SPOT_PRICED_CONTRACT_KINDS,
    SUPPLIER_SOCIAL,
)
from .coordinator_profiles import month_index_weights
from .energy_meters import (
    _bills_injection,
    _kwh_sensor_ids,
    _recorder_daily_kwh,
)
from .entry_answers import bills_fund_table
from .fees import (
    billed_peak_for,
)
from .flow_contracts import _contract_is_month_indexed
from .fluvius import ensure_analog_surcharge
from .meter_daily import _measured_kwh
from .meter_faults import _without_today
from .meter_hourly import _metered_sides
from .month_credit import month_bill
from .period_cards import period_card
from .providers import effective_kind, settlement_answer
from .providers.base import (
    ExtractorError,
)
from .signing_card import signing_card_not_read
from .signing_month import real_supplier, signing_month_of, social_kept
from .snapshot_resolve import (
    analog_meter,
    ensure_custom_network,
    replaced_meter_facts,
)
from .spot_stats import _energy_is_rlp_indexed, _spp_weighting_enabled, spots_available
from .year_gaps import billed_gap
from .ytd_cost import _compute_current_year_cost

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContractPeriod:
    """An earlier contract's days inside a window, both ends included."""

    start: date
    end: date
    data: Mapping[str, Any]


@dataclass(frozen=True)
class PricedPeriod:
    """What one earlier contract cost over its days.

    ``month_cost`` is the part inside the month that was asked about, for a
    contract that ended in it, and ``None`` for one that ended before. ``stand_in``
    says no card of the contract's own days could be had, so the period was
    priced on its card of the month before them that ``older_card`` names, or
    on the entry's current card where that is empty (``PeriodCard``).
    ``read_failed`` says that stand-in, or an archived card standing in for the
    supplier's own, is there because a read failed just now, the old supplier's
    site or an archive not answering, rather than because no archive kept its
    cards, or that the card the contract was signed on could not be read just
    now and another one priced it: only such a row may price on its own cards
    later in the day.
    ``read_by_ocr`` says the old supplier's card carries no text layer and
    the period was priced on the archive's reading of its pixels.
    ``gap`` is what the bill is no exact one for want of, and ``short`` that a
    day or more of its energy is not on it (``year_gaps.billed_gap``), for a
    comparison setting the year against others.
    """

    start: date
    end: date
    supplier: str
    contract: str
    cost: float | None
    month_cost: float | None
    stand_in: bool
    read_failed: bool = False
    read_by_ocr: bool = False
    gap: str = ""
    short: bool = False
    older_card: str = ""

    @property
    def settled(self) -> bool:
        """Whether the pricing stands for the day: on the period's own cards,
        or on the stand-in a period no archive kept is billed on for good."""
        return self.cost is not None and not self.read_failed


@dataclass(frozen=True)
class PricedPeriods:
    """One day's pricing of the earlier contracts, and what it was priced for.

    ``key`` is ``periods_key`` of the periods priced, ``day`` the local day the
    pricing ran and ``month`` the first day of the month the ``month_cost``
    parts belong to. Kept by the coordinator and in its store, so a restart the
    same day serves it rather than fetching the old supplier's cards again.
    ``peak_kw`` is the billed capacity peak a Flemish period was priced on,
    0.0 when none is, and ``monthly_peaks`` each closed month's own
    (``_billed_peaks_by_month``): the day's pricing stands only while both hold.
    """

    key: str
    day: date
    month: date
    rows: tuple[PricedPeriod, ...]
    peak_kw: float = 0.0
    monthly_peaks: tuple[tuple[str, float], ...] = ()


def priced_to_dict(priced: PricedPeriods) -> dict[str, Any]:
    return {
        "key": priced.key,
        "day": priced.day.isoformat(),
        "month": priced.month.isoformat(),
        "peak_kw": priced.peak_kw,
        "monthly_peaks": dict(priced.monthly_peaks),
        "rows": [
            {
                **asdict(row),
                "start": row.start.isoformat(),
                "end": row.end.isoformat(),
            }
            for row in priced.rows
        ],
    }


def priced_from_dict(blob: Mapping[str, Any]) -> PricedPeriods | None:
    """The stored pricing, or ``None`` for a blob that does not read back whole."""
    try:
        rows = tuple(
            PricedPeriod(
                start=date.fromisoformat(row["start"]),
                end=date.fromisoformat(row["end"]),
                supplier=str(row["supplier"]),
                contract=str(row["contract"]),
                cost=None if row["cost"] is None else float(row["cost"]),
                month_cost=(
                    None if row["month_cost"] is None else float(row["month_cost"])
                ),
                stand_in=bool(row["stand_in"]),
                read_failed=bool(row.get("read_failed", False)),
                read_by_ocr=bool(row.get("read_by_ocr", False)),
                gap=str(row.get("gap", "")),
                short=bool(row.get("short", False)),
                older_card=str(row.get("older_card", "")),
            )
            for row in blob["rows"]
        )
        return PricedPeriods(
            key=str(blob["key"]),
            day=date.fromisoformat(blob["day"]),
            month=date.fromisoformat(blob["month"]),
            rows=rows,
            peak_kw=float(blob.get("peak_kw", 0.0)),
            monthly_peaks=tuple(
                sorted(
                    (str(month), float(kw))
                    for month, kw in dict(blob.get("monthly_peaks", {})).items()
                )
            ),
        )
    except (KeyError, TypeError, ValueError):
        return None


def recorded_contracts(data: Mapping[str, Any]) -> list[tuple[date, Mapping[str, Any]]]:
    """The recorded switches, oldest first: the next contract's first day and
    the settings the household held until then. A malformed record is skipped
    rather than trusted."""
    out: list[tuple[date, Mapping[str, Any]]] = []
    for record in data.get(CONF_PREVIOUS_CONTRACTS) or ():
        if not isinstance(record, Mapping):
            continue
        settings = record.get("data")
        if not isinstance(settings, Mapping) or not settings.get(CONF_SUPPLIER):
            continue
        try:
            until = date.fromisoformat(str(record.get("until")))
        except ValueError:
            continue
        out.append((until, settings))
    out.sort(key=lambda record: record[0])
    return out


def renewed_contracts(
    settings: Mapping[str, Any],
    records: list[tuple[date, Mapping[str, Any]]],
    same: tuple[str, ...] = (CONF_SUPPLIER, CONF_CONTRACT),
) -> list[tuple[date, Mapping[str, Any]]]:
    """The last of ``records`` that the contract in ``settings`` renews, oldest
    first: the same product, each taken over on the day it ended. Or, with the
    supplier alone in ``same``, those held with its supplier without a break:
    a spell on the social tariff it supplied is none."""
    out: list[tuple[date, Mapping[str, Any]]] = []
    began = settings.get(CONF_CONTRACT_START_DATE)
    for until, before in reversed(records):
        kept = real_supplier(settings) == real_supplier(before)
        if CONF_CONTRACT in same:
            kept &= settings.get(CONF_CONTRACT) == before.get(CONF_CONTRACT)
        else:
            kept |= social_kept(settings, before)
        if not kept or began != until.isoformat():
            break
        out.insert(0, (until, before))
        began = before.get(CONF_CONTRACT_START_DATE)
    return out


def records_behind(
    settings: Mapping[str, Any], records: list[tuple[date, Mapping[str, Any]]]
) -> list[dict[str, Any]]:
    """Those of ``records``, as the entry keeps them, that decide what the
    contract in ``settings`` is owed, and owes: the switch it began with, since
    one signed with the supplier it left earns no new customer's credit, and
    every contract held with its supplier until then, since a customer's months
    and years count from the first of them. All of them on the social tariff,
    which the supplier of the contract before it may take the household back
    from."""
    if settings.get(CONF_SUPPLIER) == SUPPLIER_SOCIAL:
        behind = records
    else:
        behind = renewed_contracts(settings, records, (CONF_SUPPLIER,)) or records[-1:]
    return [
        {"until": until.isoformat(), "data": dict(before)} for until, before in behind
    ]


# Facts about the house rather than the contract that a household may only
# have entered after recording a switch: the inverter's capacity, once the
# Repairs card asked for it, a day-ahead key taken out for the new contract
# or the keyless setting ticked for it, the connection's kVA tier. An earlier contract whose copy has none takes the
# entry's. One it holds is kept, since a switch is often when the house
# changes too; the meter, its wiring and direct debit are the contract's own.
_HOUSEHOLD_BLANKS = (
    CONF_SOLAR_KVA,
    CONF_API_KEY,
    CONF_KEYLESS_SPOTS,
    CONF_CONNECTION_KVA_TIER,
)

# Questions a copy recorded before they were asked cannot answer. Whether the
# meter counts draw and injection apart is the meter's own, and so is whether
# Fluvius still reads it as analog, and whether someone was domiciled at the
# connection may change with a switch too, so a copy that answers keeps its
# answer; one that does not say at all takes the entry's.
_UNASKED_FACTS = (CONF_DOUBLE_FLOW_METER, CONF_ANALOG_METER, CONF_DOMICILED)

# Facts every contract takes from the entry, whatever its copy holds. The
# hours a Flemish day register counts were set when the meter was installed
# and do not change with the supplier, so an answer corrected after a switch
# is the answer for the months before it too. Whether the card archive may be
# read is the household's word on what the integration contacts, so it goes for
# an earlier contract's cards from the day it is given. A switch keeps none in
# its copy.
_ENTRY_FACTS = (CONF_DAY_HOURS, CONF_CARD_ARCHIVE)


def reads_energy_fund_table(data: Mapping[str, Any]) -> bool:
    """Whether this entry reads the Flemish energy fund table: its own
    settings, or those of a contract recorded before a switch, bill a rate
    off it (``bills_fund_table``)."""
    return bills_fund_table(data) or any(
        bills_fund_table(_with_household_facts(settings, data))
        for _until, settings in recorded_contracts(data)
    )


def _with_household_facts(
    settings: Mapping[str, Any], data: Mapping[str, Any]
) -> Mapping[str, Any]:
    """``settings`` with each of ``_HOUSEHOLD_BLANKS`` it left blank, and each
    of ``_UNASKED_FACTS`` it does not hold, filled from the entry's ``data``,
    and ``_ENTRY_FACTS`` as the entry holds them."""
    filled = {
        key: data[key]
        for key in _HOUSEHOLD_BLANKS
        if not settings.get(key) and data.get(key)
    }
    filled.update(_unasked_facts(settings, data))
    if not filled and all(settings.get(k) == data.get(k) for k in _ENTRY_FACTS):
        return settings
    return _with_entry_facts({**settings, **filled}, data)


def _with_entry_facts(
    settings: Mapping[str, Any], data: Mapping[str, Any]
) -> dict[str, Any]:
    """``settings`` holding each of ``_ENTRY_FACTS`` as the entry's ``data``
    does, and none the entry does not hold."""
    out = {key: value for key, value in settings.items() if key not in _ENTRY_FACTS}
    out.update({key: data[key] for key in _ENTRY_FACTS if key in data})
    return out


def _unasked_facts(
    settings: Mapping[str, Any], data: Mapping[str, Any]
) -> dict[str, Any]:
    """Each of ``_UNASKED_FACTS`` that ``settings`` does not hold, from the
    entry's ``data``: a copy kept before the question existed has no answer
    of its own, and the entry's is the household's, the day it says the
    analog meter was replaced included (``replaced_meter_facts``)."""
    filled = {k: data[k] for k in _UNASKED_FACTS if k not in settings and k in data}
    return filled | replaced_meter_facts(settings, data)


def _left_for(settings: Mapping[str, Any], following: Mapping[str, Any]) -> str | None:
    """The supplier the contract in ``settings`` was left for: the social
    tariff only where its own supplier supplies that, "another supplier" where
    it does not."""
    supplier = real_supplier(following)
    if supplier == SUPPLIER_SOCIAL and not social_kept(settings, following):
        return following.get(CONF_CONTRACT)
    return supplier


def previous_periods(
    data: Mapping[str, Any], window_start: date, today: date
) -> list[ContractPeriod]:
    """The earlier contracts' days inside ``[window_start, today]``, oldest first.

    Each runs from the day the one before it ended, or the window's first day,
    or its own start date when it billed the year from there, to the day before
    its successor started, and carries the settings kept with it, blanks in
    the household's facts filled from the entry (``_HOUSEHOLD_BLANKS``,
    ``_UNASKED_FACTS`` where the copy predates the question, and always
    ``_ENTRY_FACTS``). A contract that ended before the
    window opens has no days in it: last year's switches, and every switch on
    an entry billing the year from its current contract's start date, which is
    how that option keeps meaning "this contract only". It keeps meaning that
    once a later switch unticks the box: the year still opens on the start
    date of the latest contract that billed from it, so recording or removing
    a later switch moves neither the bill nor its reset.
    """
    records = [
        (
            until,
            settings,
            ytd_window_start(cast(ConfigEntry, _QuoteEntry(settings)), today),
        )
        for until, settings in recorded_contracts(data)
    ]
    # A contract that billed its year from its own start date keeps doing
    # so. Recording the switch unticks the box on the entry, which then
    # describes the new contract, and the days before that contract began
    # stay out of the year: those of no contract at all, and those of the
    # contracts held before it, which the box left out when it was ticked.
    first = max([window_start, *(min(own, until) for until, _, own in records)])
    periods: list[ContractPeriod] = []
    before: list[tuple[date, Mapping[str, Any]]] = []
    after = [*(settings for _, settings, _ in records[1:]), data]
    for (until, settings, own), following in zip(records, after, strict=False):
        begins = max(first, own)
        last = min(until - timedelta(days=1), today)
        if last >= begins:
            facts = {
                **_with_household_facts(settings, data),
                CONF_LEFT_ON: until.isoformat(),
                CONF_LEFT_FOR: _left_for(settings, following),
            }
            # The switches behind it, which its own copy does not hold.
            if before:
                facts[CONF_PREVIOUS_CONTRACTS] = records_behind(settings, before)
            periods.append(ContractPeriod(begins, last, facts))
        before.append((until, settings))
        first = max(first, until)
    return periods


def current_period_start(data: Mapping[str, Any], window_start: date) -> date:
    """The first day the entry's own contract bills inside the window."""
    records = recorded_contracts(data)
    return max(window_start, records[-1][0]) if records else window_start


def billed_from(data: Mapping[str, Any], window_start: date, today: date) -> date:
    """The first day any contract bills inside ``[window_start, today]``.

    ``window_start`` itself, unless an earlier contract billed its year from
    its own start date: recording the switch unticks that box on the entry,
    whose window then opens on 1 January, while the year still begins on the
    old contract's start date (``previous_periods``). A comparison measured
    from 1 January against a year billed from March set the quoted side's
    months before March against nothing.
    """
    periods = previous_periods(data, window_start, today)
    return periods[0].start if periods else current_period_start(data, window_start)


def periods_key(periods: list[ContractPeriod]) -> str:
    """What a priced result was priced for: every period's days and settings.

    Recording another switch, or a year rolling over, changes it, and a result
    stored under another key is never served for these periods. ``CONF_LEFT_ON``
    is no setting and follows from a period's end: in the key, it had the year
    read unknown after an upgrade until each contract left was priced again.
    ``CONF_LEFT_FOR`` stays out for the same reason: a supplier corrected
    afterwards reaches the contract before it with the next day's pricing.
    """
    blob = json.dumps(
        [
            [
                p.start.isoformat(),
                p.end.isoformat(),
                {
                    k: v
                    for k, v in p.data.items()
                    if k not in (CONF_LEFT_ON, CONF_LEFT_FOR)
                },
            ]
            for p in periods
        ],
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def previous_costs(
    priced: PricedPeriods | None, periods: list[ContractPeriod], month_start: date
) -> tuple[float | None, float | None]:
    """The earlier contracts' share of the year and of the running month.

    ``(0.0, 0.0)`` with no earlier contract in the window. The year's share is
    ``None`` while no pricing matches these periods, or when one of them could
    not be priced: the figure is then unknown rather than short by a whole
    contract, which on the recorder would read as a large negative change and
    then a positive one. The month's share waits on the pricing only in the
    month of a switch, the one month an earlier contract reaches into; in any
    other it is zero whatever the pricing says.
    """
    if not periods:
        return 0.0, 0.0
    matched = priced is not None and priced.key == periods_key(periods)
    rows = priced.rows if priced is not None and matched else ()
    year: float | None = None
    if matched:
        costs = [row.cost for row in rows]
        if all(cost is not None for cost in costs):
            year = sum(cost for cost in costs if cost is not None)
    if all(period.end < month_start for period in periods):
        return year, 0.0
    if not matched or priced is None or priced.month != month_start:
        return year, None
    parts = [row.month_cost for row in rows if row.end >= month_start]
    if any(part is None for part in parts):
        return year, None
    return year, sum(part for part in parts if part is not None)


def previous_rows(
    priced: PricedPeriods | None, periods: list[ContractPeriod]
) -> tuple[dict[str, Any], ...]:
    """The earlier contracts as the ``current_year_cost`` sensor lists them."""
    if not periods or priced is None or priced.key != periods_key(periods):
        return ()
    return tuple(
        {
            "supplier": row.supplier,
            "contract": row.contract,
            "from": row.start.isoformat(),
            "to": row.end.isoformat(),
            "cost_eur": None if row.cost is None else round(row.cost, 2),
            # No card of its own days could be had: priced on the contract's
            # last one before them, or on the entry's current card where no
            # archive held any.
            "priced_on_card_of": row.older_card or None,
            "priced_on_current_card": row.stand_in and not row.older_card,
            # Priced on the archive's OCR reading of a card published as
            # page images, which no parser here can read.
            "card_read_by_ocr": row.read_by_ocr,
        }
        for row in priced.rows
    )


def keep_settled(
    previous: PricedPeriods | None, key: str, rows: list[PricedPeriod]
) -> tuple[PricedPeriod, ...]:
    """``rows``, keeping the last pricing's row for a period this one could
    not price on its own supplier's cards.

    A timeout on the old supplier's site priced the period on another
    supplier's card, and that replaced the pricing on its own cards for the
    day and in the store. The window is closed, so the pricing on the nearer
    card is the better figure whatever its age, settled or not: the contract's
    own of its days, then its own of before them, then another supplier's. On as
    near a card a settled pricing beats a read that failed.
    """
    if previous is None or previous.key != key or len(previous.rows) != len(rows):
        return tuple(rows)

    def card(row: PricedPeriod) -> int:
        """How near the card priced on is to the contract's own of its days."""
        return 2 if not row.stand_in else 1 if row.older_card else 0

    return tuple(
        old
        if old.cost is not None
        and (new.cost is None or (card(old), old.settled) > (card(new), new.settled))
        else new
        for old, new in zip(previous.rows, rows, strict=True)
    )


async def previous_meter_faults(
    hass: HomeAssistant, entry: ConfigEntry, today: date
) -> list[str]:
    """The meters of the earlier contracts that do not report over their own
    days, for the register Repairs card, one entry per contract.

    Each earlier contract keeps the wiring it had, because after an
    integration swap the old sensors hold the old contract's history. A
    rename moves that history to the new sensor instead, and the old contract
    was then billed its fees alone with nothing raised, since the checks ran
    on the entry's wiring only. The same ones run here over each contract's
    own days. A consumption meter that recorded nothing over a whole closed
    window is named too, where on the running contract that may only be a
    meter wired today, unless its statistics begin after that window closed,
    and so is a feed-in meter, as the silent side, on the same condition.
    """
    faults: list[str] = []
    for period in previous_periods(entry.data, ytd_window_start(entry, today), today):
        proxy = cast(ConfigEntry, _QuoteEntry(data=dict(period.data)))
        found: list[str | None] = []
        # A fault a totals sensor covers leaves that contract's bill whole.
        used = await _measured_kwh(hass, proxy, period.start, period.end)
        found.append(None if used.covered else used.pair_fault)
        younger: set[str] = set()
        if not used.days_with_data and not used.pair_fault:
            # Every consumption sensor recorded nothing over the contract's
            # days; a pair with one dead half is already named by its fault
            # alone.
            silent, added = await _added_since(
                hass, proxy, "consumption", period, today
            )
            found += silent
            younger |= added
        if _bills_injection(proxy):
            injected = await _measured_kwh(
                hass, proxy, period.start, period.end, side="injection"
            )
            found.append(None if injected.covered else injected.pair_fault)
            if not injected.days_with_data and not injected.pair_fault:
                # A feed-in meter that recorded nothing is named as the silent
                # side below, unless the panels came after the contract ended.
                _silent, added = await _added_since(
                    hass, proxy, "injection", period, today
                )
                younger |= added
        sides = await _metered_sides(hass, proxy, period.start, period.end)
        if sides is not None:
            # The comparison names that same younger meter as the silent side,
            # and the card then stayed up until the earlier contract left the
            # year.
            found += (name for name in sides.silent if name not in younger)
        # Named once each: a pair fault lists its sensors comma-separated.
        names = dict.fromkeys(
            name for fault in found if fault for name in fault.split(", ")
        )
        if names:
            faults.append(
                f"{', '.join(names)} ({period.data.get(CONF_SUPPLIER)},"
                f" {period.start} to {period.end})"
            )
    return faults


async def _added_since(
    hass: HomeAssistant,
    entry: ConfigEntry,
    side: str,
    period: ContractPeriod,
    today: date,
) -> tuple[list[str], set[str]]:
    """The sensors ``side`` is billed off that recorded nothing over
    ``period``, split into those with no statistics since either and those
    whose statistics begin after the period ended.

    A meter added to Home Assistant since holds no history of those days, and
    no rewiring the card advises can bill them.
    """
    day_id, night_id, total_id = _kwh_sensor_ids(entry, side)
    after = period.end + timedelta(days=1)
    silent: list[str] = []
    added: set[str] = set()
    for entity_id in (day_id, night_id) if day_id and night_id else (total_id,):
        if not entity_id:
            continue
        if _without_today(
            await _recorder_daily_kwh(hass, entity_id, after, today), today
        ):
            added.add(entity_id)
        else:
            silent.append(entity_id)
    return silent, added


def _kind(period: ContractPeriod) -> str:
    return effective_kind(
        period.data.get(CONF_SUPPLIER),
        period.data.get(CONF_CONTRACT),
        quarter_hourly=settlement_answer(period.data),
    )


def _reprices_on_spots(period: ContractPeriod) -> bool:
    """Whether the walk re-prices a variable contract's energy off the day-ahead.

    Two ways, and only with a day-ahead source in the settings, a key or the
    keyless setting (``spots_available``), which is the walk's own guard (``cohort_legs._month_indexed_leg`` and the variable cohort in
    ``cohort._cohort_legs``): a card indexed on the delivery month's mean, which
    the registry flags ``month_indexed_energy`` and mostly registers as variable,
    and a signing cohort re-priced off its archived variable card's formula.
    """
    data = period.data
    if not spots_available(data):
        return False
    if _contract_is_month_indexed(data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)):
        return True
    return _kind(period) == "variable" and signing_month_of(data) is not None


def periods_need_spots(periods: list[ContractPeriod]) -> bool:
    """Whether an earlier contract bills off the day-ahead the entry's own may not.

    Asked of the registry rather than of the card, because the tick decides on
    the spots before anything has priced an old contract. A dynamic or monthly
    spot contract needs them for its energy, a variable one whenever the walk
    re-prices it on the month's mean, and a feed-in credit may settle on them
    whatever the energy does, so an earlier contract on the injection regime
    asks for them too. The spots are the Belgian day-ahead, the same for every
    supplier, so this only ever fetches what the year already holds.
    """
    return any(
        _kind(p) in SPOT_PRICED_CONTRACT_KINDS
        or _reprices_on_spots(p)
        or p.data.get(CONF_SOLAR_REGIME) == SOLAR_REGIME_INJECTION
        for p in periods
    )


def periods_need_rlp(periods: list[ContractPeriod]) -> bool:
    """Whether an earlier contract wants the residential load profile: a card
    re-priced on the month's mean may settle on its weighted mean, and a
    compensation net is spread over the profile.

    Whether a variable card weights its mean is on the card, not in the
    registry (Mega's flex cards, TotalEnergies' variables and Eneco Flex One
    do, Engie's EPEXDAM cards do not), so every card the walk re-prices asks.
    The profile is one download shared by every entry."""
    return any(
        _kind(p) == "spot_monthly"
        or _reprices_on_spots(p)
        or p.data.get(CONF_SOLAR_REGIME) == SOLAR_REGIME_COMPENSATION
        for p in periods
    )


async def ensure_period_analog_rates(
    session: aiohttp.ClientSession, periods: list[ContractPeriod]
) -> None:
    """Read the area's analog kWh rate for every year an earlier contract held
    on an analog meter covers, until the meter was replaced where it was, and
    the network rates for every year an earlier custom contract that took them
    off its region's sheet covers.

    The tick reads it for the entry's own meter only, so a contract kept analog
    at a recorded switch found none once the entry had gone digital and was
    billed the peak-metered kWh rate: 49,26 EUR short on Fluvius Antwerpen for a
    3.500 kWh household's first half of 2026, until a backfill happened to read
    it and the live figure jumped. Asked before the period's card is resolved
    (``period_card``), which is where a month no archive holds takes it.
    """
    for period in periods:
        dso = str(period.data.get(CONF_DSO, ""))
        years = range(period.start.year, period.end.year + 1)
        # An earlier contract that took its network off its region's sheet,
        # a custom one or a withdrawn product, for the same reason.
        for year in years:
            await ensure_custom_network(session, period.data, year)
        if not analog_meter(period.data, period.start):
            continue
        for year in years:
            await ensure_analog_surcharge(session, year, dso)


async def price_previous_periods(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    coordinator: Any,
    periods: list[ContractPeriod],
    *,
    month_start: date,
    overrides: Mapping[str, Any] | None = None,
    load_profiles: bool = False,
) -> list[PricedPeriod]:
    """Price every earlier contract over its own days, on its own cards.

    Each period is one ``_compute_current_year_cost`` window, closed on the day
    before the switch, so it bills exactly as the entry's own contract does:
    each month on that month's archived card, fees prorated over the days held,
    feed-in credited on the contract's own terms and a compensation net settled
    within the period. The household's own inputs come from ``coordinator``:
    the year's day-ahead spots, the load and solar profiles and the Flemish
    capacity peak, none of which depend on the supplier. The peak is billed on
    the meter the period ran on, asked of its own settings
    (``billed_peak_for``): a contract held on an analog meter was billed the
    flat charge whatever the digital meter after it measures.

    ``overrides`` re-prices the periods under a what-if the compare page quotes
    both sides on, a solar regime or a DSO tariff mode. Network access is
    expected, so neither the tick nor setup calls this: the coordinator runs it
    in the background once a day and keeps the result.

    ``load_profiles`` is that daily run. A card whose feed-in settles on the
    month's Belpex_SPP is only known once fetched, so the solar profile is
    loaded here for it, as the backfill does for the same days; otherwise the
    walk credits the card's printed forecast. The compare dialog leaves it
    off, and reads the profile the daily run left behind.
    """
    hours = getattr(coordinator, "_historical_spots", None)
    quarters = getattr(coordinator, "_historical_spot_quarters", None)
    out: list[PricedPeriod] = []
    for period in periods:
        supplier = str(period.data.get(CONF_SUPPLIER, ""))
        contract = str(period.data.get(CONF_CONTRACT, ""))
        cost: float | None = None
        month_cost: float | None = None
        stand_in = False
        read_failed = False
        read_by_ocr = False
        gap, short, older_card = "", False, ""
        try:
            found = await period_card(hass, session, coordinator, period, overrides)
            proxy, extractor, card = found.proxy, found.extractor, found.card
            stand_in, read_failed = found.stand_in, found.read_failed
            read_by_ocr, raw = found.read_by_ocr, found.raw
            older_card = "" if found.older is None else f"{found.older:%Y-%m}"
            if card is not None:
                regime = proxy.data.get(CONF_SOLAR_REGIME, "none")
                allocating = regime == SOLAR_REGIME_COMPENSATION
                # Only with spots to weight, as the tick asks for its own.
                if load_profiles and hours and _spp_weighting_enabled(proxy, card):
                    await coordinator._ensure_spp_weights()
                rlp = getattr(coordinator, "_rlp_weights", None) or None
                if allocating and overrides and not rlp:
                    rlp = _what_if_load_shape(coordinator)
                billed = (
                    billed_peak_for(proxy.data, coordinator._billed_peak_kw())
                    if proxy.data.get(CONF_REGION) == REGION_FLANDERS
                    else 0.0
                )
                inputs: dict[str, Any] = {
                    "historical_spots": hours,
                    "spot_quarters": quarters,
                    "spp_weights": getattr(coordinator, "_spp_weights", None) or None,
                    "rlp_weights": (
                        rlp
                        if _energy_is_rlp_indexed(card.energy) or allocating
                        else None
                    ),
                    "rlp_index_weights": (
                        await month_index_weights(
                            hass,
                            session,
                            extractor,
                            contract,
                            proxy,
                            card,
                            period.start,
                            period.end,
                            coordinator.rlp_weights_for_blend,
                        )
                        if hours
                        else None
                    ),
                    # The peak of the meter the contract ran on, not of the
                    # one the household has now (billed_peak_for).
                    "billed_peak_kw": billed,
                    # And each closed month on its own mean, as the entry's
                    # own contract: Fluvius bills the connection's peak,
                    # whoever supplied it (#203). An analog meter's days are
                    # billed the minimum whatever they are handed.
                    "monthly_peaks": (
                        coordinator._billed_peaks_by_month() if billed else None
                    ),
                    # A month no archive holds bills its own levies on it.
                    "snapshot_raw": raw,
                }
                bill = partial(
                    _compute_current_year_cost,
                    hass,
                    session,
                    extractor,
                    card,
                    proxy,
                    window_end=period.end,
                    **inputs,
                )
                walked: dict[str, float] = {}
                cost = await bill(breakdown=walked, window_start_override=period.start)
                index_curve = inputs["rlp_index_weights"]
                gap, short = await billed_gap(
                    hass,
                    session,
                    extractor,
                    contract,
                    card,
                    proxy,
                    walked,
                    start=period.start,
                    end=period.end,
                    today=dt_util.now().date(),
                    spots=hours or {},
                    rlp=inputs["rlp_weights"] if index_curve is None else index_curve,
                    solar=inputs["spp_weights"],
                    card_raw=card if raw is None else raw,
                )
                if period.end >= month_start:
                    month_cost, *_walk = await month_bill(
                        hass,
                        session,
                        extractor,
                        card,
                        proxy,
                        bill,
                        walked,
                        period.start,
                        max(period.start, month_start),
                    )
                # Each month bills off the card the contract was signed on, or
                # off another while that read fails: priced again then, as a
                # card standing in for a failed read is, and not put in the place
                # of a settled pricing on as near a card (``keep_settled``).
                if await signing_card_not_read(
                    hass, session, extractor, proxy, period.end
                ):
                    read_failed = True
        except (ExtractorError, KeyError, ValueError) as err:
            # A supplier the registry no longer knows, or a card that cannot
            # price the household's DSO. Reported, not raised: the entry's own
            # contract still prices, and the sensor says which period is missing.
            _LOGGER.warning(
                "Could not price the %s contract held from %s to %s: %s",
                supplier,
                period.start,
                period.end,
                err,
            )
            cost = None
            month_cost = None
        out.append(
            PricedPeriod(
                start=period.start,
                end=period.end,
                supplier=supplier,
                contract=contract,
                cost=cost,
                month_cost=month_cost,
                stand_in=stand_in,
                read_failed=read_failed,
                read_by_ocr=read_by_ocr,
                gap=gap,
                short=short,
                older_card=older_card,
            )
        )
    return out


async def previous_as_quoted(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    coordinator: Any,
    entry: ConfigEntry,
    quote_entry: ConfigEntry,
    *,
    window_start: date,
    today: date,
) -> Sequence[PricedPeriod]:
    """The contracts held before the entry's own in the window, as the compare
    page adds them to its own row, so that reads what the
    ``current_year_cost`` sensor beside it reads.

    Served from the coordinator's daily pricing while the page quotes the
    household as it is. A what-if the page quotes both sides on, a solar regime
    or a DSO tariff mode, has to reach the earlier contracts as well, so those
    are priced again under it, on the day-ahead of ``coordinator``, a copy with
    the page's laid over it (``compare_year._own_bill``). How the household pays
    is no what-if: each contract keeps its own answer.
    """
    periods = previous_periods(entry.data, window_start, today)
    if not periods:
        return ()
    overrides = {
        key: value
        for key, value in quote_entry.data.items()
        if key != CONF_DIRECT_DEBIT and entry.data.get(key) != value
    }
    month_start = today.replace(day=1)
    priced: PricedPeriods | None = getattr(coordinator, "_previous_priced", None)
    if (
        priced is not None
        and not overrides
        and previous_costs(priced, periods, month_start)[0] is not None
    ):
        return priced.rows
    return await price_previous_periods(
        hass,
        session,
        coordinator,
        periods,
        month_start=month_start,
        overrides=overrides,
    )
