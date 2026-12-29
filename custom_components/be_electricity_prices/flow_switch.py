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

"""The contract's dates and the supplier switch, as the flow asks for them.

The start, end and tariff-card dates the contract step offers and checks,
and the options menu's record-a-switch and remove-the-last-switch pair:
the one date a switch asks for, the checks it has to pass, and what
recording or removing it does to the entry's data. Split out of
``flow_schemas.py``; ``config_flow.py`` keeps the step handlers.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any, cast

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import (
    BooleanSelector,
    DateSelector,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ANALOG_REPLACED,
    CONF_CONTRACT,
    CONF_CONTRACT_END_DATE,
    CONF_CONTRACT_START_DATE,
    CONF_CUSTOM_SUPPLIER,
    CONF_DIRECT_DEBIT,
    CONF_LEFT_ON,
    CONF_MANUAL_WELCOME_DISCOUNT,
    CONF_MANUAL_YEARLY_FEE,
    CONF_PREVIOUS_CONTRACTS,
    CONF_QUARTER_HOURLY,
    CONF_REGION,
    CONF_RENEWED,
    CONF_SIGNED_ON_CARD_DATE,
    CONF_SUPPLIER,
    CONF_SWITCH_DATE,
    CONF_TARIFF_CARD_DATE,
    CONF_YTD_FROM_CONTRACT_START,
    DEFAULT_DIRECT_DEBIT,
    MANUAL_PER_KWH_KEYS,
    REGION_FLANDERS,
    SUPPLIER_CUSTOM,
)
from .providers import asks_direct_debit, signing_cards, takes_signing_rate
from .providers import get as get_extractor
from .providers.base import MinimumFee
from .snapshot_resolve import analog_meter

# The three optional dates the contract step asks.
_CONTRACT_DATE_KEYS: tuple[str, ...] = (
    CONF_CONTRACT_START_DATE,
    CONF_TARIFF_CARD_DATE,
    CONF_CONTRACT_END_DATE,
)

# The box removing the dates a step holds, which Home Assistant's date field
# cannot empty: ha-selector-date offers no clear button. Never stored.
_REMOVE_DATES = "remove_dates"

# What the box removes: the contract's dates with the signing day box, which
# is refused without the tariff card date, and the analog meter's replacement
# day. Each step's form holds only its own.
_REMOVED_ANSWERS = frozenset(
    {*_CONTRACT_DATE_KEYS, CONF_SIGNED_ON_CARD_DATE, CONF_ANALOG_REPLACED}
)


def _add_contract_date_fields(
    fields: dict[Any, Any],
    defaults: dict[str, Any],
    *,
    by_day: bool = False,
    shown: Mapping[str, Any] | None = None,
) -> None:
    """Append the optional contract start / tariff card / end date pickers,
    for a supplier that reads cards by day (``by_day``) the box saying the
    tariff card date is the day the household signed, and with a date on the
    form the box removing them: the answers ``shown`` again after an error,
    else ``defaults``.

    Pre-filled with the stored value as a *suggestion* (not a default) on the
    options / reconfigure pass, so a date left out of ``user_input`` is
    removed: the step handler pops it. A ``default`` would re-inject the
    stored value on a blank submit, making the date unclearable. The frontend's
    date field cannot be emptied, so where a date is on the form the step also
    offers the box removing them (``_REMOVE_DATES``, :func:`_without_dates`).
    """
    date_selector = DateSelector()
    for key in _CONTRACT_DATE_KEYS:
        stored = defaults.get(key)
        if stored:
            fields[vol.Optional(key, description={"suggested_value": stored})] = (
                date_selector
            )
        else:
            fields[vol.Optional(key)] = date_selector
    # Sits with the dates because it is meaningless without a start date, and
    # this is the only step that collects one. A plain default (rather than a
    # suggested_value) is right here: an unticked box DOES reach user_input as
    # False, so there is nothing to clear and nothing to re-inject.
    fields[
        vol.Optional(
            CONF_YTD_FROM_CONTRACT_START,
            default=bool(defaults.get(CONF_YTD_FROM_CONTRACT_START, False)),
        )
    ] = BooleanSelector()
    if by_day:
        fields[
            vol.Optional(
                CONF_SIGNED_ON_CARD_DATE,
                default=bool(defaults.get(CONF_SIGNED_ON_CARD_DATE, False)),
            )
        ] = BooleanSelector()
    on_form = defaults if shown is None else shown
    if any(on_form.get(key) for key in _CONTRACT_DATE_KEYS):
        fields[vol.Optional(_REMOVE_DATES, default=False)] = BooleanSelector()


def _without_dates(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """``user_input`` without the box removing the dates (``_REMOVE_DATES``),
    and, where it was ticked, without the dates it removes either: a date left
    out is removed, as one blanked by a caller other than the frontend is."""
    drop = _REMOVED_ANSWERS if user_input.get(_REMOVE_DATES) else frozenset()
    return {
        key: value
        for key, value in user_input.items()
        if key != _REMOVE_DATES and key not in drop
    }


def _validate_contract_dates(
    user_input: dict[str, Any],
    data: Mapping[str, Any] | None = None,
    stored: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Reject a future start, a card date in a month still to come (a day
    still to come where it is the day signed), an end date not after the
    start, a start before the last recorded supplier switch, or a signing
    month whose card the integration does not read for a withdrawn product.

    All three fields are independently optional: an end date without a start
    date is fine (a bare renewal reminder), so the ordering check only fires
    when both are present.

    The card date is checked only against today. It is NOT required to fall on
    or before the start date, which looks like the obvious guard and is wrong:
    a renewal re-signs a supply that began years ago onto this month's card, so
    a card date after the start date is as ordinary as one before it.

    ``data`` is the entry's settings, for its recorded switches. The contract
    configured is the one supplying since the last of them, so it cannot have
    started before it: the year would price the contract left only from that
    start, and the cohort would look the signing card up a month too early.

    The signing month is the card month, else the start date's, as the
    cohort reads it (``signing_month_of``). Outside the cards whose formulas
    a withdrawn product is read on (``Contract.signing_cards_from``) no card
    would be read for it, and each month would bill on its own card's
    formulas, the last card's once there is none, without a word. So the
    field that gave the month is refused, naming the months read
    (:func:`_signing_cards_placeholders`), unless it is the month ``stored``,
    the entry's settings before this edit, already holds on the same
    contract: an entry set up before the check, or before the months were
    known, would otherwise be refused every edit, whatever it changed.
    """
    from .contract_periods import recorded_contracts
    from .signing_month import _parse_iso_date, signing_month_of

    errors: dict[str, str] = {}
    start = _parse_iso_date(user_input.get(CONF_CONTRACT_START_DATE))
    card = _parse_iso_date(user_input.get(CONF_TARIFF_CARD_DATE))
    end = _parse_iso_date(user_input.get(CONF_CONTRACT_END_DATE))
    today = dt_util.now().date()
    records = recorded_contracts(data or {})
    if start is not None and start > today:
        errors[CONF_CONTRACT_START_DATE] = "start_date_in_future"
    elif start is not None and records and start < records[-1][0]:
        errors[CONF_CONTRACT_START_DATE] = "start_date_before_switch"
    # Any day of a month names that month's card, so one still to come in
    # this month is this month's card. Where it is the day signed (Bolt), the
    # day is the answer, and it cannot be ahead of today.
    by_day = bool(user_input.get(CONF_SIGNED_ON_CARD_DATE))
    if card is None and by_day:
        errors[CONF_SIGNED_ON_CARD_DATE] = "signing_day_needs_card_date"
    elif card is not None and by_day and card > today:
        errors[CONF_TARIFF_CARD_DATE] = "signing_day_in_future"
    elif card is not None and card.replace(day=1) > today.replace(day=1):
        errors[CONF_TARIFF_CARD_DATE] = "card_date_in_future"
    if start is not None and end is not None and end <= start:
        errors[CONF_CONTRACT_END_DATE] = "end_before_start"
    answers = {**(data or {}), **user_input}
    signed = signing_month_of(user_input)
    window = signing_cards(answers.get(CONF_SUPPLIER), answers.get(CONF_CONTRACT))
    kept = (
        stored is not None
        and not _another_contract(stored, answers)
        and signing_month_of(stored) == signed
    )
    if (
        signed is not None
        and window is not None
        and not kept
        and not window[0] <= signed <= window[1]
    ):
        errors.setdefault(
            CONF_TARIFF_CARD_DATE if card is not None else CONF_CONTRACT_START_DATE,
            "card_month_unread",
        )
    return errors


