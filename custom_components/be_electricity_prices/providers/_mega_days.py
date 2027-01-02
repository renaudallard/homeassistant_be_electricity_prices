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

"""The cards Mega's listing links, the names it files a product's cards under,
and the days of a month it issued them on.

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
"Offpeak-Impact-Var", is the month's one card. Mega put the day in product by
product, Smart Fixed's from May 2024 and Online Flex's from September 2025, and
a new product's first cards may still have none (``with_undated``).

The professional cards came out on the days the residential ones did in every
month from January 2024 to December 2026, so for the running month the days
the listing shows are enough.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta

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


def next_month(year_month: date) -> date:
    """First day of the month after ``year_month``."""
    if year_month.month == 12:
        return date(year_month.year + 1, 1, 1)
    return date(year_month.year, year_month.month + 1, 1)


def in_month_of(url: str, day: date) -> date:
    """``day``, or the day nearest it of the month ``url``'s card is of. The
    listing may still show last month's cards on the 1st, or next month's on
    the last day."""
    month = month_segment(url)
    if month is None or not 1 <= int(month[1]) <= 12:
        return day
    first = datetime.strptime(month[0], "-%m%Y-").date()
    return min(max(day, first), end_of_month(first.year, first.month))


def issued_on(url: str, day: date) -> str:
    """The name ``url``'s card goes by when it is issued on ``day``: the month
    moved in both places, and the day before the second. The day can sit
    before a variant ("Smart2204-Fixed"), and a name may hold none."""
    month = month_segment(url)
    if month is None:
        return url
    tail = re.sub(
        rf"\d{{2}}{month[1]}(?=[-._])", f"{day:%d%m}", url[month.end() :], count=1
    )
    return f"{url[: month.start()]}-{day:%m%Y}-{tail}"


def with_undated(urls: list[str]) -> list[str]:
    """``urls``, then the same names without the day, for a month Mega did not
    put it in yet: Zen Fixed, a price for three years, was first sold in
    February 2026 on "022026-Zen-Fixed"."""
    undated = []
    for url in urls:
        month = month_segment(url)
        if month is not None:
            tail = url[month.end() :]
            tail = re.sub(rf"\d{{2}}{month[1]}(?=[-._])", "", tail, count=1)
            undated.append(url[: month.end()] + tail)
    return list(dict.fromkeys(urls + undated))


# The day a card's file name holds, and the month of that day.
_DAY_RE = re.compile(r"\d{2}(\d{2})(?=[-._])")


def _of_its_month(url: str) -> str:
    """``url``, a link of the listing, or the name of the month's first card
    where its day is one of another month.

    On 1 January 2027 the listing had moved to the new month and kept the days
    of December's cards: "012027-Smart1112-Fixed", which the CDN answers with a
    web page, while it held "012027-Smart0101-Fixed". None of the 1482 names
    the card archive read before had a day of another month.
    """
    month = month_segment(url)
    day = None if month is None else _DAY_RE.search(url, month.end())
    if month is None or day is None or day[1] == month[1]:
        return url
    return f"{url[: day.start()]}01{month[1]}{url[day.end() :]}"


# A product's link on the listing: `<a data-product-element="Smart Fixed" ...
# href="...">`. The gas ones say "Mega-FR-NG", the SME pair's "B2B", and since
# 2 January 2027 a product has a second link, to its feed-in card.
_TAG_RE = re.compile(r'data-product-element="([^">]{1,80})"([^>]*+)')
_CARD = (
    r'href="(https://my\.mega\.be/resources/tarif/'
    r'Mega-FR-EL-B2C-([A-Z]{2})-\d{6}-[^"\s]{1,80}'
)
_CARD_RE = re.compile(_CARD + r'(?<!_Inj)\.pdf)"')
_FEED_IN_CARD_RE = re.compile(_CARD + r'_Inj\.pdf)"')


def listed_cards(listing: str, *, feed_in: bool = False) -> dict[tuple[str, str], str]:
    """The residential electricity cards ``listing`` links, or the ``feed_in``
    ones, by product name and region code, the first where it links two, each
    under a name of the month it is of (``_of_its_month``).

    Read in one pass: a search of the page for each product and region held
    Home Assistant's event loop for a minute on a page of 8 MiB.
    """
    link = _FEED_IN_CARD_RE if feed_in else _CARD_RE
    cards: dict[tuple[str, str], str] = {}
    for tag in _TAG_RE.finditer(listing):
        card = link.search(listing, tag.start(2), tag.end(2))
        if card is not None:
            cards.setdefault((tag[1], card[2]), _of_its_month(card[1]))
    return cards


def days_listed(listing: str, month: date) -> set[int] | None:
    """The days of ``month`` the cards ``listing`` links came out on, or
    ``None`` where it links none that says so. A name has no digit before its
    day, so nothing is read twice: this runs on Home Assistant's event loop."""
    found = re.findall(
        rf"-{month:%m%Y}-[^\"\s\d]{{0,60}}+(\d{{2}}){month:%m}(?=[-._])", listing
    )
    return set(map(int, found)) or None


def linked_first(listing: str, urls: list[str], until: date) -> list[str]:
    """``urls``, the names a product's card of the 1st may have, after the
    newest card of ``until``'s month that ``listing`` links under one of them.

    Mega files an SME card in two editions and links one: a later card of the
    month may be in the other, which the names of the 1st do not show.
    """
    first = until.replace(day=1)
    # A name without a day is the same on every one: the last one keeps it.
    dated = {
        card.rsplit("/", 1)[1]: (day, -n, card)
        for day in sorted(days_listed(listing, until) or ())
        if 1 <= day <= until.day
        for n, url in enumerate(urls)
        for card in [issued_on(url, first + timedelta(days=day - 1))]
    }
    if not dated:
        return urls
    names = re.finditer(rf"Mega-FR-EL-B2B-[A-Z]{{2}}-{until:%m%Y}-[^\"\s/?]*+", listing)
    linked = max((dated[m[0]] for m in names if m[0] in dated), default=None)
    if linked is None:
        return urls
    return [linked[2], *(name for name in urls if name != linked[2])]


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


async def holds_a_listed_card(session: aiohttp.ClientSession, listing: str) -> bool:
    """Whether the CDN holds the first card ``listing`` links."""
    url = next(iter(listed_cards(listing).values()), None)
    return url is not None and await is_filed(session, url)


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
    the later days are asked under the first of them that is filed: a Zen Fixed
    came out as "-Fix" on 15 May 2026, and the listing linked "-Fixed" the day
    before as in August.
    A later card the listing links goes before them (``linked_first``), and
    counts as issued on its own day: one of a day in between is older.
    """
    first = until.replace(day=1)
    month = [first + timedelta(days=n) for n in range(until.day)]
    for url in urls:
        if not await is_filed(session, url):
            continue
        issued = {
            next((day for day in month if issued_on(url, day) == url), first): url
        }
        names = [
            (day, issued_on(url, day))
            for day in month[1:]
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
