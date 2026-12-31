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

"""EnergyVision's document index: which version of a month's card is in
force on a day.

Since its script of 25 November 2026 (``tariefkaarten-new.min.js``, v2.29)
https://www.energyvision.be/nl-be/tariefkaart finds a month's card through
a document index: the document ids and files of a snapshot built into the
script, and the ids after it, each ``/nl-be/document/<id>`` redirecting to
its file, asked eight at a time until twelve in a row answer nothing. A
card's file is ``EV-<MMYY>-<code>-<nl|fr>[-<N>[_<DD><MM>]][_<k>].pdf``:
``N`` a later version of the card, from 2, with the day of the month it is
sold from, and ``_k`` Drupal's re-upload suffix. Per month, product and
version the index keeps the newest document, one with a day over one
without.

A later version is a new product version for the households signing from
its day: the Flemish 1.800 kWh card of December 2026 went up again on the
4th as ``EV-1226-GS1800V-nl-2_0412_1.pdf``, its welcome discount 0 EUR
where the first version gives 35. The first version is found by its name
(``energyvision._newest_upload``); this module gives the later ones.

The index is held for the process and asked again at most once an hour,
from the last document it holds on, as the listing's own script keeps it in
the browser: about twelve HEAD requests when nothing is new. The script
itself, whose snapshot moves when EnergyVision rebuilds it, is read again
once a day. It counts as read only once a walk has run to its end: a walk cut
short holds the snapshot and part of what came after it, and a version past
the cut would read as none, so until then a read raises, as a failed one does.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from typing import NamedTuple
from urllib.parse import unquote

import aiohttp
from yarl import URL

from ._energyvision_contracts import FEED_IN_CARDS_FROM, _CardDef, _ContractDef
from ._pdf import checked_request, error_text, fetch_text, shown_text
from .base import ExtractorError

_LOGGER = logging.getLogger(__name__)

SITE = "https://www.energyvision.be"
LISTING_URL = f"{SITE}/nl-be/tariefkaart"
_HOSTS = (URL(SITE).host or "",)

# The page and the script are remote text read on the event loop: each run a
# pattern reads is bounded, or it took the square of a long one's length, 7 s
# for 40 kB.
_SRC_RE = re.compile(r'src="([^"]{1,512})"')
_SCRIPT_RE = re.compile(r"/tariefkaarten[^/]*\.js")
_SNAPSHOT_RE = re.compile(r"docSnapshot:\{max:(\d{1,9}),files:\{")
_SNAPSHOT_FILE_RE = re.compile(r'(?<!\d)(\d{1,9}):"([^"]{1,512})"')
_SETTING_RE = r'{name}:(?:"([^"]{{1,200}})"|([\w./-]{{1,200}}+))[,}}]'
# The script's own pattern for a card's file, held to the file's name: tried
# from every "/EV-" of a long path, its ".+" took the square of its length,
# 2,2 s for 40.000 characters.
NAME_RE = re.compile(
    r"^EV-(\d{2})(\d{2})-(.+)-(nl|fr)(?:-(\d+)(?:_(\d{2})(\d{2}))?)?(?:_(\d{1,2}))?\.pdf$"
)
# The longest path a card's file is looked for in.
_MAX_PATH = 512
# Each product the script lists, its code and its other fields, which name
# its language (``energyvision._listed_codes`` reads the region and end).
PRODUCT_RE = re.compile(r'\{code:"([A-Z0-9-]+)",([^{}]*)')
_LANG_RE = re.compile(r'lang:"(nl|fr)"')
# Where the files of the index sit: a path anywhere else is not a card.
_FILES = "/sites/default/files/"
_MAX_VERSION = 9
# The script asks eight ids at a time and stops after twelve misses in a
# row, or three thousand ids past where it started.
_BATCH = 8
# What says no document is filed at an id. Any other refusal, a 403 or a 429,
# or a timeout, is asked again: counted as missing, as the browser's script
# counts it, it ended a walk early or passed over a card for good.
_MISSING = frozenset({404, 410})
# How ``checked_request`` refuses a redirect off the hosts it is held to.
_OFF_SITE = "its redirect is off the supplier's site"
_MAX_WALK = 3000
_TIMEOUT = 30
# How long one document is waited for, which only answers a redirect, and how
# long the index is read for in one go: the walk runs inside the probe, which
# the tick and the setup wait for, and a few addresses that hang held each of
# its batches for 30 s, minutes in all. A walk cut off goes on from there.
_DOCUMENT_TIMEOUT = 10
_READ_BUDGET_S = 60.0
# How long the walk and the script are held.
_WALK_TTL_S = 3600.0
_SCRIPT_TTL_S = 86400.0
# How long a failure stands for an index never read: every card of a tick, and
# a retry seconds later, would walk again; a retry a little later, as the live
# check and the card archive make, reads again.
_UNREAD_RETRY_S = 5.0


class Key(NamedTuple):
    """A card of the index: its month, product code, language and version."""

    month: str
    code: str
    lang: str
    version: int


@dataclass(frozen=True)
class Indexed:
    """The document the index keeps for a month, product and version."""

    path: str
    day: int | None
    doc: int


@dataclass
class _Held:
    """The index as last read: the script's snapshot and the documents
    walked after it, and when each was read on the event loop's clock."""

    snapshot: dict[int, str] = field(default_factory=dict)
    snapshot_max: int = 0
    walked: dict[int, str] = field(default_factory=dict)
    walked_to: int = 0
    documents: str = f"{SITE}/nl-be/document/"
    gap: int = 12
    # The (code, language) of each product the script lists.
    listed: frozenset[tuple[str, str]] = frozenset()
    script_at: float | None = None
    walked_at: float | None = None
    failed_at: float | None = None
    # A walk has run to its end, and what the last failed read raised.
    complete: bool = False
    error: str = ""
    # The ids that failed and are to be asked again, kept here so a walk cut
    # off before its end does not lose them.
    pending: set[int] = field(default_factory=set)
    lock: asyncio.Lock | None = None
    loop: asyncio.AbstractEventLoop | None = None


