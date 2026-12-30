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

"""The card an earlier contract of the year is priced on: the one its
supplier publishes today, the archive's reading of one published as page
images or not to be had this month, the newest one an archive kept inside the
contract's days, a withdrawn product's last card, the newest one from before
those days, or the entry's own as the last resort. The card of the month it
ended in is kept once read (``KeptCards``) and stands in before any of those,
but for a price that follows an index (``_nearest_card``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .annual_volume import entry_annual_kwh
from .compare_inputs import _QuoteEntry
from .const import (
    BELGIAN_TIME,
    CONF_CONTRACT,
    CONF_DSO,
    CONF_REGION,
    CONF_SUPPLIER,
    SUPPLIER_CUSTOM,
)
from .entry_answers import resolve_loyalty
from .providers import get as get_extractor
from .providers import withdrawn_on
from .providers._pdf import is_transient_fetch_error
from .providers._resolve import without_welcome_credit
from .providers._validity import card_valid_until
from .providers.base import CardNotReadableError, SupplierExtractor, SupplierSnapshot
from .providers.custom import build_snapshot as build_custom_snapshot
from .snapshot_codec import _archived_snapshot_from_dict, _snapshot_to_dict
from .snapshot_months import (
    ArchivedCard,
    _settles_after_its_month,
    month_card_failed,
    month_row,
)
from .snapshot_resolve import _resolve_snapshot, ensure_delivery_year_sheet
from .snapshot_stand_ins import (
    _unsettled,
    card_for_unreadable_month,
    card_of_last_month_sold,
    month_before,
    newest_archived_card,
)
from .snapshot_store import MONTH_ROW_RECALLED, _in_force, fetch_shared, iso_month

if TYPE_CHECKING:
    from .contract_periods import ContractPeriod

_LOGGER = logging.getLogger(__name__)

# The card of the month each earlier contract ended in, by supplier, contract,
# region and month ("2027-01"). The entry's own and never put in the month
# cache, whose rows bill every entry on the contract. The card and not what the
# days cost on it: a price kept leaves out a peak or an index settled since.
KeptCards = dict[tuple[str, str, str, str], ArchivedCard]


def kept_cards_to_store(kept: KeptCards) -> dict[str, Any]:
    """``kept`` for the entry's store, but for months over a year old.

    Under a fixed time, which nothing reads: the store is written when what it
    holds has changed, and one that moves would write it on every tick.
    """
    now = dt_util.now()
    oldest = f"{now.year - 1:04d}-{now.month:02d}"
    return {
        "/".join(key): {
            **_snapshot_to_dict(
                row.snapshot, MONTH_ROW_RECALLED, schema_version=row.schema_version
            ),
            "_read_by_ocr": row.read_by_ocr,
        }
        for key, row in kept.items()
        if key[3] >= oldest
    }


def kept_cards_from_store(stored: Any) -> KeptCards:
    """What :func:`kept_cards_to_store` wrote, without what does not read back."""
    kept: KeptCards = {}
    for name, data in stored.items() if isinstance(stored, dict) else ():
        try:
            supplier, contract, region, month = name.split("/")
            date.fromisoformat(f"{month}-01")
            kept[supplier, contract, region, month] = ArchivedCard(
                _archived_snapshot_from_dict(data),
                data.get("_read_by_ocr") is True,
                schema_version=data["_schema_version"],
            )
        except Exception as err:  # a damaged row costs this card alone
            _LOGGER.debug("discarding the card kept for %s: %s", name, err)
    return kept


class PeriodCard(NamedTuple):
    """The card an earlier contract is priced on (:func:`period_card`), with
    the stand-in entry and the extractor it is walked with.

    ``stand_in`` says no card of the contract's own days could be had: it is
    the contract's last one before them, of the month ``older`` names, or the
    entry's own where ``older`` is None. ``read_failed`` says that, or an
    archived card, stands in for the supplier's own because a read failed just
    now (``PricedPeriod.read_failed``), so the period is priced again, and
    ``read_by_ocr`` that it was read off the archive's OCR reading.

    ``raw`` is the card it was resolved from, which is what the walk resolves
    for a month no archive holds, owing that month's federal levies rather
    than today's (``_snapshot_for_month``): the card as parsed, or the entry's
    own (``_snapshot_raw``) where that stands in.
    """

    proxy: ConfigEntry
    extractor: SupplierExtractor
    card: SupplierSnapshot | None
    stand_in: bool = False
    read_failed: bool = False
    read_by_ocr: bool = False
    raw: SupplierSnapshot | None = None
    older: date | None = None


async def _current_card(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    proxy: ConfigEntry,
    period: ContractPeriod,
) -> tuple[ArchivedCard | None, bool]:
    """The old contract's card of this month as parsed, with whether it was
    read off the archive's OCR reading, or ``None`` where neither its supplier
    nor the archive has it, and whether a read of either failed just now (a
    timeout, a 5xx), rather than there being no card.

    A card published as page images downloads fine and no parser here can read
    it: Ecofix's, every day since August 2026. The repository's archive reads
    those off their pixels, and the live tick and the compare page price such
    a card on that row (``card_for_unreadable_month``), so an earlier contract
    on one is priced on it too rather than on another supplier's card.

    So is a contract left this month whose supplier has no card to give: the
    archive is asked for the months behind only (``_card_archive_may_hold``),
    so its row of the month the contract ended in was never looked at."""
    data = proxy.data
    region = data.get(CONF_REGION, "")
    contract = data.get(CONF_CONTRACT, "")
    if extractor.id == SUPPLIER_CUSTOM:
        card = build_custom_snapshot(data, region, data.get(CONF_DSO, ""))
        return ArchivedCard(card, read_by_ocr=False), False
    fetched = await fetch_shared(
        hass,
        session,
        extractor,
        contract,
        region,
        supplier=extractor.id,
        record_failure=False,
    )
    if fetched.row is not None:
        return ArchivedCard(fetched.row.snapshot, read_by_ocr=False), False
    # Classified as the coordinator classifies its own card's fetch.
    read_failed = isinstance(fetched.error, TimeoutError) or is_transient_fetch_error(
        fetched.error_message
    )
    today = dt_util.now().date()
    if not isinstance(
        fetched.error, CardNotReadableError
    ) and period.end < today.replace(day=1):
        return None, read_failed
    try:
        archived = await card_for_unreadable_month(
            session, extractor.id, contract, region, today, proxy
        )
    except Exception as err:  # a blip on the archive is not this period's problem
        _LOGGER.debug(
            "card archive read failed for %s/%s: %s", extractor.id, contract, err
        )
        return None, True
    return archived, read_failed


def _is_of(
    card: SupplierSnapshot, month: date, running: bool, held: ArchivedCard | None
) -> bool:
    """Whether ``card``, had today, is the one ``month`` is billed on.

    The one that ends in it is, and one that ends with the card held: a
    quarter's put right. While the month runs, so is one in force that names
    no end, or a later one unless the card held ends in the month: the next
    month's can be up early. Ecopower's name the month their index settled, not
    the one they bill, and its site keeps them.
    """

    def last_day(of: SupplierSnapshot) -> date | None:
        return card_valid_until(of.valid_until, of.publication_label)

    ends = last_day(card)
    if ends is None:
        return running and iso_month(card.publication_label) is None
    held_ends = None if held is None else last_day(held.snapshot)
    if ends == held_ends or ends.replace(day=1) == month:
        return True
    held_month = None if held_ends is None else held_ends.replace(day=1)
    return running and _in_force(card) and held_month != month


def _kept_card(
    kept: KeptCards,
    proxy: ConfigEntry,
    month: date,
    running: bool,
    found: ArchivedCard | None,
    read_failed: bool,
) -> ArchivedCard | None:
    """The card kept for ``month``, the one the contract ended in, once
    ``_current_card`` has ``found`` this one: that one where it is the month's
    own. Never one without the household's network area, which leaves the days
    at nothing where another month's card prices them."""
    data = proxy.data
    supplier = str(data.get(CONF_SUPPLIER, ""))
    if supplier == SUPPLIER_CUSTOM:
        # Its card is typed in, and the settings kept with the contract hold it.
        return None
    key = (
        supplier,
        str(data.get(CONF_CONTRACT, "")),
        str(data.get(CONF_REGION, "")),
        f"{month:%Y-%m}",
    )
    dso = data.get(CONF_DSO, "")

    def with_area(row: ArchivedCard | None) -> ArchivedCard | None:
        return None if row and dso and dso not in row.snapshot.dsos else row

    held, found = with_area(kept.get(key)), with_area(found)
    # Where the supplier did not answer, the archive's copy is no newer.
    if (
        found is not None
        and not (read_failed and held is not None)
        and _is_of(found.snapshot, month, running, held)
    ):
        held = kept[key] = found
    return held


