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

"""The cross-entry snapshot caches.

Split out of coordinator.py. Holds the shared snapshot / lock / failed-fetch
dicts that let several entries on the same (supplier, contract, region) tuple
share one fetch, the per-month dicts beside them, and the generation counter
both are gated on so a fetch that finishes after its tuple was evicted knows
not to write.

The three jobs this file used to do alongside them have their own modules:
snapshot_codec for the Store and the schema version, snapshot_resolve for the
per-entry VAT and excise-band resolution applied on load, and snapshot_months
for reading a month's card off the card archive."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, NamedTuple

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    BELGIAN_TIME,
    DOMAIN,
)
from .providers._pdf import is_transient_fetch_error, shown_text
from .providers._validity import (
    ahead_in_belgium,
    card_valid_until,
    label_month_end,
    names_other_month,
)
from .providers.base import (
    CardNotReadableError,
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
)

_LOGGER = logging.getLogger(__name__)

# Coordinator probes the supplier on every update tick (UPDATE_INTERVAL_MINUTES);
# SNAPSHOT_REFRESH_HOURS is the fallback TTL for suppliers that have no probe
# path. With a probe, the snapshot stays cached until the probe key changes.
SNAPSHOT_REFRESH_HOURS = 24
SNAPSHOT_STALE_DAYS = 7

# Process-wide snapshot sharing across config entries. Two entries that
# point at the same (supplier, contract, region) share their freshly
# fetched SupplierSnapshot, so we never poll the same PDF twice. Each
# key also has an asyncio.Lock so concurrent first-fetches deduplicate.
_SHARED_SNAPSHOTS_KEY = "snapshot_cache"
_SHARED_LOCKS_KEY = "snapshot_locks"

# Negative cache for fetch failures: when extractor.fetch raises, a
# sibling coordinator on the same (supplier, contract, region) shouldn't
# repeat the same failing network round-trip on the very next tick.
# The stored timestamp is the last failure; siblings skip retrying for
# _SHARED_FAILURE_TTL after that. Long enough to dedupe a tight burst of
# update ticks, short enough that a real recovery is picked up the next
# minute.
_SHARED_FAILED_FETCHES_KEY = "snapshot_failed_fetches"
_SHARED_FAILURE_TTL = timedelta(minutes=5)
# A card that downloaded and could not be read, by the probe key it had. The
# same card fails the same way, so it is not downloaded and parsed again while
# the probe answers that key: a Bolt card takes 42 to 161 s to parse on a
# Raspberry Pi, and the hourly tick spent that on a layout it already knew it
# could not read. Retried after a while all the same, since a refusal can
# depend on the date (a card checked against the month it is for).
_SHARED_UNREADABLE_KEY = "snapshot_unreadable_probe_keys"
_UNREADABLE_RETRY = timedelta(hours=6)

# How long one card fetch may take, parse included. The per-request timeouts
# bound the network, not the parse, so a parse that never returned held the
# tick, and the per-key lock with it, for good. Measured on a Raspberry Pi 4
# under load on 2026-10-08 across every supplier, contract and region: Bolt is
# the slowest by far, 42 to 161 s with a median of 59 s, the next Frank at
# 38 s. Ten minutes leaves that worst case room several times over.
_CARD_FETCH_BUDGET_S = 600

# How long a card already past its ``valid_until`` is reused before the
# supplier is asked again: a supplier publishing the new month's card late
# is checked every tick or so rather than once a day.
_EXPIRED_CARD_TTL = timedelta(hours=1)

# Per-(supplier, contract, region, YYYY-MM) cache of historical snapshots
# the time-correct yearly-cost flow uses to bill each past month at its
# own rate. ``None`` is a negative cache so a probe-less supplier or a
# month outside the supplier's archive horizon doesn't refetch every
# refresh. Written to the entry's store blob under ``monthly_cards`` and
# restored from it on restart (monthly_rows_to_store, restore_monthly_rows).
_MONTHLY_SNAPSHOTS_KEY = "monthly_snapshot_cache"

# Per-(supplier, contract, region, YYYY-MM) timestamp of the last
# transient ``fetch_for_month`` failure. ``_snapshot_for_month``
# deliberately does NOT cache a transient error as a negative result
# (cached None means "no archive for this month"), so without this
# secondary marker every hourly tick would re-attempt every still-
# uncached past month against a flaky CDN. Thirty minutes, not the live
# card's five: long enough that the walks run around one tick (the fill,
# a backfill, a sibling entry on the same tuple) do not each ask again for
# every month that failed, short enough that the next hourly tick does.
_MONTHLY_FAILED_FETCHES_KEY = "monthly_snapshot_failed_fetches"
_MONTHLY_FETCHED_AT_KEY = "monthly_snapshot_fetched_at"
_MONTHLY_ARCHIVE_SKIPPED_KEY = "monthly_snapshot_archive_skipped"
_MONTHLY_FAILURE_TTL = timedelta(minutes=30)
# How long a per-month archive row that can still MOVE is trusted. A card for
# a closed month is immutable once parsed and is cached for the process life;
# everything else is provisional and re-asked on the same clock the live card
# uses. Two rows are provisional: the running month, whose card a supplier can
# republish or correct mid-month, and a cached "no archive here", which for a
# supplier publishing in arrears (Ecopower) only means "not out yet" and turns
# into a real card days later.
_MONTHLY_PROVISIONAL_TTL = timedelta(hours=SNAPSHOT_REFRESH_HOURS)


@dataclass
class _SharedSnapshot:
    snapshot: SupplierSnapshot
    fetched_at: datetime
    # Last probe key seen when this snapshot was fetched. ``None`` for
    # suppliers without a probe path - those fall back to the time-based
    # TTL alone.
    probe_key: str | None = None


class FailedFetch(NamedTuple):
    """The last failed fetch on a key: when, its message, how many in a row,
    and an error of its kind for a sibling that backs off on it."""

    at: datetime
    message: str
    in_a_row: int
    error: Exception


@dataclass(frozen=True)
class SharedFetch:
    """What one trip through the shared-snapshot policy produced.

    Deliberately does not raise. The coordinator wants a failed fetch to leave
    the previous snapshot in place and turn into a Repairs card; a ranking
    sweep wants it to print one row as unreachable and carry on with the next
    contract. Neither is served by an exception unwinding the caller, so the
    exception rides back as a value. It is the object rather than just its
    text, because the coordinator classifies on the type: transient against
    unreadable, and logs the ones it did not expect with their original
    traceback.
    """

    row: _SharedSnapshot | None
    # Which arm answered: shared | local | fetch | backoff | failed. The
    # caller needs it because the arms are not interchangeable: see
    # ``probe_confirmed``.
    source: str
    probe_key: str | None
    # A probe match said the card is current, not merely that the TTL has not
    # expired. Only this is proof the supplier is reachable, which is why the
    # local arm clears a stale error on it and not on a TTL hit.
    probe_confirmed: bool
    error: BaseException | None = None
    error_message: str = ""
    # Consecutive failures on this key, carried on the negative row so a lone
    # transient timeout does not raise a repair issue on its own.
    fail_count: int = 0


def _row_is_fresh(
    row: _SharedSnapshot,
    probe_key: str | None,
    now: datetime,
    ttl: timedelta,
) -> bool:
    """Whether a cached row can be reused without re-fetching.

    One rule for a sibling's row and for the caller's own: a probe key that
    matches proves the supplier has not republished, and without a probe the
    row stands until the TTL runs out. Two copies of this drifted apart once
    already, which is what ``fetch_shared`` exists to prevent.

    Without a probe the card's own ``valid_until`` also counts: a card that
    has expired since it was fetched is asked for again on the next tick, and
    one that was already expired when fetched stands for an hour only. Age
    alone held September's card until mid-afternoon on the 1st while the
    month's cost already read October's. A card that states no date is good
    to the end of the month its title names (``card_valid_until``): most of
    Luminus's cards, Engie's Empty House and every energie.be card print only
    "octobre 2026", and were held on age alone.
    """
    if probe_key is not None:
        key, held, month = (row.probe_key or "").partition(_HELD_IN)
        if held:
            return key == probe_key and month == f"{now.astimezone(BELGIAN_TIME):%Y-%m}"
        return row.probe_key == probe_key
    age = now - row.fetched_at
    valid_until = card_valid_until(
        row.snapshot.valid_until, row.snapshot.publication_label
    )
    if valid_until is not None and valid_until < dt_util.as_local(now).date():
        if dt_util.as_local(row.fetched_at).date() <= valid_until:
            return False
        return age < min(ttl, _EXPIRED_CARD_TTL)
    return age < ttl


def _adopted(
    row: _SharedSnapshot, probe_key: str | None, now: datetime
) -> _SharedSnapshot:
    """The row to keep after adopting ``row``, restamped only if a probe said so.

    A probe match means "checked just now, still current", so the age clock
    restarts and the snapshot_age sensor reads honestly. A TTL match means only
    that the row has not expired yet: restamping there would push the expiry
    out on every tick and the supplier would never be re-fetched at all.
    """
    if probe_key is None:
        return row
    kept = row.probe_key if row.probe_key and _HELD_IN in row.probe_key else probe_key
    return _SharedSnapshot(snapshot=row.snapshot, fetched_at=now, probe_key=kept)


async def fetch_shared(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    *,
    supplier: str,
    local: _SharedSnapshot | None = None,
    local_is_stale: bool = False,
    force: bool = False,
    record_failure: bool = True,
) -> SharedFetch:
    """Resolve one supplier card through the shared cache, probe and lock.

    The whole policy in one place: the cheap probe, a sibling's row, the
    caller's own row, the negative-cache backoff, the per-key lock and the
    fetch. It lives beside the caches it manipulates rather than on the
    coordinator, because the coordinator is not the only thing that needs a
    card any more: a ranking sweep wants the same probe short-circuit, the
    same lock and the same backoff, and a second implementation of them would
    drift from this one the way the two freshness rules already had.

    ``local`` is the caller's own copy, offered as a cache row of equal
    standing and consulted after the shared one. It is what keeps this a
    single policy: without it the coordinator has to keep its own freshness
    rule and run its own probe.

    ``local_is_stale`` says ``local`` was read by an older parser: a card
    the schema gate refused on load and the caller replayed because nothing
    replaced it. It still stands on a probe match, so a card no parser can
    read is not downloaded again while the supplier keeps the same file, but
    it is neither restamped, since the probe says nothing about how old its
    parse is, nor seeded into the shared cache, where a sibling would adopt
    it as a card the running parser read and save it under that schema.

    ``supplier`` is the registry id, passed rather than read off the extractor
    so the cache key is derived in exactly one place: the caller that looked
    the extractor up. Two derivations of this key would not fail loudly: they
    would put the coordinator and the sweep in separate key spaces sharing
    nothing, and the symptom is a cache that simply never hits.

    ``force`` opts out of every adoption shortcut, for the user-facing refresh
    service. Without it a sibling that re-seeded the shared cache between the
    eviction and the next tick would silently satisfy the forced refresh.

    ``record_failure`` decides whether a failure here is written to the shared
    negative cache. It must be False for a read-only caller. A background
    tick's failure is evidence about the supplier, and the row exists so
    siblings back off instead of refiring a broken request; a dialog's failure
    is evidence about that dialog, and letting it write the row makes an
    interactive page cancel a real entry's due download for five minutes and
    inflate the consecutive-failure counter the Repairs card is thresholded on.

    Returns rather than raises; see ``SharedFetch``.
    """
    ttl = timedelta(hours=SNAPSHOT_REFRESH_HOURS)
    now = dt_util.utcnow()
    key = (supplier, contract, region)
    cache = _shared_snapshots(hass)
    failed = _shared_failed_fetches(hass)

    # Cheap probe first. None means the supplier has no probe path or the
    # probe failed; both fall through to the TTL-only flow.
    probe_key: str | None = None
    probe_fn = getattr(extractor, "probe", None)
    if probe_fn is not None:
        try:
            probe_key = await probe_fn(session, contract, region)
        except Exception as err:  # a probe is best-effort
            # Any failure at all, not just ExtractorError and TimeoutError.
            # The probe exists to SKIP work: falling back to the TTL path is
            # always correct, so its failure must never be worse than not
            # having a probe at all. Narrower here, this ran on a background
            # tick where an unexpected error could surface; it now also runs
            # on the compare page, where one would tear down a dialog the
            # user is looking at, and on a sweep, where it would end the
            # sweep at whichever row happened to hit it.
            _LOGGER.debug("probe failed for %s/%s: %s", supplier, contract, err)
            probe_key = None

    confirmed = probe_key is not None

    shared = cache.get(key)
    if not force and shared is not None and _row_is_fresh(shared, probe_key, now, ttl):
        if _holds(shared.snapshot, None if local_is_stale else local):
            assert local is not None
            return SharedFetch(local, "local", probe_key, confirmed)
        row = _adopted(shared, probe_key, now)
        cache[key] = row
        return SharedFetch(row, "shared", probe_key, confirmed)

    if not force and local is not None and _row_is_fresh(local, probe_key, now, ttl):
        if local_is_stale:
            return SharedFetch(local, "local", probe_key, confirmed)
        row = _adopted(local, probe_key, now)
        # Seed the shared cache when this caller is the first to verify a
        # disk-loaded row after a restart, so siblings adopt instead of each
        # re-running its own probe. Re-use the previous probe key when this
        # probe came back empty: probe-less suppliers stay None, and a
        # transiently-failing probe keeps the last known key.
        if cache.get(key) is None:
            cache[key] = _SharedSnapshot(
                snapshot=row.snapshot,
                fetched_at=row.fetched_at,
                probe_key=row.probe_key if probe_key is not None else local.probe_key,
            )
        return SharedFetch(row, "local", probe_key, confirmed)

    # The same card as the one that could not be read, by its probe key: the
    # answer would be the same, so wait for the key to move or the retry.
    unreadable = _shared_unreadable(hass)
    known_bad = unreadable.get(key)
    if (
        not force
        and probe_key is not None
        and known_bad is not None
        and known_bad[0] == probe_key
        and now - known_bad[1] < _UNREADABLE_RETRY
    ):
        return _backed_off(failed.get(key), probe_key, confirmed)

    # Negative cache: a sibling that just failed on this key means back off
    # rather than refire the same broken request. ``force`` bypasses it, or the
    # refresh service silently no-ops when a sibling failed in the window.
    if not force:
        last_fail = failed.get(key)
        if (
            last_fail is not None
            and dt_util.utcnow() - last_fail.at < _SHARED_FAILURE_TTL
        ):
            return _backed_off(last_fail, probe_key, confirmed)

    gen_at_entry = _tuple_generation(hass, key)
    async with _shared_lock(hass, key):
        shared = cache.get(key)
        locked_now = dt_util.utcnow()
        if (
            not force
            and shared is not None
            and _row_is_fresh(shared, probe_key, locked_now, ttl)
        ):
            if _holds(shared.snapshot, None if local_is_stale else local):
                assert local is not None
                return SharedFetch(local, "local", probe_key, confirmed)
            row = _adopted(shared, probe_key, locked_now)
            cache[key] = row
            return SharedFetch(row, "shared", probe_key, confirmed)
        # Re-check the backoff under the lock so the second waiter does not
        # repeat what the first just failed.
        if not force:
            last_fail = failed.get(key)
            if (
                last_fail is not None
                and dt_util.utcnow() - last_fail.at < _SHARED_FAILURE_TTL
            ):
                return _backed_off(last_fail, probe_key, confirmed)
        try:
            budget = asyncio.timeout(_CARD_FETCH_BUDGET_S)
            try:
                async with budget:
                    snap = await extractor.fetch(session, contract, region)
            except TimeoutError as err:
                if not budget.expired():
                    raise
                # Named, since an argless TimeoutError would leave last_error
                # blank; still a TimeoutError, so it reads as transient.
                raise TimeoutError(
                    f"{supplier}: no card within {_CARD_FETCH_BUDGET_S} s"
                ) from err
            # A card put up before its month is not in force yet: the running
            # month's own card stands in where the supplier's archive has it,
            # read outside the budget, which the card online has spent.
            running = (
                await _running_month_card(session, extractor, contract, region)
                if _not_begun(snap)
                else None
            )
            fetched_at = dt_util.utcnow()
            # Under the early card's key held to the running month alone: the
            # key alone would vouch for the stand-in after its month.
            row = (
                _SharedSnapshot(
                    snapshot=snap, fetched_at=fetched_at, probe_key=probe_key
                )
                if running is None
                else _SharedSnapshot(
                    snapshot=running,
                    fetched_at=fetched_at,
                    probe_key=_held_key(probe_key, fetched_at),
                )
            )
            # Do not write the cache if the tuple was evicted mid-fetch (entry
            # removed, or supplier swapped). The row is still useful to the
            # caller for this tick.
            if _tuple_generation(hass, key) == gen_at_entry:
                cache[key] = row
                failed.pop(key, None)
                unreadable.pop(key, None)
            if _holds(row.snapshot, None if local_is_stale else local):
                # Else the card held, which bills today: kept, so a caller
                # holding nothing still reads the early card, and taken by
                # everyone once its month has begun. The supplier answered,
                # so this is the fetch made.
                assert local is not None
                _LOGGER.debug(
                    "%s/%s: %r is not in force yet, keeping %r",
                    supplier,
                    contract,
                    row.snapshot.publication_label,
                    local.snapshot.publication_label,
                )
                return SharedFetch(local, "fetch", probe_key, confirmed)
            return SharedFetch(row, "fetch", probe_key, confirmed)
        except Exception as err:  # handed back as a value
            # Any failure populates the negative cache so siblings back off.
            # The third field counts consecutive failures on this key so a lone
            # transient timeout does not immediately raise a repair issue; it
            # rides the shared row and resets the moment a fetch succeeds.
            prev = failed.get(key)
            fail_count = (prev.in_a_row if prev is not None else 0) + 1
            # Cut where it is kept: a parser's message can quote the card as
            # long as the card makes it, and this one becomes last_error, the
            # warning of every failed tick, the compare page's status and the
            # Repairs card. Every check the taxonomy makes on it reads its
            # start (is_transient_fetch_error, is_missing_card_error), which
            # the cut keeps.
            message = shown_text(str(err))
            if record_failure and _tuple_generation(hass, key) == gen_at_entry:
                # Its kind alone, without the traceback and the card its
                # frames hold.
                kind = next(
                    (
                        known
                        for known in (TimeoutError, CardNotReadableError)
                        if isinstance(err, known)
                    ),
                    ExtractorError,
                )
                failed[key] = FailedFetch(
                    dt_util.utcnow(), message, fail_count, kind(message)
                )
                # Only a card that came back and could not be read: a network
                # failure says nothing about the card behind the key. Nor a
                # card with no text layer, which fails before any parse and
                # whose download is the one that adopts the archive's OCR
                # reading once it lands.
                if (
                    probe_key is not None
                    and not isinstance(err, (TimeoutError, CardNotReadableError))
                    and not is_transient_fetch_error(message)
                ):
                    unreadable[key] = (probe_key, dt_util.utcnow())
            return SharedFetch(
                None, "failed", probe_key, confirmed, err, message, fail_count
            )


def _backed_off(
    last_fail: FailedFetch | None, probe_key: str | None, confirmed: bool
) -> SharedFetch:
    """The answer to an entry held back on a sibling's failure: that failure,
    so it raises the same notice and falls back the same way."""
    if last_fail is None:
        return SharedFetch(None, "backoff", probe_key, confirmed)
    return SharedFetch(
        None,
        "backoff",
        probe_key,
        confirmed,
        last_fail.error,
        last_fail.message,
        last_fail.in_a_row,
    )


_ISO_MONTH_RE = re.compile(r"\s*(\d{4})-(0[1-9]|1[0-2])\s*")


def iso_month(label: str) -> date | None:
    """The first of the month a title like "2026-12" names, or ``None``.
    ``label_month_end`` leaves it alone: Ecopower dates its card by the month
    its index settled, an earlier one than it is used in, so it only says
    which of two such cards is the later one, and that a card has not begun
    (``_not_begun``)."""
    iso = _ISO_MONTH_RE.fullmatch(label)
    return None if iso is None else date(int(iso.group(1)), int(iso.group(2)), 1)


def _not_begun(snapshot: SupplierSnapshot) -> bool:
    """Whether the card is put up before its month began: its title names a
    month after today's in Belgium. EBEM, Dots, Frank and Trevion put their
    next card up on the last day of the month before."""
    label = snapshot.publication_label
    end = label_month_end(label)
    month = iso_month(label) if end is None else end.replace(day=1)
    return month is not None and ahead_in_belgium(month)


# What a stand-in's probe key carries after the probe's answer: the running
# month it holds within, so the early card's key vouches for the running
# month's card until that month is over and no further.
_HELD_IN = "|held in "


def _held_key(probe_key: str | None, now: datetime) -> str | None:
    """The probe key a running month's stand-in is kept under."""
    if probe_key is None:
        return None
    return f"{probe_key}{_HELD_IN}{now.astimezone(BELGIAN_TIME):%Y-%m}"