_HELD = _Held()
# The index a replay of a stored row reads (``replayed_index``).
_REPLAYED: ContextVar[dict[int, str] | None] = ContextVar(
    "energyvision_replayed_index", default=None
)


def forget() -> None:
    """Drop the index held, for a test."""
    global _HELD
    _HELD = _Held()


@contextmanager
def replayed_index(paths: Iterable[str]) -> Iterator[None]:
    """Inside this block the index is the card files among ``paths``, the
    ones a stored row was read on, in their order, and the site is not asked.

    For the card archive's replay, which reads no listing: the live index
    held for the run answered a row of an earlier day with a version it did
    not hold, and a row read on a later version found none to read."""
    files = {
        doc: card
        for doc, path in enumerate(paths, start=1)
        if (card := _card_path(path)) is not None
    }
    token = _REPLAYED.set(files)
    try:
        yield
    finally:
        _REPLAYED.reset(token)


def _walloon(code: str, lang: str) -> str:
    """The code a product is indexed under: a French card is Wallonia's, and
    from January 2027 its name drops the "-WAL" the code had until then."""
    return f"{code}-WAL" if lang == "fr" and not code.endswith("-WAL") else code


def listed_products(script: str) -> frozenset[tuple[str, str]]:
    """The code and language of each product the listing's script lists."""
    return frozenset(
        (_walloon(code, lang.group(1)), lang.group(1))
        for code, fields in PRODUCT_RE.findall(script)
        if (lang := _LANG_RE.search(fields)) is not None
    )


def _setting(script: str, name: str, default: str) -> str:
    found = re.search(_SETTING_RE.format(name=name), script)
    return default if found is None else found[1] or found[2]


def card_name(path: str) -> re.Match[str] | None:
    """The card's name ``path`` ends in, or None."""
    if len(path) > _MAX_PATH:
        return None
    return NAME_RE.match(path[path.rfind("/") + 1 :])


def _card_path(path: str) -> str | None:
    """``path`` where it is a card's file, else None."""
    path = unquote(path)
    return path if path.startswith(_FILES) and card_name(path) else None


