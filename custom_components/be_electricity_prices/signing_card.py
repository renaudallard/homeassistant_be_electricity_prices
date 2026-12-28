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

"""The card a contract was signed on, read by the day it was signed.

A supplier that issued more than one card within a month
(``SupplierExtractor.fetch_on_day``) signed its customers on different cards
in that month: Bolt's fixed card of March 2026 is 12,98 c/kWh up to the 13th
and 15,61 from the 14th. A household that says its tariff card date is the
day it signed (``CONF_SIGNED_ON_CARD_DATE``), or whose supply began in the
signing month, is priced on the card in force that day (``signing_day_of``)
once that month has closed; while it runs, the month's card is the current
one, a reissue included. Every other entry, and every month with one card,
takes the month's card (``month_card``).

The day's row lives in the month cache under the day's key, "YYYY-MM-DD"
beside the months' "YYYY-MM", so eviction drops it with them, and the entry's
own is kept on disk under its own store key (``signing_rows_to_store``).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, NamedTuple

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .cohort_legs import prices_later_months
from .const import (
    CONF_CONTRACT,
    CONF_REGION,
    CONF_SUPPLIER,
    DOMAIN,
    MANUAL_PER_KWH_KEYS,
)
from .providers import EXTRACTORS, holds_signing_card, takes_signing_rate
from .providers.base import SupplierExtractor, SupplierSnapshot
from .signing_month import _cohort_first_month, _tariff_card_month, signing_day_of
from .snapshot_codec import (
    _SNAPSHOT_SCHEMA_VERSION,
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from .snapshot_months import (
    _failed_lately,
    _month_card_retrievable,
    month_card,
    month_card_cached,
    month_card_failed,
)
from .snapshot_resolve import _resolve_snapshot
from .snapshot_store import (
    MONTH_ROW_RECALLED,
    _month_generation,
    _monthly_failed_fetches,
    _monthly_fetched_at,
    _monthly_lock,
    _monthly_snapshots,
    cached_month_card,
)

_LOGGER = logging.getLogger(__name__)

# How long the reads of a day fail before the automatic backfill writes its
# window on the month's card (``_given_up``): past an outage, and within a day,
# since Home Assistant may be restarted every night. A supplier that dropped the
# product, or took its older cards down, fails until a release knows better, and
# a new entry had no price history until then. Two failures further apart than
# this are two outages, unless the day was given up in the first.
_DAY_HOLD = timedelta(hours=12)
_FAILING_DAYS_KEY = "signing_days_failing"


def _failing_days(
    hass: HomeAssistant,
) -> dict[tuple[str, str, str, str], tuple[datetime, datetime]]:
    """The first and the last failed read in a row of each signing day, under
    its key in the month cache. Kept beside the failure markers, which the
    refresh service clears."""
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_FAILING_DAYS_KEY, {})  # type: ignore[no-any-return]


def _given_up(hass: HomeAssistant, key: tuple[str, str, str, str]) -> bool:
    """Whether the day's reads have failed for ``_DAY_HOLD``."""
    failing = _failing_days(hass).get(key)
    return failing is not None and failing[1] - failing[0] >= _DAY_HOLD


def _day_key(
    supplier: str, contract: str, region: str, day: date
) -> tuple[str, str, str, str]:
    """The month cache's key for the card of one day."""
    return (supplier, contract, region, day.isoformat())


def _signing_day(
    extractor: SupplierExtractor,
    contract: str,
    entry: ConfigEntry | None,
    start: date,
) -> date | None:
    """The day ``entry`` signed ``contract`` on or by, where that day picks
    its signing card: the entry's own contract, a supplier that reads cards by
    day, a day in the signing month ``start``, and a month that has closed,
    since the running month's card is the current one."""
    day = None if entry is None else signing_day_of(entry.data)
    if day is None or entry is None or extractor.fetch_on_day is None:
        return None
    data = entry.data
    if data.get(CONF_SUPPLIER) != extractor.id or data.get(CONF_CONTRACT) != contract:
        return None
    if day.replace(day=1) != start:
        return None
    if start >= dt_util.now().date().replace(day=1):
        return None
    return day


