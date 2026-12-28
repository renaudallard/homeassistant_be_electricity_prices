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

"""One month's card: reading it, storing it, and serving it back.

The shared cache in ``snapshot_store`` holds today's card per supplier tuple.
This module holds the other axis: a card as it stood in a given month.
Backfill and the year-to-date cost walk months, so these rows outnumber the
live ones by an order of magnitude, and they persist in the entry's own
store blob under ``monthly_cards`` (``coordinator_persist``).

For a closed month the repository's card archive is asked first: one small
JSON against a PDF download and a parse from the supplier. The supplier's
own ``fetch_for_month`` answers for the running month and for what the
archive does not hold, and settles a month the archive only caught while
it ran on a card indexed on that month (``_snapshot_for_month``).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import partial
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CARD_ARCHIVE_FIRST_MONTH,
    CARD_ARCHIVE_MAX_ROW_BYTES,
    CARD_ARCHIVE_URL,
    CONF_CARD_ARCHIVE,
    CONF_DSO,
    CONF_SOLAR_REGIME,
    DEFAULT_CARD_ARCHIVE,
    SOLAR_REGIME_COMPENSATION,
    SUPPLIER_CUSTOM,
)
from .providers import after_last_card, withdrawn_on
from .providers._pdf import fetch_text, is_transient_fetch_error
from .providers._settle import (
    has_unsettled_index,
    indexed_energy,
    is_settled,
    with_settled_legs,
)
from .providers._validity import names_earlier_month, names_other_month
from .providers.base import (
    ArchivedSnapshotFetcher,
    ExtractorError,
    MonthSettler,
    SupplierExtractor,
    SupplierSnapshot,
)
from .snapshot_areas import (
    _search_end,
    _short_of,
    _with_held_prosumer,
    _with_nearest_area,
)
from .snapshot_codec import (
    _SNAPSHOT_SCHEMA_VERSION,
    _archived_snapshot_from_dict,
)
from .snapshot_feed_in import reference_failed, stand_in_for_month
from .snapshot_resolve import _resolve_snapshot
from .snapshot_store import (
    _MONTHLY_FAILURE_TTL,
    _MONTHLY_PROVISIONAL_TTL,
    ARCHIVE,
    HELD,
    MONTH_ROW_RECALLED,
    OLDER,
    SUPPLIER,
    RowSource,
    _asked_while_it_ran,
    _belgian_close,
    _month_generation,
    _month_held,
    _month_key,
    _month_row_is_provisional,
    _monthly_failed_fetches,
    _monthly_fetched_at,
    _monthly_lock,
    _monthly_snapshots,
    _monthly_sources,
    next_card_not_out,
)
from .spot_stats import _injection_on_month_mean

_LOGGER = logging.getLogger(__name__)


def archived_months_present(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    months: Sequence[date],
) -> set[tuple[int, int]]:
    """Which of ``months`` this contract has a REAL archived card for.

    Read-only over the cache ``_snapshot_for_month`` already fills, so it costs
    nothing beyond the walk that has happened anyway.

    The distinction matters because ``fetch_for_month is not None`` is a
    property of the SUPPLIER, not of the contract or the month, and seventeen
    candidate contracts pass it and then have no month-addressable card:
    Bolt's whole variable folder returns None before any I/O because its cards
    carry a version suffix rather than a date, and the year-to-date path
    silently substitutes the current card for every past month. That reads as
    a real figure and is 8,5% to 23,3% out - against a row-to-row gap of about
    16 EUR, enough to move a row several places in a column the user can sort,
    with nothing on screen to tell the two kinds of row apart.

    A month is present only when the cache holds an actual snapshot for it.
    A cached ``None`` is the proxy case and is deliberately not counted,
    except after a withdrawn product's last card (``after_last_card``), which
    bills every later month for good: no card is ever held for one, and
    counting it out took the year-to-date figure off every candidate the
    comparison holds to that contract's months."""
    cache = _monthly_snapshots(hass)
    out: set[tuple[int, int]] = set()
    for month in months:
        key = (supplier, contract, region, f"{month.year:04d}-{month.month:02d}")
        if cache.get(key) is not None or after_last_card(supplier, contract, month):
            out.add((month.year, month.month))
    return out