async def _read_script(session: aiohttp.ClientSession, held: _Held) -> None:
    """Read the listing's script into ``held``: its snapshot and settings."""
    listing = await fetch_text(session, LISTING_URL, timeout=_TIMEOUT)
    linked = next(
        (src for src in _SRC_RE.findall(listing) if _SCRIPT_RE.search(src)), None
    )
    if linked is None:
        raise ExtractorError(
            f"EnergyVision: no listing script linked from {LISTING_URL}"
        )
    script_url = URL(LISTING_URL).join(URL(linked))
    if script_url.host not in _HOSTS:
        raise ExtractorError("EnergyVision: the listing script is not on its site")
    script = await fetch_text(session, str(script_url), timeout=_TIMEOUT)
    listed = listed_products(script)
    if not listed:
        raise ExtractorError("EnergyVision: the listing script lists no product")
    # Known before the snapshot is checked, so a product it does not list is
    # not failed by a script whose snapshot no longer reads.
    held.listed = listed
    snapshot = _SNAPSHOT_RE.search(script)
    end = -1 if snapshot is None else script.find("}}", snapshot.end())
    if snapshot is None or end < 0:
        raise ExtractorError(
            "EnergyVision: the listing script holds no document snapshot"
        )
    files_path = _setting(script, "filesPath", _FILES)
    documents = _setting(script, "documentPath", "/nl-be/document/")
    gap = _setting(script, "documentGap", "12")
    held.snapshot = {
        int(doc): path
        for doc, rel in _SNAPSHOT_FILE_RE.findall(script, snapshot.end(), end)
        if (path := _card_path(files_path + rel)) is not None
    }
    held.snapshot_max = int(snapshot.group(1))
    if documents.startswith("/") and not documents.startswith("//"):
        held.documents = SITE + documents
    held.gap = int(gap) if gap.isdecimal() and 0 < int(gap) <= 100 else 12


def _under_the_snapshot(held: _Held) -> None:
    """Drop what a walk held at or under a rebuilt snapshot where the
    snapshot speaks for it: a walked card of a month it covers that it does
    not name was taken down or replaced, and an id still to be asked under it
    is its to say. A later version of a month its window has moved past is
    kept, since nothing would find it again."""
    covered = {
        name.group(1, 2)
        for path in held.snapshot.values()
        if (name := card_name(path)) is not None
    }
    held.walked = {
        doc: path
        for doc, path in held.walked.items()
        if doc > held.snapshot_max
        or (name := card_name(path)) is None
        or name.group(1, 2) not in covered
    }
    held.pending = {doc for doc in held.pending if doc > held.snapshot_max}


async def _document(session: aiohttp.ClientSession, url: str) -> str | None:
    """The path of the file ``url`` redirects to, or None where nothing is
    filed there (``_MISSING``), and an empty path for a page or a document
    filed off the site, which are no card; any other answer raises."""
    try:
        async with checked_request(
            session, url, timeout=_DOCUMENT_TIMEOUT, head=True, hosts=_HOSTS
        ) as resp:
            if resp.status in _MISSING:
                return None
            if resp.status >= 400:
                raise ExtractorError(f"HTTP {resp.status} fetching {shown_text(url)}")
            path = resp.url.path
            return path if unquote(path).startswith(_FILES) else ""
    except ExtractorError as err:
        # Its redirect leaves the site: a document, but none of its files.
        # Any other refusal, to http or to the LAN, says the site is wrong.
        if str(err).endswith(_OFF_SITE):
            return ""
        raise
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ExtractorError(
            f"network error fetching {shown_text(url)}: {error_text(err)}"
        ) from err


async def _asked(
    session: aiohttp.ClientSession, held: _Held, ids: list[int]
) -> list[str | ExtractorError | None]:
    """What each of ``ids`` answered, eight at a time, a failure as such."""

    async def one(doc: int) -> str | ExtractorError | None:
        try:
            return await _document(session, f"{held.documents}{doc}")
        except ExtractorError as err:
            return err

    answers: list[str | ExtractorError | None] = []
    for at in range(0, len(ids), _BATCH):
        answers += await asyncio.gather(*(one(doc) for doc in ids[at : at + _BATCH]))
    return answers


def _found(held: _Held, doc: int, path: str) -> None:
    held.walked_to = max(held.walked_to, doc)
    card = _card_path(path)
    if card is not None:
        held.walked[doc] = card


async def _answers(session: aiohttp.ClientSession, held: _Held) -> bool:
    """Whether the site answers the snapshot's last document, a file or none:
    a batch with no such answer while it does is a run of documents that fail,
    which the walk passes over one by one."""
    try:
        return await _document(session, f"{held.documents}{held.snapshot_max}") != ""
    except ExtractorError:
        return False


