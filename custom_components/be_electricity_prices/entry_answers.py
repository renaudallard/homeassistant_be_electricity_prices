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

"""The answers an entry gave that decide how its card is resolved.

Each reads one stored answer and, where the answer only means something on
some cards, asks the registry about the card in hand. Split out of
``snapshot_resolve``, which applies them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from homeassistant.config_entries import ConfigEntry

from .const import (
    CONF_CONTRACT,
    CONF_CUSTOM_PROFESSIONAL,
    CONF_CUSTOM_VAT_RATE,
    CONF_DIRECT_DEBIT,
    CONF_DOMICILED,
    CONF_GREEN_OPTION,
    CONF_INCLUDE_VAT,
    CONF_LEFT_FOR,
    CONF_METER,
    CONF_QUARTER_HOURLY,
    CONF_REGION,
    CONF_SUPPLIER,
    DEFAULT_DIRECT_DEBIT,
    DEFAULT_DOMICILED,
    DEFAULT_GREEN_OPTION,
    DEFAULT_INCLUDE_VAT,
    METER_EXCLUSIVE_NIGHT,
    REGION_FLANDERS,
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
)
from .providers import (
    is_professional,
    offers_direct_debit,
    offers_green_option,
    offers_quarter_hourly,
    sold_without_domicile,
    withdrawn_on,
)
from .providers.base import SupplierSnapshot


def _include_vat(entry: ConfigEntry) -> bool:
    """Whether this entry wants its prices VAT-inclusive.

    Inert on a card printed VAT-inclusive, as residential cards are; it only
    bites on one published excluding VAT, a professional card or Ecopower's.

    The expert custom supplier never asks: its tax step answers instead. Only
    a business that deducts VAT, which ticks Business contract and types a 0
    rate, bills excluding it. A household types 0 too when its figures are
    VAT-inclusive, and still pays VAT on a card printed without it. Its own
    card bills the same either way, since apply_vat leaves a 0 rate alone and
    grosses a positive one as the default did, but a card printed excluding
    VAT quoted for it on the compare page is put onto the basis the entry
    bills on.
    """
    data = entry.data
    if CONF_INCLUDE_VAT not in data and data.get(CONF_SUPPLIER) == SUPPLIER_CUSTOM:
        # Unset, the rate is the month's residential one, never zero.
        rate = data.get(CONF_CUSTOM_VAT_RATE)
        if rate is None or float(rate) > 0.0:
            return True
        return not data.get(CONF_CUSTOM_PROFESSIONAL, False)
    return bool(data.get(CONF_INCLUDE_VAT, DEFAULT_INCLUDE_VAT))


def _quarter_hourly(entry: ConfigEntry, snap: SupplierSnapshot) -> bool:
    """Whether this snapshot should settle per quarter-hour for this entry.

    Both halves have to agree, exactly as the injection and month-index
    registry flags do. The stored answer alone would keep billing per quarter
    after a supplier withdrew the option; the registry flag alone knows the
    product offers a choice but not which side this household took.

    The registry half is asked about the CARD in hand, not about the entry's
    own contract, because the compare page resolves an alternative supplier's
    snapshot through a proxy that carries the user's ``supplier`` /
    ``contract``. Reading those would take a Frank customer's answer and
    settle a Mega card per quarter-hour, which Mega does not sell. Asking the
    snapshot keeps the entry's own card on exactly the same path (the two
    contracts are the same one there) and carries the preference across only
    where the target really offers the choice.
    """
    if not bool(entry.data.get(CONF_QUARTER_HOURLY, False)):
        return False
    return offers_quarter_hourly(snap.supplier, snap.contract)


def _direct_debit(entry: ConfigEntry, snap: SupplierSnapshot) -> bool:
    """Whether this entry's standing charge takes the card's direct-debit cut.

    Both halves have to agree, for the reason :func:`_quarter_hourly` gives,
    and the registry half is asked about the CARD in hand for the same one:
    the compare page resolves an alternative supplier's snapshot through a
    proxy carrying the user's own supplier and contract, and how a household
    pays is a fact about the household, so it should follow it onto a target
    whose card prices it, and nowhere else.
    """
    if not bool(entry.data.get(CONF_DIRECT_DEBIT, DEFAULT_DIRECT_DEBIT)):
        return False
    return offers_direct_debit(snap.supplier, snap.contract)


def resolve_loyalty(
    entry: ConfigEntry, snapshot: SupplierSnapshot, *, direct_debit: bool | None = None
) -> SupplierSnapshot:
    """``snapshot`` with the loyalty discounts this entry can be owed, alone.

    They are for a customer who pays by direct debit, as the entry answered or
    ``direct_debit`` says, and a card may deny them to an exclusive-night
    meter. And for a customer of the contract itself: another one, quoted or
    ranked through a proxy carrying this entry's settings, is one the household
    would be new to.
    """
    if not snapshot.loyalty_discounts:
        return snapshot
    data = entry.data
    if direct_debit is None:
        direct_debit = bool(data.get(CONF_DIRECT_DEBIT, DEFAULT_DIRECT_DEBIT))
    own = (data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)) == (
        snapshot.supplier,
        snapshot.contract,
    )
    night = data.get(CONF_METER) == METER_EXCLUSIVE_NIGHT
    owed = tuple(
        discount
        for discount in snapshot.loyalty_discounts
        if own and direct_debit and not (night and discount.excludes_night_meter)
    )
    return replace(snapshot, loyalty_discounts=owed)


def resolve_leaving(entry: ConfigEntry, snapshot: SupplierSnapshot) -> SupplierSnapshot:
    """``snapshot`` without what its card has a contract that ends owe or be
    owed, on one the social tariff took the place of: the household keeps its
    supplier, which bills it on and closes nothing."""
    if entry.data.get(CONF_LEFT_FOR) != SUPPLIER_SOCIAL:
        return snapshot
    return replace(snapshot, minimum_fee=None, welcome_credit_rest_on_leaving=False)


def _green_option(entry: ConfigEntry, snap: SupplierSnapshot) -> bool:
    """Whether this entry takes the card's green electricity option.

    Both halves, the card in hand asked, for the reason :func:`_direct_debit`
    gives: wanting green electricity is the household's choice, so on the
    comparison page it follows the household onto a target whose card prices
    the option, and nowhere else.
    """
    if not bool(entry.data.get(CONF_GREEN_OPTION, DEFAULT_GREEN_OPTION)):
        return False
    return offers_green_option(snap.supplier, snap.contract)


def asks_domicile(
    region: str | None, supplier: str | None, contract: str | None
) -> bool:
    """Whether the energy fund of this card depends on a domicile.

    Only in Flanders, which alone levies the fund, and only on a residential
    supplier card: a professional one prints the non-residential rate
    already, and so does a product sold to a connection nobody is domiciled
    at, the social tariff exempts a protected customer either way, and the
    custom supplier bills the fund typed on its tax step.
    """
    return (
        region == REGION_FLANDERS
        and supplier not in (SUPPLIER_CUSTOM, SUPPLIER_SOCIAL)
        and not is_professional(supplier, contract)
        and not sold_without_domicile(supplier, contract)
    )


def _domicile_answer(data: Mapping[str, Any]) -> bool:
    """Whether someone is domiciled at the connection, as the household
    answered, and not on a product sold where nobody is, which is not asked."""
    if sold_without_domicile(data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)):
        return False
    return bool(data.get(CONF_DOMICILED, DEFAULT_DOMICILED))


def bills_fund_table(data: Mapping[str, Any]) -> bool:
    """Whether the Flemish table is read for these settings (energy_fund.py):
    they say nobody is domiciled at a Flemish connection, or are those of a
    professional product no longer sold, whose last card prints the rate of
    its own year (``snapshot_resolve``)."""
    if data.get(CONF_REGION) != REGION_FLANDERS:
        return False
    supplier, contract = data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)
    return not _domicile_answer(data) or (
        is_professional(supplier, contract)
        and withdrawn_on(supplier, contract) is not None
    )


def _domiciled(entry: ConfigEntry, snap: SupplierSnapshot) -> bool:
    """Whether this entry's card bills the domiciled energy fund it prints.

    A domicile is a fact about the household, so on the comparison page it
    follows the household onto a target card, asked about the card in hand
    for the reason :func:`_direct_debit` gives: an Engie Empty House
    household is quoted a residential target as nobody domiciled.
    """
    if _domicile_answer(entry.data):
        return True
    return not asks_domicile(entry.data.get(CONF_REGION), snap.supplier, snap.contract)


def _custom_professional(entry: ConfigEntry, snap: SupplierSnapshot) -> bool:
    """Whether a custom formula entry is a business keeping its typed levies.

    The registry says which supplier cards are professional, and the expert
    custom supplier has no card for it to describe: the household says so on
    the tax step instead. A business there owes the professional excise and
    energy contribution it typed, which the residential corrections below
    would otherwise replace. Asked about the CARD in hand for the reason
    :func:`_quarter_hourly` gives: the compare page resolves another
    supplier's card through a proxy carrying this entry's data, and the
    answer describes the levies typed here, not that card's.
    """
    if snap.supplier != SUPPLIER_CUSTOM:
        return False
    return bool(entry.data.get(CONF_CUSTOM_PROFESSIONAL, False))
