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

"""Bolt's cards: which one is in force today, which one a past fixed month,
or day, is on, and the month a card names.

The listing links each current card under the day it applies from. On the
old file host a fixed card is filed under its month, and a card reissued
within it under the month with "_2". The first card of March 2026 is for the
1st to the 13th and says so in its title ("01/03/2026-13/03/2026 -
résidentiel"), and its reissue is for the 14th on ("14/03/2026 -
31/03/2026"). No other card on file names its days.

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

# A card the listing links, as year, slug, segment, region and the day it
# applies from: ("2026", "online", "res", "vlg", "20261201").
Listed = tuple[str, str, str, str, str]

# The day a listed card applies from.
_DAY_RE = re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})")

# A fixed card's suffix on the old host's listing: its month, and the number
# of a card reissued within it ("202603_2" from 14 March 2026).
_FIXED_SUFFIX_RE = re.compile(r"(\d{6})(?:_(\d+))?")

# The year folder, region and day of a card's address on the CDN, around its
# slug and segment: ".../2026/online_res_el_fr_vlg_20261201.pdf".
_CDN_DAY_RE = re.compile(r"([0-9]{4})/(\w+_)([A-Za-z]+)_([0-9]{8})\.pdf$")
# The region the listing links Bolt's own products under, for all three.
_FLANDERS = "vlg"
# The first day a card of Bolt's own is for one region: each one before is a
# single text for the three.
_PER_REGION_FROM = "20270101"

# The days a card is for, where its title names them.
_CARD_DAYS_RE = re.compile(
    r"(\d{2})/(\d{2})/(\d{4})\s*-\s*(\d{2})/(\d{2})/(\d{4})\s*-\s*"
    r"(?:résidentiel|professionnel)"
)


def _first_day(stamp: str) -> date | None:
    """The day ``stamp``, "20261201", names, or None for a stamp that is no
    day."""
    found = _DAY_RE.fullmatch(stamp)
    if found is None:
        return None
    try:
        return date(*map(int, found.groups()))
    except ValueError:
        return None


def card_in_force(
    listed: Iterable[Listed], slug: str, segment: str, region: str, today: date
) -> Listed | None:
    """The card of ``slug`` and ``segment`` in force on ``today`` among those
    the listing links: the latest to apply from ``today`` or before, filed
    under ``region`` where the listing links one there, else under Flanders,
    the only region it links Bolt's own products under. None where it links
    neither. A card linked before its first day is not in force yet: the card
    before it still bills.

    From January 2027 the Flemish one is for Flanders alone, and the region's
    own is filed beside it, linked or not, so its address is given. It is
    given too where the region's link is still a month behind the Flemish
    one, but not for a Flemish card reissued within the month."""
    in_force = [
        card
        for card in listed
        if card[1].lower() == slug
        and card[2].lower() == segment
        and (first := _first_day(card[4])) is not None
        and first <= today
    ]
    own, flemish = (
        max(
            (card for card in in_force if card[3].lower() == code),
            key=lambda card: card[4],
            default=None,
        )
        for code in (region, _FLANDERS)
    )
    if flemish is None or flemish[4] < _PER_REGION_FROM:
        return own or flemish
    if own is not None and own[4][:6] >= flemish[4][:6]:
        return own
    year, name, kind, _code, day = flemish
    return year, name, kind, region, day


def flemish_card_instead(url: str, err: BaseException) -> str | None:
    """The address of the Flemish card to read in place of a region's own at
    ``url``, where ``err``, what reading that one raised, says Bolt files
    none, or None. Its CDN answers a file it does not hold with a 403, as it
    would a reader it turned away: only the Flemish card, read off the same
    host, tells the two apart, and it says whom it is for. Plenty Online has
    no January 2027 card for Wallonia and Brussels."""
    found = _CDN_DAY_RE.search(url)
    if (
        found is None
        or found.group(3) == _FLANDERS
        or found.group(4) < _PER_REGION_FROM
        or not str(err).startswith(("HTTP 403 ", "HTTP 404 ", "HTTP 410 "))
    ):
        return None
    year, name, _region, day = found.groups()
    return f"{url[: found.start()]}{year}/{name}{_FLANDERS}_{day}.pdf"


def beside_card(url: str, card_url: str) -> str:
    """``url``, the card in force another is priced on, as it was for the one
    at ``card_url``: the card filed under that one's own day where the listing
    links a later one. The Online card moves to January 2027 on its own, and
    Plenty Online's December card is priced on December's. That one is filed
    under Flanders whichever region the later card is for: Bolt linked no
    Online card under another up to then. An address on the old file host
    names no day and is left as it is."""
    later, own = _CDN_DAY_RE.search(url), _CDN_DAY_RE.search(card_url)
    if later is None or own is None or later.group(4) <= own.group(4):
        return url
    year, day = own.group(1), own.group(4)
    region = later.group(3) if day >= _PER_REGION_FROM else _FLANDERS
    return f"{url[: later.start()]}{year}/{later.group(2)}{region}_{day}.pdf"


def fixed_suffix(
    listed: Iterable[tuple[str, str, str, str]], slug: str, segment: str, month: str
) -> str:
    """``month``, or its highest reissue among the cards the old host's
    listing links (``listed``, as folder, slug, segment and version) for the
    fixed card of ``slug`` and ``segment``, "202603_2" where it links that:
    the card in force."""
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


def publication_month(text: str) -> str:
    """The card's "<Month> <Year>" header, verbatim, or the subscription month
    the sheets of a January 2027 card name: "Mois de souscription : Janvier 2027
    Origine de l'électricité : Durable".

    The accented-letter classes span the whole Latin-1 range rather than
    the handful of accents French month names actually use. Bolt's August
    2026 fixed card prints "Aôut 2026" - the circumflex on the wrong vowel
    - and an exact `[a-zéèû]` class dropped the label to "" on a typo that
    changes nothing about the card's meaning. Besides the display label
    (diagnostics, the snapshot_publication attribute) it checks that a card
    and the index card it is priced on are the same month's, and it names
    the quarter an index table should be (``check_quarter_table``), so a
    blank label can refuse a card a misspelt one reads.
    """
    match = re.search(
        r"^(?:Mois de souscription\s*:\s*)?([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]+\s+\d{4})"
        r"\s*(?:/|Origine\b)",
        text,
        re.MULTILINE,
    )
    return match.group(1) if match else ""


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