async def _walk_on(session: aiohttp.ClientSession, held: _Held) -> None:
    """Ask the documents after the last one ``held`` knows of, as the
    listing's script does, keeping the cards' files and the ids that failed
    (``_Held.pending``). A failure counts towards the misses that end the
    walk. A site that answers none of a batch, or one page for all of it, as
    one down may, fails it: counted as documents, the pages took the walk to
    its end and hid every later card for a day."""
    # Three thousand past the snapshot, all walks together, as the script
    # bounds its own from the snapshot it holds.
    doc = max(held.snapshot_max, held.walked_to) + 1
    misses = 0
    while misses < held.gap and doc - held.snapshot_max <= _MAX_WALK:
        batch = list(range(doc, doc + _BATCH))
        doc += _BATCH
        answers = await _asked(session, held, batch)
        if all(
            answer == "" or isinstance(answer, ExtractorError) for answer in answers
        ) and not await _answers(session, held):
            raise next(
                (answer for answer in answers if isinstance(answer, ExtractorError)),
                ExtractorError(
                    f"network error fetching {held.documents}: a page, not a file"
                ),
            )
        for n, answer in zip(batch, answers, strict=True):
            if isinstance(answer, ExtractorError):
                held.pending.add(n)
                misses += 1
                continue
            # Answered now, it is asked no more.
            held.pending.discard(n)
            if answer is None:
                misses += 1
                # Asked again from the snapshot, a document gone is no card.
                held.walked.pop(n, None)
            else:
                misses = 0
                _found(held, n, answer)


async def _walk(session: aiohttp.ClientSession, held: _Held) -> None:
    """Walk on from the last document ``held`` knows of, then ask the ids
    that failed, in this walk or one cut off before, once more, walking on
    again from a document found then. An id still failing with a document
    found after it is passed over and asked again by the next walk; one past
    the last document found leaves the walk short of where the documents
    end, so it fails."""
    while True:
        await _walk_on(session, held)
        if not held.pending:
            return
        before = held.walked_to
        ids = sorted(held.pending)
        errors: dict[int, ExtractorError] = {}
        for n, answer in zip(ids, await _asked(session, held, ids), strict=True):
            if isinstance(answer, ExtractorError):
                errors[n] = answer
                continue
            held.pending.discard(n)
            if answer is None:
                held.walked.pop(n, None)
            else:
                _found(held, n, answer)
        past = [errors[n] for n in sorted(errors) if n > held.walked_to]
        if past:
            raise past[0]
        if errors:
            _LOGGER.debug("EnergyVision: documents %s passed over", sorted(errors))
        if held.walked_to <= before:
            return


@asynccontextmanager
async def _budget() -> AsyncIterator[None]:
    """Hold a read of the index to ``_READ_BUDGET_S``."""
    limit = asyncio.timeout(_READ_BUDGET_S)
    try:
        async with limit:
            yield
    except TimeoutError as err:
        if not limit.expired():
            raise
        raise ExtractorError(
            f"network error fetching {LISTING_URL}: no index within "
            f"{_READ_BUDGET_S:g} s"
        ) from err


async def index_files(session: aiohttp.ClientSession) -> dict[int, str]:
    """Every card file the listing's index holds, by document id, read
    again where it is due. A read that fails leaves what was held, which is
    served until the next is due. Before a walk has run to its end it raises
    ExtractorError, and while one waits after a failure, what that failure
    raised."""
    replayed = _REPLAYED.get()
    if replayed is not None:
        return dict(replayed)
    held = _HELD
    loop = asyncio.get_running_loop()
    if held.lock is None or held.loop is not loop:
        held.lock, held.loop = asyncio.Lock(), loop
    async with held.lock:
        now = loop.time()
        # After a read that failed, the next waits as long as a walk does,
        # where an index is held to serve meanwhile.
        wait = _WALK_TTL_S if held.complete else _UNREAD_RETRY_S
        if held.failed_at is not None and now - held.failed_at < wait:
            if not held.complete:
                raise ExtractorError(held.error)
            return held.walked | held.snapshot
        try:
            async with _budget():
                if held.script_at is None or now - held.script_at >= _SCRIPT_TTL_S:
                    await _read_script(session, held)
                    held.script_at = now
                    # Walked again from the snapshot: an id walked before may name
                    # another file now, and one passed over may answer.
                    held.walked_to, held.walked_at = held.snapshot_max, None
                    _under_the_snapshot(held)
                if held.walked_at is None or now - held.walked_at >= _WALK_TTL_S:
                    await _walk(session, held)
                    held.walked_at = now
                    held.complete = True
        except ExtractorError as err:
            # When it failed, not when it began: a timeout takes its 30 s.
            held.failed_at, held.error = loop.time(), str(err)
            if not held.complete:
                raise
            _LOGGER.debug("EnergyVision: document index not read again: %s", err)
        else:
            held.failed_at = None
        return held.walked | held.snapshot