def _signing_cards_placeholders(data: Mapping[str, Any]) -> dict[str, str] | None:
    """The first and last card month the ``card_month_unread`` error names
    for the contract in ``data``, or None for one that refuses no month."""
    window = signing_cards(data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT))
    if window is None:
        return None
    return {"first_card": f"{window[0]:%m/%Y}", "last_card": f"{window[1]:%m/%Y}"}


_MANUAL_RATE_KEYS: tuple[str, ...] = (
    *MANUAL_PER_KWH_KEYS,
    CONF_MANUAL_YEARLY_FEE,
    CONF_MANUAL_WELCOME_DISCOUNT,
)


def _another_contract(stored: Mapping[str, Any], data: Mapping[str, Any]) -> bool:
    """Whether ``data`` has moved off the stored entry's supplier, contract or
    region, so the stored contract's card and typed signing rate no longer
    describe the one being set up."""
    return any(
        data.get(key) != stored.get(key)
        for key in (CONF_SUPPLIER, CONF_CONTRACT, CONF_REGION)
    )


def _left_signing_rate(
    stored: Mapping[str, Any] | None, data: Mapping[str, Any]
) -> bool:
    """Whether the signing figures in ``data`` are of a contract the entry has
    left: it moved off the ``stored`` one, or it is asked for no per-kWh
    figure and holds some. Offered there, the fee beside them would
    be saved without them and pass for this contract's own."""
    return (stored is not None and _another_contract(stored, data)) or (
        not takes_signing_rate(data) and any(key in data for key in MANUAL_PER_KWH_KEYS)
    )