def _row_read_by_ocr(row: dict[str, Any]) -> bool:
    """Whether any document this row read had to be read off its pixels.

    The archive marks the SOURCE, not the row: ``ocr`` sits beside the pdf
    digest it describes, so a row that reads a readable card and an unreadable
    one says which was which. This is the row-level question the Repairs card
    asks, answered by looking.
    """
    sources = row.get("_sources")
    if not isinstance(sources, list):
        return False
    return any(isinstance(source, dict) and source.get("ocr") for source in sources)


@dataclass(frozen=True)
class ArchivedCard:
    """One month's row off the repository's card archive.

    ``read_by_ocr`` says the card that month carried no text layer and the
    archive walk read it off its pixels. It rides beside the snapshot because
    the figures are the same shape either way and only the user needs to know
    the difference.

    Read off the sources rather than a mark on the row, because the fact
    belongs to a document: a row can read two, and only one of them need be
    the unreadable one (137 of the archive's rows read two cards). The row
    once carried its own derived copy as ``_ocr``; nothing kept it in step
    with the sources, and it is gone.
    """

    snapshot: SupplierSnapshot
    read_by_ocr: bool
    # The row is the card as the daily walk caught it while it was current
    # (``_via: live``), rather than what the supplier's own archive answered
    # for the month once it had closed (``_via: archive``). For most cards the
    # two are the same document. For one indexed on its own month they are
    # not: see ``_awaits_settlement``.
    captured_live: bool = False
    parsed_before: bool = False  # under an older schema than the running one
    # The schema the row was parsed under, which an entry holding the row as
    # its own card saves it under, so that a restart asks the archive again.
    schema_version: int = _SNAPSHOT_SCHEMA_VERSION
    # The last day the archive read anything new in the row, its source texts
    # included, ISO: the supplier served this edition of the card then, and may
    # have before.
    seen_on: str = ""


def _settles_after_its_month(snap: SupplierSnapshot) -> bool:
    """Whether a card's figures for its own month are an estimate the month
    itself settles.

    A leg indexed on the delivery month's mean cannot print that mean while
    the month runs, so the card prints last month's and the supplier invoices
    the month on its own once it is known: Eneco and EBEM name it on the next
    card, Trevion prints both of its indices there, and Mega's next card states
    the figures it billed "pour le mois de" the one before. Bolt's variable
    cards are the same on the quarter, whose indices the next quarter's card
    prints. The parser marks each such leg. It is not the whole test at
    runtime: a supplier whose month lookup answers with the same card has
    nothing to settle, which is what ``SupplierExtractor.settles_on_next_card``
    says.
    """
    return indexed_energy(snap.energy) or _injection_on_month_mean(snap)


def _awaits_settlement(archived: ArchivedCard) -> bool:
    """Whether an archive row for a closed month still carries the estimate.

    A row caught live on a month-indexed card holds what the card printed
    while the month ran. The archive keeps it as the month's card, which it
    is, but the month did not bill at it: from September 2026 every closed
    month is such a row until the daily walk has asked the supplier's own
    archive for it again, and served as settled it billed a keyless Eneco,
    EBEM or Mega September 9 to 10 EUR under what was invoiced, for good.
    So does an unsettled older-schema row the archive could not re-read:
    Eneco Fix's August 2026 feed-in billed 6,38 c/kWh, not the 8,06 settled.
    """
    snap = archived.snapshot
    stale = archived.parsed_before and not is_settled(snap)
    return (archived.captured_live or stale) and _settles_after_its_month(snap)


async def _settled_by_supplier(
    session: aiohttp.ClientSession,
    fetch_for_month: ArchivedSnapshotFetcher,
    contract: str,
    region: str,
    year_month: date,
    archived: SupplierSnapshot,
) -> SupplierSnapshot:
    """The month as the supplier settled it, or the archive row meanwhile.

    The supplier's own path is what settles a month on the card after it, so
    it is asked. A settled answer replaces the row. An answer still waiting on
    that card, or a failure to ask, keeps the row but marks it provisional, so
    it bills now, is asked again on the provisional TTL and is never stored
    as settled. So does no card for the month while the month after it runs:
    on the 1st a site can still show the month just closed as the running one,
    which Mega's lookup answers None to, and the estimate filed as settled
    then billed the month for good. Later the supplier has nothing better to
    offer, and the row stands as it is.
    """
    try:
        own = await fetch_for_month(session, contract, region, year_month)
    except Exception as err:  # the archive row still bills the month
        _LOGGER.debug(
            "settling %s/%s/%04d-%02d failed: %s",
            contract,
            region,
            year_month.year,
            year_month.month,
            err,
        )
        return replace(archived, provisional=True)
    if own is None:
        today = dt_util.now().date()
        since = (today.year - year_month.year) * 12 + today.month - year_month.month
        return archived if since > 1 else replace(archived, provisional=True)
    if own.provisional:
        return replace(archived, provisional=True)
    return own