def _in_force(snapshot: SupplierSnapshot) -> bool:
    """Whether the card bills today: its month has begun and it has not run
    out (``card_valid_until``)."""
    if _not_begun(snapshot):
        return False
    until = card_valid_until(snapshot.valid_until, snapshot.publication_label)
    return until is None or until >= dt_util.now(BELGIAN_TIME).date()


def _holds(row: SupplierSnapshot, local: _SharedSnapshot | None) -> bool:
    """Whether ``local``, the caller's own card, bills today in place of
    ``row``, a card put up before its month."""
    return _not_begun(row) and local is not None and _in_force(local.snapshot)


async def _running_month_card(
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
) -> SupplierSnapshot | None:
    """The running month's own card from the supplier's archive, or None
    where it has none for the month, cannot be reached or answers another
    month's."""
    first = dt_util.now(BELGIAN_TIME).date().replace(day=1)
    fetch_for_month = extractor.month_fetcher(contract, region, first)
    if fetch_for_month is None:
        return None
    try:
        # Bounded as the card online is: it runs under the tuple's lock.
        async with asyncio.timeout(_CARD_FETCH_BUDGET_S):
            card = await fetch_for_month(session, contract, region, first)
    except Exception as err:  # the card online still answers
        _LOGGER.debug("%s card for %s not read: %s", extractor.id, first, err)
        return None
    if card is None or names_other_month(card.publication_label, first):
        return None
    return card