async def _day_row(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    day: date,
    *,
    cached_only: bool,
) -> SupplierSnapshot | None:
    """The card in force on ``day`` as parsed, or None where the month has
    one card, where it is not held under ``cached_only``, or where reading it
    failed, which leaves a failure marker instead of a row. One the refresh
    service asked for again (``MONTH_ROW_RECALLED``) stands until an answer
    is in, as a month's does. Never asked of the card archive, which holds one
    card a month."""
    fetch = extractor.fetch_on_day
    if fetch is None:
        return None
    cache = _monthly_snapshots(hass)
    stamped = _monthly_fetched_at(hass)
    key = _day_key(extractor.id, contract, region, day)

    def settled() -> bool:
        """Whether the day is not to be asked now: answered, or failed lately."""
        return (key in cache and stamped.get(key) != MONTH_ROW_RECALLED) or (
            _failed_lately(hass, key)
        )

    if cached_only or settled():
        return cache.get(key)
    generation = _month_generation(hass, key)
    async with _monthly_lock(hass, key):
        if settled():
            return cache.get(key)
        try:
            row = await fetch(session, contract, region, day)
        except Exception as err:  # the month's card still prices the contract
            _LOGGER.debug(
                "fetch_on_day failed for %s/%s/%s/%s: %s",
                extractor.id,
                contract,
                region,
                key[3],
                err,
            )
            _monthly_failed_fetches(hass)[key] = now = dt_util.utcnow()
            first, last = _failing_days(hass).get(key, (now, now))
            if last - first < _DAY_HOLD <= now - last:
                first = now
            _failing_days(hass)[key] = (first, now)
            return cache.get(key)
        _failing_days(hass).pop(key, None)
        if _month_generation(hass, key) == generation:
            cache[key] = row
            stamped[key] = dt_util.utcnow()
        return row


async def signing_day_card(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    start: date,
    entry: ConfigEntry | None,
    *,
    cached_only: bool = False,
) -> SupplierSnapshot | None:
    """The card ``contract`` was signed on in ``start`` by the day the entry
    signed, resolved for that month as ``month_card`` resolves it, or None:
    no day named, a month with one card, a day not held under
    ``cached_only``, or a read that failed. The caller then reads the month's
    own card (``month_card``), which is all an entry without the day ever
    reads."""
    day = _signing_day(extractor, contract, entry, start)
    if day is None or entry is None:
        return None
    row = await _day_row(
        hass, session, extractor, contract, region, day, cached_only=cached_only
    )
    return None if row is None else _resolve_snapshot(entry, row, delivery_month=start)


def signing_card_failed(
    hass: HomeAssistant,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    start: date,
    entry: ConfigEntry | None,
    *,
    give_up: bool = False,
) -> bool:
    """Whether reading the signing card failed just now: the day's, which the
    month's card then stands in for, or the month's own
    (``month_card_failed``), unless the day's card is held, which prices the
    contract whatever became of the month's. With ``give_up`` a day that has
    failed for ``_DAY_HOLD`` is left to the month's card."""
    day = _signing_day(extractor, contract, entry, start)
    if day is not None:
        key = _day_key(extractor.id, contract, region, day)
        cache = _monthly_snapshots(hass)
        if cache.get(key) is not None:
            return False
        if (
            key not in cache
            and _failed_lately(hass, key)
            and not (give_up and _given_up(hass, key))
        ):
            return True
    return month_card_failed(hass, extractor.id, contract, region, start)


class SignedTerms(NamedTuple):
    """What is known of the prices the entry's contract was signed at."""

    month: date
    """The month whose card it was signed on."""
    first: date
    """The first month billed at them (``_cohort_first_month``). One before
    it was on whatever the household had then, which the entry does not know."""
    held: bool
    """Whether they can be had: False where no signing rate was typed and no
    archive holds the card. A read that failed just now is held to be one that
    will work (``signing_card_not_read``)."""
    lasting: bool
    """Whether they price the later months too, which a card printing no
    formula does not."""

    def bills(self, month: date) -> bool:
        """Whether ``month`` is billed at them rather than on its own card,
        which a new customer signed that month."""
        return (
            month >= self.first and self.held and (self.lasting or month == self.month)
        )