async def _latest_archived_card(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    proxy: ConfigEntry,
    period: ContractPeriod,
) -> tuple[SupplierSnapshot | None, bool]:
    """The newest card an archive holds for the old contract inside its days,
    as parsed, else a withdrawn product's last card, and, when there is
    neither, whether a read failed just now.

    For a supplier that has left the market and no longer publishes one: DATS
    24's cards answer 404 since September 2026, and the project's archive keeps
    the months it captured. ``month_row`` answers None for a month no archive
    holds and for a month whose read failed, which ``month_card_failed`` tells
    apart. The card is returned as parsed, so a month no archive holds is
    billed its own federal levies on it rather than those of the card's month,
    and without what settled the card's own month (``_unsettled``), which
    that month still bills on its own row: a month-indexed card stood in
    for the months after it at its month's settled index.

    A withdrawn product's card address is gone once it is no longer sold
    (Mega Off-peak after October 2026), so a period after its last card month
    finds nothing inside its days. It is priced on that last card, as the
    entry's own contract on the product is (``card_of_last_month_sold``),
    rather than on the household's current card from another supplier.
    """
    data = proxy.data
    contract = data.get(CONF_CONTRACT, "")
    region = data.get(CONF_REGION, "")
    month = date(period.end.year, period.end.month, 1)
    first = date(period.start.year, period.start.month, 1)
    failed = False
    while month >= first:
        card = await month_row(
            hass, session, extractor, contract, region, month, proxy, nearest_area=True
        )
        if card is not None:
            return _unsettled(card), False
        failed = failed or month_card_failed(
            hass, extractor.id, contract, region, month
        )
        month = (month - timedelta(days=1)).replace(day=1)
    withdrawn = withdrawn_on(extractor.id, contract)
    if withdrawn is None:
        return None, failed
    try:
        archived = await card_of_last_month_sold(
            session, extractor.id, contract, region, withdrawn, proxy
        )
    except Exception as err:  # a blip on the archive is not this period's problem
        _LOGGER.debug(
            "card archive read failed for %s/%s: %s", extractor.id, contract, err
        )
        return None, True
    if archived is None:
        return None, failed
    return archived.snapshot, False