def _shared_unreadable(
    hass: HomeAssistant,
) -> dict[tuple[str, str, str], tuple[str, datetime]]:
    """Per-key probe key of the last card that could not be read, and when."""
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_SHARED_UNREADABLE_KEY, {})  # type: ignore[no-any-return]


def _shared_snapshots(
    hass: HomeAssistant,
) -> dict[tuple[str, str, str], _SharedSnapshot]:
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_SHARED_SNAPSHOTS_KEY, {})  # type: ignore[no-any-return]


def _shared_failed_fetches(
    hass: HomeAssistant,
) -> dict[tuple[str, str, str], FailedFetch]:
    """Per-key recent fetch failures.

    Storing the error message alongside the timestamp lets a sibling
    coordinator that hits the negative-cache short-circuit surface the
    real failure reason in its UpdateFailed instead of an opaque
    'cold start'. ``in_a_row`` counts consecutive failures on the key so
    the coordinator can defer the 'extractor failed' repair issue past a lone
    transient timeout (see _EXTRACTOR_ISSUE_THRESHOLD); it resets whenever a
    fetch succeeds and the row is popped.
    """
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_SHARED_FAILED_FETCHES_KEY, {})  # type: ignore[no-any-return]


def failure_since(
    hass: HomeAssistant, key: tuple[str, str, str], row: _SharedSnapshot
) -> str | None:
    """The message of the failed fetch on ``key`` that came after ``row`` was
    fetched, or last restamped on a probe match, or None.

    A fetch that succeeds forgets the failure (``fetch_shared``), so a row
    older than it is one nothing has vouched for since: a TTL match on it
    says the row has not expired, not that the failure is over.
    """
    failed = _shared_failed_fetches(hass).get(key)
    return (
        failed.message if failed is not None and failed.at >= row.fetched_at else None
    )


