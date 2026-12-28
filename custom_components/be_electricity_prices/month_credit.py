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

"""A month's bill, with its share of the welcome credit the year was granted.

The entry's own running month (``coordinator_costs.py``) and the last month of
a contract left in it (``contract_periods.py``) are both the year's bill over a
shorter window, and both take the credit off the year's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import date, timedelta

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .cohort import signing_month_snapshot
from .const import (
    CONF_CONTRACT,
    CONF_REGION,
    CONF_SOLAR_REGIME,
    SOLAR_REGIME_COMPENSATION,
    WELCOME_CREDIT_ANNIVERSARY,
)
from .first_year import first_year_volume
from .providers.base import SupplierExtractor, SupplierSnapshot
from .signing_month import credited_from
from .welcome_credit import (
    FirstYearVolume,
    grants_a_welcome_credit,
    last_credited_day,
)
from .ytd_cost import window_welcome_credit


def credit_accrued_before(
    signing: SupplierSnapshot, start: date | None, year_from: date, month_from: date
) -> bool:
    """Whether a welcome credit can have reached the year's days before the
    month, which is when the month's share has to be told from the year's.

    A lump is credited on one day, so it counts only where that day fell
    among them; a pro-rata credit accrues on every first-year day that did.
    """
    if start is None or month_from <= max(start, year_from):
        return False
    if not grants_a_welcome_credit(signing):
        return False
    last = last_credited_day(signing, start)
    if signing.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY:
        return year_from <= last < month_from
    return last >= year_from


# What both walks leave as sums over their days, so the year's less the
# month's are the year's to the day before the month.
_SUMMED = (
    "welcome_credit_eligible_eur",
    "consumption_ytd_kwh",
    "injection_ytd_kwh",
    "energy_component_ytd_eur",
    "credit_energy_component_eur",
    "credit_consumption_kwh",
)


def credit_before_month(
    signing: SupplierSnapshot,
    entry: ConfigEntry,
    year_from: date,
    month_from: date,
    year: Mapping[str, float],
    month: Mapping[str, float],
    metered: FirstYearVolume | None = None,
) -> float:
    """The welcome credit the year to date had reached by the day before the
    month, off the breakdowns of both walks, and on the first contract year's
    own volume once it has closed, as the year's walk priced it.

    Nothing where the credit cannot have reached those days. A lump paid in
    them is the year's own, which keeps one value once paid. A pro-rata credit
    is priced on the year's figures less the month's: each walk leaves sums
    over its own days, so what is left is the year to the day before the month,
    which then needs no walk of its own. A third one over those days cost a
    year's walk on every tick: 0,26 s on a per-day walk and 0,81 s on a
    per-hour one, on a Raspberry Pi.
    """
    start = credited_from(entry)
    if not credit_accrued_before(signing, start, year_from, month_from):
        return 0.0
    if signing.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY:
        return year.get("welcome_credit_eur", 0.0)
    earlier = {key: year.get(key, 0.0) - month.get(key, 0.0) for key in _SUMMED}
    return window_welcome_credit(
        signing,
        entry,
        year_from,
        month_from - timedelta(days=1),
        earlier["welcome_credit_eligible_eur"],
        earlier,
        metered,
    )


async def month_bill(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    card: SupplierSnapshot,
    entry: ConfigEntry,
    bill: Callable[..., Awaitable[float | None]],
    year: Mapping[str, float],
    year_from: date,
    month_from: date,
    *,
    cached_only: bool = False,
) -> tuple[float | None, dict[str, float], SupplierSnapshot]:
    """``bill``, ``entry``'s bill on ``card``, from ``month_from`` on, with
    the breakdown of that walk and the card the contract was signed on.
    ``year`` is the breakdown the same bill left from ``year_from``.

    Billed on its own window but for the welcome credit, which is the year's
    to date less the year's to the day before the month. Capped on its own
    window, a month whose charges fell under its share of the credit took less
    of it than the year does over the same days, so the months stopped adding
    up to the year: 0,77 EUR over July to September on a 2.500 kWh GS1800V
    contract signed on 10 July. Not under compensation, where the month nets
    its own window and a per-kWh credit is valued on that window's net share: a
    summer of export pulls the year's share below what came before, which
    showed July and August a negative credit, and such months do not add up to
    the year anyway.
    """
    month: dict[str, float] = {}
    cost = await bill(breakdown=month, window_start_override=month_from)
    # The card the welcome credit is read off, the same row the year's walk
    # just resolved, so a cache hit.
    signing = await signing_month_snapshot(
        hass,
        session,
        extractor,
        entry.data[CONF_CONTRACT],
        entry.data.get(CONF_REGION, ""),
        entry,
        card,
        cached_only=cached_only,
    )
    if (
        cost is not None
        and entry.data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_COMPENSATION
    ):
        credit = year.get("welcome_credit_eur", 0.0) - credit_before_month(
            signing,
            entry,
            year_from,
            month_from,
            year,
            month,
            await first_year_volume(hass, entry, signing, year_from),
        )
        cost += month.get("welcome_credit_eur", 0.0) - credit
        # The credit the published figure carries, not the one the month's own
        # window capped.
        month["welcome_credit_eur"] = credit
    return cost, month, signing