def build_index(files: dict[int, str]) -> dict[Key, Indexed]:
    """The index the script builds of ``files``, a path by document id: per
    month, product code, language and version, the newest document, one
    whose name carries a day over one without. A day of another month than
    the card's is not one of its versions."""
    index: dict[Key, Indexed] = {}
    for doc, path in files.items():
        name = card_name(path)
        if name is None:
            continue
        month, year, code, lang, version, day, day_month, _upload = name.groups()
        if day is not None and int(day_month) != int(month):
            continue
        label = f"20{year}-{month}"
        if label >= f"{FEED_IN_CARDS_FROM:%Y-%m}":
            code = _walloon(code, lang)
        key = Key(label, code, lang, int(version) if version else 1)
        held = index.get(key)
        dated = day is not None
        if (
            held is None
            or (dated and held.day is None)
            or (dated == (held.day is not None) and doc > held.doc)
        ):
            index[key] = Indexed(path, int(day) if dated else None, doc)
    return index


def later_version(
    index: dict[Key, Indexed], code: str, lang: str, month: date, day: date
) -> Indexed | None:
    """The version after the first of ``month``'s card in force on ``day``,
    or None where the first is: the highest up from the second, each one
    with a day only from that day in its month. A month after ``day``'s has
    none in force."""
    label = f"{month:%Y-%m}"
    found: Indexed | None = None
    for version in range(2, _MAX_VERSION + 1):
        held = index.get(Key(label, code, lang, version))
        if (
            held is None
            or month > day.replace(day=1)
            or (
                month == day.replace(day=1)
                and held.day is not None
                and held.day > day.day
            )
        ):
            break
        found = held
    return found


def has_later_versions(
    index: dict[Key, Indexed], code: str, lang: str, month: date
) -> bool:
    """Whether ``month``'s card has a version after its first."""
    return Key(f"{month:%Y-%m}", code, lang, 2) in index


def indexed_as(contract: _ContractDef, card: _CardDef) -> tuple[str, str] | None:
    """The product code and language EnergyVision's document index files
    ``card`` under, or None where the card is not found through it: a Brusol
    card, or a product whose files are named another way."""
    if card.index_url is not None or not contract.file_name.startswith(
        "EV-{month}-{code}-{token}"
    ):
        return None
    region, _, lang = card.token.rpartition("-")
    return (f"{contract.code}-{region}" if region else contract.code), lang


async def index_of(
    session: aiohttp.ClientSession, contract: _ContractDef, card: _CardDef
) -> tuple[dict[Key, Indexed], str, str] | None:
    """The document index, with the code and language it files ``card``
    under, or None for a card it does not hold: one of a product the script
    does not list, whose documents its snapshot leaves out, so their later
    versions would go unseen once the script is built again. A failure
    raises."""
    names = indexed_as(contract, card)
    if names is None:
        return None

    def unlisted() -> bool:
        # Known once a script was read, a walk after it failing or not.
        return (
            _REPLAYED.get() is None and bool(_HELD.listed) and names not in _HELD.listed
        )

    held = _HELD
    # Not read again while its script is not due: an entry on no listed card
    # would otherwise keep the first list it saw, though a later one may list
    # its product.
    due = held.script_at is None or (
        held.loop is asyncio.get_running_loop()
        and held.loop.time() - held.script_at >= _SCRIPT_TTL_S
    )
    if unlisted() and not due:
        return None
    try:
        files = await index_files(session)
    except ExtractorError:
        if unlisted():
            return None
        raise
    if _REPLAYED.get() is None and names not in _HELD.listed:
        return None
    return build_index(files), *names


def indexed_url(indexed: Indexed) -> str:
    """The address of ``indexed``'s file."""
    return str(URL(SITE).with_path(indexed.path))


async def later_card(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    card: _CardDef,
    first: date,
    day: date,
) -> str | None:
    """The address of the version after the first of the card of the month
    starting ``first`` in force on ``day``, or None where the first is."""
    found = await index_of(session, contract, card)
    if found is None:
        return None
    later = later_version(*found, first, day)
    return None if later is None else indexed_url(later)