def evict_shared_caches(
    hass: HomeAssistant, key: tuple[str, str, str], extractor_id: str
) -> None:
    """Drop every shared-cache entry pinned to the given supplier tuple.

    Called from ``async_unload_entry`` once the unloaded entry's
    (supplier, contract, region) is no longer referenced by any other
    loaded entry. Without this, removing the last entry on a given
    tuple leaks the snapshot, the per-month archive cache, the
    failed-fetch marker, and the asyncio.Lock into ``hass.data`` for
    the lifetime of the HA process.
    """
    # Bump the generation counter first so any in-flight cache
    # writer that resumes after this eviction can detect the change
    # and skip its write (the bucket row is gone, so a write would
    # re-create an orphaned row pointing at evicted-tuple data). A
    # month row's writer compares this tuple-level counter too, which
    # also covers a month whose first fetch is in flight and so has no
    # row to bump yet.
    _bump_tuple_generation(hass, key)
    _shared_snapshots(hass).pop(key, None)
    _shared_failed_fetches(hass).pop(key, None)
    _shared_unreadable(hass).pop(key, None)
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    locks: dict[tuple[str, str, str], asyncio.Lock] = bucket.setdefault(
        _SHARED_LOCKS_KEY, {}
    )
    # Only drop the lock when it isn't currently held. If a coroutine
    # is mid-fetch (held lock) and a future entry on the same tuple
    # acquired a fresh lock through ``_shared_lock``, the dedup
    # property would silently break and both coroutines would fan out
    # the same network call. Leaving a locked lock in place defers
    # cleanup to the next eviction; the alternative (cancelling the
    # in-flight fetch) is more invasive than the leak it would
    # prevent.
    held = locks.get(key)
    if held is not None and not held.locked():
        locks.pop(key, None)
    monthly_locks: dict[tuple[str, str, str, str], asyncio.Lock] = bucket.setdefault(
        _MONTHLY_LOCKS_KEY, {}
    )
    for k in _drop_monthly_rows(hass, key, extractor_id):
        held_m = monthly_locks.get(k)
        if held_m is not None and not held_m.locked():
            monthly_locks.pop(k, None)


