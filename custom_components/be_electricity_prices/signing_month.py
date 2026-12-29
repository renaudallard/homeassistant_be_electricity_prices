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

"""The month a household signed its contract, and what a card read for a
later month owes it from the one it signed.

Split out of ``cohort`` so the resolver can ask it: ``cohort`` imports the
resolver, and the signing month is a fact about the entry like the others
``_resolve_snapshot`` bakes in.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry

from .const import (
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_CUSTOM_SUPPLIER,
    CONF_LEFT_ON,
    CONF_MANUAL_WELCOME_DISCOUNT,
    CONF_REGION,
    CONF_RENEWED,
    CONF_SIGNED_ON_CARD_DATE,
    CONF_SUPPLIER,
    CONF_TARIFF_CARD_DATE,
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
    WELCOME_CREDIT_PRO_RATA,
)
from .providers import (
    after_last_card,
    feed_in_floor_from,
    first_card,
    first_card_read,
    renewal_credit_from,
    supplies_social,
)
from .providers._resolve import without_welcome_credit
from .providers.base import SupplierSnapshot


def _parse_iso_date(value: Any) -> date | None:
    """Parse a stored ISO ``YYYY-MM-DD`` date string, or ``None``.

    Accepts the DateSelector return value used for the contract lifecycle
    fields; returns ``None`` for a missing / malformed value.
    """
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _tariff_card_month(entry: ConfigEntry) -> date | None:
    """First-of-month of the card this contract is billed on, or ``None``.

    A fixed or dynamic contract is locked to the card in force when it was
    SIGNED, which is not always the month supply began: a supplier switch
    takes about a month to go through, so a customer who signed in June is
    supplied from July on June's card, and energie.be goes as far as printing
    that month in the product name ("... 06/26"). Reading the start date as
    the card month therefore billed a switcher one card too late, which on
    Eneco's fixed card between July and August 2026 is 0,1681 against 0,2028
    EUR/kWh, 121 EUR/yr at 3500 kWh (issue #96).

    So the card month is its own optional field, and the start date is the
    fallback for every entry that does not set one, which is the behaviour
    they already had. The day within the month is irrelevant to which monthly
    card applies, so normalise to the first.
    """
    return signing_month_of(entry.data)


def _cohort_first_month(entry: ConfigEntry, card_month: date) -> date:
    """First-of-month the signed formula bills from: the later of
    ``card_month`` and the contract start date's month.

    Neither alone will do. A switcher signs on the card of the month before
    supply begins, so on June's card supplied from August, July was not on the
    contract yet. A renewal re-signs a supply that began years ago onto this
    month's card, so on August's card supplied since 2020, July was on the
    terms it renewed, not a card published after it.
    """
    d = _parse_iso_date(entry.data.get(CONF_CONTRACT_START_DATE))
    return card_month if d is None else max(card_month, date(d.year, d.month, 1))


def _later_card(entry: ConfigEntry) -> date | None:
    """The tariff card month, where it comes after the contract start date: the
    card of a renewal, or of a product the supply moved to. ``None`` past a
    withdrawn product's last card, a month none was chosen in."""
    data = entry.data
    began = _parse_iso_date(data.get(CONF_CONTRACT_START_DATE))
    signed = _tariff_card_month(entry)
    own = data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)
    if began is None or signed is None or signed <= began:
        return None
    return None if after_last_card(*own, signed) else signed


def _product_since(entry: ConfigEntry) -> date | None:
    """The day the household took its product, or ``None`` where that cannot be
    placed: the contract start date.

    A supply older than its product (``Contract.first_cards``) moved to it
    later, and a card month typed within the product's first year says when. A
    later card may be a renewal's."""
    data = entry.data
    began = _parse_iso_date(data.get(CONF_CONTRACT_START_DATE))
    if began is None:
        return None
    own = data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)
    first = first_card(*own, data.get(CONF_REGION, ""))
    if first <= began:
        return began
    signed = _later_card(entry)
    if signed is not None and first <= signed < first.replace(year=first.year + 1):
        return signed
    return None


def contract_since(entry: ConfigEntry) -> date | None:
    """A day the household's contract years count from, or ``None`` without a
    contract start date.

    The start date, or the month of a later card that renewed the supply. One
    of the month its anniversary falls in, or of the month before, is what a
    renewal on that anniversary is signed on, and the years count from the
    start date still."""
    began = _parse_iso_date(entry.data.get(CONF_CONTRACT_START_DATE))
    signed = _later_card(entry)
    if began is None or signed is None:
        return began
    return began if (began.month - signed.month) % 12 <= 1 else signed


