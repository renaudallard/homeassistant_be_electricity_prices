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

"""The names Mega files a product's cards under, and the days of a month it
issued them on.

The CDN keeps every card under a name that gives its month twice and, before
the second, the day it came out:

    Mega-FR-EL-B2C-WL-122026-Cosy1112.pdf

is Cosy Flex's of 11 December 2026. Every product has a card of the 1st, and
in a third of the product months of 2026 more came after it, most with another
discount for a new customer and some at another price: Cosy Fixed was sold at
14,62 c/kWh up to 5 March 2026 and at 17,13 from the 6th. The listing links the
running month's newest card only, and no professional card but the SME pair, so
for any other the days are asked for one by one: a name with no card under it
answers a HEAD with a web page. A name with no day in it,
"Offpeak-Impact-Var", is the month's one card.

The professional cards came out on the days the residential ones did in every
month from January 2024 to December 2026, so for the running month the days
the listing shows are enough.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta

import aiohttp

from ._pdf import head_or_raise, is_missing_card_error
from ._validity import end_of_month
from .base import ExtractorError

# The -MMYYYY- segment of a card's file name.
_MMYYYY_RE = re.compile(r"-(\d{2})\d{4}-")

# How many names are asked at once.
_BATCH = 8


def month_segment(url: str) -> re.Match[str] | None:
    """The first -MMYYYY- segment of ``url``'s file name, the part after its
    last slash and before the ".pdf" it ends in, or ``None``.

    Searched for inside those bounds rather than checked ahead from each
    candidate: that check read the rest of the name again from every one, so
    a name made of such segments cost the square of its length. A line break
    ending ``url`` is passed over, as ``$`` passes over it.
    """
    end = len(url) - 1 if url.endswith("\n") else len(url)
    if not url.endswith(".pdf", 0, end):
        return None
    return _MMYYYY_RE.search(url, url.rfind("/", 0, end) + 1, end - len(".pdf"))


def issued_on(url: str, day: date) -> str:
    """The name ``url``'s card goes by when it is issued on ``day``: the month
    moved in both places, and the day before the second. The day can sit
    before a variant ("Smart2204-Fixed"), and a name may hold none."""
    month = month_segment(url)
    if month is None:
        return url
    tail = re.sub(
        rf"\d{{2}}{month[1]}(?=[-.])", f"{day:%d%m}", url[month.end() :], count=1
    )
    return f"{url[: month.start()]}-{day:%m%Y}-{tail}"


def days_listed(listing: str, month: date) -> set[int] | None:
    """The days of ``month`` the cards ``listing`` links came out on, or
    ``None`` where it links none that says so. A name has no digit before its
    day, so nothing is read twice: this runs on Home Assistant's event loop."""
    found = re.findall(
        rf"-{month:%m%Y}-[^\"\s\d]{{0,60}}+(\d{{2}}){month:%m}(?=[-.])", listing
    )
    return set(map(int, found)) or None


async def is_filed(session: aiohttp.ClientSession, url: str) -> bool:
    """Whether Mega files a card at ``url``. A failure that does not say so
    raises: taken for a missing card, it would hide a later one."""
    try:
        await head_or_raise(session, url)
    except ExtractorError as err:
        if not is_missing_card_error(str(err)):
            raise
        return False
    return True


async def issued_cards(
    session: aiohttp.ClientSession,
    urls: list[str],
    until: date,
    days: set[int] | None = None,
) -> dict[date, str]:
    """The cards of one product Mega issued in ``until``'s month up to that
    day, by the day each came out, or nothing where it has none that month.
    ``days`` are the only ones to ask for beside the 1st, where they are known.

    ``urls`` are the names the card of the 1st may have, likeliest first, and
    the later days are asked under the first of them that is filed: on 15 May
    2026 a Zen Fixed came out as "-Fix" while the listing stayed on "-Fixed".
    """
    first = until.replace(day=1)
    for url in urls:
        if not await is_filed(session, url):
            continue
        issued = {first: url}
        after = [first + timedelta(days=n) for n in range(1, until.day)]
        names = [
            (day, issued_on(url, day))
            for day in after
            if days is None or day.day in days
        ]
        later = [(day, name) for day, name in names if name != url]
        for at in range(0, len(later), _BATCH):
            batch = later[at : at + _BATCH]
            answers = await asyncio.gather(
                *(is_filed(session, name) for _day, name in batch),
                return_exceptions=True,
            )
            for (day, name), answer in zip(batch, answers, strict=True):
                if isinstance(answer, BaseException):
                    raise answer
                if answer:
                    issued[day] = name
        return issued
    return {}


def card_on_day(issued: dict[date, str], day: date) -> tuple[str, str]:
    """The one of a month's ``issued`` cards in force on ``day``, and the days
    it was sold on, "2026-04-08 to 2026-04-21". The cards all name the month,
    and the "Publié le" on each is the day its file was made, which moves when
    Mega files a card again under its name."""
    since = max(first for first in issued if first <= day)
    later = [first - timedelta(days=1) for first in issued if first > day]
    until = min(later, default=end_of_month(day.year, day.month))
    return issued[since], f"{since} to {until}"