def _drop_monthly_rows(
    hass: HomeAssistant, key: tuple[str, str, str], extractor_id: str
) -> list[tuple[str, str, str, str]]:
    """Drop every per-month archive row pinned to one supplier tuple, and the
    marker of every month whose read failed.

    Returns the keys removed so a caller can clean up alongside them: on
    unload, the eviction of an entry's tuple.
    """
    monthly = _monthly_snapshots(hass)
    monthly_failed = _monthly_failed_fetches(hass)
    monthly_stamped = _monthly_fetched_at(hass)
    stale = [
        k
        for k in {*monthly, *monthly_failed}
        if k[:3] == (extractor_id, key[1], key[2])
    ]
    skipped = _monthly_archive_skipped(hass)
    for k in stale:
        monthly.pop(k, None)
        monthly_failed.pop(k, None)
        monthly_stamped.pop(k, None)
        skipped.pop(k, None)
    return stale


# The stamp of a row the refresh service asked for again (``_month_row``).
MONTH_ROW_RECALLED = datetime.fromtimestamp(0, UTC)


def recall_monthly_rows(
    hass: HomeAssistant, key: tuple[str, str, str]
) -> list[tuple[str, str, str, str]]:
    """Have every per-month row of one supplier tuple asked for again, for the
    refresh service: a closed month's card has no TTL, so nothing else would.

    Each keeps billing its month until the answer is in. Dropped at once, a
    refresh pressed with the network down billed the whole year on today's
    card, 1.946 EUR for 1.554 on an Engie Easy Variable year, and the store
    saved beside it had nothing for a restart to bring back. All but a "no
    card" given before its month was over, which says nothing of the closed
    month: under this stamp it passed for an answer about it once the month
    had turned.
    """
    failed = _monthly_failed_fetches(hass)
    for k in [k for k in failed if k[:3] == key]:
        del failed[k]
    cache = _monthly_snapshots(hass)
    stamped = _monthly_fetched_at(hass)
    held = [k for k in cache if k[:3] == key]
    for k in held:
        at = stamped.get(k)
        # A signing day's row, "2026-11-05", answers for that day.
        if (
            cache[k] is None
            and len(k[3]) == len("2026-11")
            and at not in (None, MONTH_ROW_RECALLED)
            and f"{dt_util.as_local(at):%Y-%m}" <= k[3]
        ):
            del cache[k], stamped[k]
        else:
            stamped[k] = MONTH_ROW_RECALLED
    return held