async def _settled_in_place(
    session: aiohttp.ClientSession,
    settle: MonthSettler,
    contract: str,
    region: str,
    year_month: date,
    held: SupplierSnapshot,
) -> SupplierSnapshot:
    """``held`` re-priced in place on its month's index (``settle``), or
    ``held`` provisional when that cannot be had yet or failed, so it bills
    now and is asked again. Whatever made ``held`` provisional still holds."""
    try:
        settled = await settle(
            session, contract, region, year_month, replace(held, provisional=False)
        )
    except Exception as err:  # the held card still bills the month
        _LOGGER.debug(
            "settling %s/%s/%04d-%02d in place failed: %s",
            contract,
            region,
            year_month.year,
            year_month.month,
            err,
        )
        return replace(held, provisional=True)
    return replace(settled, provisional=settled.provisional or held.provisional)


async def _archived_card_from_github(
    session: aiohttp.ClientSession,
    supplier: str,
    contract: str,
    region: str,
    year_month: date,
) -> ArchivedCard | None:
    """The card the repository's own archive holds for this month, or None.

    ``archive_cards.yml`` stores what every extractor parsed, daily, in
    the ``be_price_cards`` repository (``scripts/archive_cards.py``), and
    mirrors the supplier archives into it, so a closed month is one small
    JSON there against a PDF download and a parse from the supplier: that is
    why the month cache asks here first. The row was parsed by the extractor
    of its day and re-parsed by the daily walk the day after a parser change,
    so it is read at the degraded schema floor, the page-image replay's
    position: for a past month a row parsed under an older schema beats the
    current card as a proxy, and the supplier's own archive still answers for
    a month the project's archive does not hold.

    None on a 404, which is a month the archive predates, a contract it does
    not cover or a row never written, on a row that no longer decodes or
    holds a figure that is not a finite number of its unit's size, and on a
    live row whose card names another month. A transient failure propagates
    so the caller's negative cache treats it like a supplier archive blip and
    asks again later.
    """
    url = (
        f"{CARD_ARCHIVE_URL}/{supplier}/{contract}/{region}/"
        f"{year_month.year:04d}-{year_month.month:02d}.json"
    )
    try:
        body = await fetch_text(session, url, limit=CARD_ARCHIVE_MAX_ROW_BYTES)
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
        return None
    try:
        row = json.loads(body)
        snapshot = _archived_snapshot_from_dict(row)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as err:
        # RecursionError: a row nested deeper than the JSON decoder's stack,
        # which is no ValueError and stopped the walk back to an older row. Nor
        # is OverflowError, an endless wait in months.
        _LOGGER.debug("card archive row %s does not decode: %s", url, err)
        return None
    # A live row is filed under the month its card names, so one naming
    # another was written over (issue #156): the month is asked elsewhere.
    # Not a card with no end date naming an earlier month, which the archive
    # files under each month it was seen in force in as well.
    if (
        row.get("_via", "live") == "live"
        and names_other_month(snapshot.publication_label, year_month)
        and not (
            snapshot.valid_until is None
            and names_earlier_month(snapshot.publication_label, year_month)
        )
    ):
        return None
    stamped = row.get("_schema_version", 1)
    parsed_before = stamped < _SNAPSHOT_SCHEMA_VERSION
    if parsed_before:
        # Parsed before the running parser, and re-parsed on the archive's next
        # run. Good enough to bill until then, not to keep: cached as settled
        # it was persisted under the running schema and served from disk for
        # good, so a fix that reached the archive never reached the entry. A
        # provisional row is re-asked daily and stored only as provisional.
        snapshot = replace(snapshot, provisional=True)
    return ArchivedCard(
        snapshot=snapshot,
        read_by_ocr=_row_read_by_ocr(row),
        captured_live=row.get("_via", "live") == "live",
        parsed_before=parsed_before,
        # Where older, the row's own stamp, which the codec held to at least
        # the degraded floor: a finite number, so int() cannot fail on it.
        schema_version=int(stamped) if parsed_before else _SNAPSHOT_SCHEMA_VERSION,
        seen_on=str(row.get("_seen_on", "")),
    )