async def signed_terms(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    entry: ConfigEntry,
) -> SignedTerms | None:
    """The terms ``entry``'s contract was signed at, for a caller that holds
    what it priced to a bill; None with no signing month named, or a supplier
    billing everybody the month's card. Reads as ``signing_card_not_read``."""
    signing = _tariff_card_month(entry)
    if signing is None or not holds_signing_card(entry.data.get(CONF_SUPPLIER)):
        return None
    held = lasting = signing >= dt_util.now().date().replace(day=1) or (
        takes_signing_rate(entry.data)
        and any(entry.data.get(key) is not None for key in MANUAL_PER_KWH_KEYS)
    )
    if not held:
        card = await _signing_card(hass, session, extractor, entry, signing)
        lasting = (
            prices_later_months(card)
            if card is not None
            else signing_card_failed(
                hass,
                extractor,
                entry.data[CONF_CONTRACT],
                entry.data.get(CONF_REGION, ""),
                signing,
                entry,
            )
        )
        held = lasting or card is not None
    return SignedTerms(signing, _cohort_first_month(entry, signing), held, lasting)


async def _signing_card(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    entry: ConfigEntry,
    signing: date,
) -> SupplierSnapshot | None:
    """The card ``entry`` was signed on in ``signing``: the day's where it
    names one, else the month's."""
    contract = entry.data[CONF_CONTRACT]
    region = entry.data.get(CONF_REGION, "")
    return await signing_day_card(
        hass, session, extractor, contract, region, signing, entry
    ) or await month_card(hass, session, extractor, contract, region, signing, entry)


async def signing_card_not_read(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    entry: ConfigEntry,
    until: date,
    *,
    give_up: bool = False,
) -> date | None:
    """The month ``entry``'s contract was signed in, where reading its card
    failed just now (``signing_card_failed``), or None, also where nothing
    up to ``until`` bills off that card: a month before the signed formula
    bills from (``_cohort_first_month``), or a supplier ``_cohort_legs``
    reads no signing card for.

    Read as ``_cohort_legs`` reads it, for its energy and credit, the day's
    card where the entry names one and else the month's, with no search for
    a network area it lacks, which bills nothing: after a walk it is a cache
    hit or the failure marker. Every month of the contract is billed off that
    card, or off the card standing in for it until the read works, so a
    caller that keeps what it priced asks again later instead, or with
    ``give_up`` leaves a day that keeps failing to the month's card."""
    signing = _tariff_card_month(entry)
    if (
        signing is None
        or signing >= dt_util.now().date().replace(day=1)
        or until < _cohort_first_month(entry, signing)
        or not holds_signing_card(entry.data.get(CONF_SUPPLIER))
    ):
        return None
    await _signing_card(hass, session, extractor, entry, signing)
    if signing_card_failed(
        hass,
        extractor,
        entry.data[CONF_CONTRACT],
        entry.data.get(CONF_REGION, ""),
        signing,
        entry,
        give_up=give_up,
    ):
        return signing
    return None


def signing_card_cached(
    hass: HomeAssistant,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    start: date,
    entry: ConfigEntry | None,
) -> bool:
    """Whether the cache holds an answer for the signing card's day, where
    the entry names one a day is read for, so a caller that cannot fetch can
    tell a day not yet read from one answered by the month's card."""
    day = _signing_day(extractor, contract, entry, start)
    return day is None or _day_key(
        extractor.id, contract, region, day
    ) in _monthly_snapshots(hass)


def held_signing_day(
    hass: HomeAssistant,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    start: date,
    entry: ConfigEntry | None,
) -> SupplierSnapshot | None:
    """The card of the day the entry signed as the cache holds it, as
    parsed, or None where it names no day or the cache holds no card for
    it."""
    day = _signing_day(extractor, contract, entry, start)
    if day is None:
        return None
    return _monthly_snapshots(hass).get(_day_key(extractor.id, contract, region, day))