def _shared_lock(hass: HomeAssistant, key: tuple[str, str, str]) -> asyncio.Lock:
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    locks: dict[tuple[str, str, str], asyncio.Lock] = bucket.setdefault(
        _SHARED_LOCKS_KEY, {}
    )
    if key not in locks:
        locks[key] = asyncio.Lock()
    return locks[key]


def _monthly_snapshots(
    hass: HomeAssistant,
) -> dict[tuple[str, str, str, str], SupplierSnapshot | None]:
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_MONTHLY_SNAPSHOTS_KEY, {})  # type: ignore[no-any-return]


def cached_month_card(
    hass: HomeAssistant, supplier: str, contract: str, region: str, year_month: date
) -> SupplierSnapshot | None:
    """The archived card the cache holds for that month, without fetching;
    None when the month was never resolved or resolved to nothing."""
    return _monthly_snapshots(hass).get(
        _month_key(supplier, contract, region, year_month)
    )


def _month_held(
    hass: HomeAssistant, supplier: str, contract: str, region: str, year_month: date
) -> tuple[bool, SupplierSnapshot | None]:
    """Whether the month cache holds an answer for this month, and the
    answer: what ``_with_nearest_area`` reads around a short card."""
    key = _month_key(supplier, contract, region, year_month)
    cache = _monthly_snapshots(hass)
    return key in cache, cache.get(key)


