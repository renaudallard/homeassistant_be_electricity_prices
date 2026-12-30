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
those days, or the entry's own as the last resort.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .annual_volume import entry_annual_kwh
from .compare_inputs import _QuoteEntry
from .const import CONF_CONTRACT, CONF_DSO, CONF_REGION, CONF_SUPPLIER, SUPPLIER_CUSTOM
from .entry_answers import resolve_loyalty
from .providers import get as get_extractor
from .providers import withdrawn_on
from .providers._pdf import is_transient_fetch_error
from .providers._resolve import without_welcome_credit
from .providers.base import CardNotReadableError, SupplierExtractor, SupplierSnapshot
from .providers.custom import build_snapshot as build_custom_snapshot
from .snapshot_months import ArchivedCard, month_card_failed, month_row
from .snapshot_resolve import _resolve_snapshot, ensure_delivery_year_sheet
from .snapshot_stand_ins import (
    _unsettled,
    card_for_unreadable_month,
    card_of_last_month_sold,
    month_before,
    newest_archived_card,
)
from .snapshot_store import fetch_shared

if TYPE_CHECKING:
    from .contract_periods import ContractPeriod

_LOGGER = logging.getLogger(__name__)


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
) -> tuple[SupplierSnapshot | None, bool, bool]:
    """The old contract's card of this month as parsed, or ``None`` where
    neither its supplier nor the archive has it, whether it was read off the
    archive's OCR reading, and whether a read of either failed just now (a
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
        return (
            build_custom_snapshot(data, region, data.get(CONF_DSO, "")),
            False,
            False,
        )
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
        return fetched.row.snapshot, False, False
    # Classified as the coordinator classifies its own card's fetch.
    read_failed = isinstance(fetched.error, TimeoutError) or is_transient_fetch_error(
        fetched.error_message
    )
    today = dt_util.now().date()
    if not isinstance(
        fetched.error, CardNotReadableError
    ) and period.end < today.replace(day=1):
        return None, False, read_failed
    try:
        archived = await card_for_unreadable_month(
            session, extractor.id, contract, region, today, proxy
        )
    except Exception as err:  # a blip on the archive is not this period's problem
        _LOGGER.debug(
            "card archive read failed for %s/%s: %s", extractor.id, contract, err
        )
        return None, False, True
    if archived is None:
        return None, False, read_failed
    return archived.snapshot, archived.read_by_ocr, read_failed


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
    raw, read_by_ocr, read_failed = await _current_card(
        hass, session, extractor, proxy, period
    )
    if raw is None and fallback is not None:
        raw, archive_failed = await _latest_archived_card(
            hass, session, extractor, proxy, period
        )
        read_failed = read_failed or archive_failed
        if raw is None:
            before, archive_failed = await _card_before(
                session, extractor, proxy, period
            )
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