async def _card_before(
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    proxy: ConfigEntry,
    period: ContractPeriod,
) -> tuple[tuple[date, ArchivedCard] | None, bool]:
    """The old contract's newest archived card from before ``period``, with
    its month, and whether that read failed just now.

    A contract left in January has only that month's card inside its days. A
    supplier that is down, that brings January's card out late, or that
    stopped selling the product with the year left nothing there, and the days
    were billed on another supplier's card while the archive held the
    contract's own of December.
    """
    try:
        found = await newest_archived_card(
            session,
            extractor.id,
            proxy.data.get(CONF_CONTRACT, ""),
            proxy.data.get(CONF_REGION, ""),
            month_before(period.start),
            proxy,
        )
    except Exception as err:  # a blip on the archive is not this period's problem
        _LOGGER.debug("card archive read failed for %s: %s", extractor.id, err)
        return None, True
    if found is None:
        return None, False
    month, archived, passed_unread = found
    return (month, archived), passed_unread


async def _delivery_year_sheets(
    session: aiohttp.ClientSession,
    proxy: ConfigEntry,
    raw: SupplierSnapshot | None,
    period: ContractPeriod,
) -> None:
    """Read the network sheet of every year ``period`` covers that ``raw``
    does not price, for a month of it the card stands in for: such a month
    bills its own year's network once that sheet is read (``network_year``),
    and the walk resolves it after this, so a sheet read later came too late
    for it (:func:`ensure_delivery_year_sheet`)."""
    if raw is None:
        return
    for year in range(period.start.year, period.end.year + 1):
        await ensure_delivery_year_sheet(session, proxy.data, raw, year)