def _archive_allowed(entry: ConfigEntry | None) -> bool:
    """Whether the entry lets the integration read the repository's card
    archive. The box exists so a household can keep it from contacting
    GitHub at all; a caller with no entry in hand keeps the default."""
    return entry is None or bool(
        entry.data.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE)
    )


def _card_archive_may_hold(
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    year_month: date,
    today: date,
    entry: ConfigEntry | None,
) -> bool:
    """Whether the repository's card archive may be asked for this month.

    Not when the entry has switched the archive off: that box exists so a
    household can keep the integration from contacting GitHub, and a caller
    with no entry in hand (the shared cache's own bookkeeping) keeps the
    default. Only a closed month: the running month's card is the one being
    served live, which is what the current snapshot holds, and the
    repository's copy of it is a day behind at best. And before
    ``CARD_ARCHIVE_FIRST_MONTH`` the project's archive holds only what a
    backfill mirrored from a supplier's own archive, so an earlier month is
    asked only where that archive covers the contract and the month
    (``SupplierExtractor.month_fetcher``): any other is a 404 a day for
    nothing.
    """
    if not _archive_allowed(entry):
        return False
    month = (year_month.year, year_month.month)
    return month < (today.year, today.month) and (
        month >= CARD_ARCHIVE_FIRST_MONTH
        or extractor.month_fetcher(contract, region, year_month) is not None
    )


def _month_card_retrievable(
    hass: HomeAssistant,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    year_month: date,
    today: date,
    entry: ConfigEntry | None,
) -> bool:
    """Whether ``_snapshot_for_month`` may find the month's own card rather than
    hand back the current one as its proxy: in the supplier's archive or the
    repository's, which has all from ``CARD_ARCHIVE_FIRST_MONTH``, or held already."""
    return (
        extractor.month_fetcher(contract, region, year_month) is not None
        or _card_archive_may_hold(extractor, contract, region, year_month, today, entry)
        or _month_held(hass, extractor.id, contract, region, year_month)[1] is not None
    )


def _failed_lately(hass: HomeAssistant, *keys: tuple[str, str, str, str]) -> bool:
    """Whether the last read under one of ``keys`` failed inside the marker."""
    failed = _monthly_failed_fetches(hass)
    return any(
        at is not None and dt_util.utcnow() - at < _MONTHLY_FAILURE_TTL
        for at in map(failed.get, keys)
    )


def _without_archive(key: tuple[str, str, str, str]) -> tuple[str, str, str, str]:
    """The failure marker of a read of month ``key`` that could not ask the
    project's archive, which holds back no entry that can."""
    return (*key[:3], f"{key[3]} without archive")


def month_card_failed(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    year_month: date,
    entry: ConfigEntry | None = None,
) -> bool:
    """Whether ``_snapshot_for_month`` last handed back the current card for
    this month because reading the month's own card failed.

    It hands back the very same object when no archive holds the month, which
    is a fact about the month, and while a failed read waits out its marker,
    which is not: the archive may well hold it half an hour later. The live
    walk heals on its own next tick; a caller that keeps what it priced (the
    backfill) must tell the two apart, and only the caches can. A cached card
    is an answer; a fresh failure marker without one is a failed read, a "no
    card" asked again included. ``entry``'s month no archive holds also waits
    for the card its stand-in's feed-in settles on
    (``snapshot_feed_in.reference_failed``).
    """
    key = _month_key(supplier, contract, region, year_month)
    cache = _monthly_snapshots(hass)
    if cache.get(key) is not None:
        return False
    if _failed_lately(hass, key, _without_archive(key)):
        return True
    return (
        key in cache
        and entry is not None
        and reference_failed(hass, supplier, contract, region, year_month, entry)
    )