def _month_key(
    supplier: str, contract: str, region: str, year_month: date
) -> tuple[str, str, str, str]:
    """The month cache's key for one contract's card."""
    return (supplier, contract, region, f"{year_month.year:04d}-{year_month.month:02d}")


def _monthly_fetched_at(
    hass: HomeAssistant,
) -> dict[tuple[str, str, str, str], datetime]:
    """Per-(supplier, contract, region, YYYY-MM) time the row was cached.

    Only read for a provisional row; a closed month's card never expires, so
    its timestamp is written and then ignored.
    """
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_MONTHLY_FETCHED_AT_KEY, {})  # type: ignore[no-any-return]


def _month_row_is_provisional(
    snap: SupplierSnapshot | None, year_month: date, today: date
) -> bool:
    """Whether a cached row for ``year_month`` can still change.

    A parsed card for a month that has closed is a historical fact and stays
    cached. A row for the running month is not: the supplier can republish or
    correct it, and this repo already treats that as normal. A cached ``None``
    is not either, whatever the month: it means the archive had nothing at the
    moment it was asked, which for a supplier publishing in arrears is a
    statement about the calendar rather than about the month. Nor is a row the
    extractor itself flagged ``provisional``: Eneco settles a month on the
    index printed on the NEXT card, and a month fetched before that card is
    out still carries the printed estimate.
    """
    return (
        snap is None
        or snap.provisional
        or (year_month.year, year_month.month) >= (today.year, today.month)
    )


def _asked_while_it_ran(
    stamped: datetime | None, year_month: date, today: date
) -> bool:
    """Whether a cached row of a month that has since closed was asked for
    while that month was still running.

    A provisional row of that kind answers a question about the running
    month, not the closed one: "no card can be addressed by date yet" (Bolt's
    variable folder, TotalEnergies, Ecofix), or the estimate a month-indexed
    card printed. Kept on its TTL it outlived the 1st by up to a day, and with
    the live card moved on the closed month was billed on the new month's
    card: 0,0487 EUR/kWh over on a Bolt Variable September for most of 1
    October, and for good wherever a backfill ran meanwhile, while the
    archive, which held the month, was never asked. A row the refresh service
    asked for again no longer says when it was asked before, and the service
    drops a "no card" of that kind itself (``recall_monthly_rows``).
    """
    if (
        stamped is None
        or stamped == MONTH_ROW_RECALLED
        or (year_month.year, year_month.month) >= (today.year, today.month)
    ):
        return False
    after = date(
        year_month.year + (year_month.month == 12), year_month.month % 12 + 1, 1
    )
    return dt_util.as_local(stamped).date() < after


def _belgian_close(stamped: datetime | None, year_month: date) -> datetime | None:
    """When the month is over in Belgium, for a row asked once Home
    Assistant's day said its month was over but before it was over in
    Belgium, else None.

    East of Belgium Home Assistant's month turns first: in Tokyo November is
    over at 16:00 on the 30th in Belgium, and a row asked then was kept for
    good, while EnergyVision can upload November's card again that evening.
    Such a row is asked again as an open month until that moment, and once
    more after it. Where both turn together, or Belgium's first, nothing
    changes.
    """
    after = date(
        year_month.year + (year_month.month == 12), year_month.month % 12 + 1, 1
    )
    close = datetime.combine(after, time(), BELGIAN_TIME)
    local = datetime.combine(after, time(), dt_util.get_default_time_zone())
    return close if stamped is not None and local <= stamped < close else None