def cached_signing_card(
    hass: HomeAssistant,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    start: date,
    entry: ConfigEntry | None,
) -> SupplierSnapshot | None:
    """The signing card as parsed, from the cache alone: the day's card where
    it holds one, else the month's (``cached_month_card``)."""
    held = held_signing_day(hass, extractor, contract, region, start, entry)
    if held is not None:
        return held
    return cached_month_card(hass, extractor.id, contract, region, start)


def billed_signing_card(
    hass: HomeAssistant,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    start: date,
    entry: ConfigEntry,
    current: SupplierSnapshot | None,
) -> SupplierSnapshot | None:
    """The card the terms of a contract signed in ``start`` are read off, as
    parsed: :func:`cached_signing_card`, else ``current`` where no archive has
    one, or ``None`` while the month's may still come."""
    held = cached_signing_card(hass, extractor, contract, region, start, entry)
    if held is not None:
        return held
    today = dt_util.now().date()
    if month_card_cached(
        hass, extractor.id, contract, region, start, entry
    ) or not _month_card_retrievable(
        hass, extractor, contract, region, start, today, entry
    ):
        return current
    return None


def signing_rows_to_store(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    entry: ConfigEntry,
) -> dict[str, dict[str, Any]]:
    """The entry's signing day's row, for the store, keyed by the day.

    A day of a closed month is history, and finding it can mean reading
    several cards, so it is kept until the snapshot schema moves: a row as
    the card was parsed, or a marker where the month had one card, carrying
    the schema it was established under. Nothing for an entry that names no
    day, or a day the cache does not hold.
    """
    extractor = EXTRACTORS.get(supplier)
    day = signing_day_of(entry.data)
    if (
        extractor is None
        or day is None
        or _signing_day(extractor, contract, entry, day.replace(day=1)) is None
    ):
        return {}
    key = _day_key(extractor.id, contract, region, day)
    cache = _monthly_snapshots(hass)
    if key not in cache:
        return {}
    row = cache[key]
    stamp = _monthly_fetched_at(hass).get(key) or dt_util.utcnow()
    if row is not None:
        return {key[3]: _snapshot_to_dict(row, stamp)}
    if stamp == MONTH_ROW_RECALLED:
        # The marker holds no stamp: written, a restart took it for answered.
        return {}
    return {key[3]: {"_absent": True, "_schema_version": _SNAPSHOT_SCHEMA_VERSION}}


def restore_signing_rows(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    rows: dict[str, Any],
) -> int:
    """Seed the cache with stored signing days' rows, returning how many.

    A row the cache already holds is left alone, and a row or marker written
    under another snapshot schema is dropped, so a parser fix reaches it as
    it reaches the month rows. A day of a month that has not closed is
    dropped too: the running month's card is the current one.
    """
    running = dt_util.now().date().replace(day=1)
    cache = _monthly_snapshots(hass)
    stamped = _monthly_fetched_at(hass)
    restored = 0
    for day_id, data in rows.items():
        if not isinstance(day_id, str) or not isinstance(data, dict):
            continue
        try:
            day = date.fromisoformat(day_id)
        except ValueError:
            continue
        key = _day_key(supplier, contract, region, day)
        if key in cache or day.replace(day=1) >= running:
            continue
        if data.get("_absent") is True:
            if data.get("_schema_version") != _SNAPSHOT_SCHEMA_VERSION:
                continue
            cache[key] = None
            stamped[key] = dt_util.utcnow()
            restored += 1
            continue
        try:
            row = _snapshot_from_dict(data)
        except (KeyError, ValueError, TypeError) as err:
            _LOGGER.debug("discarding stored signing card %s: %s", day_id, err)
            continue
        cache[key] = row
        try:
            stamped[key] = datetime.fromisoformat(data["_cached_at"])
        except (KeyError, TypeError, ValueError):
            stamped[key] = dt_util.utcnow()
        restored += 1
    return restored