def nearer_card_not_read(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    year_month: date,
    dso: str,
) -> date | None:
    """The month of its year whose failed read stopped the search for ``dso``
    around this month's short card (``_with_nearest_area``), or None: the
    month waits for that read as for its own (``month_card_failed``)."""
    card = _monthly_snapshots(hass).get(
        _month_key(supplier, contract, region, year_month)
    )
    if card is None or not _short_of(card, dso):
        return None
    stopped = _search_end(
        dso,
        year_month,
        dt_util.now().date().replace(day=1),
        partial(_month_held, hass, supplier, contract, region),
    )
    if stopped is None or not month_card_failed(
        hass, supplier, contract, region, stopped
    ):
        return None
    return stopped


def _unasked(
    hass: HomeAssistant, key: tuple[str, str, str, str], entry: ConfigEntry | None
) -> bool:
    """Whether the month's row was last answered without the repository's card
    archive, by an entry that may not ask it, where ``entry`` may: a card then
    stands until it has asked, and so does a "no card" the archive had given,
    but one found without it is no answer."""
    source = _monthly_sources(hass).get(key, RowSource())
    return not source.asked and _archive_allowed(entry)


def month_card_cached(
    hass: HomeAssistant,
    supplier: str,
    contract: str,
    region: str,
    year_month: date,
    entry: ConfigEntry | None = None,
) -> bool:
    """Whether the month cache holds an answer for this month: its card, or
    ``None`` for a month no archive ``entry`` may ask has. Either stands until
    the next one, so a caller can tell it from a month never read."""
    key = _month_key(supplier, contract, region, year_month)
    cache = _monthly_snapshots(hass)
    return key in cache and (
        cache[key] is not None
        or not _unasked(hass, key, entry)
        or _monthly_sources(hass)[key].giver == ARCHIVE
    )


async def _snapshot_for_month(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    year_month: date,
    current_snapshot: SupplierSnapshot,
    entry: ConfigEntry | None = None,
    *,
    cached_only: bool = False,
    current_raw: SupplierSnapshot | None = None,
) -> SupplierSnapshot:
    """The card ``year_month`` is billed on: its own (``month_card``), with
    the entry's network area where it lacks it (``nearest_area``), or the
    current card standing in for it.

    The stand-in is ``current_snapshot`` itself, unless the caller hands the
    card it was resolved from as ``current_raw``: the two federal levies are
    then resolved for the delivery month (``_proxy_for_month``), since the
    law and not the card decides them, and a January bill on October's card
    still owes January's; feed-in figures per register are the month's own
    quarter's where the supplier prints them on another card
    (``snapshot_feed_in``). Whether the answer is a stand-in is
    ``month_card`` returning None, never the identity of what comes back.
    """
    card = await month_card(
        hass,
        session,
        extractor,
        contract,
        region,
        year_month,
        entry,
        cached_only=cached_only,
        nearest_area=True,
    )
    if card is not None:
        return card
    return await stand_in_for_month(
        hass,
        session,
        extractor,
        contract,
        region,
        year_month,
        current_snapshot,
        entry,
        cached_only=cached_only,
        current_raw=current_raw,
    )