def next_card_not_out(
    hass: HomeAssistant, key: tuple[str, str, str], year_month: date
) -> bool:
    """Whether the live card held for ``key`` is dated before the month that
    follows ``year_month``, while that month runs. A card indexed on its
    delivery quarter (Bolt) reads both as quarters: its months settle on the
    card of the quarter after, which an entry with a day-ahead source then
    bills on its months' own indices instead (``month_registers``).

    A supplier settling a month in place reads the next card off its live
    address (``SupplierExtractor.settle_month``), a download and a parse on
    every provisional re-ask: 10 to 13 s of CPU on a Raspberry Pi for
    TotalEnergies' layout read and about 38 s for a Bolt variable card,
    reachable inside setup through the cohort lookup. The card the
    coordinator holds already says when that answer would be "not out yet".
    """
    row = _shared_snapshots(hass).get(key)
    if row is None:
        return False
    span = 3 if getattr(row.snapshot.energy, "quarter_indexed", False) else 1
    after = (year_month.month - 1) // span * span + span
    following = date(year_month.year + after // 12, after % 12 + 1, 1)
    running = dt_util.now().date()
    ahead = (running.year - following.year) * 12 + running.month - following.month
    if not 0 <= ahead < span:
        return False
    ends = card_valid_until(row.snapshot.valid_until, row.snapshot.publication_label)
    return ends is not None and ends < following


def _monthly_archive_skipped(
    hass: HomeAssistant,
) -> dict[tuple[str, str, str, str], bool]:
    """Month rows last answered without the project's archive, each with whether
    the card or the "no card" it holds is one the archive had given before.

    The cache is shared by every entry on a tuple, and whether the archive may
    be asked is each entry's own choice. What an entry that switched it off
    found, a card included, says nothing about what the archive holds, so an
    entry that may ask it asks again: rather than bill that month on its
    current card, miss the correction it was asked to look for, or go without
    the campaign Luminus leaves out of its own archive. A "no card" of the
    archive's own stands for that entry until it has its answer, and a card of
    the archive's stays for one that may not ask it (``_month_row``).
    """
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_MONTHLY_ARCHIVE_SKIPPED_KEY, {})  # type: ignore[no-any-return]


def _monthly_failed_fetches(
    hass: HomeAssistant,
) -> dict[tuple[str, str, str, str], datetime]:
    """Per-(supplier, contract, region, YYYY-MM) timestamp of the last
    transient ``fetch_for_month`` failure."""
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    return bucket.setdefault(_MONTHLY_FAILED_FETCHES_KEY, {})  # type: ignore[no-any-return]


_MONTHLY_LOCKS_KEY = "monthly_snapshot_locks"

# Generation counter bumped by evict_shared_caches when a tuple's
# rows are dropped. Cache writers that may have been awaiting at the
# moment of eviction (held lock, mid-fetch) check the counter on
# resume and skip the write if it has advanced. Without this guard a
# slow fetcher would re-create an orphaned cache row that future
# entries on the same tuple could read as stale data.
_TUPLE_GENERATIONS_KEY = "tuple_generations"


def _tuple_generation(hass: HomeAssistant, key: tuple[str, ...]) -> int:
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    gens: dict[tuple[str, ...], int] = bucket.setdefault(_TUPLE_GENERATIONS_KEY, {})
    return gens.get(key, 0)


def _bump_tuple_generation(hass: HomeAssistant, key: tuple[str, ...]) -> None:
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    gens: dict[tuple[str, ...], int] = bucket.setdefault(_TUPLE_GENERATIONS_KEY, {})
    gens[key] = gens.get(key, 0) + 1


def _month_generation(
    hass: HomeAssistant, key: tuple[str, str, str, str]
) -> tuple[int, int]:
    """What a month row's writer compares across its fetch: the tuple's
    generation, which eviction bumps whether or not the month has a row
    yet, and the row's own, which the refresh service bumps."""
    return _tuple_generation(hass, key[:3]), _tuple_generation(hass, key)


def _monthly_lock(hass: HomeAssistant, key: tuple[str, str, str, str]) -> asyncio.Lock:
    """Per-(supplier, contract, region, YYYY-MM) lock used to dedupe
    concurrent fetch_for_month calls. Without it, two coordinators on
    the same supplier tuple racing on first YTD evaluation each fan
    out 12 monthly fetches before either populates _monthly_snapshots."""
    bucket: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    locks: dict[tuple[str, str, str, str], asyncio.Lock] = bucket.setdefault(
        _MONTHLY_LOCKS_KEY, {}
    )
    if key not in locks:
        locks[key] = asyncio.Lock()
    return locks[key]