def credited_from(entry: ConfigEntry) -> date | None:
    """The day the first year a welcome credit is for counts from, or ``None``
    where none can be placed.

    The day the product was taken (:func:`_product_since`): a household
    supplied by Mega since 2022 that took Zen Fixed, first sold in February
    2026, on March's card is owed that card's discount fourteen months from
    March. A renewal is owed nothing unless the card grants it then too
    (``Contract.renewal_credit_from``).

    Read off the household's own contract, for a candidate on the comparison
    page too: each is credited as if signed when it signed its own."""
    data = entry.data
    signed = _later_card(entry)
    own = data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)
    if signed is not None and signed >= renewal_credit_from(*own):
        return signed
    return _product_since(entry)


def _signed_as(snapshot: SupplierSnapshot, entry: ConfigEntry) -> SupplierSnapshot:
    """``snapshot`` as signed when ``entry``'s contract was (:func:`_signed_in`),
    less its welcome credit where that was before the product had a card
    (``Contract.first_cards``). A business on Mega's Zen Fixed, first sold in
    February 2026, that kept the date its supply began, November 2025, was
    credited December's 756 EUR. With a card of the product's first year typed,
    the credit counts from that month (:func:`credited_from`)."""
    signed = _tariff_card_month(entry)
    if signed is None:  # No start date either, and the credit needs one.
        return snapshot
    region = entry.data.get(CONF_REGION, "")
    if signed < first_card_read(snapshot.supplier, snapshot.contract, region):
        return without_welcome_credit(snapshot)
    return _signed_in(snapshot, signed)


def _signed_in(snapshot: SupplierSnapshot, card_month: date) -> SupplierSnapshot:
    """``snapshot``, less a welcome credit its card ties to another month.

    A card that names the month a contract must be signed in grants nothing
    to one signed in any other, whichever card ends up standing in for it.
    That stand-in is the current card wherever the signing month's own cannot
    be had: a Bolt variable card is addressed by version rather than by month,
    so a Plenty Online contract signed in March read October's "reduction de
    9,0 c€/kWh ... au cours du mois d'octobre 2026", about 315 EUR it was never
    offered. A candidate on the compare page is credited as if signed when the
    household signed its own, so the same rule holds for it (:func:`_signed_as`).
    """
    month = snapshot.welcome_credit_signing_month
    if month is None or month == card_month:
        return snapshot
    return without_welcome_credit(snapshot)


def with_typed_discount(
    snapshot: SupplierSnapshot, entry: ConfigEntry, contract: str
) -> SupplierSnapshot:
    """``snapshot``, the card ``contract`` is credited off, granting the welcome
    discount typed on the signing-rate step in place of its own, whatever shape
    that has, or as it is where the box was left blank or ``contract`` is not
    the entry's own.

    Luminus sold Comfy at 43 % off through one offer in the month its card
    said 30 (#234). The figure is the household's own, so no rule on who or
    which month the card's offer is for applies to it. A share of what each kWh
    of the first year was billed, as Luminus's cards word theirs; 0 grants none.

    A bonus on the feed-in is another offer of the card's and stays. One the
    card pays after a year accrues over that year instead, since a card has one
    ``welcome_credit_kind`` and the discount comes off each bill."""
    typed = entry.data.get(CONF_MANUAL_WELCOME_DISCOUNT)
    if typed is None or contract != entry.data.get(CONF_CONTRACT):
        return snapshot
    return replace(
        without_welcome_credit(snapshot),
        welcome_credit_pct_of_energy=float(typed) / 100.0,
        welcome_credit_cap_eur=None,
        welcome_credit_injection_eur_per_kwh=(
            snapshot.welcome_credit_injection_eur_per_kwh
        ),
        welcome_credit_kind=WELCOME_CREDIT_PRO_RATA,
        welcome_credit_lump_capped=False,
        welcome_credit_requires_direct_debit=False,
    )


def loyal_since(entry: ConfigEntry) -> date | None:
    """The day the household became a customer of its contract, which a
    loyalty discount counts from, or ``None`` without a contract start date.

    The start date, or that of the first of the contracts it renews: a renewal
    recorded as a switch keeps the household a customer "sans interruption
    depuis au moins 24 mois", as Luminus's cards count since October 2026."""
    from .contract_periods import recorded_contracts, renewed_contracts

    data = entry.data
    renewed = renewed_contracts(data, recorded_contracts(data))
    if not renewed:
        return _parse_iso_date(data.get(CONF_CONTRACT_START_DATE))
    until, first = renewed[0]
    return _parse_iso_date(first.get(CONF_CONTRACT_START_DATE)) or until