async def month_card(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    year_month: date,
    entry: ConfigEntry | None = None,
    *,
    cached_only: bool = False,
    nearest_area: bool = False,
) -> SupplierSnapshot | None:
    """The month's own card, resolved for the month, or None where the
    caller has to stand its current card in for it.

    Three tiers, in order. The repository's card archive
    (``_archived_card_from_github``) comes first for a closed month it can
    hold (``_card_archive_may_hold``): one small JSON per month, holding the
    supplier archives mirrored and every card captured live, against a PDF
    download and a parse per month from the supplier, which is what made
    the first year-to-date fill of a Frank or Bolt entry minutes on a
    Raspberry Pi. The supplier's own archive (``fetch_for_month``) answers
    for what the project's archive does not hold: the running month, a
    month before its horizon, a row it cannot serve. Mega and Luminus refuse
    the running month, whose archived edition can lag behind a corrected live
    card, so that month falls to the current snapshot. It is also asked over a
    row the archive caught live on a card indexed on its own month, which
    holds the estimate the card printed rather than what the month settled
    at, or that the archive could not re-read and never settled
    (``_awaits_settlement``); a supplier that settles in place (``settle_month``,
    Luminus, TotalEnergies, Bolt, the social tariff) re-prices the row it holds
    instead, whichever tier gave it, unless the live card held is older
    (``next_card_not_out``). None when neither has the month: the current card
    is then the proxy, and it is the running month's card by definition, so
    that month never reaches the repository.
    A blip reading the archive is not "no card": a card of the month already
    held stays, asked of the supplier only where it still has to settle on
    its next one, else the supplier is asked, and a month neither could give
    is retried on the failure marker rather than cached. Otherwise both answer
    None, so a caller that keeps what it priced asks ``month_card_failed``
    which it got.

    Caches the result per (supplier, contract, region, YYYY-MM): a hit skips the network
    round-trip on subsequent refreshes. ``None`` is cached too: "no archive has this
    month" is a stable signal we shouldn't keep re-asking.

    The cache is shared across entries, so it holds archived cards exactly as parsed and
    each caller's own VAT / consumption facts are applied on the way out, and
    so is the network area a month's card lacks when ``nearest_area``
    asks for it (``_with_nearest_area``): a caller billing the month does, one
    reading a card for its energy or a credit has no use for the area and
    would only fetch the months around it.

    ``cached_only`` answers from the cache and never reaches the network: a
    month with no row answers None, the same proxy a supplier without an
    archive gets. The first coordinator tick asks for it
    because that tick runs inside config-entry setup, and one archived card
    per elapsed month is not something setup can afford (Frank Energie's
    cards take ~25 s each to lay out on a Raspberry Pi, so a September start
    spent ~226 s there and Home Assistant cancelled the whole of bootstrap
    stage 2 over it). The warm-up that follows fills the cache off the setup
    path and asks for a refresh.
    """
    snap = await month_row(
        hass,
        session,
        extractor,
        contract,
        region,
        year_month,
        entry,
        cached_only=cached_only,
        nearest_area=nearest_area,
    )
    if snap is None or entry is None:
        return snap
    return _resolve_snapshot(entry, snap, delivery_month=year_month)


async def month_row(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    year_month: date,
    entry: ConfigEntry | None = None,
    *,
    cached_only: bool = False,
    nearest_area: bool = False,
) -> SupplierSnapshot | None:
    """``month_card``'s card as parsed, before the entry's facts are applied,
    for a caller that resolves it for other months too."""

    async def row(month: date) -> SupplierSnapshot | None:
        return await _month_row(
            hass,
            session,
            extractor,
            contract,
            region,
            month,
            entry,
            cached_only=cached_only,
        )

    snap = await row(year_month)
    if snap is None or entry is None or not nearest_area:
        return snap
    dso = str(entry.data.get(CONF_DSO, ""))
    held = partial(_month_held, hass, extractor.id, contract, region)
    snap = await _with_nearest_area(snap, dso, year_month, row, held)
    if entry.data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_COMPENSATION:
        return snap
    return _with_held_prosumer(snap, dso, year_month, held)