def _nearest_card(
    kept: SupplierSnapshot, other: SupplierSnapshot | None, shown: bool
) -> SupplierSnapshot | None:
    """The card ``kept`` as it stands in for ``other``, the one that would
    without it, or ``None`` where that is left to.

    It is where the energy price follows an index of the month or the quarter:
    the card kept prints an estimate, and a later one states what it came to.
    By either card, since an older parser may have read the one kept without
    its index, and where they are not the same kind of price. A feed-in that
    follows one is taken off ``other`` alone, if that is the card ``shown`` now
    and not an older one of the archive's. With no other card such an estimate
    stands in for nothing: the last pricing is nearer (``keep_settled``).
    """

    def indexed(card: SupplierSnapshot) -> bool:
        """Whether its energy price is. One weighted on the load profile is
        too where the card gives no formula, as Mega's Pro one of Flanders."""
        return _settles_after_its_month(replace(card, injection=None)) or getattr(
            card.energy, "rlp_indexed", False
        )

    if indexed(kept):
        return None
    estimated = _settles_after_its_month(kept)
    if other is None:
        return None if estimated else kept
    if type(other.energy) is not type(kept.energy) or indexed(other):
        return None
    feed_in = estimated or _settles_after_its_month(other)
    if shown and feed_in and other.injection:
        return replace(kept, injection=other.injection)
    return kept


async def period_card(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    coordinator: Any,
    period: ContractPeriod,
    overrides: Mapping[str, Any] | None = None,
) -> PeriodCard:
    """The card an earlier contract is priced on (:class:`PeriodCard`).

    It is the one its supplier publishes today, or the archive's row of this
    month where it cannot (``_current_card``), resolved for this household, and
    each month still bills on its own archived card through the walk: this one
    only stands in for a month no archive holds, exactly as the entry's current
    card does for its own contract. A supplier that no longer publishes one
    falls back to the newest card an archive kept inside the period, or a
    withdrawn product's last card (``_latest_archived_card``), then to the
    newest one from before the period (``_card_before``), and one with none to
    the entry's current card, the last resort. ``None`` only when the entry has
    no card of its own either.

    A supplier with no past cards shows a month's own until the next is up, and
    can show an older one again: a contract left on 15 January moved to
    December's prices the day its site showed that card, and to February's on 1
    February. So the card of the month the contract ended in is kept once read
    (``KeptCards``) and stands in for all of these from then on, but for a
    price that follows an index (``_nearest_card``).

    The entry's card prices the days and nothing it offers a new customer or
    one it keeps: it is walked with the old contract's start date, so a welcome
    credit left on it was credited to a contract that never signed that card,
    259 EUR of Mega ristourne on a DATS 24 year.

    Raises ``ExtractorError`` for a supplier the registry no longer knows.
    """
    proxy = cast(
        ConfigEntry,
        _QuoteEntry(
            data={**period.data, **(overrides or {})}, runtime_data=coordinator
        ),
    )
    extractor = get_extractor(str(period.data.get(CONF_SUPPLIER, "")))
    fallback = getattr(coordinator, "_snapshot", None)
    older: date | None = None
    found, read_failed = await _current_card(hass, session, extractor, proxy, period)
    month = period.end.replace(day=1)
    running = month >= dt_util.now(BELGIAN_TIME).date().replace(day=1)
    kept = getattr(coordinator, "_previous_cards", {})
    held = _kept_card(kept, proxy, month, running, found, read_failed)
    raw = None if found is None else found.snapshot
    read_by_ocr = found is not None and found.read_by_ocr
    if raw is None and fallback is not None:
        raw, archive_failed = await _latest_archived_card(
            hass, session, extractor, proxy, period
        )
        read_failed = read_failed or archive_failed
    own = held and _nearest_card(held.snapshot, raw, found is not None)
    if held and own:
        raw, read_by_ocr = own, held.read_by_ocr
    elif raw is None and fallback is not None:
        before, archive_failed = await _card_before(session, extractor, proxy, period)
        read_failed = read_failed or archive_failed
        if before is not None:
            older, archived = before
            raw, read_by_ocr = archived.snapshot, archived.read_by_ocr
    await _delivery_year_sheets(session, proxy, raw, period)
    card = (
        None
        if raw is None
        else _resolve_snapshot(proxy, raw, annual_kwh=entry_annual_kwh(proxy))
    )
    if card is None:
        stand_in = (
            None
            if fallback is None
            else resolve_loyalty(proxy, without_welcome_credit(fallback))
        )
        own_raw = getattr(coordinator, "_snapshot_raw", None)
        await _delivery_year_sheets(session, proxy, own_raw, period)
        return PeriodCard(
            proxy,
            extractor,
            stand_in,
            stand_in=True,
            read_failed=read_failed,
            raw=own_raw,
        )
    return PeriodCard(
        proxy,
        extractor,
        card,
        stand_in=older is not None,
        read_failed=read_failed,
        read_by_ocr=read_by_ocr,
        raw=raw,
        older=older,
    )