def real_supplier(settings: Mapping[str, Any]) -> str | None:
    """Who supplies the contract in ``settings``: on a typed card the supplier
    the household named (``CONF_CUSTOM_SUPPLIER``), ``SUPPLIER_CUSTOM`` where it
    named none."""
    supplier: str | None = settings.get(CONF_SUPPLIER)
    if supplier == SUPPLIER_CUSTOM:
        return settings.get(CONF_CUSTOM_SUPPLIER) or supplier
    return supplier


def customer_since(entry: ConfigEntry, *same: str) -> date | None:
    """The day the household became a customer of its contract's supplier, or
    with ``CONF_CONTRACT`` in ``same`` of its product there: the start date of
    the first of those contracts held without a break, or ``None`` where that
    one gives none or is a renewal's (``CONF_RENEWED``)."""
    from .contract_periods import recorded_contracts, renewed_contracts

    data = entry.data
    held = renewed_contracts(data, recorded_contracts(data), (CONF_SUPPLIER, *same))
    first = held[0][1] if held else data
    if first.get(CONF_RENEWED):
        return None
    if same and not held:
        return _product_since(entry)
    return _parse_iso_date(first.get(CONF_CONTRACT_START_DATE))


def social_kept(settings: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether ``other`` is the social tariff, supplied by whoever supplies the
    contract in ``settings``."""
    return other.get(CONF_SUPPLIER) == SUPPLIER_SOCIAL and supplies_social(
        real_supplier(settings), other.get(CONF_CONTRACT)
    )


def lump_due_by(entry: ConfigEntry, end: date) -> date:
    """The day a lump has to fall due by to come off a window to ``end``.

    The day after it where the contract was left then (``CONF_LEFT_ON``):
    twelve months from 1 November are complete on the evening of 31 October,
    so a contract left on its anniversary is owed the lump on its last bill.
    A day past the window says as much of a credit accrued by the day, whose
    card may grant the rest on that bill (``welcome_credit_rest_on_leaving``).
    """
    left = end + timedelta(days=1)
    return left if entry.data.get(CONF_LEFT_ON) == left.isoformat() else end


def signing_month_of(data: Mapping[str, Any]) -> date | None:
    """:func:`_tariff_card_month` of an entry's settings, for a caller that
    holds them rather than the entry: the config flow's answers."""
    d = _parse_iso_date(data.get(CONF_TARIFF_CARD_DATE)) or _parse_iso_date(
        data.get(CONF_CONTRACT_START_DATE)
    )
    if d is None:
        return None
    return date(d.year, d.month, 1)


def signing_day_of(data: Mapping[str, Any]) -> date | None:
    """The last day the household can have signed on: the tariff card date
    where its settings say that is the day (``CONF_SIGNED_ON_CARD_DATE``), else
    the day its supply began, or ``None`` with neither. A card issued later in
    the month cannot be the one it signed: with a start on 1 March 2026 alone,
    Mega's Cosy Fixed was priced on the card of the 12th, 17,20 c/kWh for
    14,67."""
    signed = data.get(CONF_SIGNED_ON_CARD_DATE)
    return _parse_iso_date(
        data.get(CONF_TARIFF_CARD_DATE if signed else CONF_CONTRACT_START_DATE)
    )


def resolve_signed_feed_in_floor(
    entry: ConfigEntry, snap: SupplierSnapshot
) -> SupplierSnapshot:
    """``snap`` without the feed-in floor where the card the household signed
    did not grant one.

    A product read off a later card than the one signed takes its terms, and
    a guaranteed minimum is not always among the earlier issue's: EnergyVision's
    Goedkope stroom put "garanderen wij in elk geval 1 €cent/kWh" on its June
    2025 card (``Contract.feed_in_floor_from``), and the November 2024 to
    March 2025 issues print no floor. A signing month before that drops the
    floor; one from it, or none known, keeps the card read's terms.

    Only on the entry's own contract, the one the signing month is about: a
    proxy carrying this entry's dates and another contract's card keeps that
    card's floor.
    """
    since = feed_in_floor_from(snap.supplier, snap.contract)
    inj = snap.injection
    if since is None or inj is None or inj.minimum is None:
        return snap
    data = entry.data
    if (data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)) != (
        snap.supplier,
        snap.contract,
    ):
        return snap
    signed = _tariff_card_month(entry)
    if signed is None or signed >= since:
        return snap
    return replace(snap, injection=replace(inj, minimum=None))