def _drop_left_contract_answers(
    stored: Mapping[str, Any], data: dict[str, Any]
) -> None:
    """Forget the stored contract's dates and settlement once an edit has moved
    to another supplier or region, so their steps start from nothing.

    Run on the entry step, before a contract is picked, where moving off the
    stored supplier or region is what ``_another_contract`` reads. Pre-filled,
    the dates were submitted as the new contract's own, and the card month put
    it on the card of the month the old one was signed, which a newly typed
    start date does not override (``_tariff_card_month``). A supply that
    began in an earlier year cannot be recorded as a switch, so this edit is how
    such a change is made. The box billing the year from the start date goes
    with them, as ``_record_switch`` drops it. So does the settlement answer,
    which is the household's arrangement with the supplier it leaves: ticked
    for Frank's quarter-hour grid and submitted as shown, it made a Bolt
    variable card dynamic. Only an answer still holding the stored value goes:
    the start date a recorded switch has just moved to the switch day is the
    new contract's own. So is a stored start date on the day of the last
    switch recorded this year (``_removable_switch``), whichever supplier the
    edit moves to: it is the day the contract after the switch began, so
    correcting the supplier picked at the switch keeps it.
    """
    if not _another_contract(stored, data):
        return
    switch = _removable_switch(stored, dt_util.now().date())
    starts_on_switch = switch is not None and (
        stored.get(CONF_CONTRACT_START_DATE) == switch[0].isoformat()
    )
    for key in (
        *_CONTRACT_DATE_KEYS,
        CONF_YTD_FROM_CONTRACT_START,
        CONF_SIGNED_ON_CARD_DATE,
        CONF_QUARTER_HOURLY,
    ):
        if key == CONF_CONTRACT_START_DATE and starts_on_switch:
            continue
        if key in data and data[key] == stored.get(key):
            del data[key]


def _carried_card_month(
    stored: Mapping[str, Any] | None,
    data: Mapping[str, Any],
    user_input: Mapping[str, Any],
) -> bool:
    """Whether the contract step came back on another contract with the stored
    contract's card month as the form showed it.

    The step's schema is built before the contract is picked, so on an edit
    that keeps the supplier and region the box offers the month the contract
    being left was signed, and that month wins over the start date. A month
    typed differently is the new contract's own, and so is any month once the
    box has been asked again empty (``data`` then holds none).
    """
    if stored is None or user_input.get(CONF_CONTRACT) == stored.get(CONF_CONTRACT):
        return False
    month = user_input.get(CONF_TARIFF_CARD_DATE)
    return month is not None and month == data.get(CONF_TARIFF_CARD_DATE)