async def _month_row(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    year_month: date,
    entry: ConfigEntry | None = None,
    *,
    cached_only: bool = False,
) -> SupplierSnapshot | None:
    """The month's row as cached, before the entry's facts are applied: what
    ``month_card`` and ``_with_nearest_area`` read."""

    cache = _monthly_snapshots(hass)
    failed = _monthly_failed_fetches(hass)
    cache_key = _month_key(extractor.id, contract, region, year_month)
    fetched_at = _monthly_fetched_at(hass)
    sources = _monthly_sources(hass)
    today = dt_util.now().date()
    fetch_for_month = extractor.month_fetcher(contract, region, year_month)
    may_ask_archive = _card_archive_may_hold(
        extractor, contract, region, year_month, today, entry
    )
    # Whether the archive may hold the month and this entry may not ask it.
    kept_off = not may_ask_archive and _card_archive_may_hold(
        extractor, contract, region, year_month, today, None
    )
    marker = _without_archive(cache_key) if kept_off else cache_key
    failed_lately = partial(_failed_lately, hass, cache_key, marker)

    held: SupplierSnapshot | None = None
    held_at: datetime | None = None
    if cache_key in cache:
        row = cache[cache_key]
        stamped = fetched_at.get(cache_key)
        close = _belgian_close(stamped, year_month)
        ran = _asked_while_it_ran(stamped, year_month, today)
        if cached_only or (
            not _unasked(hass, cache_key, entry)
            and not ran
            and (
                (
                    close is None
                    and stamped != MONTH_ROW_RECALLED
                    and not _month_row_is_provisional(row, year_month, today)
                )
                or (
                    stamped is not None
                    and dt_util.utcnow() - stamped < _MONTHLY_PROVISIONAL_TTL
                    and (close is None or dt_util.utcnow() < close)
                )
            )
        ):
            # A caller that cannot fetch keeps the row it has, expired or not: dropping
            # it here would forfeit a month it is already holding and hand back the
            # current card in its place.
            return row
        # Provisional and past its TTL: re-ask. Without this a supplier
        # correcting the running month's card moved current_price within a day while the
        # year-to-date and every backfilled row kept billing the vintage first cached at
        # startup, and a month whose card had not published yet stayed "no archive" for
        # the life of the HA process even after the card appeared. One asked while its
        # month was still running is re-asked once that month has closed, whatever its
        # age, a plain card too: the supplier may have replaced it later on the last
        # day. The row stays in the cache until an answer comes: a failed re-ask,
        # a cancelled one and a reader that never fetches all keep billing the
        # month as before. All but a "no card" of the month while it ran, which
        # says nothing of the closed one.
        if row is None and ran:
            del cache[cache_key]
            fetched_at.pop(cache_key, None)
        elif failed_lately():
            return row
        else:
            held, held_at = row, stamped
    if extractor.id == SUPPLIER_CUSTOM:
        # Assembled from the entry rather than published: no archive holds
        # a card for it, whatever the month, so this row is never provisional.
        cache[cache_key] = None
        fetched_at[cache_key] = dt_util.utcnow()
        return None
    if cached_only:
        # Uncached and no fetch allowed: the documented fallback. Nothing is
        # written to the cache, so the warm-up still asks the archives.
        return None
    # Negative cache: a transient archive failure is intentionally NOT written to
    # ``cache`` (a cached None means "no archive has this month"); without this
    # secondary marker the hourly YTD walk would re-attempt every uncached month against
    # a flaky CDN. Skip the retry while the marker is fresh; the current card is the
    # documented proxy for non-archive months.
    if failed_lately():
        return None
    gen_at_entry = _month_generation(hass, cache_key)
    async with _monthly_lock(hass, cache_key):
        # Re-check under the lock so the second waiter doesn't repeat
        # what the first just did: its answer carries a new stamp. One found
        # without the archive that this entry may ask is the card held now.
        if cache_key in cache and fetched_at.get(cache_key) != held_at:
            if not _unasked(hass, cache_key, entry):
                return cache[cache_key]
            held, held_at = cache[cache_key], fetched_at.get(cache_key)
        if failed_lately():
            return held
        fetch_failed = False
        archive_failed = False
        taken_down = False
        snap: SupplierSnapshot | None = None
        archived: ArchivedCard | None = None
        if may_ask_archive:
            try:
                archived = await _archived_card_from_github(
                    session, extractor.id, contract, region, year_month
                )
            except (
                Exception
            ) as err:  # a blip on the archive must not cost the supplier tier
                _LOGGER.debug(
                    "card archive read failed for %s/%s/%s/%s: %s",
                    extractor.id,
                    contract,
                    region,
                    cache_key[3],
                    err,
                )
                archive_failed = True
        # The closed month's card, unless read while the month still ran, here
        # or in Belgium.
        closed = year_month < today.replace(day=1)
        ran = _asked_while_it_ran(held_at, year_month, today) or (
            _belgian_close(held_at, year_month) is not None
        )
        kept = held if closed and not ran else None
        waits = (
            kept is not None
            and extractor.settles_on_next_card
            and has_unsettled_index(kept)
        )
        # Who gave the row held. No row is no word of the archive's.
        gave = (
            sources.get(cache_key, RowSource()).giver
            if cache_key in cache
            else SUPPLIER
        )
        # Where the archive says nothing this time, having failed or being one
        # this entry may not ask, the card held stays, unless it still has to
        # settle on the supplier's next one: the supplier's copy may lack what
        # the archive read while the card was on sale, as Luminus's lacks the
        # campaign for new customers, and was downloaded again on each day
        # without it. But the supplier is asked for its own card again when the
        # refresh action wants it, or while an entry kept from the archive has
        # it to settle. Such an entry also asks it for one an older parser read or an
        # entry held; where months settle in place, for one held without a campaign.
        campaign = gave == HELD and kept and kept.welcome_credit_new_customers
        recalled = held_at == MONTH_ROW_RECALLED and gave in (SUPPLIER, HELD)
        again = (recalled and not campaign) or (kept_off and waits and gave == SUPPLIER)
        if gave in (OLDER, HELD) and extractor.settle_month is None:
            again = kept_off
        unheard = (archive_failed or kept_off) and not again
        giver = gave
        if archived is not None:
            snap = archived.snapshot
            giver = OLDER if archived.parsed_before else ARCHIVE
            if (
                fetch_for_month is not None
                and extractor.settles_on_next_card
                and extractor.settle_month is None
                and _awaits_settlement(archived)
            ):
                snap = await _settled_by_supplier(
                    session,
                    fetch_for_month,
                    contract,
                    region,
                    year_month,
                    snap,
                )
                if snap is not archived.snapshot and not snap.provisional:
                    giver = SUPPLIER
        elif (
            kept is not None
            and unheard
            and (
                extractor.settle_month is not None
                or (fetch_for_month is not None and not waits)
            )
        ):
            # Whether it is still to be asked again is for the steps below.
            snap = replace(kept, provisional=False)
        if snap is None and fetch_for_month is not None:
            try:
                snap = await fetch_for_month(session, contract, region, year_month)
                giver = gave if snap is None else SUPPLIER
                if snap is None and kept is not None:
                    # No longer offered: the card held is still the month's, and
                    # may settle in place below. Until it has, it is asked for
                    # again: a card can be taken down for some days.
                    taken_down = kept.provisional
                    waiting = gave in (OLDER, HELD) or extractor.settle_month is None
                    snap = replace(kept, provisional=kept.provisional and waiting)
            except Exception as err:  # per-month fetch must never break the year loop
                _LOGGER.debug(
                    "fetch_for_month failed for %s/%s/%s/%s: %s",
                    extractor.id,
                    contract,
                    region,
                    cache_key[3],
                    err,
                )
                snap = None
                fetch_failed = True
        if (
            snap is not None
            and extractor.settle_month is not None
            and _settles_after_its_month(snap)
            and not is_settled(snap)
        ):
            # A withdrawn product's live card is its last, and no card of its
            # own follows it: its last month settles on another product's
            # (TotalEnergies' ``_SETTLES_WITHDRAWN``), whatever date the card
            # held ends on.
            snap = (
                replace(snap, provisional=True)
                if withdrawn_on(extractor.id, contract) is None
                and next_card_not_out(
                    hass, (extractor.id, contract, region), year_month
                )
                else await _settled_in_place(
                    session, extractor.settle_month, contract, region, year_month, snap
                )
            )
        if snap is not None and kept is not None and has_unsettled_index(snap):
            # Leg by leg, no estimate takes the place of what a month settled
            # at. The rest is the card held now's where that one stays.
            if unheard or is_settled(kept):
                giver = gave
                held = with_settled_legs(kept, snap)
                snap = replace(held, provisional=snap.provisional)
            else:
                snap = with_settled_legs(snap, kept)
            snap = replace(snap, provisional=snap.provisional or taken_down)
        if snap is None and archive_failed:
            # The archive may well hold the month; ask again on the failure
            # marker rather than cache a None the TTL would hold for a day.
            fetch_failed = True
        elif snap is not None and archive_failed:
            # Until the archive has answered.
            snap = replace(snap, provisional=True)
        if fetch_failed:
            failed[marker] = dt_util.utcnow()
            snap = held
        elif snap is None and closed:
            # A closed month's card asked for once more and no longer offered,
            # or asked of nobody by an entry kept from the archive that gave
            # it, is still the card of its month.
            snap = held
        # Skip the cache write if eviction ran during the await: the tuple is no longer
        # this entry's, and re-creating the row would orphan it for any future re-add of
        # the same tuple. Also skip when the fetch raised: a transient error must not be
        # cached as "supplier doesn't archive this month", which is the meaning a cached
        # None carries here. Leaving the key absent lets the next refresh retry instead
        # of locking in stale "uncredited" output until the entry reloads.
        if not fetch_failed and _month_generation(hass, cache_key) == gen_at_entry:
            cache[cache_key] = snap
            fetched_at[cache_key] = dt_util.utcnow()
            for key in (cache_key, _without_archive(cache_key)):
                failed.pop(key, None)
            if snap is None and may_ask_archive:
                giver = ARCHIVE
            sources[cache_key] = RowSource(giver, asked=not kept_off)
    return snap
