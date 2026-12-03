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

"""Bolt's fixed cards: which one a month, or a day, is on.

A fixed card is filed under its month, and a card reissued within it under
the month with "_2". The first card of March 2026 is for the 1st to the 13th
and says so in its title ("01/03/2026-13/03/2026 - résidentiel"), and its
reissue is for the 14th on ("14/03/2026 - 31/03/2026"). No other card on file
names its days.

The functions take the reader and the address builder from ``bolt.py``, so
the card is read through the same fetch helper the rest of the provider uses.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable
from datetime import date, timedelta

from ._pdf import is_missing_card_error, is_transient_fetch_error
from .base import ExtractorError

# Reads a card's text off its address.
TextReader = Callable[[str], Awaitable[str]]
# The address of the card filed under a suffix: "202603", "202603_2".
CardUrl = Callable[[str], str]

# A fixed card's suffix on the listing: its month, and the number of a card
# reissued within it ("202603_2" from 14 March 2026).
_FIXED_SUFFIX_RE = re.compile(r"(\d{6})(?:_(\d+))?")

# The days a card is for, where its title names them.
_CARD_DAYS_RE = re.compile(
    r"(\d{2})/(\d{2})/(\d{4})\s*-\s*(\d{2})/(\d{2})/(\d{4})\s*-\s*"
    r"(?:résidentiel|professionnel)"
)


def fixed_suffix(
    listed: Iterable[tuple[str, str, str, str]], slug: str, segment: str, month: str
) -> str:
    """``month``, or its highest reissue among the cards the listing links
    (``listed``, as folder, slug, segment and version) for the fixed card of
    ``slug`` and ``segment``, "202603_2" where it links that: the card in
    force."""
    reissues = [
        int(found.group(2))
        for folder, card_slug, card_segment, version in listed
        if folder.lower() == "fix"
        and card_slug.lower() == slug
        and card_segment.lower() == segment
        and (found := _FIXED_SUFFIX_RE.fullmatch(version)) is not None
        and found.group(1) == month
        and found.group(2) is not None
    ]
    return f"{month}_{max(reissues)}" if reissues else month


def card_days(text: str) -> tuple[date, date] | None:
    """The first and last day a card's title says it is for, or None where
    it names its month instead, or days no calendar has."""
    found = _CARD_DAYS_RE.search(text)
    if found is None:
        return None
    day, month, year, last_day, last_month, last_year = map(int, found.groups())
    try:
        return date(year, month, day), date(last_year, last_month, last_day)
    except ValueError:
        return None


async def _read(read: TextReader, url: str) -> str | None:
    """The card's text, or None where Bolt has no such card. A transient
    failure raises, so the caller retries rather than takes it as absent."""
    try:
        return await read(url)
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
        return None


async def _read_filed(read: TextReader, url: str) -> str | None:
    """The card's text, or None where Bolt files no card at ``url``: its
    CDN answers a reissue it never made with a 404 (checked 3 December
    2026). Any other failure raises, a web page served in the card's place
    or a card that would not read included, since an answer of None is
    kept for good as a month with one card."""
    try:
        return await read(url)
    except ExtractorError as err:
        message = str(err)
        if message.startswith("HTTP ") and is_missing_card_error(message):
            return None
        raise


async def card_on_last_day(
    read: TextReader, url_of: CardUrl, year_month: date
) -> tuple[str, str] | None:
    """The address and text of the card in force on the last day of
    ``year_month``, or None where Bolt has none: the month's card, or its
    reissue where the month's card names days ending before the month does.
    """
    month = f"{year_month:%Y%m}"
    following = date(
        year_month.year + (year_month.month == 12), year_month.month % 12 + 1, 1
    )
    for suffix in (month, f"{month}_2"):
        url = url_of(suffix)
        text = await _read(read, url)
        if text is None:
            return None
        if _CARD_DAYS_RE.search(text) is None:
            return url, text
        days = card_days(text)
        if days is None:
            return None
        if days[1] >= following - timedelta(days=1):
            return url, text
    return None


async def card_on_day(
    read: TextReader, url_of: CardUrl, day: date
) -> tuple[str, str] | None:
    """The address and text of the card in force on ``day``, for a month
    Bolt reissued its card in, or None for a month with one card: the one
    whose title names days that hold ``day``. A month whose reissue does not
    say which days each card is for has no answer either, and its month's
    card stands. A read that fails other than on Bolt's 404 raises."""
    month = f"{day:%Y%m}"
    reissue_url = url_of(f"{month}_2")
    reissue = await _read_filed(read, reissue_url)
    if reissue is None:
        return None
    first_url = url_of(month)
    first = await _read_filed(read, first_url)
    for url, text in ((first_url, first), (reissue_url, reissue)):
        days = None if text is None else card_days(text)
        if text is not None and days is not None and days[0] <= day <= days[1]:
            return url, text
    return None