def _asks_renewed(hass: HomeAssistant, entry: ConfigEntry, today: date) -> bool:
    """Whether what ``entry``'s contract owes when left early depends on its
    start date being a renewal's (``CONF_RENEWED``): on the card it was signed
    on, else today's, and on a new customer's first year while the entry holds
    neither. Not where a switch recorded on that date says what came before,
    which a typed card does not unless the household named another supplier.
    What is left of a term shrinks by the day, so the first day a switch can
    still be recorded for tells."""
    from .compare_inputs import _QuoteEntry
    from .contract_periods import recorded_contracts
    from .coordinator import BePricesCoordinator
    from .fees import owed_share
    from .signing_card import billed_signing_card
    from .signing_month import _parse_iso_date, real_supplier, signing_month_of

    data = entry.data
    start = _parse_iso_date(data.get(CONF_CONTRACT_START_DATE))
    signed = signing_month_of(data)
    if start is None or signed is None:
        return False
    if any(
        until == start
        and (
            before.get(CONF_SUPPLIER) != SUPPLIER_CUSTOM
            or real_supplier(before) not in (SUPPLIER_CUSTOM, real_supplier(data))
        )
        for until, before in recorded_contracts(data)
    ):
        return False
    owed: MinimumFee | None = MinimumFee(months=12, new_customer=True)
    coord = getattr(entry, "runtime_data", None)
    if isinstance(coord, BePricesCoordinator):
        card = coord._snapshot_raw
        card = (
            billed_signing_card(
                hass,
                get_extractor(data[CONF_SUPPLIER]),
                data[CONF_CONTRACT],
                data.get(CONF_REGION, ""),
                signed,
                entry,
                card,
            )
            or card
        )
        if card is not None:
            owed = card.minimum_fee
    last = max(start, date(today.year - 1, 12, 31))
    left = {**data, CONF_LEFT_ON: (last + timedelta(days=1)).isoformat()}
    new, renewed = (
        owed_share(
            cast(ConfigEntry, _QuoteEntry(data={**left, CONF_RENEWED: answer})),
            last,
            owed,
        )
        for answer in (False, True)
    )
    return new != renewed


def _switch_schema(
    today: date, data: Mapping[str, Any], *, ask_renewed: bool = False
) -> vol.Schema:
    """What a supplier switch asks: the new contract's first day, how the
    household paid the contract it leaves where that decides what it cost and
    ``data``, the entry's settings, holds no answer, and with ``ask_renewed``
    (:func:`_asks_renewed`) whether that contract was a renewal. Only an entry
    set up before its product asked how it is paid holds no answer, and nothing
    asks once it has left."""
    fields: dict[Any, Any] = {
        vol.Required(CONF_SWITCH_DATE, default=today.isoformat()): DateSelector()
    }
    if CONF_DIRECT_DEBIT not in data and asks_direct_debit(
        data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)
    ):
        fields[vol.Optional(CONF_DIRECT_DEBIT, default=DEFAULT_DIRECT_DEBIT)] = (
            BooleanSelector()
        )
    if ask_renewed:
        fields[vol.Optional(CONF_RENEWED, default=False)] = BooleanSelector()
    return vol.Schema(fields)


def _validate_switch_date(
    data: Mapping[str, Any], user_input: dict[str, Any]
) -> dict[str, str]:
    """Refuse a switch date of another year, or that overlaps a recorded one.

    It has to fall in this year, whose bill it splits, and not after today,
    since the day is when the new contract started supplying, not when it will.
    On 1 January the contract being left has no day this year and nothing of it
    is priced, but it still says what the new one is owed: a customer of its
    supplier earns no new customer's credit. And after the last switch recorded,
    because each contract ends where the next begins, and after the start date
    of the contract being left, which cannot end before it began.
    """
    from .contract_periods import recorded_contracts
    from .signing_month import _parse_iso_date

    until = _parse_iso_date(user_input.get(CONF_SWITCH_DATE))
    today = dt_util.now().date()
    if until is None or until > today or until.year < today.year:
        return {CONF_SWITCH_DATE: "switch_date_outside_year"}
    records = recorded_contracts(data)
    if records and until <= records[-1][0]:
        return {CONF_SWITCH_DATE: "switch_date_before_last"}
    # The contract being left cannot end before it began.
    started = _parse_iso_date(data.get(CONF_CONTRACT_START_DATE))
    if started is not None and until <= started:
        return {CONF_SWITCH_DATE: "switch_date_before_start"}
    return {}


