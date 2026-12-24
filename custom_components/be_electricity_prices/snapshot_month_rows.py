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

"""The month cache's rows an entry keeps on disk.

A closed month's card is a historical fact, so the rows ``snapshot_months``
caches in memory are written to the entry's store blob under
``monthly_cards`` (``coordinator_persist``) and seeded back on setup, which
spares every restart a download and a parse per elapsed month.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import date, datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .snapshot_codec import (
    _SNAPSHOT_SCHEMA_VERSION,
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from .snapshot_store import (
    MONTH_ROW_RECALLED,
    _asked_while_it_ran,
    _monthly_archive_skipped,
    _monthly_fetched_at,
    _monthly_snapshots,
)

_LOGGER = logging.getLogger(__name__)


def monthly_rows_to_store(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    months: Sequence[date],
) -> dict[str, dict[str, Any]]:
    """Serialise this contract's SETTLED per-month archive rows for the Store.

    The per-month cache lives in memory, so every Home Assistant restart used
    to re-fetch one archived card per elapsed month. That is one PDF apiece,
    about 25 s each for Frank Energie on a Raspberry Pi, and it is what issue
    #88 spent its bootstrap budget on. A closed month's card is a historical
    fact, so writing it to disk retires that cost for good rather than merely
    moving it off the setup path.

    The running month's card is never written: it can still be corrected,
    and it is asked for again on every read anyway. A closed month's row
    that is still provisional, waiting on the index the next card prints or
    parsed by the archive under the schema before the running one, is
    written marked ``_provisional`` and restored as provisional, so it is
    asked again on its TTL exactly as in memory and never served as settled.
    Left out, a restart in the day after a schema bump had no card for those
    months, and its first tick, which reads the meters but may not fetch,
    billed them on the current card until the fill landed.

    A CLOSED month that came back with no card is written too, as a marker
    carrying the instant it was asked. Establishing that costs the same
    download and parse as a card does: Frank Energie publishes nothing for
    March 2026 and spends 24 s saying so, and dropping the marker made every
    restart pay it again, for ever. It is not a permanent answer: a supplier
    publishing in arrears turns "not out yet" into a real card days later, so
    the month is asked again a day after it, as in memory.

    ``months`` bounds the write to the calendar year so far plus the signing
    month, so a blob does not accumulate every month an entry has ever
    walked (about 5 KB per row).
    """
    today = dt_util.now().date()
    running = (today.year, today.month)
    cache = _monthly_snapshots(hass)
    stamped = _monthly_fetched_at(hass)
    out: dict[str, dict[str, Any]] = {}
    for month in months:
        month_id = f"{month.year:04d}-{month.month:02d}"
        cache_key = (supplier, contract, region, month_id)
        if cache_key not in cache:
            continue
        snap = cache[cache_key]
        stamp = stamped.get(cache_key)
        if snap is None:
            # Written on its stamp alone, so a marker with no stamp, which
            # nothing writes today, is skipped rather than restored as
            # ageless. Never for the running month: that one is re-asked on
            # every tick anyway, and nor once that month has closed, since
            # it is asked again on the first read after the close.
            if (
                stamp is None
                or (month.year, month.month) >= running
                or _asked_while_it_ran(stamp, month, today)
            ):
                continue
            out[month_id] = {
                "_cached_at": stamp.isoformat(),
                "_absent": True,
                "_schema_version": _SNAPSHOT_SCHEMA_VERSION,
            }
        elif (month.year, month.month) >= running:
            continue
        elif snap.provisional and (
            stamp is None or _asked_while_it_ran(stamp, month, today)
        ):
            # Like the marker above: a row asked while its month ran answers
            # for the running month and is asked again once it has closed. One
            # the refresh action has asked again keeps billing its month until
            # the answer is in, over a restart too.
            continue
        else:
            out[month_id] = _snapshot_to_dict(snap, stamp or dt_util.utcnow())
            if snap.provisional:
                out[month_id]["_provisional"] = True
        skipped = _monthly_archive_skipped(hass).get(cache_key)
        if skipped is False or (skipped and snap is not None):
            # Last asked for without the archive, which an entry restoring
            # this row may be allowed to ask. A "no card" the archive had
            # given before is one like any other, asked again in a day, while
            # a card it gave stays for an entry that may not ask it.
            out[month_id]["_archive_skipped"] = True
            out[month_id]["_archive_gave"] = skipped
    return out


def restore_monthly_rows(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    rows: dict[str, Any],
) -> int:
    """Seed the per-month archive cache from a stored blob, returning the
    number of months restored.

    A card already in the cache stays unless the one stored was read later:
    the entries of one contract share the cache and each stores it, and the
    first to load may have saved before a card was corrected. A row that no
    longer parses, or that was written under an older snapshot schema, is
    dropped rather than migrated, the same healing gate the live snapshot
    uses, so a parser fix reaches these months as soon as
    ``_SNAPSHOT_SCHEMA_VERSION`` moves, and so is a marker for a month that had
    no card, which such a fix can find. And a row for what is now the running
    month is dropped too: the file may be older than the clock is, and the
    running month's card must be re-asked whatever the disk says. A row
    written as provisional comes back provisional, with the time it was
    cached, so the month cache asks for it again on its TTL. A marker does the
    same, however old: dropped, the month counted as never asked, and an entry
    restarted while its supplier or the archive was away went without the
    welcome credit until they answered.
    """
    today = dt_util.now().date()
    cache = _monthly_snapshots(hass)
    stamped = _monthly_fetched_at(hass)
    restored = 0
    for month_id, data in rows.items():
        if not isinstance(month_id, str) or not isinstance(data, dict):
            continue
        try:
            month = date(int(month_id[:4]), int(month_id[5:7]), 1)
        except ValueError:
            continue
        cache_key = (supplier, contract, region, month_id)
        stamp: datetime | None = None
        with suppress(KeyError, TypeError, ValueError):
            stamp = datetime.fromisoformat(data["_cached_at"])
        if data.get("_absent"):
            if cache_key in cache or stamp is None:
                continue
            # An updated extractor may be able to find a previously missing card.
            if data.get("_schema_version") != _SNAPSHOT_SCHEMA_VERSION:
                continue
            if _asked_while_it_ran(stamp, month, today):
                continue
            if (month.year, month.month) >= (today.year, today.month):
                # A marker for the running month is never written, but a blob
                # written before midnight on the 1st carries one for what has
                # since become the running month.
                continue
            cache[cache_key] = None
            stamped[cache_key] = stamp
        else:
            held_at = stamped.get(cache_key)
            if cache.get(cache_key) is not None and (
                stamp is None
                or held_at is None
                or held_at == MONTH_ROW_RECALLED
                or stamp <= held_at
            ):
                continue
            try:
                snap = _snapshot_from_dict(data)
            except (KeyError, ValueError, TypeError) as err:
                _LOGGER.debug("discarding stored archive row %s: %s", month_id, err)
                continue
            if (month.year, month.month) >= (today.year, today.month):
                continue
            if data.get("_provisional") is True:
                snap = replace(snap, provisional=True)
            cache[cache_key] = snap
            stamped[cache_key] = stamp or dt_util.utcnow()
        if data.get("_archive_skipped") is True:
            gave = data.get("_archive_gave") is True
            _monthly_archive_skipped(hass)[cache_key] = gave
        else:
            _monthly_archive_skipped(hass).pop(cache_key, None)
        restored += 1
    return restored