def _record_switch(data: Mapping[str, Any], until: date) -> dict[str, Any]:
    """The entry's settings with its current contract kept as the one held until
    the day before ``until``, ready for the new contract to be picked.

    The settings are kept whole, so the old contract is priced on exactly what
    was configured for it. The switches up to 1 January price nothing this
    year and are dropped, but for those that decide what the contract held into
    this year is owed (``records_behind``). The start date moves to the switch
    day, since the contract now being set up is the new one, and the answers
    that belonged to the old contract go: its card month, a typed signing rate,
    its end date, whether it was a renewal and the supplier a typed card named,
    none of which describe the new one. So does the box that bills the year from
    the contract start, which would leave the old contract out of the year.
    The meter's day hours and the card archive box are not kept with the old
    contract: every contract reads the entry's (``_ENTRY_FACTS``), so a later
    change reaches it.
    """
    from .contract_periods import _ENTRY_FACTS, recorded_contracts, records_behind

    held = {
        key: value
        for key, value in data.items()
        if key != CONF_PREVIOUS_CONTRACTS and key not in _ENTRY_FACTS
    }
    records = recorded_contracts(data)
    earlier = [r for r in records if r[0] <= date(until.year, 1, 1)]
    this_year = [*records[len(earlier) :], (until, held)]
    out = {
        **data,
        CONF_PREVIOUS_CONTRACTS: [
            *records_behind(this_year[0][1], earlier),
            *(
                {"until": when.isoformat(), "data": dict(settings)}
                for when, settings in this_year
            ),
        ],
        CONF_CONTRACT_START_DATE: until.isoformat(),
    }
    for key in (
        CONF_TARIFF_CARD_DATE,
        CONF_SIGNED_ON_CARD_DATE,
        CONF_CONTRACT_END_DATE,
        CONF_YTD_FROM_CONTRACT_START,
        CONF_RENEWED,
        CONF_CUSTOM_SUPPLIER,
        *_MANUAL_RATE_KEYS,
    ):
        out.pop(key, None)
    return out


def held_in_flanders(data: Mapping[str, Any]) -> bool:
    """Whether a contract kept at a recorded switch was held in Flanders. Its
    days are billed on the entry's day hours (``_ENTRY_FACTS``), so an entry
    that has moved to another region holds them for it."""
    from .contract_periods import recorded_contracts

    return any(
        settings.get(CONF_REGION) == REGION_FLANDERS
        for _until, settings in recorded_contracts(data)
    )


def _removable_switch(
    data: Mapping[str, Any], today: date
) -> tuple[date, Mapping[str, Any]] | None:
    """The last recorded switch, when it falls in ``today``'s year.

    Only a date of this year can still be recorded, so only such a switch can
    be a mistake worth undoing. One of an earlier year is a real change of
    supplier long settled.
    """
    from .contract_periods import recorded_contracts

    records = recorded_contracts(data)
    if not records or records[-1][0].year < today.year:
        return None
    return records[-1]


def _remove_last_switch(data: Mapping[str, Any]) -> dict[str, Any]:
    """The entry's settings as they stood before its last switch was recorded.

    ``_record_switch`` keeps those settings whole as the contract held until the
    switch, so they are put back as they were: the contract being left, its
    start date, card month, signing rate, end date and year-to-date box. The
    switches recorded before it stay. A switch recorded with the wrong date, or
    that never happened, has no other way out: a new one must be later than the
    last, and it would keep the contract set up since as the one left. The one
    exception is a question added after the switch was recorded: the copy holds
    no answer to it, so the entry's answer is kept rather than lost, the way
    the earlier contract's period reads it while the switch stands. So is the
    day the analog meter was replaced, or the blank given for it, where the
    copy holds none and the contract put back is not analog, even on a copy
    that answered the box unticked, whose period does not read it while the
    switch stands: the day is the connection's. The meter's day hours and the
    card archive box are the entry's whatever the copy holds, as they are while
    the switch stands. Whether the contract was a renewal goes, to be asked
    again when it is left.
    """
    from .contract_periods import (
        _unasked_facts,
        _with_entry_facts,
        recorded_contracts,
    )

    records = recorded_contracts(data)
    if not records:
        return dict(data)
    held = _with_entry_facts(records[-1][1], data)
    held.update(_unasked_facts(held, data))
    held.pop(CONF_PREVIOUS_CONTRACTS, None)
    held.pop(CONF_RENEWED, None)
    kept = [
        {"until": when.isoformat(), "data": dict(settings)}
        for when, settings in records[:-1]
    ]
    if kept:
        held[CONF_PREVIOUS_CONTRACTS] = kept
    if (
        CONF_ANALOG_REPLACED in data
        and CONF_ANALOG_REPLACED not in held
        and not analog_meter(held)
    ):
        held[CONF_ANALOG_REPLACED] = data[CONF_ANALOG_REPLACED]
    return held
